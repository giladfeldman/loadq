#!/usr/bin/env python3
"""loadq - one machine-wide queue for heavy work, shared by every Claude Code session. Windows, per user.

The problem it answers (measured 2026-11-16): every session, subagent, test runner and
worker pool sizes its parallelism as if it had the laptop to itself. Twenty of them at once ask for
far more CPU and memory than exists, Windows starts paging, everything slows together, timeouts fire,
work is retried, and the retries add more load. loadq closes that loop: heavy work asks for tokens
from one shared budget before it starts, and waits its turn when the budget is spent.

Design in one breath
  * One budget per machine (CPU tokens + a memory floor), kept in a SQLite file every process can
    open. No daemon: each waiting client does the bookkeeping itself, and a lease whose process has
    died is removed by the next client that looks (liveness = PID + creation time, so a reused PID
    never keeps a dead lease alive).
  * Connected tasks share one lease. `loadq run` exports LOADQ_LEASE; anything started inside it
    (a test that launches a server, a script that launches workers, a nested `loadq run`) runs on
    the parent's tokens instead of queueing again. That is the GNU make jobserver rule, and it is
    what prevents the classic nested deadlock (parent holds the only token, child waits for one).
  * Fair between sessions. Waiting requests are ordered by priority, then by how much the requesting
    group (a session and all its subagents and subsessions) already runs, then by arrival. Waiting
    raises priority over time, so nothing starves.
  * Contained. Each admitted command runs in a Windows Job Object with kill-on-close: when the runner
    dies (session closed, tool timeout, crash), the whole process tree dies with it, so no orphan
    keeps eating CPU for a day. Batch work runs at below-normal priority, so the foreground stays usable.
  * Width is handed down. The command is told how many workers it may use (LOADQ_WIDTH plus the usual
    OMP/MKL/OpenBLAS/R/pytest-xdist variables), and an optional hard CPU cap enforces it.

Commands
  run [--cpu N] [--mem MB] [--prio interactive|normal|batch] [--group G] [--label L]
      [--max-wait SEC] [--hard-cap] [--quick] -- COMMAND...   queue, then run COMMAND under a lease
  status [--json]                                    budget, pressure, running and waiting work
  width                                              tokens of the current lease (1 if none)
  history [--n N]                                    recent finished runs: wait and run times
  hook pre-tool [--enforce]                          Claude Code PreToolUse hook (stdin JSON)
  reap                                               drop leases whose process is gone
  present on|off|status [--hours H]                  presenting mode: queued runs above 512 MB / 1 CPU wait
  --self-test                                        prove the behaviour above, with controls
Exit codes: COMMAND's own code; 75 = gave up waiting (--max-wait); 2 = usage error.
State: %LOADQ_HOME% or %LOCALAPPDATA%\\loadq (state.db, config.json).
"""
from __future__ import annotations

import argparse
import contextlib
import ctypes
import calendar
import json
import os
import random
import re
import sqlite3
import subprocess
import sys
import time
import uuid
from collections.abc import Iterable, Iterator
from ctypes import wintypes

IS_WIN = os.name == "nt"
NCPU = os.cpu_count() or 4
DEFAULTS = {
    # stop|report|off: Compose containers an ended session started (d-c306ac). report by default (consult round 14):
    # ownership is inferred from folder and start time, so a stack started from another terminal could be stopped
    "session_end_docker": "report",
    # Settings that replaced one machine's folder layout (public release 2026-12-14); empty = not used.
    "projects_root": "",              # folder holding the user's projects (also LOADQ_PROJECTS_ROOT)
    "launcher": "",                   # a loadq.py the hook's advice names instead of the installed program
    "issue_logger": None,             # a command (list) given `add --title ...` for recurring self-check issues
    "cpu_tokens": max(2, NCPU - 4),   # leave headroom for the UI, the sessions themselves and Windows
    "mem_floor_mb": 3072,             # never admit work that would push available RAM below this
    "commit_ratio_ceiling": 99,       # retired as a gate 2026-11-19 (owner chose the big slot): it was 1.5x and
                                      # was exceeded on 54 of 54 ticks by the open sessions alone, so every request
                                      # above the lane size waited for an empty queue (16.8 h measured). A value
                                      # in config.json brings it back.
    "commit_reserve_mb": 4096,        # commit headroom (limit - total) to keep after the request; checked on the
                                      # full path and the big slot only: the progress path (idle queue) and the
                                      # lane ignore it, and with no headroom reading (None: not on
                                      # Windows, where pressure() has no such key) it passes
    # Big slot (owner 2026-11-19, consult round 4): a request above the lane size that has waited big_after_s
    # (awake) may start with the free-RAM floor easing from mem_floor_mb to big_floor_mb over big_ease_s; one
    # such request at a time, the longest waiter first; for big_drain_s the lane shrinks to 1 place so queued
    # small work frees memory for it; after that small work runs normally and a big request that fits may go.
    "big_after_s": 3600,
    "big_ease_s": 3600,
    "big_floor_mb": 1024,
    "big_drain_s": 3600,
    # Hold limit (d-9c1519, d-7516b6): retired as a rule 2026-12-17 by the reservation (reserve_strict_s); kept
    # so an older copy that reads this config keeps its own behaviour.
    "hold_max_s": 7200,
    # The reservation (consult round 16, 2026-12-17): the first request that cannot start gets a start time; after
    # it has waited this long (awake), only runs that end before that time may pass it.
    "reserve_strict_s": 5400,
    # Counting real CPU use (owner, 2026-12-17): a run's tokens follow its measured use; these two limits keep the
    # laptop responsive when idle runs wake together. Booked tokens may reach burst_factor x cpu_tokens; nothing new
    # starts while the whole machine is busier than busy_stop.
    "burst_factor": 2.0,
    "busy_stop": 0.85,
    "charge_grace_s": 300,  # awake seconds after a start before a live charge may fall (CHARGE_GRACE_S)
    # Waiting notice (owner approved with the big slot 2026-11-19; built 2026-11-26): once at each of these
    # awake waits the request says what holds it - to its session, in the trace, in `status` and the report.
    "notice_wait_min": 60,
    "notice_long_wait_min": 120,
    "default_mem_mb": 1024,
    "aging_s": 600,                   # every 10 min of waiting lifts a request one priority step
    "recent_start_s": 60,             # memory promised to just-started leases not yet visible in counters
    "poll_s": 1.0,
    "min_lane": 2,                    # this many queued tasks always run, whatever the memory gauges say
                                      # (2026-11-17: under outside load, a one-at-a-time rule stalled 6 jobs 75 min)
    "long_run_s": 1800,               # a task running longer than this no longer holds a lane place
    # Short runs (owner directive 2026-11-17: "nothing should be running for long ... less than an hour").
    "task_ttl_min": 60,               # every queued task is stopped, whole tree, after this
    "service_ttl_min": 60,            # same for servers a test needs
    "max_ttl_min": 60,                # --ttl-min above this is lowered to it (raise here, deliberately)
    "task_mem_cap_mb": 12288,         # Job Object memory cap per task tree (allocations past it fail)
    # Hog watch: any process tree, queued or not, using this much for longer than hog_min is reported.
    "hog_min": 60, "hog_cores": 0.5, "hog_mb": 1024,
    "hog_gap_min": 35,                # a sample gap longer than this ends a hog stretch (the task was not running)
    # Keys the code read with a default of its own, so a config.json value skipped the number check (d-5387f6):
    "lane_mem_mb": 2048,              # a request up to this size is "small": it may use a lane place
    "ack_s": 30,                      # an admitted request its own client never picked up goes back to waiting
    "mem_cap_floor_mb": 4096,         # the measured-peak memory cap is never set below this
    # Quick lane (d-8e9bcc, owner "Yes, fix it here" 2026-12-04). A run declared --quick (known to take under a
    # minute) may start while the RAM floor or a full lane holds the line: 2-3 Dec a 15 s R run waited 68 min, and
    # 316 of 858 runs of <= 60 s and <= 300 MB in the history waited over 10 min. Label history foresaw only 7 of
    # those 316, so the lane is declared, and the declaration is enforced: a quick run is stopped at quick_ttl_min.
    "quick_mem_mb": 512,              # a quick request (declared or measured peak) is at most this size
    "quick_ttl_min": 5,               # ...and is stopped after this many minutes, whatever --ttl-min says
    "quick_floor_mb": 1024,           # ...and starts only while this much RAM stays free after it
    "quick_slots": 1,                 # quick runs at a time; they hold no lane place
    # Presenting mode (owner 2026-12-04: he teaches and presents from this laptop; ~30 sessions and the queue made it
    # lag). While it is on, a queued request above present_mem_mb or present_cpu is HELD (never a running job
    # killed), and running work is capped at present_tokens CPU tokens. Switched on by `loadq present on`, by the
    # flag file, or by detection: Windows presentation mode / a full-screen app / Focus (quiet time) / a duplicated
    # or projector-only display; an extended display counts only with present_extended.
    "present_mem_mb": 512,            # a request up to this size (and present_cpu) still passes: the small quick lane
    "present_cpu": 1,
    "present_tokens": 2,              # CPU tokens that may be in use at all while presenting
    "present_default_h": 4,           # `loadq present on` lasts this many hours unless --hours says otherwise
    "present_auto": True,             # detect presenting from Windows (False: the manual switch only)
    "present_extended": False,        # an extended display (a desk monitor) is not presenting by itself
    "_live_present": False,           # set True by config() only: decide() then reads the presenting state itself
}
SELFTEST_MIN_FREE_MB = 4000
VERSION = "1.0.0"  # the release version (CHANGELOG.md); `loadq version`
PROTO = 3  # lease rows written by this version; older waiters decide only for themselves and are skipped
FORCE_VER = 3  # first row version whose waiting program honours `start-now` (2026-12-14: a version-2 waiter
               # ignored the flag, and the window showed it "Starting" for hours)


def force_honoured(r: dict) -> bool:
    """A start-now mark counts only when the program waiting on the row reads it."""
    return bool(r.get("force")) and (r.get("ver") or 0) >= FORCE_VER
PRIO = {"interactive": 0, "normal": 1, "batch": 2}
WIDTH_VARS = ("LOADQ_WIDTH", "OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS",
              "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS", "MC_CORES",
              "PYTEST_XDIST_AUTO_NUM_WORKERS", "UV_CONCURRENT_BUILDS")


def home() -> str:
    h = os.environ.get("LOADQ_HOME") or os.path.join(
        os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "loadq")
    os.makedirs(h, exist_ok=True)
    return h


# ---------------------------------------------------------------- notes to sessions (owner 2026-12-14)
# What happens to a session's queued work outside that session (started early or cancelled from the window or
# another session, a ticket waiting for hours) is left as a note for it. Each note is its own file,
# notices/<session id>.<unique>, written whole and renamed into place: two writers never overwrite each other and a
# reader never sees half a note (consult round 14: one shared file read-modified-written lost and repeated notes).
# The PreToolUse hook's shell filter tests whether any <session id>.* file exists, so a session with no note starts
# nothing extra; with a note, the hook hands it to the session on its next shell command, and `loadq wait` prints it
# too. A reader claims each note by renaming it first, so a note is delivered once. Delivery is best effort: a
# reader killed between its claim and its reply loses that note, and notes older than a day are dropped unread.
NOTICE_MAX, NOTICE_TTL_S, NOTICE_CLAIM_S = 12, 86400, 120
SID = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{7,79}")


def notice_dir() -> str:
    return os.path.join(home(), "notices")


def _notice_files(d: str, sid: str | None = None) -> list:
    """(name, mtime) of the note files in `d` (for `sid`, or all), oldest first; claimed files included."""
    out = []
    try:
        with os.scandir(d) as it:
            for e in it:
                if sid is None or e.name.startswith(sid + "."):
                    try:
                        out.append((e.name, e.stat().st_mtime))
                    except OSError:
                        pass
    except OSError:
        pass
    return sorted(out, key=lambda x: (x[1], x[0]))


def _sweep_notices(d: str, now: float) -> None:
    """Drop notes nobody collected within NOTICE_TTL_S (a session that ended, or was cleared, never reads them)."""
    for name, mt in _notice_files(d):
        if now - mt > NOTICE_TTL_S:
            try:
                os.remove(os.path.join(d, name))
            except OSError:
                pass


def post_notice(sid: str, text: str, skip_self: bool = True) -> bool:
    """Leave `text` for session `sid` (at most NOTICE_MAX waiting notes, the oldest dropped; never raises).
    skip_self: a session is not told about what it did itself."""
    sid = str(sid or "")
    if not SID.fullmatch(sid) or (skip_self and sid == os.environ.get("CLAUDE_CODE_SESSION_ID")):
        return False
    try:
        d = notice_dir()
        os.makedirs(d, exist_ok=True)
        now = time.time()
        _sweep_notices(d, now)
        # one line, no control characters: the text reaches the session as hook context (consult round 14 L8)
        clean = " ".join(str(text).split())[:300]
        name = f"{sid}.{time.time_ns():020d}-{os.getpid()}-{uuid.uuid4().hex[:8]}.n"
        tmp = os.path.join(d, f".{name}.tmp")  # starts with '.', so no reader or the hook filter sees it
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"t": now, "text": clean}) + "\n")
        os.replace(tmp, os.path.join(d, name))
        waiting = [n for n, _ in _notice_files(d, sid) if n.endswith(".n")]
        for old in waiting[:-NOTICE_MAX]:
            try:
                os.remove(os.path.join(d, old))
            except OSError:
                pass
        trace("notice", to=sid, text=clean[:160])
        return True
    except OSError:
        return False


def _claim_time(name: str, mt: float) -> float:
    """When a `.taking-` claim was made: from its name (`.taking-t<epoch>-`), else the file's mtime (old format)."""
    m = re.search(r"\.taking-t(\d{9,11})-", name)
    return float(m.group(1)) if m else mt


def take_notices(sid: str, now: float | None = None) -> list:
    """The notes waiting for `sid`, oldest first, removed as they are read. Each note file is claimed by renaming
    it first, so two readers never both deliver it; a claim left behind by a reader that died is taken over after
    NOTICE_CLAIM_S. Notes older than NOTICE_TTL_S, and records that are not a note, are dropped. Never raises."""
    sid = str(sid or "")
    if not SID.fullmatch(sid):
        return []
    now = time.time() if now is None else now
    d = notice_dir()
    out = []
    for name, mt in _notice_files(d, sid):
        if not (name.endswith(".n") or (".taking-" in name and now - _claim_time(name, mt) > NOTICE_CLAIM_S)):
            continue
        base = name.split(".taking-")[0]
        # The claim time goes in the name: a rename keeps the note's old mtime, so aging a claim by mtime let a
        # second reader take over a claim made a moment ago and deliver the note twice (review 2026-12-14).
        mine = os.path.join(d, f"{base}.taking-t{int(now)}-{os.getpid()}-{uuid.uuid4().hex[:6]}")
        try:
            os.replace(os.path.join(d, name), mine)
        except OSError:
            continue  # another reader claimed it first
        try:
            with open(mine, encoding="utf-8") as fh:
                for ln in fh:
                    try:
                        n = json.loads(ln)
                        t, text = float(n["t"]), n["text"]
                    except (ValueError, TypeError, KeyError, IndexError):
                        continue  # not a note record (consult round 14: `[]` used to raise inside the hook)
                    if isinstance(text, str) and text and now - t <= NOTICE_TTL_S:
                        out.append(text)
        except OSError:
            pass
        try:
            os.remove(mine)
        except OSError:
            pass
    if out:
        trace("notice_taken", to=sid, n=len(out))
    return out


def notices_text(notes: list) -> str:
    return "loadq news about this session's queued work:\n" + "\n".join("- " + n for n in notes) if notes else ""


def actor() -> str:
    """Who did an action, as the note names it."""
    sid = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    return f"another Claude Code session ({sid[:8]})" if sid else "the user (queue window or terminal)"


def claude_dir() -> str:
    """Claude Code's settings folder: CLAUDE_CONFIG_DIR when set, else ~/.claude (as Claude Code resolves it)."""
    return os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")


def advice_cmd(ps: bool, cfg: dict | None = None) -> str:
    """How the hook's advice tells Claude to call loadq, in that shell's syntax: the `launcher` setting (a .py
    started with python) when set, else this loadq.exe, else python with this file. Always a full path, so the
    advice works whether or not loadq is on PATH."""
    cfg = config() if cfg is None else cfg
    target = str(cfg.get("launcher") or "")
    path = target or self_cmd()[-1]  # the .py to start with python, or (frozen, no launcher) loadq.exe itself
    is_py = path.lower().endswith(".py")
    if not is_py:
        import shutil
        found = shutil.which("loadq")
        try:
            if found and os.path.samefile(found, path):
                return "loadq"  # on PATH and the same program: the short form (every advice costs tokens)
        except OSError:
            pass
    path = path.replace("/", "\\") if ps else path.replace("\\", "/")
    # a path with a character double quotes still expand ($, a backtick, `"`, bash's `!`) goes in single quotes,
    # which both shells take literally (consult round 14: a launcher under C:\Tools\$Team was expanded)
    if any(ch in path for ch in '$`"!'):
        q = "'" + (path.replace("'", "''") if ps else path.replace("'", "'\\''")) + "'"
    else:
        q = f'"{path}"'
    if is_py:
        return f"python {q}"
    return f"& {q}" if ps else q


def projects_root(cfg: dict | None = None) -> str:
    """The folder that holds the user's projects (`projects_root` setting or LOADQ_PROJECTS_ROOT; empty when
    unset). Sessions there are named by their sub-folder, and a session at that root claims no project beneath it."""
    cfg = config() if cfg is None else cfg
    return str(cfg.get("projects_root") or os.environ.get("LOADQ_PROJECTS_ROOT") or "").rstrip("\\/")


def task_name() -> str:
    """The scheduled task's name; LOADQ_TASK_NAME lets an install test use its own and never touch the real one."""
    return os.environ.get("LOADQ_TASK_NAME") or "loadq-tick"


def app_path() -> str:
    """The installed copy every caller runs (d-046f87). Only `install` replaces it, after the candidate
    compiles and its checks pass, so an edit in progress in the source folder never reaches the queue
    (2026-11-18: a stray NUL byte in the source broke every loadq call for about a minute)."""
    return os.path.join(home(), "app", "loadq.py")


def repo_dir() -> str:
    """The source folder (measure/). The installed copy finds it in app/source.json."""
    here = os.path.dirname(os.path.abspath(__file__))
    for d in (here, os.path.dirname(here)):
        if os.path.isdir(os.path.join(d, "measure")):
            return d
    try:
        with open(os.path.join(here, "source.json"), encoding="utf-8") as fh:
            return json.load(fh)["repo"]
    except (OSError, ValueError, KeyError):
        return here


# ---------------------------------------------------------------- trace: one line per event, never a cost
# Owner 2026-11-18: "we should be able to know everything about this queuing system". Every decision loadq
# takes is appended to LOADQ_HOME/trace.jsonl: who called (Claude Code session, process, folder), what was
# queued, why it waits (the predicate that actually failed), when and by which path it started, every charge
# change, every stop, how it ended, and every `wait` call (so a polling loop shows up). Cost per event: one
# file append in this process, no program started. A trace failure never changes what loadq does.
TRACE_MAX_BYTES = 20 << 20   # then the file moves to trace-archive/ (never deleted) and a new one starts
_trace_ctx: dict = {}


_held: dict = {"on": False, "events": [], "after": []}


def hold_begin() -> None:
    """From here until hold_commit()/hold_drop(), traced events and deferred file writes wait: they belong to a
    state-file transaction and must not happen if it rolls back (d-089c57: a round that raised after reap() had
    traced a removal re-reaped the same entry later and traced it twice)."""
    _held.update(on=True, events=[], after=[])


def hold_commit(skip: set | frozenset = frozenset()) -> list[str]:
    """Write the held events (except those whose id is in skip) and run the deferred writes; returns the ids of
    the events whose trace write reported success."""
    evs, after = _held["events"], _held["after"]
    _held.update(on=False, events=[], after=[])
    written = []
    for rec in evs:
        if rec.get("eid") in skip:
            continue
        if _trace_write(rec) and rec.get("eid"):
            written.append(rec["eid"])
    for fn in after:
        try:
            fn()
        except Exception as e:  # a deferred bookkeeping write never breaks the caller
            trace("deferred_error", why=repr(e)[:200])
    return written


def hold_drop() -> None:
    _held.update(on=False, events=[], after=[])


def defer(fn) -> None:
    """Run fn once the open transaction commits (now, when none is open)."""
    if _held["on"]:
        _held["after"].append(fn)
    else:
        fn()


_pending_done: list[str] = []  # ids of events the trace write reported done, copies still in pending_trace


def read_stdin_json():
    """Hook input as JSON. Read as bytes and decoded utf-8-sig: a PowerShell 5.1 pipe starts it with a byte-order
    mark, which json.load(sys.stdin) rejects, so the hook failed open (d-ed2b2f)."""
    raw = sys.stdin.buffer.read() if hasattr(sys.stdin, "buffer") else sys.stdin.read().encode("utf-8")
    return json.loads(raw.decode("utf-8-sig") or "{}")


TXN_RETRY_S = 300  # d-328c81: past the connection's 60 s busy timeout, BEGIN is retried this long, then raised


def txn_begin(c) -> None:
    """BEGIN IMMEDIATE. Under heavy contention (~130 queued tickets, 2026-12-07) the 60 s busy timeout ran out
    and 'database is locked' crashed the caller; it now retries with a short back-off before giving up."""
    t0 = time.time()
    while True:
        try:
            c.execute("BEGIN IMMEDIATE")
            break
        except sqlite3.OperationalError as e:
            if "locked" not in str(e) and "busy" not in str(e) or time.time() - t0 > TXN_RETRY_S:
                raise
            time.sleep(0.2 + random.random() * 0.8)
    hold_begin()


def txn_commit(c) -> None:
    """Commit, then write the transaction's held events. A process killed between the two (d-025507) would lose
    them while the state change stands, so each held event is first stored in pending_trace INSIDE the
    transaction (both happen or neither), with an event id; the trace line carries the same id. Copies already
    written are removed in the process's next transaction (no extra lock), the rest by the self-check, which
    writes any copy the trace lacks (recover_pending)."""
    evs = _held["events"]
    rows = []
    for rec in evs:
        rec["eid"] = uuid.uuid4().hex[:12]
        rows.append((rec["eid"], rec["t"], time.time(), json.dumps(rec, separators=(",", ":"), default=str)))
    try:
        if rows:
            c.executemany("INSERT INTO pending_trace(id, t, tc, rec) VALUES (?,?,?,?)", rows)
        done = _pending_done[:500]
        if done:
            c.execute(f"DELETE FROM pending_trace WHERE id IN ({','.join('?' * len(done))})", done)
    except sqlite3.OperationalError as e:
        if "no such table" not in str(e):  # a state file made before this table: no copies kept this once
            raise
        rows, done = [], []
    c.execute("COMMIT")
    del _pending_done[:len(done)]
    gone: set = set()
    if rows:
        # copies the self-check already wrote and removed (this process stalled over a minute after COMMIT, e.g.
        # across sleep) are not written a second time (consult round 9)
        ids = [r[0] for r in rows]
        try:
            have = {x[0] for x in c.execute(f"SELECT id FROM pending_trace WHERE id IN ({','.join('?' * len(ids))})",
                                            ids)}
            gone = set(ids) - have
        except sqlite3.Error:
            gone = set()
    # only events the trace write reported done leave pending_trace: a failed write (disk full, file held) stays
    # for the self-check to write (consult round 9: every id was released whether or not it was written)
    _pending_done.extend(hold_commit(gone))


def recover_pending(c, now: float, min_age: float = 60.0) -> int:
    """Write the held events of transactions whose process died between COMMIT and its trace write (d-025507):
    copies in pending_trace committed over `min_age` s ago whose event id is not in the trace. Each is written
    once, marked recovered; every checked copy is then removed. Returns how many were written."""
    rows = c.execute("SELECT id, t, rec FROM pending_trace WHERE tc < ?", (now - min_age,)).fetchall()
    if not rows:
        return 0
    since = min(r[1] for r in rows) - 5
    seen = {e.get("eid") for e in iter_trace(since, max_bytes=None, needle='"eid"')}
    n = 0
    for r in rows:
        if r[0] not in seen:
            try:
                rec = json.loads(r[2])
            except ValueError:
                continue
            rec["recovered"] = True
            _trace_write(rec)
            n += 1
    ids = [r[0] for r in rows]
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        c.execute(f"DELETE FROM pending_trace WHERE id IN ({','.join('?' * len(part))})", part)
    return n


def txn_rollback(c) -> None:
    hold_drop()
    try:
        c.execute("ROLLBACK")
    except sqlite3.Error:
        pass


def reap_now(c) -> int:
    """reap() in its own transaction: removals and their traces happen together or not at all."""
    txn_begin(c)
    try:
        n = reap(c)
        txn_commit(c)
        return n
    except BaseException:
        txn_rollback(c)
        raise


def listed(items: Iterable, n: int = 8) -> str:
    """Names for a message: the first n, then how many more, so a count and its list never disagree."""
    items = list(items)
    more = f", and {len(items) - n} more" if len(items) > n else ""
    return ", ".join(map(str, items[:n])) + more


def trace(ev: str, **kv) -> None:
    try:
        rec = {"t": round(time.time(), 3), "ev": ev, "pid": os.getpid()}
        rec.update(_trace_ctx)
        rec.update({k: v for k, v in kv.items() if v is not None})
    except Exception:
        return
    if _held["on"]:
        _held["events"].append(rec)
        return
    _trace_write(rec)


def _trace_write(rec: dict) -> bool:
    """Append one trace line; True when the whole line was written (rotation trouble afterwards does not undo it)."""
    ok = False
    try:
        line = (json.dumps(rec, separators=(",", ":"), default=str) + "\n").encode("utf-8")
        p = os.path.join(home(), "trace.jsonl")
        if IS_WIN:
            # FILE_APPEND_DATA without FILE_WRITE_DATA: Windows puts every write at the current end of file, so
            # lines from many processes never overwrite each other (a CRT "a" file seeks, then writes: a race).
            h = _k32t.CreateFileW(p, 0x4, 0x7, None, 4, 0x80, None)  # APPEND_DATA, share all, OPEN_ALWAYS
            if h in (None, -1, 0xFFFFFFFFFFFFFFFF):
                return False
            try:
                n = wintypes.DWORD()
                ok = bool(_k32t.WriteFile(h, line, len(line), ctypes.byref(n), None)) and n.value == len(line)
                size = ctypes.c_longlong()
                big = _k32t.GetFileSizeEx(h, ctypes.byref(size)) and size.value > TRACE_MAX_BYTES
            finally:
                _k32t.CloseHandle(h)
        else:
            with open(p, "ab") as fh:
                ok = fh.write(line) == len(line)
                big = fh.tell() > TRACE_MAX_BYTES
        if big:
            d = os.path.join(home(), "trace-archive")
            os.makedirs(d, exist_ok=True)
            # a unique name: two rotations in one second must not overwrite each other (os.replace would)
            os.rename(p, os.path.join(d, time.strftime("trace-%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6] + ".jsonl"))
    except Exception:
        pass
    return ok


def trace_context(**kv) -> None:
    """Fields every later event of this process carries (set once per call in main)."""
    _trace_ctx.update({k: v for k, v in kv.items() if v is not None})


if IS_WIN:
    _k32t = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32t.CreateFileW.restype = ctypes.c_void_p
    _k32t.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                  wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
    _k32t.WriteFile.argtypes = [ctypes.c_void_p, ctypes.c_char_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    _k32t.GetFileSizeEx.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_longlong)]
    _k32t.CloseHandle.argtypes = [ctypes.c_void_p]


POSITIVE_KEYS = {"cpu_tokens", "task_ttl_min", "service_ttl_min", "max_ttl_min", "task_mem_cap_mb", "poll_s",
                 "long_run_s", "min_lane", "hog_min", "aging_s", "notice_wait_min", "notice_long_wait_min",
                 "lane_mem_mb", "ack_s", "mem_cap_floor_mb", "hog_gap_min",
                 "quick_mem_mb", "quick_ttl_min", "quick_floor_mb", "quick_slots",
                 "present_mem_mb", "present_cpu", "present_tokens", "present_default_h"}


def config() -> dict:
    cfg = dict(DEFAULTS)
    p = os.path.join(home(), "config.json")
    if os.path.exists(p):
        try:
            with open(p, encoding="utf-8") as fh:
                user = json.load(fh)
            if not isinstance(user, dict):
                raise ValueError("not an object")
        except (OSError, ValueError) as e:
            print(f"loadq: config.json unreadable ({e}); using defaults", file=sys.stderr)
            user = {}
        for k, v in user.items():
            d = DEFAULTS.get(k)
            # a positive number setting must stay a positive finite number (0 / null / NaN would disable a limit)
            if isinstance(d, (int, float)) and not isinstance(d, bool):
                low = 0 if k in POSITIVE_KEYS else -1  # 0 would switch these limits off
                if (not isinstance(v, (int, float)) or isinstance(v, bool) or not (v == v)
                        or v <= low or v == float("inf")):
                    print(f"loadq: config {k}={v!r} ignored (needs a {'positive' if low == 0 else 'non-negative'} "
                          f"number); using {d}", file=sys.stderr)
                    continue
            cfg[k] = v
    # Marks a config handed to decide() by this copy's config(): a waiter still running the code it started with
    # (current_rules loads this copy's decide and config, not its run loop) never sets pres["presenting"], so decide
    # reads the presenting state itself when this mark is there. Not in DEFAULTS: a check's own dict stays pure.
    cfg["_live_present"] = True
    return cfg


# ---------------------------------------------------------------- Windows: liveness, memory, jobs
if IS_WIN:
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.CreateJobObjectW.restype = wintypes.HANDLE

    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD),
                    ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [(n, ctypes.c_ulonglong) for n in ("r", "w", "o", "rb", "wb", "ob")]

    class BASIC_LIMIT(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class EXT_LIMIT(ctypes.Structure):
        _fields_ = [("Basic", BASIC_LIMIT), ("Io", IO_COUNTERS), ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]

    class PERF_INFO(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD)] + [(n, ctypes.c_size_t) for n in (
            "CommitTotal", "CommitLimit", "CommitPeak", "PhysicalTotal", "PhysicalAvailable", "SystemCache",
            "KernelTotal", "KernelPaged", "KernelNonpaged", "PageSize")] + [
            (n, wintypes.DWORD) for n in ("HandleCount", "ProcessCount", "ThreadCount")]

    class CPU_RATE(ctypes.Structure):
        _fields_ = [("ControlFlags", wintypes.DWORD), ("CpuRate", wintypes.DWORD)]


def _proc_look(pid: int) -> tuple[str, int | None]:
    """One look at a process: ('alive', creation time in 100-ns ticks), ('gone', None), or ('unknown', None)
    when a call failed for a reason that says nothing about the process (d-04f4f6: a failed lookup on a live
    runner read as "gone", and reap() deleted its live queue entry). No such process (error 87) is gone. Access
    denied (5) is NOT proof it is gone: an elevated program of this same user denies it too (consult round 7;
    measured 2026-11-27: 72 live processes denied it, Everything.exe and conhost.exe among them), so its creation
    time is read from the kernel's process list instead, which needs no access to the process."""
    if not IS_WIN:
        try:
            os.kill(pid, 0)
            return "alive", 1
        except ProcessLookupError:
            return "gone", None
        except PermissionError:
            return "gone", None
        except OSError:
            return "unknown", None
    h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        err = ctypes.get_last_error()
        if err == 87:
            return "gone", None
        if err != 5:
            return "unknown", None
        try:
            row = proc_ids(_SPI_DENIED).get(pid)  # its own buffer: proc_name_at reads _SPI_BUF's later
        except Exception:
            return "unknown", None
        return ("alive", row[0]) if row else ("gone", None)
    try:
        code = wintypes.DWORD()
        if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
            return "unknown", None
        if code.value != 259:  # STILL_ACTIVE: an exited process whose handle someone still holds
            return "gone", None
        c, e, k, u = (wintypes.FILETIME() for _ in range(4))
        if not k32.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(k), ctypes.byref(u)):
            return "unknown", None
        return "alive", (c.dwHighDateTime << 32) | c.dwLowDateTime
    finally:
        k32.CloseHandle(h)


def proc_look(pid: int, tries: int = 3) -> tuple[str, int | None]:
    """_proc_look, asked again (up to `tries` looks, 50 ms apart) while the answer is 'unknown'."""
    st = ("unknown", None)
    for i in range(max(1, tries)):
        st = _proc_look(pid)
        if st[0] != "unknown":
            return st
        if i < tries - 1:
            time.sleep(0.05)
    return st


def proc_ctime(pid: int) -> int | None:
    """Creation time of a live process (100-ns ticks), or None if it is gone or could not be read."""
    return proc_look(pid)[1]


def proc_alive(pid, ctime) -> bool | None:
    """Whether `pid` is still the process created at `ctime`: True, False, or None when it could not be told
    (every look failed). Callers that delete or give up on a False must keep the entry on a None."""
    if not pid:
        return False
    st, ct = proc_look(int(pid))
    if st == "unknown":
        return None
    return st == "alive" and ct == ctime


FILETIME_UNIX0 = 116444736000000000  # 1601 -> 1970 in 100-ns ticks


def handle_ctime(h) -> int | None:
    c, e, k, u = (wintypes.FILETIME() for _ in range(4))
    if not k32.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(k), ctypes.byref(u)):
        return None
    return (c.dwHighDateTime << 32) | c.dwLowDateTime


def terminate_if(pid: int, ctime_ticks: int | None, tol: int = 0) -> bool:
    """Stop pid only if it is still the process created at ctime_ticks: the check and the stop go
    through the same handle, so a reused number can never be hit."""
    if not IS_WIN or not ctime_ticks:
        return False
    h = k32.OpenProcess(0x0001 | 0x1000, False, pid)  # TERMINATE | QUERY_LIMITED_INFORMATION
    if not h:
        return False
    try:
        ct = handle_ctime(h)
        if ct is None or abs(ct - ctime_ticks) > tol:
            return False
        return bool(k32.TerminateProcess(h, 1))
    finally:
        k32.CloseHandle(h)


def awake() -> float:
    """Seconds the machine has been awake since boot. Windows' unbiased interrupt time leaves out sleep and
    Modern Standby (measured 2026-11-18: 69.5 h awake of 122.3 h since boot; the event log shows 48.6 h of
    standby). Wall time counted standby toward the 60-minute limit: a run was stopped at "60 min" with
    38 min of it spent asleep. Every limit and alert on elapsed time uses this clock."""
    if IS_WIN:
        try:
            v = ctypes.c_ulonglong()
            if ctypes.windll.kernel32.QueryUnbiasedInterruptTime(ctypes.byref(v)):
                return v.value / 1e7
        except Exception:
            pass
    return time.monotonic()


def boot_wall() -> float | None:
    """Wall time of the last boot: now minus the interrupt time that counts standby (QueryInterruptTime). The
    awake clock is 0 at that moment, which anchors awake_age() for processes older than every clock sample.
    Checked 2026-11-27: 2026-11-13 18:37:56, Windows' own LastBootUpTime 18:37:57."""
    if not IS_WIN:
        return None
    try:
        v = ctypes.c_ulonglong()
        ctypes.WinDLL("kernelbase").QueryInterruptTime(ctypes.byref(v))
        return time.time() - v.value / 1e7
    except Exception:
        return None


CLOCK_KEEP_S = 8 * 86400  # how far back watch_state keeps (wall, awake) pairs: past the longest report window


def awake_age(ct: float, now: float, aw_now: float, clock: list | None) -> float:
    """Awake seconds since wall time `ct` (d-2f7f0e): wall age minus the standby known to lie after `ct`.
    `clock` is [(wall, awake), ...] oldest first: the boot anchor plus one pair per scheduled tick. Between the
    pairs around `ct`, where the machine may have slept is unknown, so that stretch counts as awake (the
    estimate never makes a tree younger than it can be); after the next pair, and between ticks, it is exact.
    With no pair after `ct` the result is the wall age. A pair only shortens the age, never lengthens it."""
    wall = max(0.0, now - ct)
    if not clock:
        return wall
    before = [q for q in clock if q[0] <= ct]
    after = [q for q in clock if ct < q[0] <= now] + [(now, aw_now)]
    t1, a1 = after[0]
    est = a1 - (t1 - ct)  # awake reading at ct if the machine never slept between ct and t1
    if before:
        est = max(est, before[-1][1])
    return min(wall, max(0.0, aw_now - est))


def clock_pairs(state: dict | None = None) -> list:
    """(wall, awake) pairs from watch_state.json, with the boot anchor first."""
    if state is None:
        try:
            with open(os.path.join(home(), "watch_state.json"), encoding="utf-8") as fh:
                state = json.load(fh)
        except Exception:
            state = {}
    pairs = [tuple(p) for p in state.get("clock") or [] if isinstance(p, (list, tuple)) and len(p) == 2]
    bw = boot_wall()
    if bw is not None:
        pairs = [(bw, 0.0)] + [p for p in pairs if p[0] > bw]
    return sorted(pairs)


def pressure() -> dict:
    if not IS_WIN:
        return {"avail_mb": 1 << 20, "commit_ratio": 0.0}
    # System-wide figures (GetPerformanceInfo), not the per-process view MEMORYSTATUSEX gives; commit is
    # compared with physical RAM because the commit LIMIT moves as the pagefile auto-grows.
    pi = PERF_INFO()
    pi.cb = ctypes.sizeof(pi)
    if not ctypes.WinDLL("psapi").GetPerformanceInfo(ctypes.byref(pi), pi.cb):
        raise OSError(ctypes.get_last_error(), "GetPerformanceInfo")
    page = pi.PageSize
    return {"avail_mb": pi.PhysicalAvailable * page // (1 << 20),
            "commit_ratio": round(pi.CommitTotal / pi.PhysicalTotal, 2),
            "total_mb": pi.PhysicalTotal * page // (1 << 20),
            # headroom to the commit limit (RAM + pagefile as now sized): the candidate replacement for the
            # 1.5x ceiling, traced beside it so the two can be compared before anything changes (d-ff3fe0)
            "headroom_mb": (pi.CommitLimit - pi.CommitTotal) * page // (1 << 20)}


# ---------------------------------------------------------------- presenting mode
# Measured 2026-12-04 on this laptop (Windows 11, one internal display, no presentation running):
# SHQueryUserNotificationState answered 5 (QUNS_ACCEPTS_NOTIFICATIONS) and QueryDisplayConfig(QDC_DATABASE_CURRENT)
# answered topology 1 (internal). The registry Focus/Do-Not-Disturb flag (PushNotifications\ToastEnabled) reads 0 here
# with no Focus on, so it cannot tell Focus from the owner's own setting and is NOT used; Focus is read through
# QUNS_QUIET_TIME instead. Clone / projector-only / presentation-mode answers could not be produced without a
# projector: they are tested by simulation (LOADQ_PRESENT_SIM), the same code path the live answers take.
QUNS_REASONS = {2: "a full-screen app is busy (QUNS_BUSY)", 3: "a full-screen Direct3D app (QUNS_RUNNING_D3D_FULL_SCREEN)",
                4: "Windows presentation mode (QUNS_PRESENTATION_MODE)", 6: "Focus / quiet time is on (QUNS_QUIET_TIME)"}
TOPOLOGY_NAMES = {1: "internal", 2: "duplicated (clone)", 4: "extended", 8: "external only"}
_PRESENT_CACHE: dict = {"t": 0.0, "key": None, "val": None}
PRESENT_CACHE_S = 5.0  # every waiter asks once a second; the answer is looked up at most this often per process


def notification_state() -> int | None:
    """SHQueryUserNotificationState (1 not present, 2 busy, 3 D3D full screen, 4 presentation mode, 5 accepts
    notifications, 6 quiet time, 7 app); None when it cannot be asked."""
    if not IS_WIN:
        return None
    try:
        st = ctypes.c_int(0)
        if ctypes.windll.shell32.SHQueryUserNotificationState(ctypes.byref(st)) != 0:
            return None
        return st.value
    except (OSError, AttributeError):
        return None


def display_topology() -> int | None:
    """The current display topology: 1 internal, 2 clone (duplicated), 4 extended, 8 external only; None when
    it cannot be read (no display session, or not Windows)."""
    if not IS_WIN:
        return None
    try:
        u32 = ctypes.windll.user32
        n_p, n_m = wintypes.UINT(), wintypes.UINT()
        if u32.GetDisplayConfigBufferSizes(0x4, ctypes.byref(n_p), ctypes.byref(n_m)) != 0:  # QDC_DATABASE_CURRENT
            n_p, n_m = wintypes.UINT(), wintypes.UINT()  # refused: read the active paths below
        paths = (ctypes.c_byte * (72 * max(1, n_p.value)))()   # DISPLAYCONFIG_PATH_INFO is 72 bytes
        modes = (ctypes.c_byte * (64 * max(1, n_m.value)))()   # DISPLAYCONFIG_MODE_INFO is 64 bytes
        topo = ctypes.c_int(0)
        if n_p.value and u32.QueryDisplayConfig(0x4, ctypes.byref(n_p), paths, ctypes.byref(n_m), modes,
                                                ctypes.byref(topo)) == 0 and topo.value in TOPOLOGY_NAMES:
            return topo.value
        # The saved topology was empty or refused (measured 2026-12-04 21:00: 0 paths, error 5, while a session
        # was busy): read the ACTIVE paths instead. Only what they show for certain is reported.
        n_p, n_m = wintypes.UINT(), wintypes.UINT()
        if u32.GetDisplayConfigBufferSizes(0x2, ctypes.byref(n_p), ctypes.byref(n_m)) != 0 or not n_p.value:
            return None
        paths = (ctypes.c_byte * (72 * n_p.value))()
        modes = (ctypes.c_byte * (64 * max(1, n_m.value)))()
        if u32.QueryDisplayConfig(0x2, ctypes.byref(n_p), paths, ctypes.byref(n_m), modes, None) != 0:
            return None
        return topology_from_paths(bytes(paths)[:72 * n_p.value])
    except (OSError, AttributeError):
        return None


def topology_from_paths(buf: bytes) -> int | None:
    """From DISPLAYCONFIG_PATH_INFO records (72 bytes each: source adapter LUID 8 + source id 4 at offset 0..12):
    2 duplicated when two active paths draw from one source, 4 extended when several sources, 1 when a single
    path. An external-only display cannot be told from a desk monitor this way, so it is never inferred here."""
    n = len(buf) // 72
    if n == 0:
        return None
    srcs = [bytes(buf[i * 72:i * 72 + 12]) for i in range(n)]
    if len(set(srcs)) < n:
        return 2
    return 4 if n > 1 else 1


def present_flag_path() -> str:
    return os.path.join(home(), "present.flag")


def present_flag(now: float) -> dict | None:
    """The manual switch: {"set": t, "until": t, "by": text} while on, else None. A flag past its `until` is
    expired (the tick removes it), so a forgotten `present on` never holds the queue for good."""
    try:
        with open(present_flag_path(), encoding="utf-8") as fh:
            f = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(f, dict) or not isinstance(f.get("until"), (int, float)) or f["until"] <= now:
        return None
    return f


def present_probes() -> dict:
    """What Windows says now, or what LOADQ_PRESENT_SIM says for the self-test: off | clone | extend | external |
    qun:N (a notification state). `off` also makes the self-test independent of the owner really presenting."""
    sim = (os.environ.get("LOADQ_PRESENT_SIM") or "").strip().lower()
    if sim == "off":
        return {"qun": 5, "topology": 1, "sim": sim}
    if sim in ("clone", "extend", "external"):
        return {"qun": 5, "topology": {"clone": 2, "extend": 4, "external": 8}[sim], "sim": sim}
    if sim.startswith("qun:") and sim[4:].isdigit():
        return {"qun": int(sim[4:]), "topology": 1, "sim": sim}
    return {"qun": notification_state(), "topology": display_topology(), "sim": ""}


def presenting(cfg: dict, now: float, probes: dict | None = None, flag: object = "read") -> dict | None:
    """None, or {"source": "manual"|"auto", "reason": text}. `probes` and `flag` can be given (checks); otherwise
    they are read, and the answer is kept PRESENT_CACHE_S seconds per process."""
    key = (os.environ.get("LOADQ_PRESENT_SIM"), home())
    if probes is None and flag == "read" and _PRESENT_CACHE["key"] == key and now - _PRESENT_CACHE["t"] < PRESENT_CACHE_S \
            and now >= _PRESENT_CACHE["t"]:
        return _PRESENT_CACHE["val"]
    f = present_flag(now) if flag == "read" else flag
    val = None
    if f:
        val = {"source": "manual", "reason": "switched on with `loadq present on`, until "
               + time.strftime("%H:%M", time.localtime(f["until"]))}
    elif cfg.get("present_auto", True):
        pr = present_probes() if probes is None else probes
        topo = pr.get("topology")
        if pr.get("qun") in QUNS_REASONS:
            val = {"source": "auto", "reason": QUNS_REASONS[pr["qun"]]}
        elif topo in (2, 8) or (topo == 4 and cfg.get("present_extended")):
            val = {"source": "auto", "reason": f"display is {TOPOLOGY_NAMES[topo]}"}
    if probes is None and flag == "read":
        _PRESENT_CACHE.update(t=now, key=key, val=val)
    return val


def present_note(cfg: dict, p: dict | None) -> str:
    """The one line `status` shows; empty when not presenting."""
    if not p:
        return ""
    return (f"PRESENTING MODE ({p['reason']}): new requests above {cfg.get('present_mem_mb', 512)} MB or "
            f"{cfg.get('present_cpu', 1)} CPU wait, at most {cfg.get('present_tokens', 2)} CPU tokens run; "
            f"running jobs are not stopped; `loadq present off` releases")


_SYS_PREV: list = []
_SYS_PREV_WAIT: list = []  # the waiting loop's own previous reading (its busy stop), apart from the charge's


def first_time(*vals, default: float) -> float:
    """The first time value that is set (a 0.0 time is a value, review 2026-12-17), else `default`."""
    return next((v for v in vals if v is not None), default)


def machine_busy() -> float | None:
    """Share of all cores busy since the previous call in this process (GetSystemTimes; None on the first
    call). Used to tell a command that uses little CPU from one starved by outside work (d-4b3065)."""
    return _busy_since(_SYS_PREV)


def waiting_busy() -> float | None:
    """The same share for the waiting loop's busy stop (2026-12-17), with its own previous reading, so it never
    shortens the interval the running command's charge is measured over."""
    return _busy_since(_SYS_PREV_WAIT)


def _busy_since(store: list) -> float | None:
    if not IS_WIN:
        return None
    idle, kern, user = (wintypes.FILETIME() for _ in range(3))
    if not k32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user)):
        return None
    v = [(t.dwHighDateTime << 32) | t.dwLowDateTime for t in (idle, kern, user)]
    prev = store[:]
    store[:] = v
    if not prev:
        return None
    di, dk, du = (v[i] - prev[i] for i in range(3))
    total = dk + du  # kernel time includes idle time
    return None if total <= 0 else round(max(0.0, min(1.0, 1 - di / total)), 3)


def pages_in_per_s(sample_s: float = 1.0) -> float | None:
    """Pages read from disk per second (PDH counter \\Memory\\Pages Input/sec, no program started): what
    memory pressure really costs. Recorded with the commit ratio each tick, so the 1.5x ceiling can be
    judged against measured paging rather than assumed (d-f6f302, d-ff3fe0)."""
    if not IS_WIN:
        return None

    class FMT(ctypes.Structure):
        _fields_ = [("CStatus", wintypes.DWORD), ("pad", wintypes.DWORD), ("doubleValue", ctypes.c_double)]
    pdh = ctypes.WinDLL("pdh")
    q, c = ctypes.c_void_p(), ctypes.c_void_p()
    if pdh.PdhOpenQueryW(None, None, ctypes.byref(q)) != 0:
        return None
    try:
        if pdh.PdhAddEnglishCounterW(q, ctypes.c_wchar_p("\\Memory\\Pages Input/sec"), None, ctypes.byref(c)) != 0:
            return None
        pdh.PdhCollectQueryData(q)
        time.sleep(sample_s)
        if pdh.PdhCollectQueryData(q) != 0:
            return None
        v = FMT()
        if pdh.PdhGetFormattedCounterValue(c, 0x200, None, ctypes.byref(v)) != 0:  # PDH_FMT_DOUBLE
            return None
        return round(v.doubleValue, 1)
    finally:
        pdh.PdhCloseQuery(q)


def paging_counts() -> dict | None:
    """Cumulative pages read from and written to disk since boot, with the counter's own time stamp (PDH raw
    values of \\Memory\\Pages Input/sec and Pages Output/sec; no program started). Two of these give the average
    paging rate over the whole interval between them, not a 1 s sample that a program start's file reads can fill
    (d-c7ef0d)."""
    if not IS_WIN:
        return None

    class RAW(ctypes.Structure):
        _fields_ = [("CStatus", wintypes.DWORD), ("TimeStamp", wintypes.FILETIME), ("FirstValue", ctypes.c_longlong),
                    ("SecondValue", ctypes.c_longlong), ("MultiCount", wintypes.DWORD)]
    pdh = ctypes.WinDLL("pdh")
    q = ctypes.c_void_p()
    if pdh.PdhOpenQueryW(None, None, ctypes.byref(q)) != 0:
        return None
    try:
        hs = []
        for path in ("\\Memory\\Pages Input/sec", "\\Memory\\Pages Output/sec"):
            h = ctypes.c_void_p()
            if pdh.PdhAddEnglishCounterW(q, ctypes.c_wchar_p(path), None, ctypes.byref(h)) != 0:
                return None
            hs.append(h)
        if pdh.PdhCollectQueryData(q) != 0:
            return None
        out = {}
        for key, h in zip(("pin", "pout"), hs):
            r, typ = RAW(), wintypes.DWORD()
            if pdh.PdhGetRawCounterValue(h, ctypes.byref(typ), ctypes.byref(r)) != 0 or r.CStatus not in (0, 1):
                return None
            out[key] = r.FirstValue
            out["ts"] = ((r.TimeStamp.dwHighDateTime << 32) | r.TimeStamp.dwLowDateTime) / 1e7
        return out
    finally:
        pdh.PdhCloseQuery(q)


def paging_avg(prev: dict | None, cur: dict | None, min_s: float = 60, max_s: float = 7200) -> dict:
    """Average pages read/written per second between two paging_counts(); {} when the interval is too short, too
    long (a missed tick, standby) or the counters went back (a reboot)."""
    if not prev or not cur:
        return {}
    try:
        span = cur["ts"] - prev["ts"]
        din, dout = cur["pin"] - prev["pin"], cur["pout"] - prev["pout"]
    except (KeyError, TypeError):
        return {}
    if not (min_s <= span <= max_s) or din < 0 or dout < 0:
        return {}
    return {"pages_in_avg_s": round(din / span, 1), "pages_out_avg_s": round(dout / span, 1), "paging_span_s": round(span)}


SATURATED = 0.75  # machine CPU busy above this share: measured use says nothing about a command's demand
TICK_SLOW_S = 600  # a scheduled tick longer than this (awake seconds) is alerted: near 15 min the scheduler skips runs


CHARGE_STEP = 0.25     # a live charge moves in quarter tokens, never under one quarter (consult round 16)
CHARGE_GRACE_S = 300   # awake seconds after its start during which a run's charge is never lowered below its booking


def next_charge(charge: float, rate: float, width: int, busy: float | None, age: float | None = None,
                grace: float = CHARGE_GRACE_S) -> float:
    """The live CPU charge after a re-measure: what the job used plus 25%, in quarter tokens between 0.25 and its
    width (owner chose "count real use", 2026-12-17: a 1-token run using 0.05 cores held a whole token) - but
    never lowered while the whole machine is saturated, when a starved command measures low because outside work
    took the cores (d-4b3065; d-d19570), nor in its first `grace` seconds (setting charge_grace_s), before it has ramped up."""
    q = -(-rate * CPU_HEADROOM // CHARGE_STEP) * CHARGE_STEP
    new = max(CHARGE_STEP, min(float(width), q))
    new = int(new) if new == int(new) else new
    if new < charge and ((busy is not None and busy >= SATURATED) or (age is not None and age < grace)):
        return charge
    return new


def mem_cap_for(flat_cap: int, asked_cap: int | None, peak: int | None, floor: int = 4096) -> int:
    """Memory cap of a task tree: what the caller asked (--mem-cap-mb), else 3x the largest peak of the
    same command's last 5 runs, never under `floor` and never above the flat cap (d-96ffa4)."""
    if (asked_cap or 0) > 0:
        return int(asked_cap)
    if peak:
        return int(min(flat_cap, max(floor, 3 * peak)))
    return int(flat_cap)


DOCKER_START = re.compile(r"\bdocker(?:-compose)?(?:\s+compose)?\s+(?:run|up|start|exec|create)\b")


def starts_containers(command: list[str]) -> bool:
    """Whether the command starts Docker containers, which run outside the run's job (d-2fb4a6)."""
    return bool(DOCKER_START.search(" ".join(map(str, command))))


def docker_running() -> dict | None:
    """Running containers, {id: name}, or None when Docker cannot be asked (not installed, daemon stopped,
    slow). Asked only around a run that starts containers, so the run can name what it left running: the
    containers live in Docker's own VM, outside the run's job, so its time limit and kill-on-close miss them."""
    try:
        r = subprocess.run(["docker", "ps", "--no-trunc", "--format", "{{.ID}} {{.Names}}"], capture_output=True,
                           text=True, timeout=20, stdin=subprocess.DEVNULL,
                           creationflags=0x08000000 if IS_WIN else 0)  # CREATE_NO_WINDOW
    except Exception:
        return None
    if r.returncode != 0:
        return None
    return {ln.split(" ", 1)[0]: (ln.split(" ", 1) + [""])[1] for ln in r.stdout.splitlines() if ln.strip()}


def docker_workdirs(ids: list[str]) -> dict | None:
    """{container id: the folder Docker Compose started it from} (its com.docker.compose.project.working_dir
    label; "" for a container Compose did not start), or None when Docker cannot be asked."""
    if not ids:
        return {}
    try:
        r = subprocess.run(["docker", "inspect", "--format",
                            '{{.Id}} {{index .Config.Labels "com.docker.compose.project.working_dir"}}', *ids],
                           capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL,
                           creationflags=0x08000000 if IS_WIN else 0)  # CREATE_NO_WINDOW
    except Exception:
        return None
    if r.returncode != 0:
        return None
    out = {}
    for ln in r.stdout.splitlines():
        cid, _, wd = ln.strip().partition(" ")
        if cid:
            out[cid] = "" if wd.strip() == "<no value>" else wd.strip()
    return out


def own_folder(wd: str, cwd: str) -> bool:
    """Whether a Compose working folder is the run's folder or inside it."""
    if not wd:
        return False
    w, c = (os.path.normcase(os.path.normpath(x)) for x in (wd, cwd))
    return w == c or w.startswith(c.rstrip("\\/") + os.sep)


def docker_stop(ids: list[str]) -> list[str]:
    """`docker stop` the given containers; returns the ids Docker reported stopped (it prints each one)."""
    if not ids:
        return []
    try:
        r = subprocess.run(["docker", "stop", *ids], capture_output=True, text=True, timeout=120,
                           stdin=subprocess.DEVNULL, creationflags=0x08000000 if IS_WIN else 0)  # CREATE_NO_WINDOW
    except Exception:
        return []
    said = {ln.strip() for ln in r.stdout.splitlines() if ln.strip()}
    return [i for i in ids if i in said or i[:12] in said]


def health_age_min(hl: dict, now: float, anow: float) -> float:
    """Minutes since the last self-check: awake minutes when it recorded them, so a laptop in standby
    does not show the scheduled task as stopped (d-67513d)."""
    if hl.get("a") is not None and 0 <= anow - hl["a"]:
        return (anow - hl["a"]) / 60
    return (now - hl["t"]) / 60


class BASIC_ACCT(ctypes.Structure):
    _fields_ = [("TotalUserTime", ctypes.c_longlong), ("TotalKernelTime", ctypes.c_longlong),
                ("ThisPeriodTotalUserTime", ctypes.c_longlong), ("ThisPeriodTotalKernelTime", ctypes.c_longlong),
                ("TotalPageFaultCount", wintypes.DWORD), ("TotalProcesses", wintypes.DWORD),
                ("ActiveProcesses", wintypes.DWORD), ("TotalTerminatedProcesses", wintypes.DWORD)]


def job_stats(job) -> tuple[int | None, float | None]:
    """Real peak memory (MB) and CPU seconds of everything that ran in the job."""
    if not job:
        return None, None
    ext, acct = EXT_LIMIT(), BASIC_ACCT()
    peak = cpu = None
    if k32.QueryInformationJobObject(job, 9, ctypes.byref(ext), ctypes.sizeof(ext), None):
        peak = int(ext.PeakJobMemoryUsed // (1 << 20))
    if k32.QueryInformationJobObject(job, 1, ctypes.byref(acct), ctypes.sizeof(acct), None):
        cpu = round((acct.TotalUserTime + acct.TotalKernelTime) / 1e7, 1)
    return peak, cpu


def job_procs(job) -> int | None:
    """How many processes the command started in all (every child, however short-lived)."""
    acct = BASIC_ACCT()
    if job and k32.QueryInformationJobObject(job, 1, ctypes.byref(acct), ctypes.sizeof(acct), None):
        return int(acct.TotalProcesses)
    return None


def make_job(batch: bool, hard_cap_pct: float | None, mem_cap_mb: int = 0):
    """Job Object: kill the whole tree when the last handle closes; optional priority, CPU and memory cap."""
    if not IS_WIN:
        return None
    job = k32.CreateJobObjectW(None, None)
    if not job:
        raise OSError(ctypes.get_last_error(), "CreateJobObjectW")
    info = EXT_LIMIT()
    info.Basic.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if mem_cap_mb:
        info.Basic.LimitFlags |= 0x200  # JOB_OBJECT_LIMIT_JOB_MEMORY: commits past the cap fail
        info.JobMemoryLimit = mem_cap_mb << 20
    if batch:
        info.Basic.LimitFlags |= 0x20  # JOB_OBJECT_LIMIT_PRIORITY_CLASS
        info.Basic.PriorityClass = 0x4000  # BELOW_NORMAL_PRIORITY_CLASS
    if not k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
        raise OSError(ctypes.get_last_error(), "SetInformationJobObject(extended)")
    if hard_cap_pct:
        rate = CPU_RATE(0x1 | 0x4, max(1, min(10000, int(hard_cap_pct * 100))))  # ENABLE | HARD_CAP
        if not k32.SetInformationJobObject(job, 15, ctypes.byref(rate), ctypes.sizeof(rate)):
            raise OSError(ctypes.get_last_error(), "SetInformationJobObject(cpu rate)")
    return job


def assign(job, pid: int, handle: int | None = None) -> bool:
    """Put a (suspended) process in the job. With the Popen handle no process number is looked up at all."""
    if handle:
        return bool(k32.AssignProcessToJobObject(job, wintypes.HANDLE(handle)))
    h = k32.OpenProcess(0x0100 | 0x0001, False, pid)  # SET_QUOTA | TERMINATE
    if not h:
        return False
    try:
        return bool(k32.AssignProcessToJobObject(job, h))
    finally:
        k32.CloseHandle(h)


def resume(pid: int, handle: int | None = None) -> None:
    """Let a process started suspended run. Raises if it cannot: a command left suspended would sit
    until its time limit doing nothing (d-02751d: every Win32 call's result is checked)."""
    own = None
    if not handle:
        own = handle = k32.OpenProcess(0x0800, False, pid)  # PROCESS_SUSPEND_RESUME
        if not handle:
            raise OSError(ctypes.get_last_error(), f"OpenProcess({pid}) to resume it")
    try:
        st = ctypes.WinDLL("ntdll").NtResumeProcess(wintypes.HANDLE(handle))
        if st != 0:
            raise OSError(st, f"NtResumeProcess({pid}) NTSTATUS 0x{st & 0xFFFFFFFF:08X}")
    finally:
        if own:
            k32.CloseHandle(own)


# ---------------------------------------------------------------- state
SCHEMA = """
CREATE TABLE IF NOT EXISTS lease(id TEXT PRIMARY KEY, pid INT, ctime INT, grp TEXT, parent TEXT,
  cpu INT, mem INT, prio INT, label TEXT, state TEXT, t_enq REAL, t_start REAL);
CREATE TABLE IF NOT EXISTS history(id TEXT, grp TEXT, label TEXT, cpu INT, prio INT, wait_s REAL,
  run_s REAL, rc INT, t_end REAL);
CREATE TABLE IF NOT EXISTS pending_trace(id TEXT PRIMARY KEY, t REAL, tc REAL, rec TEXT);
CREATE TABLE IF NOT EXISTS samples(lease TEXT, t REAL, cores REAL, peak_mb INT);
CREATE TABLE IF NOT EXISTS level(kind TEXT, key TEXT, name TEXT, prio INT, t REAL, until REAL, PRIMARY KEY(kind, key));
CREATE TABLE IF NOT EXISTS cancelled(ckey TEXT PRIMARY KEY, t REAL, ticket TEXT, what TEXT);
CREATE INDEX IF NOT EXISTS h_label ON history(label, t_end);
CREATE INDEX IF NOT EXISTS h_end ON history(t_end);
"""
# h_ckey is created after the ckey column is added (older state files lack it)


def db() -> sqlite3.Connection:
    c = sqlite3.connect(os.path.join(home(), "state.db"), timeout=60, isolation_level=None)
    c.execute("PRAGMA journal_mode=WAL")
    c.executescript(SCHEMA)
    # Columns added after the first release; older state files get each one added once.
    # Only a missing column is added, and only "duplicate column" (another client added it first) is ignored: a
    # lock error is raised, never read as "already there" (consult round 6: the column then stayed missing and
    # a later write failed).
    have = {t: {r[1] for r in c.execute(f"PRAGMA table_info({t})")} for t in ("lease", "history")}
    for tbl, col, ddl in (("lease", "kind", "TEXT DEFAULT 'task'"),
                          ("lease", "ver", "INT"),
                          ("history", "peak_mb", "INT"),
                          ("history", "cpu_s", "REAL"),
                          ("lease", "ack", "INT"),
                          ("lease", "a_start", "REAL"),   # awake() when the run started
                          ("lease", "a_enq", "REAL"),     # awake() when the request was queued (d-67513d)
                          ("history", "stop", "TEXT"),    # 'limit' / 'cancel' / None: why it ended (d-60a4aa)
                          ("lease", "ticket", "TEXT"),    # the submitted ticket, so a reap can name it (r5)
                          ("history", "peak_at_s", "REAL"),  # awake s from start to peak memory (d-aef6f1)
                          ("history", "ckey", "TEXT"),  # hash of folder+command: estimates key on it (d-168aea)
                          ("lease", "keep", "INT"),    # run --keep-after-session: session end leaves it (d-e9c653)
                          ("lease", "force", "INT"),   # `loadq start-now`: any waiting client starts it at once
                          ("lease", "ckey", "TEXT"),   # folder+command key, so status can estimate its run time
                          ("lease", "cmd", "TEXT"),    # the command as typed (shown by status/detail; local only)
                          ("lease", "cwd", "TEXT"),    # the folder it runs in
                          ("lease", "ttl_s", "REAL"),  # its time limit in seconds
                          ("lease", "expect_s", "REAL"),  # run --expect-min: the asker's own run-time estimate
                          ("lease", "sid", "TEXT"),  # the Claude Code session that queued it (session priority)
                          ("lease", "booked", "REAL")):  # the tokens it asked; `cpu` is its live charge
        if col in have[tbl]:
            continue
        try:
            c.execute(f"ALTER TABLE {tbl} ADD COLUMN {col} {ddl}")
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e):
                raise
    c.execute("CREATE INDEX IF NOT EXISTS h_ckey ON history(ckey, t_end)")
    c.execute("CREATE INDEX IF NOT EXISTS s_lease ON samples(lease, t)")
    c.row_factory = sqlite3.Row
    return c


def reap(c: sqlite3.Connection) -> int:
    """Remove entries whose runner process is gone. A runner that is killed (its session's shell stopped) writes
    no event of its own, so the removal is traced as "gone" (d-5bbc90: 10 of 15 big requests in 48 h left the
    queue unrecorded). Callers hold a transaction (txn_begin), so each entry is reaped, and traced, once: the
    trace and the ticket write wait for the commit (d-089c57). A runner whose liveness cannot be read (every look
    failed) keeps its entry (d-04f4f6) and its ticket. A removed entry's ticket is marked lost at once, so `wait`
    answers 4 now instead of after the self-check's 10-minute look (d-b68e7c)."""
    n = 0
    anow = awake()
    for r in c.execute("SELECT * FROM lease").fetchall():
        alive = proc_alive(r["pid"], r["ctime"])
        if alive is None:
            trace("reap_unknown", lease=r["id"], pid=r["pid"])
            continue
        if not alive:
            c.execute("DELETE FROM lease WHERE id=? OR parent=?", (r["id"], r["id"]))
            n += 1
            if r["parent"] is None:
                a_enq = r["a_enq"] if "a_enq" in r.keys() else None
                tk = r["ticket"] if "ticket" in r.keys() else None
                # the ticket, so the report tells a cancel from a runner that ended even when the ticket's `enq`
                # is older than its window (consult round 5)
                trace("gone", lease=r["id"], state=r["state"], label=r["label"], mem=r["mem"], cpu=r["cpu"],
                      ticket=tk,
                      age_s=round(time.time() - (time.time() if r["t_enq"] is None else r["t_enq"]), 1),
                      awake_s=round(anow - a_enq, 1) if (anow is not None and a_enq is not None) else None)
                if tk:
                    why = f"runner ended while {'queued' if r['state'] == 'wait' else 'running'} (queue entry reaped)"
                    defer(lambda tk=tk, why=why: ticket_write(tk, only_if=("queued", "running"), state="lost", why=why))
    return n


# ---------------------------------------------------------------- the admission rule (pure, tested)
def decide(waiting: list[dict], running: list[dict], cfg: dict, pres: dict, now: float,
           why: dict | None = None, anow: float | None = None, order_out: list | None = None) -> list[str]:
    """Which waiting requests start now. Strict head-of-line within the ordering, so a big request
    is never starved by a stream of small ones - except that a request held only by the memory gauges lets
    small lane tasks pass (they ignore those gauges anyway); at least one request always runs, so a request bigger
    than the whole budget (or a machine already under pressure from outside work) still progresses.
    `why`, if given, receives for every request: how it was admitted (progress / lane / full), or the
    exact rule that held it back, or which request ahead of it in the line it waits behind."""
    cap = cfg["cpu_tokens"]
    pmode = pres["presenting"] if "presenting" in pres else (presenting(cfg, now) if cfg.get("_live_present") else None)
    held_present: list[dict] = []
    if pmode:
        # Presenting mode: a request above the small size is held (never started, whatever else is free); the rest
        # run under a smaller CPU budget. Running work is counted, never stopped.
        cap = min(cap, cfg.get("present_tokens", 2))
        pm, pc = cfg.get("present_mem_mb", 512), cfg.get("present_cpu", 1)
        held_present = [w for w in waiting if w["mem"] > pm or w["cpu"] > pc]
        waiting = [w for w in waiting if w not in held_present]
        if why is not None:
            for w in held_present:
                why[w["id"]] = (f"PRESENTING MODE ({pmode.get('reason', 'on')}): held - asks {w['mem']} MB / {w['cpu']} CPU, "
                                f"above {pm} MB / {pc} CPU; released by `loadq present off` or when the presentation ends")
    used = sum(r["cpu"] for r in running)
    # Booked: what each running run asked when it started. `cpu` is its live charge (measured use + 25%, or 0
    # while idle), so `used` counts real use; the booked sum bounds what idle runs can take back if they all wake
    # at once (consult round 16, owner chose "count real use" 2026-12-17).
    booked = sum(r["cpu"] if r.get("booked") is None else max(r["booked"], r["cpu"]) for r in running)
    burst_cap = cfg.get("burst_factor", 2.0) * cap
    busy, busy_stop = pres.get("busy"), cfg.get("busy_stop", 0.85)

    def cpu_fail(need):
        f = []
        if used + need > cap:
            f.append(f"CPU tokens {used:g}+{need:g} > {cap:g}")
        if booked + need > burst_cap:
            f.append(f"CPU booked {booked:g}+{need:g} > {burst_cap:g} (idle runs may wake and take their tokens back)")
        return f
    grp_used: dict[str, int] = {}
    for r in running:
        grp_used[r["grp"]] = grp_used.get(r["grp"], 0) + r["cpu"]
    def since(r, a_key, t_key):
        """Awake seconds since the row's event when both are known (d-67513d); wall seconds for a row an
        older loadq wrote. Standby is not waiting, running or aging."""
        if anow is not None and r.get(a_key) is not None:
            return anow - r[a_key]
        t = r.get(t_key)
        return now - (now if t is None else t)  # a missing time is "just now"; 0 is a time (self-test since 48f1dcd)

    # `is not None`, as in since(): a start time of 0.0 is a time (consult round 5)
    promised = sum(r["mem"] for r in running
                   if r["t_start"] is not None and since(r, "a_start", "t_start") < cfg["recent_start_s"])

    def key(w):
        rank = max(0, w["prio"] - int(since(w, "a_enq", "t_enq") // cfg["aging_s"]))
        return (rank, grp_used.get(w["grp"], 0), w["t_enq"])

    # Tasks that hold a lane place: not services, and not tasks already running past long_run_s
    # (otherwise one 5-hour run freezes the queue, as measured 2026-11-17).
    lane_holders = [r for r in running if r.get("kind", "task") not in ("service", "quick")
                    and since(r, "a_start", "t_start") < cfg.get("long_run_s", 3600)]
    lane = cfg.get("min_lane", 2)
    tasks_running = [r for r in running if r.get("kind", "task") != "service"]
    admit = []
    # Quick lane (d-8e9bcc): a request declared --quick and no bigger than quick_mem_mb may start while the RAM
    # floor, a full lane or a request held by memory would hold it - one quick place, CPU tokens counted, and only
    # while quick_floor_mb stays free. Quick runs hold no lane place; they are stopped at quick_ttl_min.
    q_max, q_floor, q_slots = cfg.get("quick_mem_mb", 512), cfg.get("quick_floor_mb", 1024), cfg.get("quick_slots", 1)
    q_used = [sum(1 for r in tasks_running if r.get("kind") == "quick")]

    def is_quick(w):
        return w.get("kind") == "quick" and w["mem"] <= q_max

    def quick_fails(w, need):
        f = []
        if q_used[0] >= q_slots:
            f.append(f"the quick place is taken ({q_used[0]} of {q_slots} running)")
        f += cpu_fail(need)
        if pres["avail_mb"] - promised - w["mem"] < q_floor:
            f.append(f"RAM free {pres['avail_mb']} - {promised} promised - {w['mem']} asked < quick floor {q_floor} MB")
        if headroom is not None and headroom - promised - w["mem"] < q_floor:  # consult round 11 F3
            f.append(f"commit headroom {headroom} - {promised} promised - {w['mem']} asked < quick floor {q_floor} MB")
        return f
    order = sorted(waiting, key=key)
    if order_out is not None:  # the line as the runner orders it (the window's "Next in line", status queue_pos)
        order_out[:] = [w["id"] for w in order]
    lane_max = cfg.get("lane_mem_mb", 2048)
    headroom = pres.get("headroom_mb")
    reserve = cfg.get("commit_reserve_mb", 4096)
    # Big slot: aging alone only reorders a line whose memory gate can stay shut all day (2026-11-19: the
    # 1.5x ceiling and the 3 GB floor held every request above the lane size; the progress guarantee needs an
    # empty queue, which came once in 24 h). One request above the lane size, the longest waiter first, may
    # start on easier memory terms once it has waited big_after_s; never while another one runs.
    big_after = cfg.get("big_after_s", 3600)
    big_running = any(r["mem"] > lane_max for r in tasks_running)
    bigs = [] if big_running else sorted(
        (w for w in waiting if w["mem"] > lane_max and since(w, "a_enq", "t_enq") >= big_after),
        key=lambda w: -since(w, "a_enq", "t_enq"))
    big_ids = {w["id"] for w in bigs}
    draining = bool(bigs) and since(bigs[0], "a_enq", "t_enq") < big_after + cfg.get("big_drain_s", 3600)
    if draining:
        lane = min(lane, 1)  # queued small work frees memory for the first big request
    order = bigs + [w for w in order if w["id"] not in big_ids]
    big_done = False
    # The reservation (EASY backfilling, consult round 16, Sonnet 5.5 + Sol 6.2): the first request that cannot
    # start is the head. It gets a start time: the moment, within the running work's hard time limits, when it
    # fits if nothing else starts. A later request may still start now if it ends before then, or if it fits
    # beside the head at that moment (what is left over once the head has what it needs). This replaced the
    # strict order that let one large request hold every other request back for hours (2026-12-17: 87 waited
    # behind one 3 GB request while the CPU sat idle). After reserve_strict_s of waiting the head lets only runs
    # that end before its start time pass, so it cannot be overtaken for ever.
    ttl_default = cfg.get("task_ttl_min", 60) * 60
    started: list[tuple] = []  # (seconds left, tokens, MB) of what this pass admits
    head, res = None, None

    def left_s(r):  # awake seconds until a running run reaches its time limit (an overdue one is being stopped)
        lim = r.get("ttl_s") or ttl_default
        if r.get("t_start") is None:
            return lim
        return max(60.0, lim - since(r, "a_start", "t_start"))

    def reservation(w, need, floor):
        if floor > -10 ** 8 and pres.get("commit_ratio", 0) >= cfg["commit_ratio_ceiling"]:
            return None  # the commit ratio cannot be projected from the runs that end
        rel = sorted([(left_s(r), r["cpu"], min(r["mem"], r.get("peak_mb") or r["mem"])) for r in running] + started,
                     key=lambda t: t[0])
        cpu_u, mem_a = used, pres["avail_mb"] - promised
        hr = None if headroom is None else headroom - promised
        for t, c_, m_ in rel:
            cpu_u, mem_a, hr = cpu_u - c_, mem_a + m_, (None if hr is None else hr + m_)
            if cpu_u + need <= cap and mem_a - w["mem"] >= floor and (hr is None or hr - w["mem"] >= reserve):
                return {"t": t, "cpu": cap - cpu_u - need, "mem": mem_a - w["mem"] - floor,
                        "hr": None if hr is None else hr - w["mem"] - reserve,
                        "strict": since(w, "a_enq", "t_enq") >= cfg.get("reserve_strict_s", 5400)}
        return None

    def take_head(w, need, floor):
        nonlocal head, res
        if head is not None:
            if why is not None:
                why[w["id"]] = (f"behind {head['id']} ({str(head.get('label') or '')[:40]}), which holds the reservation; "
                                + why.get(w["id"], ""))
            return
        r = reservation(w, need, floor)
        if r is None:
            # It would not fit even once every running run has ended (memory held outside the queue, or a commit
            # ratio that ending runs cannot be shown to lower): no start time can be promised. For hold_max_s it
            # still keeps medium requests from taking its memory - only small tasks with a free lane place, and
            # quick runs, pass it (d-9c1519, owner 2026-11-18 "let small pass"); after that it holds nobody back.
            if since(w, "a_enq", "t_enq") < cfg.get("hold_max_s", 7200):
                head, res = w, {"t": float("inf"), "soft": True}
                if why is not None:
                    why[w["id"]] += (" [held by memory the running work does not free: only small tasks with a free"
                                     " lane place pass it]")
            elif why is not None:
                why[w["id"]] += (f" [held by memory over {cfg.get('hold_max_s', 7200) // 60} min: waits without"
                                 " holding the line]")
            return
        r["soft"] = False
        head, res = w, r
        if why is not None:
            why[w["id"]] += (f" [reserved: starts within ~{max(1, round(r['t'] / 60))} min, when running work reaches its"
                             f" time limit; meanwhile only runs that end before then or fit beside it start"
                             + ("; waited long: only runs that end before then" if r["strict"] else "") + "]")

    def backfill(w, need, small=False):
        """None when w may start beside the reservation (and books what it uses of it), else the reason."""
        if head is None:
            return None
        if res["soft"]:
            if small or is_quick(w):
                return None
            return (f"behind {head['id']} ({str(head.get('label') or '')[:40]}), held by memory; only small tasks"
                    " with a free lane place pass it")
        if (w.get("ttl_s") or ttl_default) <= res["t"]:
            return None  # ends before the head's start time
        if (not res["strict"] and need <= res["cpu"] and w["mem"] <= res["mem"]
                and (res["hr"] is None or w["mem"] <= res["hr"])):
            res["cpu"] -= need
            res["mem"] -= w["mem"]
            if res["hr"] is not None:
                res["hr"] -= w["mem"]
            return None
        return (f"behind {head['id']} ({str(head.get('label') or '')[:40]}), which holds the reservation (starts within"
                f" ~{max(1, round(res['t'] / 60))} min): this run would still be running then and use what it needs")

    def admitted(w, need):
        nonlocal used, booked, promised
        admit.append(w["id"])
        used += need
        booked += need
        promised += w["mem"]
        grp_used[w["grp"]] = grp_used.get(w["grp"], 0) + need
        started.append((w.get("ttl_s") or ttl_default, need, w["mem"]))

    for i, w in enumerate(order):
        need = min(w["cpu"], cap)
        failed: list[str] = []
        if w["id"] in big_ids and (tasks_running or admit):  # an idle queue keeps the progress guarantee below
            waited = since(w, "a_enq", "t_enq")
            ease = min(1.0, max(0.0, (waited - big_after) / max(1, cfg.get("big_ease_s", 3600))))
            floor = int(cfg["mem_floor_mb"] - ease * max(0, cfg["mem_floor_mb"] - cfg.get("big_floor_mb", 1024)))
            if big_done:
                failed.append("one big-slot request at a time")
            failed += cpu_fail(need)
            if pres["avail_mb"] - promised - w["mem"] < floor:
                failed.append(f"RAM free {pres['avail_mb']} - {promised} promised - {w['mem']} asked < big-slot floor "
                              f"{floor} MB (eases to {cfg.get('big_floor_mb', 1024)})")
            if headroom is not None and headroom - promised - w["mem"] < reserve:
                failed.append(f"commit headroom {headroom} - {promised} promised - {w['mem']} asked < {reserve} MB")
            if not failed and head is not None:
                b = backfill(w, need)
                if b:
                    failed.append(b)
            busy_only = False
            if not failed and busy is not None and busy >= busy_stop:  # checked last: a held run keeps its reason
                failed.append(f"the machine is {busy:.0%} busy: new runs wait until it is under {busy_stop:.0%}")
                busy_only = True  # the machine, not the running work, holds it: no reservation to take
            if failed:
                if why is not None:
                    why[w["id"]] = "big slot, waited %d min: %s" % (waited // 60, "; ".join(failed))
                if (not big_done or head is None) and not busy_only:
                    take_head(w, need, floor)
                if draining and w is bigs[0]:
                    big_done = True  # while it drains, no later big request takes the memory it waits for
                continue
            if why is not None:
                why[w["id"]] = f"admitted: big slot (waited {int(waited // 60)} min, floor {floor} MB)"
            admitted(w, need)
            big_done = True
            continue
        lane_ok = len(lane_holders) + len(admit) < lane and w["mem"] <= lane_max
        path = None
        if not tasks_running and not admit:
            path = "progress"  # progress guarantee: when no task runs at all, one starts whatever the gauges say
        elif lane_ok:
            # Lane: for small tasks the memory gauges are ignored - outside work, not queued work, fills
            # them; CPU tokens still count. A big task needs the full check (consult r2: a memory-blind
            # lane for big tasks only adds load to a full machine).
            path = "lane"
            failed += cpu_fail(need)
        else:
            path = "full"
            failed += cpu_fail(need)
            if pres["avail_mb"] - promised - w["mem"] < cfg["mem_floor_mb"]:
                failed.append(f"RAM free {pres['avail_mb']} - {promised} promised - {w['mem']} asked "
                              f"< floor {cfg['mem_floor_mb']} MB")
            if pres["commit_ratio"] >= cfg["commit_ratio_ceiling"]:
                failed.append(f"memory commit {pres['commit_ratio']}x RAM >= ceiling {cfg['commit_ratio_ceiling']}x")
            if headroom is not None and headroom - promised - w["mem"] < reserve:
                failed.append(f"commit headroom {headroom} - {promised} promised - {w['mem']} asked < {reserve} MB")
            if not failed:
                lane_note = ("lane full" if len(lane_holders) + len(admit) >= lane
                             else f"too big for the lane ({w['mem']} MB)")
                path = f"full ({lane_note})"
        if failed and path == "full" and is_quick(w) and not any(f.startswith("CPU") for f in failed):
            qf = quick_fails(w, need)  # held by memory alone: the quick place may still take it
            if qf:
                failed.append("quick lane: " + "; ".join(qf))
            else:
                failed, path = [], "quick"
        if not failed and head is not None and path != "progress":
            b = backfill(w, need, small=path == "lane" or path == "quick")
            if b:
                if why is not None:
                    why[w["id"]] = b
                continue
        if (not failed and path not in ("progress", "quick") and busy is not None and busy >= busy_stop
                and tasks_running):
            if why is not None:  # checked last: a request held for another reason keeps that reason
                why[w["id"]] = f"the machine is {busy:.0%} busy: new runs wait until it is under {busy_stop:.0%}"
            continue
        if failed:
            if why is not None:
                lane_note = ("lane full: " + str(len(lane_holders) + len(admit)) + " small tasks running"
                             if len(lane_holders) + len(admit) >= lane else
                             f"too big for the lane ({w['mem']} MB > {cfg.get('lane_mem_mb', 2048)})" if path == "full" else "")
                why[w["id"]] = "; ".join(failed) + (f" ({lane_note})" if lane_note else "")
            take_head(w, need, cfg["mem_floor_mb"] if path == "full" else -10 ** 9)
            continue
        if path == "quick":
            q_used[0] += 1
            path = f"quick ({w['mem']} MB, quick place {q_used[0]} of {q_slots})"
        if why is not None:
            why[w["id"]] = "admitted: " + path
        if w["mem"] > lane_max:
            big_done = True  # a big request started by any path uses the one big place
        admitted(w, need)
    if why is not None and pmode:
        for w in waiting:  # a small request held only by the smaller budget says so
            if w["id"] not in admit and "CPU tokens" in why.get(w["id"], ""):
                why[w["id"]] += f" [presenting mode: CPU budget {cap}]"
    if why is not None and big_running:  # say why an old big request did not get the big slot
        holder = next(r for r in tasks_running if r["mem"] > lane_max)
        for w in waiting:
            if w["mem"] > lane_max and w["id"] not in admit and since(w, "a_enq", "t_enq") >= big_after:
                why[w["id"]] = (f"big slot taken by {str(holder.get('label') or holder['id'])[:40]} "
                                f"({holder['mem']} MB running); " + why.get(w["id"], ""))
    return admit


SAMPLE_KEEP_S = 7 * 86400  # per-run CPU/memory samples kept this long (graphs in the queue window)


def record_sample(c, lease: str, t: float, cores: float, peak_mb) -> None:
    """One point of a run's CPU (cores over the last RECHARGE_S) and peak memory, for the queue window's graphs.
    Never fails the run: a locked or full state file only loses the point."""
    try:
        c.execute("INSERT INTO samples(lease, t, cores, peak_mb) VALUES(?,?,?,?)",
                  (lease, round(t, 1), round(cores, 2), int(peak_mb) if peak_mb is not None else None))
    except sqlite3.Error:
        pass


def prune_samples(c, now: float) -> int:
    return c.execute("DELETE FROM samples WHERE t < ?", (now - SAMPLE_KEEP_S,)).rowcount


def admitted_kind(kind: str | None, path: str | None) -> str:
    """The lease kind a started request runs under. A --quick request keeps kind 'quick' (holds the quick place,
    no lane place) only when the quick path admitted it; admitted by the lane, full or progress path it is an
    ordinary task and holds a lane place like one (consult round 11 F1: otherwise a quick run admitted by the lane
    held neither, and small runs exceeded min_lane + quick_slots). Its 5-minute limit stays either way."""
    if kind == "quick" and not str(path or "").startswith("admitted: quick"):
        return "task"
    return kind or "task"


def _own_mtime() -> int | None:
    try:
        return os.stat(os.path.abspath(__file__)).st_mtime_ns
    except (OSError, NameError):
        return None


_START_MTIME = _own_mtime()  # the code this process runs: the installed file as it was when the process started
_RULES: dict = {"mtime": None, "mod": None}


_CFG_SEEN: dict = {}


def refresh_config(cfg: dict) -> dict:
    """`cfg`, or the settings read again when config.json changed since this process last read it (consult round
    14: a waiter kept the floor it started with, so `set-floor` reported success while waiting runs used the old
    one). The first call only records the file's state."""
    p = os.path.join(home(), "config.json")
    try:
        st = os.stat(p)
        key = (st.st_mtime_ns, st.st_size)
    except OSError:
        key = None
    if "key" not in _CFG_SEEN:
        _CFG_SEEN["key"] = key
        return cfg
    if key == _CFG_SEEN["key"]:
        return cfg
    _CFG_SEEN["key"] = key
    new = config()
    trace("config_reread", floor_mb=new.get("mem_floor_mb"))
    return new


def current_rules(cfg: dict) -> tuple:
    """(decide, config) to admit with. A waiter keeps the code it started with, so after an install it went on
    applying the retired rule to every request it admitted (d-4b0b94: one waiter cited the retired 1.5x commit
    ceiling 5,670 times for 3.9 h after the big-slot install). When this process runs the installed copy and that
    file has been replaced since, the new copy's admission rule and settings are loaded (once per install) and
    used instead. A process run from the source folder (checks, self-test) keeps its own; a new copy that fails
    to load is traced and this process's own rule stays."""
    try:
        here, ap = os.path.normcase(os.path.abspath(__file__)), os.path.normcase(os.path.abspath(app_path()))
    except NameError:
        return decide, cfg
    if here != ap:
        return decide, cfg
    try:
        mt = os.stat(ap).st_mtime_ns
    except OSError:
        return decide, cfg
    if mt == _START_MTIME:
        return decide, cfg
    if _RULES["mtime"] != mt:
        _RULES.update(mtime=mt, mod=None)
        try:
            import importlib.util
            spec = importlib.util.spec_from_file_location(f"loadq_installed_{mt}", ap)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            if not callable(getattr(mod, "decide", None)) or not callable(getattr(mod, "config", None)):
                raise AttributeError("no decide/config")
            _RULES["mod"] = mod
            trace("rules_reload", mtime=mt)
        except Exception as e:
            trace("rules_reload_failed", why=repr(e)[:200])
    mod = _RULES["mod"]
    if mod is None:
        return decide, cfg
    try:
        return mod.decide, mod.config()
    except Exception as e:
        trace("rules_reload_failed", why=repr(e)[:200])
        return decide, cfg


def why_waiting(c, cfg, pres) -> str:
    used = c.execute("SELECT COALESCE(SUM(cpu),0) FROM lease WHERE state='run' AND parent IS NULL").fetchone()[0]
    parts = [f"{used}/{cfg['cpu_tokens']} CPU tokens in use"]
    if pres.get("presenting"):
        parts.insert(0, f"presenting mode ({pres['presenting']['reason']})")
    if pres["avail_mb"] < cfg["mem_floor_mb"] + cfg["default_mem_mb"]:
        parts.append(f"only {pres['avail_mb']} MB RAM free")
    if pres["commit_ratio"] >= cfg["commit_ratio_ceiling"]:
        parts.append(f"memory commit {pres['commit_ratio']}x RAM")
    if pres.get("headroom_mb") is not None and pres["headroom_mb"] < cfg.get("commit_reserve_mb", 4096) + cfg["default_mem_mb"]:
        parts.append(f"only {pres['headroom_mb']} MB commit headroom")
    return ", ".join(parts)


# ---------------------------------------------------------------- run
def child_env(lease_id: str, grp: str, width: int) -> dict:
    env = dict(os.environ)
    env["LOADQ_LEASE"] = lease_id
    env["LOADQ_GROUP"] = grp
    for v in WIDTH_VARS:
        env[v] = str(width)
    return env


# Windows starts a bare program name by its own rule, not the caller's shell rule: System32 is searched
# before PATH (so `bash` is the WSL launcher, not Git's bash) and only .exe is tried (so `npm`, a .cmd, is
# "not found"). Both broke the hook's own advice in real sessions (debt d-03065e, d-a841dd). Resolve the
# name through PATH and PATHEXT, the way the shell that typed it would.
GIT_BASH = [os.path.join(os.environ.get(v, ""), "Git", "bin", "bash.exe") for v in ("ProgramFiles", "ProgramW6432")]


SHELLS = {"bash", "sh", "dash", "zsh"}
POSARG = re.compile(r"\$(?:[0-9@*#]|\{[0-9@*#])")


def split_script(argv: list[str]) -> str | None:
    """Why a `bash -c SCRIPT` command looks cut in two, or None (d-1e27b4). PowerShell 5.1 splits a quoted script at
    its inner double quotes: `bash -c 'echo "a b" > f'` arrives as ['bash','-c','echo a','b > f']; bash runs
    `echo a`, takes the rest as $0, exits 0 and writes nothing. Extra words after the script are used only through
    $0, $1, $@ ...; a script that names none of them cannot have meant them."""
    if len(argv) < 4 or os.path.splitext(os.path.basename(argv[0]))[0].lower() not in SHELLS:
        return None
    i = next((k for k, x in enumerate(argv[1:], 1) if re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", x)), None)
    if i is None or i + 2 > len(argv) - 1:
        return None
    script, extra = argv[i + 1], argv[i + 2:]
    if POSARG.search(script):
        return None
    return (f"the shell would run only {script!r} and ignore {' '.join(extra)!r}: the script was split into "
            f"{len(extra) + 1} words. PowerShell 5.1 splits a quoted script at its inner double quotes. Put the "
            f"script in a .sh file, or quote it so it arrives as one word (check with: python -c \"import sys; "
            f"print(sys.argv)\" <same arguments>)")


def resolve_argv(argv: list[str], env: dict) -> list[str]:
    if not IS_WIN or not argv or os.path.dirname(argv[0]):
        return argv
    import shutil
    exe = shutil.which(argv[0], path=env.get("PATH"))
    if exe is None:
        return argv
    sysdir = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32").lower()
    windowsapps = os.path.join("microsoft", "windowsapps").lower()
    if os.path.splitext(os.path.basename(exe))[0].lower() == "bash" and (
            os.path.dirname(exe).lower() == sysdir or windowsapps in exe.lower()):
        exe = next((g for g in GIT_BASH if os.path.isfile(g)), exe)  # the WSL launcher only if no Git bash
    return [exe] + argv[1:]


def parent_lease(c) -> sqlite3.Row | None:
    lid = os.environ.get("LOADQ_LEASE")
    if not lid:
        return None
    r = c.execute("SELECT * FROM lease WHERE id=? AND state='run'", (lid,)).fetchone()
    if r and proc_alive(r["pid"], r["ctime"]) is not False:  # an unreadable parent is not proof it ended
        return r
    return None


WIDTH_FLAG = re.compile(r"(?:^|\s)(?:-n|--numprocesses|--workers|--jobs|-j|--ncpus|--cores)(?:=|\s+|(?<=-j)|(?<=-n))(\d+|auto|logical)\b")


def infer_width(command: list[str], cap: int) -> int | None:
    """The worker count the command itself asks for (pytest -n 6, --workers 10, make -j8). The env vars
    loadq sets cannot shrink an explicit flag, so the lease must at least be charged for it."""
    best = None
    # judge each pipeline step: in `pytest -q | tail -n 40` the 40 belongs to tail, not pytest
    for step in re.split(r"&&|\|\||[;|\n]", " ".join(command)):
        for m in WIDTH_FLAG.finditer(step):
            if m.group(0).strip().startswith("-n") and "pytest" not in step and "xdist" not in step:
                continue  # `head -n 5` is not a worker count
            v = m.group(1)
            # auto = a fair share (at most 4); the width env vars loadq sets make xdist/BLAS obey it
            w = max(1, min(4, cap)) if not v.isdigit() else max(1, int(v))
            best = w if best is None else max(best, w)
    return best


def label_of(a) -> str:
    """The key run history is kept under (CPU and memory estimates, the long-run warning). A command longer
    than 80 characters carries a hash of its full text and folder, so two commands that differ only past
    character 80 no longer share estimates (d-07e9c9)."""
    if a.label:
        return a.label
    full = " ".join(a.command)
    lab = f"{os.path.basename(os.getcwd())}: " + full[:80]
    if len(full) > 80:
        import hashlib
        lab += " #" + hashlib.sha1(json.dumps([os.getcwd(), a.command]).encode()).hexdigest()[:8]
    return lab


def hkey(a) -> tuple[str, bool]:
    """(ckey, explicit_label) for the estimate helpers."""
    return cmd_key(a), bool(a.label)


def cmd_key(a) -> str:
    """Hash of the folder and the full command. Run history is matched on it, so two different commands that
    share a --label never size each other (d-168aea, d-1177bb: a --mem 2000 build was booked 10,516 MB from
    other runs labelled 'qa-build', never fit, and held the queue for 9 h)."""
    return ckey_of(os.getcwd(), a.command)


def ckey_of(cwd: str, command) -> str:
    import hashlib
    return hashlib.sha1(json.dumps([cwd, list(command)]).encode()).hexdigest()[:12]


CANCEL_STICK_S = 24 * 3600  # a command the user cancelled is refused in the same folder this long


def cancel_key(cwd: str, command) -> str:
    """The identity of "the same command here" for a sticky cancel: the folder compared as Windows does (case,
    slashes, a trailing separator) and the command as given (consult round 15 #7)."""
    import hashlib
    return hashlib.sha1(json.dumps([norm_folder(cwd), list(command)]).encode()).hexdigest()[:12]


def user_cancelled(ckey: str, now: float | None = None) -> dict | None:
    """The user's cancel of this folder+command within CANCEL_STICK_S, or None. A session queued again the runs
    the user had cancelled the day before, and they looked like survivors in the window (2026-12-17)."""
    now = time.time() if now is None else now  # 0.0 is a time (review 2026-12-17)
    try:
        c = db()
        try:
            r = c.execute("SELECT t, ticket, what FROM cancelled WHERE ckey=? AND t>=?", (ckey, now - CANCEL_STICK_S)).fetchone()
            r = None if r is None else dict(zip(("t", "ticket", "what"), r))
        finally:
            c.close()
    except sqlite3.Error:
        return None  # never block work on an unreadable record
    return r


def refuse_cancelled(prog: str, cwd: str, command: list[str], a: argparse.Namespace) -> bool:
    """True (after saying why) when the user cancelled this command here within the day and the caller did not
    pass --after-cancel."""
    key = cancel_key(cwd, command)
    if getattr(a, "after_cancel", False):
        # the user agreed to run it again: the block is lifted, not merely stepped over once (consult round 15 #3)
        try:
            c = db()
            try:
                c.execute("DELETE FROM cancelled WHERE ckey=?", (key,))
            finally:
                c.close()
        except sqlite3.Error as e:
            trace("cancel_lift_fail", ckey=key, error=str(e)[:160])
        return False
    if not os.environ.get("CLAUDE_CODE_SESSION_ID"):
        return False  # a person at a terminal (or a script of theirs) re-running what they cancelled is never refused
    hit = user_cancelled(key)
    if not hit:
        return False
    when = time.strftime("%d %b %H:%M", time.localtime(hit["t"]))
    print(f"loadq {prog}: refused - the user cancelled this command in this folder at {when} (ticket {hit['ticket']}). "
          f"Do not queue it again unless the user asks; once they have, add --after-cancel.", file=sys.stderr)
    trace("refused_cancelled", ticket=hit["ticket"], ckey=key)
    return True


def hist_where(label: str, ckey: str | None, explicit_label: bool) -> tuple[str, tuple]:
    """The history rows that describe 'the same command'. Same ckey when known; a run recorded before ckey
    existed is matched by label only when the label is the generated one (it already names the folder and
    command). An explicit --label alone never matches: it may be shared by unrelated commands."""
    if ckey and explicit_label:
        return "ckey=?", (ckey,)
    if ckey:
        return "(ckey=? OR (ckey IS NULL AND label=?))", (ckey, label)
    return "label=?", (label,)


CPU_HEADROOM = 1.25  # charge 25% above the highest recent measured use
CPU_MIN_RUNS = 3     # history needed before measured use is trusted
WAITING_SAMPLE_S = 300  # a waiter re-traces an unchanged waiting rule this often (its gauges, d-2d6c52)
RECHARGE_S = 30      # how often a running command re-measures its CPU use and updates its charge
PEAK_SAMPLE_S = 10   # how often a run's peak memory is sampled in its first PEAK_EARLY_S, to time the peak (d-aef6f1)
PEAK_EARLY_S = 300
RUN_IDLE_S = float(os.environ.get("LOADQ_RUN_IDLE_S") or 600)  # (the env var only for the checks) a run using no CPU this long is traced as idle and gives its CPU tokens back until it
                        # wakes (d-47aa6c); never stopped for it (d-edd9c6)
IDLE_CORES = 0.02    # below this many cores a run counts as idle


def warn_before(ttl_min: float) -> float:
    """Seconds before the time limit at which the run is told it will be stopped: 5 minutes, or a quarter of
    a shorter limit (d-edd9c6). A notice, not a signal: Ctrl-Break would need the command in its own
    process group, which stops Ctrl-C from the session reaching it."""
    return min(300.0, ttl_min * 60 / 4)


def idle_step(idle_since: float | None, prev_t: float, t_now: float, rate: float, noted: bool):
    """One CPU sample of a running command -> (idle_since, noted, emit). `emit` is the idle minutes to trace,
    once per idle stretch, when the command has used under IDLE_CORES for RUN_IDLE_S; any use ends the stretch.
    Traced only: a run waiting on the network idles legitimately (d-edd9c6)."""
    if rate >= IDLE_CORES:
        return None, False, None
    since = prev_t if idle_since is None else idle_since
    if not noted and t_now - since >= RUN_IDLE_S:
        return since, True, round((t_now - since) / 60, 1)
    return since, noted, None


def idle_charge(charge: float, held: float | None, noted: bool, rate: float, width: int, live: bool):
    """-> (charge, held). Owner decision 2026-12-10 ("Yes, after 10 min", d-47aa6c): a run idle for
    RUN_IDLE_S (noted by idle_step) gives its CPU tokens back - charge 0, `held` keeps what it had - and keeps
    running. When it uses CPU again it takes tokens back at once, without queueing: its measured use for a
    live-charged run, else what it held. Measured 2026-12-10: 8 idle runs held 8 of 10 tokens for ~55 min
    while ~25 requests waited. A run with no tokens (a service) has nothing to give back."""
    if held is None:
        if noted and charge > 0:
            return 0, charge
        return charge, None
    if rate >= IDLE_CORES:
        return (next_charge(0, rate, width, None) if live else held), None
    return charge, held


def cpu_estimate(c, label: str, ckey: str | None = None, explicit_label: bool = False) -> int | None:
    """Cores the same command really used: the highest CPU-seconds per second of its last 5 finished runs
    (20 s or longer), plus headroom. Measured 2026-11-17 over 66 runs: commands used 34% of the tokens they
    were charged (declared 8 -> median 2.2 cores), so the queue held requests 25-48 min with the CPU 55%
    busy. Owner approved charging measured use, 2026-11-17. None until CPU_MIN_RUNS runs exist."""
    w, p = hist_where(label, ckey, explicit_label)
    rows = c.execute(f"SELECT cpu_s, run_s FROM history WHERE {w} AND cpu_s IS NOT NULL AND run_s>=20 "
                     "ORDER BY t_end DESC LIMIT 5", p).fetchall()
    if len(rows) < CPU_MIN_RUNS:
        return None
    high = max(r[0] / r[1] for r in rows)
    return max(1, int(-(-high * CPU_HEADROOM // 1)))  # ceiling


def mem_estimate(c, label: str, ckey: str | None = None, explicit_label: bool = False) -> int | None:
    """Largest real peak of the last 5 finished runs of the same command (job accounting; 'same' per hist_where)."""
    w, p = hist_where(label, ckey, explicit_label)
    r = c.execute(f"SELECT MAX(peak_mb) FROM (SELECT peak_mb FROM history WHERE {w} AND peak_mb>0 "
                  "ORDER BY t_end DESC LIMIT 5)", p).fetchone()
    return r[0] if r and r[0] else None


def limit_stops(rows: list[dict]) -> tuple[int, int, int]:
    """(stopped by loadq at the time limit, the command's own exit 124, exit 124 from an older runner that
    recorded no reason). A command may exit 124 itself (`timeout` does); only `stop` says loadq stopped it
    (d-60a4aa)."""
    lim = sum(1 for r in rows if r.get("stop") == "limit")
    own = sum(1 for r in rows if r.get("rc") == 124 and r.get("stop") == "")
    old = sum(1 for r in rows if r.get("rc") == 124 and r.get("stop") is None)
    return lim, own, old


def runtime_warning(c, label: str, limit_min: float, ckey: str | None = None, explicit_label: bool = False) -> str | None:
    """Short runs (owner directive 2026-11-17, debt d-c1d455): say at admission, not 60 minutes in, when
    the same command in the same folder was recently stopped at the limit or ran close to it."""
    rows = [{"run_s": r[0], "rc": r[1], "stop": r[2]} for r in
            c.execute("SELECT run_s, rc, stop FROM history WHERE %s ORDER BY t_end DESC LIMIT 5"
                      % hist_where(label, ckey, explicit_label)[0], hist_where(label, ckey, explicit_label)[1]).fetchall()]
    if not rows:
        return None
    lim, _, old = limit_stops(rows)
    hit = lim + old  # an older runner's 124 is most likely the limit; a recorded own exit 124 is not
    longest = max((r["run_s"] or 0) for r in rows) / 60
    if hit or longest >= 0.75 * limit_min:
        what = f"{hit} of its last {len(rows)} runs were stopped at the limit" if hit else \
            f"its longest recent run took {longest:.0f} min"
        return (f"loadq: warning - {what}; it will be stopped at {limit_min:g} min. Split it into shorter runs "
                f"(fewer test files per call, pytest -k / --lf, a smaller --limit).")
    return None


def wait_notice_due(waited_s: float, given: set, cfg: dict):
    """The notice threshold (minutes) this wait has just crossed, or None. Each is given once; a wait that
    jumps past both at once (standby, a frozen poll) gets only the later one, and never the earlier after it."""
    ths = sorted({cfg.get("notice_wait_min", 60), cfg.get("notice_long_wait_min", 120)})
    crossed = [t for t in ths if waited_s >= t * 60]
    if not crossed or any(g >= crossed[-1] for g in given):
        return None
    return crossed[-1]


def wait_notice_text(mins, reason: str, ahead: int, ticket: str | None) -> str:
    stop = f"`loadq cancel {ticket}` gives up" if ticket else "stopping the command gives up"
    return (f"loadq: NOTICE - waited {mins:g} min (awake) in the queue, {ahead} ahead. What holds it: {reason}. "
            f"It keeps its place; {stop}; asking for less memory or CPU (fewer workers, fewer test files) "
            f"starts it sooner.")


def long_waiters(rows: list, cfg: dict, now: float, anow) -> list:
    """Queued requests past the later notice, longest first (for `status`)."""
    lim = cfg.get("notice_long_wait_min", 120) * 60
    out = []
    for r in rows:
        if r.get("state") != "wait":
            continue
        age = (anow - r["a_enq"]) if (anow is not None and r.get("a_enq") is not None) else now - r["t_enq"]
        if age >= lim:
            out.append(dict(r, age_s=age))
    return sorted(out, key=lambda r: -r["age_s"])


def reason_kind(text, n: int = 90) -> str:
    """Group key for a waiting reason or a self-check issue: standalone numbers become N, lease ids (12 hex
    characters) are dropped, labels keep their digits (r2-workers-b), and a long text is cut at a word with "...".
    Before 2026-11-27 every digit became N, so the first live report read "behind NfNf (vl-tsc-tests)"."""
    s = re.sub(r"\b[0-9a-f]{12}\b\s*", "", str(text or ""))
    s = re.sub(r"(?<![\w.-])\d+(?:\.\d+)?(?![\w-])", "N", s)
    if len(s) > n:
        s = s[:n].rsplit(" ", 1)[0] + "..."
    return s


def long_wait_lines(ev: list, cfg: dict) -> list:
    """Daily-report lines: how many requests reached each notice, and what held them."""
    out = []
    for key in ("notice_wait_min", "notice_long_wait_min"):
        t = cfg.get(key, 60 if key == "notice_wait_min" else 120)
        hit = {}
        for e in ev:
            if e.get("ev") == "long_wait" and (e.get("mins") or 0) >= t:
                hit[e.get("lease")] = e
        why: dict = {}
        for e in hit.values():
            k = reason_kind(str(e.get("why") or "").split(";")[0])
            why[k] = why.get(k, 0) + 1
        top = "; ".join(f"{n}x {k}" for k, n in sorted(why.items(), key=lambda kv: -kv[1])[:3])
        out.append(f"- Queue notices: {len(hit)} waited {t:g}+ min (awake)" + (f" - held by: {top}" if top else ""))
    return out


def cmd_run(a) -> int:
    if not a.command:
        print("loadq run: nothing to run (put the command after --)", file=sys.stderr)
        return 2
    cut = split_script(list(a.command))
    if cut:
        print(f"loadq run: refused - {cut}", file=sys.stderr)
        return 2
    if not getattr(a, "ticket", None) and refuse_cancelled("run", os.getcwd(), a.command, a):
        return 2
    c = db()
    try:
        return _cmd_run(a, c)
    finally:
        c.close()  # closed explicitly, never left to garbage collection (ResourceWarning, 2026-12-01)


def _cmd_run(a, c) -> int:
    cfg = config()
    if getattr(a, "quick", False) and a.service:
        print("loadq run: --quick is for a short task, not a --service; use one or the other", file=sys.stderr)
        return 2
    inferred = infer_width(a.command, cfg["cpu_tokens"])
    a.cpu = max(a.cpu or 1, inferred or 1)  # a declared --cpu 1 cannot hide `pytest -n 8`
    # this process's own creation time through its own handle, which cannot fail the way a lookup can: a None
    # stored here would make every later liveness check False, and the next waiter would reap this live run
    # (consult round 7)
    me, my_ct = os.getpid(), (handle_ctime(wintypes.HANDLE(-1)) if IS_WIN else proc_ctime(os.getpid()))
    if my_ct is None:
        print("loadq run: cannot read this process's own start time; not queueing a run that would look ended",
              file=sys.stderr)
        return 2
    lid = uuid.uuid4().hex[:12]
    grp = own_grp = (a.group or os.environ.get("LOADQ_GROUP") or os.environ.get("CLAUDE_CODE_SESSION_ID")
                     or f"pid{os.getppid()}")
    t_enq = time.time()
    par = parent_lease(c)
    if par is not None:
        # Connected task: run on the parent's tokens, no queueing (jobserver rule; no nested deadlock).
        # The parent's declared width (its LOADQ_WIDTH), not its charge, which may be the smaller measured use.
        ew = os.environ.get("LOADQ_WIDTH", "")
        # at least 1: an idle parent has given its tokens back (charge 0, d-47aa6c)
        width, grp = (int(ew) if ew.isdigit() and int(ew) > 0 else max(1, par["cpu"])), par["grp"]
        # one statement: no second write that can fail after the row exists (consult round 6); inserted only while
        # the parent is still running, in that same statement, so a parent that ended since the read above never
        # gets a child (consult round 7)
        if c.execute("INSERT INTO lease(id,pid,ctime,grp,parent,cpu,mem,prio,label,state,t_enq,t_start,kind,ver,ack) "
                     "SELECT ?,?,?,?,?,?,?,?,?,?,?,?,?,?,1 WHERE EXISTS "
                     "(SELECT 1 FROM lease WHERE id=? AND state='run')",
                     (lid, me, my_ct, grp, par["id"], width, 0, par["prio"], a.label or a.command[0], "run", t_enq,
                      t_enq, "service" if a.service else "task", PROTO, par["id"])).rowcount == 1:
            trace("nested", lease=lid, parent=par["id"], width=width, grp=grp, label=a.label or a.command[0])
            a.quick = False  # runs at once on the parent's tokens: nothing to pass, so no quick limit either
        else:
            trace("nested_parent_gone", lease=lid, parent=par["id"])
            par, grp = None, own_grp  # then it queues like any run
    if par is None:
        # A service (a server a test needs) holds memory but no CPU tokens, and expires after --ttl-min.
        cpu = 0 if a.service else max(1, min(a.cpu, cfg["cpu_tokens"]))
        width = max(1, cpu)  # the command still runs as wide as it asked (LOADQ_WIDTH, -n)
        # A command that starts containers is measured only through its docker client (~30 MB, little CPU): its
        # measured use says nothing about the work, so it is charged what it declared (d-2fb4a6)
        measured = not starts_containers(a.command)
        if cpu and measured:  # ...but is charged what it really used, never more than it declared
            est = cpu_estimate(c, label_of(a), *hkey(a))
            if est is not None and est < cpu:
                cpu = est
        quick = bool(getattr(a, "quick", False))
        # an undeclared quick run is charged the quick size, not the 1024 MB default it could never fit under
        # An explicit --mem is raised only by this exact command's own measured peak, and says so (d-1177bb)
        est_mem = (mem_estimate(c, label_of(a), *hkey(a)) if measured else 0) or 0
        if a.mem and est_mem > a.mem:
            print(f"loadq: --mem {a.mem} raised to {est_mem} MB - this exact command's measured peak in its last "
                  f"runs", file=sys.stderr)
        mem = max(a.mem or 0, est_mem) or (cfg["quick_mem_mb" if quick else "default_mem_mb"])
        if quick and mem > cfg["quick_mem_mb"]:
            print(f"loadq: --quick ignored - {mem} MB (declared, or this command's measured peak) is above "
                  f"quick_mem_mb {cfg['quick_mem_mb']}; queued as an ordinary task", file=sys.stderr)
            quick = False
        a.quick = quick
        try:
            total = pressure().get("total_mb")
        except Exception:  # a pre-check never crashes the run: a gauge error is met (and traced) inside the round
            total = None
        if total and mem > total - cfg.get("big_floor_mb", 1024):  # d-7516b6: can never start on this machine
            print(f"loadq run: refused - {mem} MB asked, but this machine has {total} MB RAM and keeps "
                  f"{cfg.get('big_floor_mb', 1024)} MB free; it could never start. Lower --mem or split the job.",
                  file=sys.stderr)
            return 2
        lim = cfg["max_ttl_min"]
        if a.ttl_min is not None and a.ttl_min == a.ttl_min and 0 < a.ttl_min < lim:
            lim = a.ttl_min
        if quick:
            lim = min(lim, cfg["quick_ttl_min"])
        warn = runtime_warning(c, label_of(a), lim, *hkey(a))
        if warn:
            print(warn, file=sys.stderr)
        a_enq = awake()
        # the ticket and awake time in the INSERT itself (consult round 6: a separate UPDATE could fail after the
        # row existed, leaving an entry with no ticket and no awake time)
        c.execute("INSERT INTO lease(id,pid,ctime,grp,parent,cpu,mem,prio,label,state,t_enq,t_start,kind,ver,ack,a_enq,"
                  "ticket,keep,ckey,cmd,cwd,ttl_s,expect_s,sid,booked) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?,?,?,?,?,?,?,?,?,?)",
                  (lid, me, my_ct, grp, None, cpu, mem, PRIO[a.prio],
                   label_of(a), "wait", t_enq, None, "service" if a.service else "quick" if quick else "task", PROTO,
                   a_enq, a.ticket, 1 if getattr(a, "keep_after_session", False) else None, cmd_key(a),
                   shown_cmd(a.command), os.getcwd(), round(lim * 60, 1), expect_seconds(a),
                   os.environ.get("CLAUDE_CODE_SESSION_ID") or None, cpu))
        trace("enq", lease=lid, label=label_of(a), asked=a.cpu, charge=cpu, width=width, mem=mem, grp=grp,
              prio=a.prio, ttl=lim, ticket=a.ticket, service=a.service or None, quick=quick or None)
        if a.ticket:
            ticket_write(a.ticket, lease=lid)
        last_note, last_why, notices, last_waiting = 0.0, None, set(), 0.0
        last_owner = awake()
        runner_owner()  # read now, while the session runs: read at the first check, an ended session is no owner (r13)
        while True:
            try:
                txn_begin(c)  # inside the try: a state file locked past the timeout is an error too
                reap(c)
                # A request another client started but whose own client never picked it up (frozen,
                # paged out) goes back to waiting after ack_s, so it does not hold tokens for nothing.
                # ack=-1 marks it: from then on only its own client may start it, so it cannot
                # come back to the head of the line and hold the tokens again.
                stale = c.execute("SELECT id, label FROM lease WHERE state='run' AND ack=0 AND t_start<?",
                                  (time.time() - cfg["ack_s"],)).fetchall()
                for r_ in stale:  # traced, so a start that never happened is not lost from the record (d-089c57)
                    c.execute("UPDATE lease SET state='wait', t_start=NULL, ack=-1 WHERE id=? AND state='run' AND ack=0",
                              (r_["id"],))
                    trace("unacked", lease=r_["id"], label=r_["label"], by=lid, ack_s=cfg["ack_s"])
                rows = [dict(r) for r in c.execute("SELECT * FROM lease WHERE parent IS NULL")]
                pres = pressure()
                pres["presenting"] = presenting(cfg, time.time())  # presenting mode: heavy requests are held (decide)
                pres["busy"] = waiting_busy()  # since this waiter's previous look; None on its first
                running_ids = [r["id"] for r in rows if r["state"] == "run"]
                if running_ids:  # the reservation credits a run's measured peak, not its booking, when it ends
                    peaks = dict(c.execute("SELECT lease, MAX(peak_mb) FROM samples WHERE lease IN (%s) GROUP BY lease"
                                           % ",".join("?" * len(running_ids)), running_ids).fetchall())
                    for r in rows:
                        if peaks.get(r["id"]):
                            r["peak_mb"] = peaks[r["id"]]
                cfg = refresh_config(cfg)  # `set-floor` and window settings reach runs already waiting
                rule, rcfg = current_rules(cfg)
                # Waiters from an older loadq decide only for themselves; skipping them here means
                # they cannot hold the head of the line for clients running this version.
                why: dict = {}
                running = [r for r in rows if r["state"] == "run"]
                cands = [r for r in rows if r["state"] == "wait" and (r.get("ver") or 0) >= PROTO
                         and (r.get("ack") != -1 or r["id"] == lid)]
                cands = with_levels(cands, load_levels(c))  # project / session priority (owner, 2026-12-14)
                try:
                    go = rule(cands, running, rcfg, pres, time.time(), why, anow=awake())
                except Exception as e_rule:
                    if rule is decide:
                        raise
                    # the newer copy's rule failed here: this process's own rule decides, from now on
                    trace("rules_reload_failed", why=repr(e_rule)[:200])
                    _RULES["mod"] = None
                    why = {}
                    go = decide(cands, running, cfg, pres, time.time(), why, anow=awake())
                go = apply_controls(list(go), cands, why, pause_state(time.time()))
                # Any waiting client starts every admitted request, not only its own, so one frozen
                # or paged-out waiter at the head cannot hold up the rest.
                kinds = {r["id"]: r.get("kind") for r in cands}
                for gid in go:
                    # a --quick request admitted by another path runs as an ordinary task: it holds a lane place,
                    # not the quick place (consult round 11 F1)
                    cur = c.execute("UPDATE lease SET state='run', t_start=?, kind=? WHERE id=? AND state='wait'",
                                    (time.time(), admitted_kind(kinds.get(gid), why.get(gid)), gid))
                    if cur.rowcount:
                        trace("admit", lease=gid, by=lid, path=why.get(gid), avail_mb=pres["avail_mb"],
                              commit=pres["commit_ratio"], headroom_mb=pres.get("headroom_mb"), tokens=sum(r["cpu"] for r in running),
                              running=len(running))
                mine = c.execute("SELECT state, ack FROM lease WHERE id=?", (lid,)).fetchone()
                if mine is not None and mine["state"] == "run":
                    c.execute("UPDATE lease SET ack=1 WHERE id=?", (lid,))  # picked up by its own client
                txn_commit(c)
            except BaseException as exc:
                # Consult round 5: the ROLLBACK may itself fail (no transaction when BEGIN failed), and another
                # runner may have committed this request to 'run' since the round began. Read the state that is
                # really there; trace a removal only when this handler made one. The round's own traces (a reap,
                # an admission) are dropped with its rows (d-089c57). The look and the removal are one
                # transaction, so the traced state is the state removed (consult round 6, d-a50c82).
                txn_rollback(c)
                row = None
                try:
                    c.execute("BEGIN IMMEDIATE")
                    try:
                        row = c.execute("SELECT state FROM lease WHERE id=?", (lid,)).fetchone()
                        was = row["state"] if row is not None else "missing"
                        if row is not None:
                            c.execute("DELETE FROM lease WHERE id=? OR parent=?", (lid, lid))
                        c.execute("COMMIT")
                    except BaseException:
                        try:
                            c.execute("ROLLBACK")
                        except sqlite3.Error:
                            pass
                        raise
                except sqlite3.Error as e2:
                    was, row = f"unknown ({type(e2).__name__}: {e2})"[:120], None
                info = dict(lease=lid, state=was, label=label_of(a), mem=mem, cpu=cpu, ticket=a.ticket,
                            why=repr(exc)[:200], awake_s=round(awake() - a_enq, 1))
                # no row (someone else removed it, and traced that) or the state file unreadable: nothing was
                # removed here, so the error is recorded as runner_error, never as a second `gone`
                trace("gone" if row is not None else "runner_error", **info)
                raise
            if mine is None:
                # Removed by someone else without a trace of its own (a state file moved aside, a manual edit):
                # recorded here, and the ticket answers 1 instead of "lost" (consult round 5).
                trace("gone", lease=lid, state="wait", label=label_of(a), mem=mem, cpu=cpu, ticket=a.ticket,
                      why="entry disappeared", awake_s=round(awake() - a_enq, 1))
                print("loadq: this request's queue entry disappeared; submit again", file=sys.stderr)
                if a.ticket:
                    ticket_write(a.ticket, state="done", rc=1, why="queue entry disappeared",
                                 wait_s=round(awake() - a_enq, 1))
                return 1
            if mine["state"] == "run":
                break
            waited = awake() - a_enq  # awake time: a laptop asleep in standby is not a queue wait
            # the rule that actually held this request back this round (not a summary of the gauges)
            reason = why.get(lid) or why_waiting(c, cfg, pres)
            # Traced when the RULE changes, not its live figures: the reason text carries RAM and commit numbers
            # that move every round, so comparing the full text wrote one event per second per waiter (2026-11-30:
            # 16,045 of 20,700 trace lines, 4,912 for one request; d-2d6c52). A sample every WAITING_SAMPLE_S
            # keeps the gauges on record for the commit-ceiling analysis.
            kind = reason_kind(reason, 1000)  # the whole rule, figures as N
            if kind != last_why or awake() - last_waiting >= WAITING_SAMPLE_S:
                trace("waiting", lease=lid, why=reason, waited=round(waited, 1), avail_mb=pres["avail_mb"],
                      commit=pres["commit_ratio"], headroom_mb=pres.get("headroom_mb"), asked_mb=mem, ahead=sum(1 for r in rows if r["state"] == "wait" and r["t_enq"] < t_enq),
                      sample=True if kind == last_why else None)
                last_why, last_waiting = kind, awake()
            due = wait_notice_due(waited, notices, cfg)
            if due is not None:
                notices.add(due)
                ahead = sum(1 for r in rows if r["state"] == "wait" and r["t_enq"] < t_enq)
                trace("long_wait", lease=lid, mins=due, why=reason, waited=round(waited, 1), asked_mb=mem, cpu=cpu,
                      label=label_of(a), ahead=ahead, ticket=a.ticket)
                print(wait_notice_text(due, reason, ahead, a.ticket), file=sys.stderr, flush=True)
                if a.ticket:
                    ticket_write(a.ticket, notice_min=due)
                    # a ticket's waiter has no session watching its output: the session is told by note
                    post_notice(os.environ.get("CLAUDE_CODE_SESSION_ID") or (grp if UUID.fullmatch(str(grp)) else ""),
                                f"ticket {a.ticket} ('{label_of(a)}') has waited {due} min ({reason}). "
                                f"`loadq detail {a.ticket}` says why; `loadq wait` collects it when done.", skip_self=False)
            if a.max_wait is not None and waited > a.max_wait:
                # Atomic: give up only while still queued. Another runner may have admitted this request since
                # the round's commit; then it runs instead of leaving a phantom admission (d-3534a5).
                if not c.execute("DELETE FROM lease WHERE id=? AND state='wait'", (lid,)).rowcount:
                    continue
                trace("giveup", lease=lid, waited=round(waited, 1), why=reason, ticket=a.ticket)
                print(f"loadq: gave up after {waited:.0f}s in the queue ({reason})", file=sys.stderr)
                if a.ticket:  # `wait` then answers 75, not "lost" (consult round 5)
                    ticket_write(a.ticket, state="done", rc=75, gave_up=True, why=reason, wait_s=round(waited, 1))
                return 75
            if awake() - last_owner >= OWNER_CHECK_S:
                last_owner = awake()
                gone = owner_gone(runner_owner(), a.ticket, bool(getattr(a, "keep_after_session", False)))
                # atomic, like --max-wait: only while still queued
                if gone and c.execute("DELETE FROM lease WHERE id=? AND state='wait'", (lid,)).rowcount:
                    trace("owner_gone", lease=lid, state="wait", ticket=a.ticket, label=label_of(a), why=gone,
                          waited=round(waited, 1))
                    print(f"loadq: left the queue: {gone}", file=sys.stderr)
                    if a.ticket:
                        ticket_write(a.ticket, state="done", rc=130, cancelled=True, why=gone, wait_s=round(waited, 1))
                    return 130
            if a.ticket and int(waited) % 5 == 0:
                ticket_write(a.ticket, state="queued", why=reason)
            if waited - last_note >= 30:
                ahead = sum(1 for r in rows if r["state"] == "wait" and r["t_enq"] < t_enq)
                print(f"loadq: queued {waited:.0f}s, {ahead} ahead; {reason}", file=sys.stderr, flush=True)
                last_note = waited
            time.sleep(cfg["poll_s"])
    t_start = time.time()
    a_start = awake()  # time limits count awake time only (see awake())
    peak_seen, peak_at = 0, None  # highest peak sampled while running, and the awake second it was seen
    if par is not None:
        a_enq = a_start
    trace("start", lease=lid, waited=round(a_start - a_enq, 1), cmd=" ".join(map(str, a.command))[:300])
    try:
        c.execute("UPDATE lease SET a_start=? WHERE id=?", (a_start, lid))
    except sqlite3.Error:
        pass  # the doctor then falls back to wall time, as for an older-version run
    rc = 1
    job = None
    mem_cap = 0
    docker_before = None  # running containers before a command that starts them (d-2fb4a6)
    stop = ""  # 'limit' when loadq stopped it at its time limit; a command's own exit 124 is not that (NULL: older runner)
    if a.ticket:
        ticket_write(a.ticket, state="running", t_start=t_start, wait_s=round(a_start - a_enq, 1))
    try:
        cap = 100.0 * width / NCPU if a.hard_cap else None
        # 0 cannot remove the cap; without --mem-cap-mb it is sized from the command's measured peak
        # (d-96ffa4). A run that reaches it is told so at the end.
        mem_cap = mem_cap_for(cfg["task_mem_cap_mb"], a.mem_cap_mb,
                              mem_estimate(c, label_of(a), *hkey(a)) if par is None else None, cfg.get("mem_cap_floor_mb", 4096))
        if getattr(a, "quick", False) and not (a.mem_cap_mb or 0) > 0:
            # a quick run is charged quick_mem_mb; capped at the lane size, so a wrong declaration cannot take
            # gigabytes while the queue is short of memory (consult round 11 F2)
            mem_cap = min(mem_cap, cfg["lane_mem_mb"])
        # the priority it was admitted with: `loadq bump` may have raised it while it waited, and the run's own
        # Windows priority and its history entry follow that (consult round 14: both kept the asked one)
        try:
            pr = c.execute("SELECT prio FROM lease WHERE id=?", (lid,)).fetchone()
            if pr is not None and pr[0] in PRIO.values() and par is None:
                a.prio = {v: k for k, v in PRIO.items()}[pr[0]]
        except Exception:
            pass
        job = make_job(batch=(a.prio == "batch"), hard_cap_pct=cap, mem_cap_mb=int(mem_cap or 0))
        # Start the command suspended, put it in the job, then let it run: every process it starts
        # is inside the job from birth. The runner stays outside, so it can report the exit code.
        cmd = a.command[0] if len(a.command) == 1 else a.command
        if starts_containers(a.command):
            print("loadq: containers this command starts run in Docker's own processes, outside this run's job: the "
                  "time limit, memory cap and measured use cover only the docker client. Stop them when done "
                  "(docker compose down).", file=sys.stderr)
            trace("docker", lease=lid)
            docker_before = docker_running()
        try:
            # A detached ticket runner has no console, so Windows does not hand its log file to the
            # child by default: pass the runner's output handles explicitly (else the log stays empty).
            io = dict(stdout=sys.stdout, stderr=sys.stderr, stdin=subprocess.DEVNULL) if a.ticket else {}
            if a.ticket:
                sys.stdout.flush(); sys.stderr.flush()
            env = child_env(lid, grp, width)
            if not isinstance(cmd, str):
                cmd = resolve_argv(cmd, env)
            # A runner with no console of its own (the detached ticket runner) would make Windows open
            # a new, visible terminal window for every console program it starts (bash, cmd, python).
            # CREATE_NO_WINDOW gives the child a hidden console instead (d-16bce1). A runner that has
            # a console (even a headless one, as under Claude Code, where GetConsoleWindow is 0) keeps
            # sharing it: there GetConsoleCP is non-zero, and the child inherits its output as before.
            flags = 0x4 if job else 0  # CREATE_SUSPENDED
            if os.name == "nt" and not ctypes.windll.kernel32.GetConsoleCP():
                flags |= 0x08000000  # CREATE_NO_WINDOW
                if not io:  # a new console would otherwise replace the inherited output handles
                    io = dict(stdout=sys.stdout, stderr=sys.stderr, stdin=subprocess.DEVNULL)
                    sys.stdout.flush(); sys.stderr.flush()
            p = subprocess.Popen(cmd, env=env, shell=isinstance(cmd, str),
                                 creationflags=flags, **io)
        except FileNotFoundError:
            print(f"loadq: command not found: {a.command[0]} (a shell alias or function needs "
                  f"`-- bash -c '...'` or `-- powershell -Command '...'`)", file=sys.stderr)
            rc = 127
            trace("notfound", lease=lid, prog=a.command[0])
            return rc
        if job:
            if not assign(job, p.pid, int(p._handle)):
                # fail closed: an uncontained command would escape the time limit and the memory cap
                p.kill()
                trace("nojob", lease=lid)
                print("loadq: could not place the command in a job object; not started (run it again)", file=sys.stderr)
                rc = 1
                return rc
            try:
                resume(p.pid, int(p._handle))
            except OSError as e:
                p.kill()
                trace("noresume", lease=lid, err=str(e)[:160])
                print(f"loadq: could not start the command ({e}); not started (run it again)", file=sys.stderr)
                rc = 1
                return rc
        # Short runs: every task and service has a time limit; --ttl-min can lower it, not raise it
        # past max_ttl_min (owner directive 2026-11-17: nothing runs longer than an hour).
        ttl = a.ttl_min if a.ttl_min is not None else cfg["service_ttl_min" if a.service else "task_ttl_min"]
        if not (ttl == ttl) or ttl <= 0:  # 0 / negative / NaN would mean "no limit"
            ttl = cfg["max_ttl_min"]
        if ttl > cfg["max_ttl_min"]:
            print(f"loadq: --ttl-min {ttl:g} lowered to the {cfg['max_ttl_min']:g}-minute maximum", file=sys.stderr)
            ttl = cfg["max_ttl_min"]
        if getattr(a, "quick", False) and ttl > cfg["quick_ttl_min"]:
            ttl = cfg["quick_ttl_min"]  # the declaration is enforced: a quick run is short or it is stopped
        try:
            # Live CPU charge (owner approved "measured CPU", 2026-11-17): every RECHARGE_S the runner
            # measures what its whole job really used over the last interval and sets its own charge to
            # that plus 25%, between 1 and the declared width. History alone covered 3 of 61 commands.
            deadline = a_start + ttl * 60
            live = job is not None and par is None and not a.service  # a 1-token run too (2026-12-17)
            last_t, last_cpu, charge = a_start, 0.0, (cpu if par is None else width)  # a nested run has no own cpu
            warn_s, warned, idle_since, idle_noted = warn_before(ttl), False, None, False
            held = None  # the tokens an idle run gave back (d-47aa6c)
            last_owner_r = awake()
            if live:
                machine_busy()  # first sample, so the first re-measure has an interval to compare
            while True:
                left = deadline - awake()
                if left <= 0:
                    raise subprocess.TimeoutExpired(p.args, ttl * 60)
                # every 10 s in the first 5 minutes, so the time to peak memory is known to 10 s where the
                # 60 s promise window (recent_start_s) is decided; then every RECHARGE_S
                step = min(PEAK_SAMPLE_S, RECHARGE_S) if job is not None and awake() - a_start < PEAK_EARLY_S else RECHARGE_S
                try:
                    rc = p.wait(timeout=min(step, left - warn_s if not warned and left > warn_s else left))
                    break
                except subprocess.TimeoutExpired:
                    left = deadline - awake()
                    if not warned and 0 < left <= warn_s + 1:
                        warned = True
                        print(f"loadq: {f'{left / 60:.0f} minutes' if left >= 90 else f'{left:.0f} seconds'} left of this run's "
                              f"{ttl:g}-minute limit; it will be "
                              f"stopped then. Split long work into shorter runs.", file=sys.stderr)
                        trace("limit_warn", lease=lid, left_s=round(left), ttl_min=ttl)
                    if par is None and awake() - last_owner_r >= OWNER_CHECK_S:
                        last_owner_r = awake()
                        gone = owner_gone(runner_owner(), a.ticket, bool(getattr(a, "keep_after_session", False)))
                        if gone:
                            raise OwnerGone(gone)
                    if job is None:
                        continue
                    pk, cs = job_stats(job)
                    t_now = awake()  # CPU time does not advance in standby, so neither may the interval
                    if pk is not None and pk > peak_seen:
                        peak_seen, peak_at = pk, t_now - a_start  # the peak was reached by this sample
                    # the CPU charge keeps its own RECHARGE_S cadence (the 10 s peak samples do not re-charge)
                    # never re-charge on an interval under 5 s (too short to measure CPU use), as before d-aef6f1
                    if t_now - a_start < RECHARGE_S or cs is None or t_now - last_t < max(5, RECHARGE_S - 1):
                        continue
                    rate = max(0.0, cs - last_cpu) / (t_now - last_t)
                    prev_t, last_t, last_cpu = last_t, t_now, cs
                    record_sample(c, lid, time.time(), rate, pk)
                    idle_since, idle_noted, idle_min = idle_step(idle_since, prev_t, t_now, rate, idle_noted)
                    if idle_min is not None:
                        trace("idle", lease=lid, idle_min=idle_min, cpu_s=round(cs, 1))
                    if par is None:  # a nested run books no tokens of its own
                        new, new_held = idle_charge(charge, held, idle_noted, rate, width, live)
                        if new != charge:
                            try:
                                if c.execute("UPDATE lease SET cpu=? WHERE id=?", (new, lid)).rowcount == 1:
                                    trace("idle_release" if new_held is not None else "idle_wake", lease=lid,
                                          old=charge, new=new, cores=round(rate, 2))
                                    charge, held = new, new_held
                            except sqlite3.Error:
                                pass
                        if held is not None:
                            continue  # given back: no live re-charge while idle
                    if not live:
                        continue
                    busy = machine_busy()
                    new = next_charge(charge, rate, width, busy, t_now - a_start,
                                      config().get("charge_grace_s", CHARGE_GRACE_S))
                    if new == charge and next_charge(charge, rate, width, None) < charge and busy is not None \
                            and busy >= SATURATED:
                        trace("charge_hold", lease=lid, charge=charge, cores=round(rate, 2), busy=busy)
                    if new != charge:
                        try:
                            # traced only when the row really changed: a lease already removed has no charge
                            # (consult round 7)
                            if c.execute("UPDATE lease SET cpu=? WHERE id=?", (new, lid)).rowcount == 1:
                                trace("charge", lease=lid, old=charge, new=new, cores=round(rate, 2))
                                charge = new
                        except sqlite3.Error:
                            pass
        except subprocess.TimeoutExpired:
            if getattr(a, "quick", False):
                print(f"loadq: --quick run reached its {ttl:g}-minute quick limit; stopping its process tree. A run "
                      f"that needs longer is not quick: submit it again without --quick.", file=sys.stderr)
            else:
                print(f"loadq: {'service' if a.service else 'task'} reached its {ttl:g}-minute limit; stopping its process tree. "
                      f"Split the work into shorter runs (fewer test files per call, pytest -k / --lf, a smaller "
                      f"--limit), each well under {ttl:g} minutes.", file=sys.stderr)
            rc = 124
            stop = "limit"
            trace("limit", lease=lid, ttl_min=ttl, quick=getattr(a, "quick", False) or None)
        except OwnerGone as og:  # the session that asked for this run has ended: its tree stops with the job
            print(f"loadq: stopping this run: {og}", file=sys.stderr)
            rc = 130
            stop = "owner"
            trace("owner_gone", lease=lid, state="run", ticket=a.ticket, label=label_of(a), why=str(og))
        return rc
    except KeyboardInterrupt:
        rc = 130
        return rc
    finally:
        now = time.time()
        run_s = awake() - a_start  # awake time: a run that spanned standby is not "slow"
        peak_mb, cpu_s = job_stats(job)  # real use, so the next run of this command is sized from it
        # when the peak was reached, to the sample interval: a peak above the last sample came after it, so by the end
        peak_at_s = None if not peak_mb else round(peak_at if peak_at is not None and peak_mb <= peak_seen
                                                   else run_s, 1)
        job_used_cap = bool(peak_mb and mem_cap and peak_mb >= 0.97 * mem_cap)
        if job_used_cap:
            print(f"loadq: the command reached its memory cap ({peak_mb} of {mem_cap} MB); allocations past it fail. "
                  f"If it needs more, run it again with --mem-cap-mb N (at most {cfg['task_mem_cap_mb']}).",
                  file=sys.stderr)
        nproc = job_procs(job)
        # Close the job first: kill-on-close stops whatever the command left running, even if the
        # bookkeeping below fails (consult r2). A killed runner closes it the same way.
        if job:
            k32.CloseHandle(job)
            job = None
        # Bookkeeping never changes the command's own exit code: a runner loaded from an older version
        # once failed its history insert against a newer table and reported exit 1 after pytest passed
        # (debt d-d65a06). A failed write is reported on stderr; the ticket is still marked done.
        kept = True  # the entry is still there until its DELETE succeeds; a reaper will then trace it `gone`
        try:
            c.execute("DELETE FROM lease WHERE id=? OR parent=?", (lid, lid))
            kept = False
            c.execute("INSERT INTO history(id,grp,label,cpu,prio,wait_s,run_s,rc,t_end,peak_mb,cpu_s,stop,peak_at_s,ckey) "
                      "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (lid, grp, label_of(a), width, PRIO[a.prio],
                       round(a_start - a_enq, 2), round(run_s, 2), rc, now, peak_mb, cpu_s, stop, peak_at_s, cmd_key(a)))
        except Exception as e:
            print(f"loadq: could not record this run ({type(e).__name__}: {e}); its exit code {rc} stands", file=sys.stderr)
        # Windows refused to start the program (2026-11-30 13:35: seven runs given their turn while the machine
        # shut down all ended this way in 0.1 s); the code is Windows', not the command's, and nothing ran
        refused = rc in LAUNCH_REFUSED and run_s < 5
        if refused:
            print(f"loadq: Windows could not start the command (exit {rc} = 0x{rc & 0xFFFFFFFF:08X}, "
                  f"{LAUNCH_REFUSED[rc]}); none of it ran. Submit it again.", file=sys.stderr)
        trace("end", lease=lid, rc=rc, run_s=round(run_s, 1), cpu_s=cpu_s, peak_mb=peak_mb, peak_at_s=peak_at_s,
              procs=nproc,
              ticket=a.ticket, stop=stop, mem_cap=mem_cap if job_used_cap else None, entry_kept=kept or None,
              refused=refused or None)
        if a.ticket:
            ticket_write(a.ticket, state="done", rc=rc, run_s=round(run_s, 1), refused=refused or None,
                         **({"cancelled": True, "why": "its session ended"} if stop == "owner" else {}))
        if docker_before is not None:  # name the containers this run started and left running (d-2fb4a6)
            after = docker_running() or {}
            left = {k: v for k, v in after.items() if k not in docker_before}
            if left:
                names = sorted(v or k[:12] for k, v in left.items())
                if stop == "limit":
                    # stopped at its time limit: the containers it started are stopped too, so the limit holds for
                    # work in Docker's VM as well (owner, 2026-11-27: "Stop them at the limit"). "New since this
                    # run began" is not proof a container is this run's: another run's or the user's own may have
                    # started in the same hour (consult round 7). Only a container Compose started from this run's
                    # folder is stopped; any other new one is named with its stop command and left running.
                    wd = docker_workdirs(sorted(left)) or {}
                    here = os.getcwd()
                    mine = sorted(k for k in left if own_folder(wd.get(k, ""), here))
                    other = sorted(k for k in left if k not in mine)
                    ok = docker_stop(mine) if mine else []
                    if mine:
                        print(f"loadq: stopped {len(ok)} of {len(mine)} container(s) this run started (Compose, this "
                              f"folder), at its time limit: {listed(sorted(left[k] or k[:12] for k in mine))}",
                              file=sys.stderr)
                    if other:
                        print(f"loadq: {len(other)} other container(s) started during this run, not proven to be its "
                              f"own, left running: {listed(sorted(left[k] or k[:12] for k in other))}. Stop "
                              f"them if they are: docker stop {' '.join(k[:12] for k in other)}", file=sys.stderr)
                    trace("docker_stopped", lease=lid, n=len(left), mine=len(mine), stopped=len(ok),
                          names=sorted(left[k] or k[:12] for k in mine)[:20],
                          other=sorted(left[k] or k[:12] for k in other)[:20], workdirs_read=bool(wd) or not left)
                else:
                    print(f"loadq: this run left {len(left)} container(s) running outside its job: {listed(names)}. "
                          f"Stop them when done: docker stop {' '.join(k[:12] for k in sorted(left))}", file=sys.stderr)
                    trace("docker_left", lease=lid, n=len(left), names=names[:20], stop=stop)


# ---------------------------------------------------------------- status / history / width
# ---------------------------------------------------------------- tickets (submit / wait)
# Queue time must not burn the 2-minute shell timeout, and a retry must not launch a duplicate.
# `submit` starts a detached runner and returns a ticket at once; `wait` reports position or result.
# Resubmitting the same (group, folder, command) re-attaches while it is queued or running; every new
# run gets its own id (key + random suffix), so no two runs ever share a ticket.
def tickets_dir() -> str:
    d = os.path.join(home(), "tickets")
    os.makedirs(d, exist_ok=True)
    return d


def ticket_write(tid: str, only_if: tuple | None = None, **kv) -> bool:
    """Read-modify-write under a lock file, so the submitter and the runner never overwrite each other. With
    `only_if`, the write happens only while the ticket's state is one of those (checked under the lock): marking a
    ticket lost must never overwrite the "done" its runner wrote an instant before (d-b68e7c). False: not written."""
    lock = os.path.join(tickets_dir(), tid + ".lock")
    fd = None
    for _ in range(200):  # 10 s; a lock older than 30 s is from a dead writer
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(lock) > 30:
                    os.remove(lock)
            except OSError:
                pass
            time.sleep(0.05)
    try:
        return _ticket_write(tid, only_if, **kv)
    finally:
        if fd is not None:
            os.close(fd)
            try:
                os.remove(lock)
            except OSError:
                pass


def ticket_alive(st: dict) -> bool:
    """A runner that cannot be read (every look failed) counts as alive: `wait` keeps waiting and the self-check
    does not mark it lost on one failed lookup (d-04f4f6)."""
    ct = st.get("runner_ctime")
    return bool(st.get("runner_pid")) and ct is not None and proc_alive(st["runner_pid"], ct) is not False


def replace_retry(src: str, dst: str, tries: int = 40, pause: float = 0.05) -> None:
    """os.replace that waits out a brief lock: on Windows a reader, a scan or the virus checker may hold the
    target open for an instant (2026-11-18: `install` failed once with WinError 5, then went through)."""
    for _ in range(tries - 1):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            time.sleep(pause)
    os.replace(src, dst)


def _ticket_write(tid: str, only_if: tuple | None = None, **kv) -> bool:
    p = os.path.join(tickets_dir(), tid + ".json")
    st = (ticket_read(tid) if os.path.exists(p) else None) or {}
    if only_if is not None and st.get("state") not in only_if:
        return False
    st.update(kv, t_update=time.time())
    tmp = p + f".{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(st, fh)
        replace_retry(tmp, p)
    finally:  # a replace that failed leaves no .tmp behind (28 had piled up in tickets/, never archived)
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    return True


def _read_json(p: str, tries: int = 40) -> dict | None:
    """None only when the file is not there. On Windows a read fails for an instant while the writer
    replaces the file (a sharing violation, or a half-seen file): retry for up to ~2 s. Seen 2026-11-18
    16:44: `wait` on a queued ticket answered 'no ticket' (exit 2) mid-loop (d-7961d0, d-cea233)."""
    for i in range(tries):
        try:
            with open(p, encoding="utf-8") as fh:
                return json.load(fh)
        except FileNotFoundError:
            if i >= 2:  # os.replace never leaves the name missing: absent on three looks is absent
                return None
        except (OSError, ValueError):
            pass
        time.sleep(0.05)
    return None


def open_tickets() -> tuple[list, dict]:
    """Every ticket still 'queued' or 'running', as (id, state). A ticket file once read in any other state is not
    opened again while its size and modification time are unchanged: any rewrite changes them, so it is read again.
    d-eb817f: the self-check opened all ~2,460 ticket files each tick (a week's runs) and that part alone took up to
    357 s of a scheduled tick under paging. The finished files' signatures are kept in lostscan.json."""
    cp = os.path.join(home(), "lostscan.json")
    try:
        with open(cp, encoding="utf-8") as fh:
            known = json.load(fh)
    except (OSError, ValueError):
        known = {}
    if not isinstance(known, dict):
        known = {}
    keep, out, scan = {}, [], {"files": 0, "opened": 0}
    try:
        with os.scandir(tickets_dir()) as it:
            for e in it:
                if not e.name.endswith(".json"):
                    continue
                scan["files"] += 1
                try:
                    s = e.stat()  # from the directory listing itself on Windows: no extra lookup per file
                except OSError:
                    continue
                sig = [s.st_mtime_ns, s.st_size]
                if known.get(e.name) == sig:
                    keep[e.name] = sig
                    continue
                scan["opened"] += 1
                st = _read_json(e.path, tries=3)
                if st is None:  # unreadable for now (or gone): not remembered, read again next time
                    continue
                if not isinstance(st, dict) or not st.get("state"):  # parsed, but not a ticket: never stops the check
                    scan["bad"] = scan.get("bad", 0) + 1
                    keep[e.name] = sig
                    continue
                if st["state"] in ("queued", "running"):
                    out.append((e.name[:-5], st))
                else:
                    keep[e.name] = sig
    except OSError:
        pass
    if keep != known:
        try:
            tmp = cp + f".{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(keep, fh)
            replace_retry(tmp, cp)
        except OSError:
            pass
    return out, scan


def ticket_read(tid: str) -> dict | None:
    return _read_json(os.path.join(tickets_dir(), tid + ".json"))


def ticket_read_at(home_dir: str, tid: str) -> dict | None:
    return _read_json(os.path.join(home_dir, "tickets", tid + ".json"))


def ticket_from_lease(ident: str) -> str | None:
    """The ticket of the queue entry `status` shows as this id: its lease id (or a unique prefix of it, 6+
    characters), or the '#xxxxxxxx' hash at the end of its label. None when no single entry matches."""
    key = (ident or "").strip().lstrip("#")
    if not re.fullmatch(r"[0-9a-f]{6,}", key):
        return None
    try:
        c = db()
        try:
            rows = c.execute("SELECT ticket FROM lease WHERE (id LIKE ? OR label LIKE ?) AND ticket IS NOT NULL",
                             (key + "%", "%#" + key)).fetchall()
        finally:
            c.close()
    except sqlite3.Error:
        return None
    tickets = {r[0] for r in rows if r[0]}
    return tickets.pop() if len(tickets) == 1 else None


def resolve_ticket(tid: str) -> tuple[str, str | None]:
    """The ticket an id means, and a note when it was not given in full: `submit` prints KEY-SUFFIX, and a
    loop that kept only KEY asked 472 times in a day for a ticket that does not exist (2026-11-18 trace).
    A unique prefix, or the bare key, means the newest ticket that starts with it."""
    d = tickets_dir()
    if os.path.exists(os.path.join(d, tid + ".json")):
        return tid, None
    via = ticket_from_lease(tid)  # d-4fbe45: the lease id or the '#xxxxxxxx' label hash `status` shows
    if via:
        return via, f"loadq: {tid} is a queue entry; using its ticket {via}"
    if not re.fullmatch(r"[0-9a-f-]{4,}", tid or ""):
        return tid, None
    names = [f[:-5] for f in os.listdir(d) if f.endswith(".json") and f.startswith(tid)]
    if not names:
        return tid, None
    names.sort(key=lambda t: os.path.getmtime(os.path.join(d, t + ".json")), reverse=True)
    more = f" (newest of {len(names)})" if len(names) > 1 else ""
    return names[0], f"loadq: {tid} is not a full ticket id; using {names[0]}{more}"


RUN_OPTS = ("cpu", "mem", "prio", "group", "label", "max_wait", "hard_cap", "service", "ttl_min", "mem_cap_mb", "quick",
            "expect_min")
NOT_IDENTITY = ("expect_min",)  # a new guess of the run time is the same work, not a new run
RUN_DEFAULTS = {"mem": 0, "prio": "normal"}


def cmd_submit(a) -> int:
    import hashlib
    if not a.command:
        print("loadq submit: nothing to run (put the command after --)", file=sys.stderr)
        return 2
    cut = split_script(list(a.command))
    if cut:  # refused before a ticket exists
        print(f"loadq submit: refused - {cut}", file=sys.stderr)
        return 2
    if getattr(a, "quick", False) and a.service:  # refused before a ticket exists (consult round 11 F7)
        print("loadq submit: --quick is for a short task, not a --service; use one or the other", file=sys.stderr)
        return 2
    grp = a.group or os.environ.get("LOADQ_GROUP") or os.environ.get("CLAUDE_CODE_SESSION_ID") or ""
    # The options are part of the work: a resubmit with a new --cpu / --ttl-min / --mem is a new run,
    # not the old one re-attached (d-73491e).
    opts = {o: getattr(a, o, None) for o in RUN_OPTS if o not in NOT_IDENTITY
            and getattr(a, o, None) not in (None, False) and RUN_DEFAULTS.get(o) != getattr(a, o, None)}
    key = hashlib.sha1(json.dumps([grp, os.getcwd(), a.command] + ([opts] if opts else []), sort_keys=True,
                                  default=str).encode()).hexdigest()[:12]
    if not a.new:
        # Re-attach only while the same work is still queued or running: a finished result is never
        # handed back for a new submission, since the code may have changed since (consult r2).
        # Matches the legacy bare-key id too, so a run submitted by an older loadq is still found.
        names = sorted((f for f in os.listdir(tickets_dir())
                        if f == key + ".json" or (f.startswith(key + "-") and f.endswith(".json"))),
                       key=lambda f: os.path.getmtime(os.path.join(tickets_dir(), f)), reverse=True)
        for f in names:
            old = f[:-5]
            st = ticket_read(old)
            if st and st.get("state") in ("queued", "running") and ticket_alive(st):
                if getattr(a, "keep_after_session", False) and not st.get("keep"):  # consult round 13
                    ticket_write(old, keep=True)
                print(f"{old} attached (already {st['state']}; no second copy started)")
                trace("attach", ticket=old, state=st["state"])
                return 0
    # a new run of a command the user cancelled here (after the re-attach above: a live copy is never refused,
    # consult round 15 #2)
    if refuse_cancelled("submit", os.getcwd(), a.command, a):
        return 2
    # Every new run gets its own id, so `wait` and the log never show an earlier run's result
    # (d-b8c340: the same id three times made `wait` return a stale 'finished' at once).
    tid = key + "-" + uuid.uuid4().hex[:6]
    argv = self_cmd() + ["run", "--ticket", tid]
    for o in RUN_OPTS:
        v = getattr(a, o, None)
        if v is True:
            argv.append("--" + o.replace("_", "-"))
        elif v is not None and v is not False and RUN_DEFAULTS.get(o) != v:
            argv += ["--" + o.replace("_", "-"), str(v)]
    if not a.group and grp:
        argv += ["--group", grp]
    argv += ["--"] + a.command
    ticket_write(tid, state="queued", runner_pid=None, cmd=a.command, cwd=os.getcwd(), t_submit=time.time(), rc=None,
                 session=os.environ.get("CLAUDE_CODE_SESSION_ID") or (grp if UUID.fullmatch(str(grp or "")) else None),
                 **({"keep": True} if getattr(a, "keep_after_session", False) else {}))  # session-end leaves it
    # NEW_PROCESS_GROUP | CREATE_NO_WINDOW: the runner gets a HIDDEN console that every descendant inherits.
    # Never DETACHED_PROCESS (2026-12-04): it overrides CREATE_NO_WINDOW and leaves the runner with no console at
    # all, so when sys.executable is a venv launcher (…\.venv\Scripts\python.exe) the real interpreter it starts
    # allocates a NEW, visible terminal window that stays open for the whole run (4 such windows found that day).
    flags = 0x00000200 | 0x08000000
    with open(os.path.join(tickets_dir(), tid + ".log"), "wb") as log:  # one run per log
        try:  # leave the caller's job, so the work survives the shell call that submitted it
            p = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                 creationflags=flags | 0x01000000)  # CREATE_BREAKAWAY_FROM_JOB
            broke_away = True
        except OSError:  # the caller's job forbids breakaway: start inside it
            p = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, creationflags=flags)
            broke_away = False
    # creation time read from the Popen handle: valid even if the runner has already exited
    ticket_write(tid, runner_pid=p.pid, runner_ctime=(handle_ctime(int(p._handle)) if IS_WIN else None) or proc_ctime(p.pid),
                 broke_away=broke_away)
    trace("submit", ticket=tid, runner=p.pid, broke_away=broke_away, cmd=" ".join(map(str, a.command))[:300])
    print(f"{tid} submitted - check with: loadq wait {tid} --timeout 540  (exit 3 = still queued or running; any other "
          f"exit code is the command's own result - stop waiting). {WAIT_ADVICE}"
          + ("" if getattr(a, "keep_after_session", False) else " Stopped if this session ends (--keep-after-session keeps it)."))
    try:  # the session sees a near-the-limit warning now, not only in the log at the end
        lim = a.ttl_min if a.ttl_min and a.ttl_min == a.ttl_min and 0 < a.ttl_min < config()["max_ttl_min"] else config()["max_ttl_min"]
        if getattr(a, "quick", False):
            lim = min(lim, config()["quick_ttl_min"])
        wc = db()
        try:
            warn = runtime_warning(wc, label_of(a), lim, *hkey(a))
        finally:
            wc.close()  # closed explicitly, never left to garbage collection (ResourceWarning, 2026-12-01)
        if warn:
            print(warn)
    except Exception:
        pass
    return 0


LAUNCH_REFUSED = {3221225794: "STATUS_DLL_INIT_FAILED: Windows is shutting down or out of desktop memory",
                  -1073741502: "STATUS_DLL_INIT_FAILED: Windows is shutting down or out of desktop memory"}
SHORT_WAIT_S = 60.0        # a `wait --timeout` under this is "short"
SHORT_WAIT_STILLS = 3      # "still queued/running" answers in 10 min before a short timeout is lifted
SHORT_WAIT_LIFT_S = 100.0  # the lifted timeout: inside the default 2-minute shell limit
WAIT_ADVICE = ("Fewest re-asks: --timeout 540 in a shell call whose own timeout is 600000 ms "
               "(--timeout 110 under the default 2-minute limit).")


def cmd_wait(a) -> int:
    rc = _cmd_wait(a)
    notes = notices_text(take_notices(os.environ.get("CLAUDE_CODE_SESSION_ID", "")))
    if notes:
        print(notes, file=sys.stderr)
    return rc


def _cmd_wait(a) -> int:
    if not (a.timeout == a.timeout) or a.timeout < 0 or a.timeout == float("inf"):  # NaN never times out
        print(f"loadq: --timeout must be a number of seconds, not {a.timeout}", file=sys.stderr)
        return 2
    # A loop that does not stop on the command's own exit code asks for the same finished ticket again and
    # again (2026-11-18 trace: 342 and 208 calls in 10 min from two sessions, each a Python start). After the
    # result was handed back 3 times in 10 minutes, every further answer is held for up to 60 s: the loop
    # slows ~60-fold, and the answer itself is unchanged.
    a.ticket, note = resolve_ticket(a.ticket)
    if note:
        print(note, file=sys.stderr)
    now = time.time()
    # asked again after the result twice already: this call is the third re-ask (parallel waits that were all
    # answered at once are not re-asks, d-753df1)
    recent = read_trace(now - 600, max_bytes=2 << 20, needle=a.ticket)
    repeats = reasks(recent, a.ticket)
    # A loop of short waits on a ticket that is still queued/running (2026-11-29: `wait --timeout 25` 89 times in
    # 50 min for one ticket, d-2937ab; each call is a program start and, for a session, a full re-read of its
    # context, d-a5f724): after 3 "still" answers in 10 min, a timeout under 60 s is lifted to 100 s, which still
    # ends inside the default 2-minute shell limit. The answer is the same, only later.
    stills = sum(1 for e in recent if e.get("ev") == "waited" and e.get("ticket") == a.ticket and e.get("rc") == 3)
    if stills >= SHORT_WAIT_STILLS and a.timeout < SHORT_WAIT_S and repeats < 2:
        trace("lift", ticket=a.ticket, asked_s=a.timeout, lifted_s=SHORT_WAIT_LIFT_S, stills=stills)
        print(f"loadq: ticket {a.ticket} was still queued/running at {stills} short waits in 10 min; this wait lasts up "
              f"to {SHORT_WAIT_LIFT_S:.0f}s instead of {a.timeout:g}s. {WAIT_ADVICE}", file=sys.stderr, flush=True)
        a.timeout = SHORT_WAIT_LIFT_S
    if repeats >= 2:
        hold = min(a.timeout, 60.0)
        trace("backoff", ticket=a.ticket, repeats=repeats, hold_s=hold)
        print(f"loadq: ticket {a.ticket} asked again {repeats} times after its result in 10 min - a loop around `wait` must stop "
              f"on any exit code other than 3; answering again in {hold:.0f}s", file=sys.stderr, flush=True)
        time.sleep(hold)
    end = time.time() + a.timeout
    trace("wait", ticket=a.ticket, timeout=a.timeout)
    rc = _wait_loop(a, end)
    trace("waited", ticket=a.ticket, rc=rc)
    return rc


def finished_rc(rc, ticket: str = "") -> int:
    """The exit code `wait` gives for a finished ticket: the command's own, except 3. Exit 3 tells a caller
    'still queued or running - wait again', so a command that itself exited 3 kept a session's loop asking
    12,800 times for a finished ticket (2026-12-10, d-343c93 / d-0951a5). It is returned as 1 and said."""
    rc = int(rc or 0)
    if rc == WAIT_STILL_RC:
        print(f"loadq: the command's own exit code was {WAIT_STILL_RC}; returned as 1, because {WAIT_STILL_RC} from "
              f"`wait` means 'still queued or running'", file=sys.stderr)
        return 1
    return rc


WAIT_STILL_RC = 3


def _wait_loop(a, end: float) -> int:
    while True:
        st = ticket_read(a.ticket)
        if st is None:
            print(f"loadq: no ticket {a.ticket}", file=sys.stderr)
            return 2
        if st.get("state") == "done":
            lp = os.path.join(tickets_dir(), a.ticket + ".log")
            tail = ""
            if os.path.exists(lp):
                with open(lp, "rb") as fh:  # only the end: a build log can be hundreds of MB (consult round 10)
                    fh.seek(max(0, os.path.getsize(lp) - 24000))
                    tail = fh.read().decode("utf-8", errors="replace")[-6000:]
            print(tail, end="" if tail.endswith("\n") or not tail else "\n")
            how = "cancelled" if st.get("cancelled") else "gave up waiting (--max-wait)" if st.get("gave_up") else \
                "was refused by Windows at start (none of the command ran; submit it again)" if st.get("refused") \
                else "finished"
            print(f"loadq: ticket {a.ticket} {how}, exit code {st.get('rc')}, ran {st.get('run_s') or 0:.0f}s "
                  f"after {st.get('wait_s') or 0:.0f}s in the queue")
            return finished_rc(st.get("rc"), a.ticket)
        if st.get("state") == "lost" or (st.get("runner_pid") and not ticket_alive(st)):
            # The runner writes "done" and then exits: it may have finished between the read above and this
            # check (consult r3, Fable #15). Read again before calling it lost.
            again = ticket_read(a.ticket)
            if again and again.get("state") == "done":
                continue
            print(f"loadq: ticket {a.ticket} lost - its runner stopped without finishing; submit again", file=sys.stderr)
            return 4
        if time.time() >= end:
            extra = f", {st['why']}" if st.get("state") == "queued" and st.get("why") else ""
            t0_ = next((st[k] for k in ("t_start", "t_submit") if st.get(k) is not None), None)
            since = time.time() - (time.time() if t0_ is None else t0_)  # 0.0 is a time (review 2026-12-17)
            note = ""
            if st.get("state") == "queued" and st.get("notice_min"):
                note = (f" - NOTICE: queued over {st['notice_min']:g} min (awake); it keeps its place, "
                        f"`loadq cancel {a.ticket}` gives up")
            print(f"loadq: ticket {a.ticket} still {st.get('state')} ({since:.0f}s{extra}){note}; wait again with the same "
                  f"ticket. {WAIT_ADVICE}")
            return 3
        time.sleep(1)


def cmd_cancel(a) -> int:
    """Stop a submitted ticket, queued or running (d-cea233: leftover queued jobs had to be stopped by
    killing runner processes by hand). The runner is stopped through a handle checked against its creation
    time; its job then stops the whole command tree, and its queue entry goes."""
    tid, note = resolve_ticket(a.ticket)
    if note:
        print(note, file=sys.stderr)
    st = ticket_read(tid)
    if st is None:
        print(f"loadq: no ticket {tid}", file=sys.stderr)
        return 2
    if st.get("state") == "done":
        print(f"loadq: ticket {tid} already finished (exit code {st.get('rc')}); nothing to cancel")
        return 0
    alive = ticket_alive(st)
    stopped = alive and terminate_if(st["runner_pid"], st["runner_ctime"])
    if alive and not stopped:
        again = ticket_read(tid) or {}
        if again.get("state") == "done":
            print(f"loadq: ticket {tid} finished before it could be cancelled (exit code {again.get('rc')})")
            return 0
        print(f"loadq: could not stop the runner of ticket {tid} (process {st.get('runner_pid')})", file=sys.stderr)
        return 1
    for _ in range(40):  # the runner's handle closes with it: wait until it is really gone
        if not ticket_alive(st):
            break
        time.sleep(0.05)
    # only over a state the runner has not finished: a "done" it wrote an instant before the stop stays (consult
    # round 7: a passing run could be relabelled cancelled)
    if not ticket_write(tid, only_if=("queued", "running", "lost"), state="done", rc=130, cancelled=True,
                        was=st.get("state")):
        again = ticket_read(tid) or {}
        trace("cancel", ticket=tid, was=st.get("state"), stopped=stopped, finished_first=True, rc=again.get("rc"))
        print(f"loadq: ticket {tid} finished before it could be cancelled (exit code {again.get('rc')})")
        return 0
    # Cancelled by the user (or another session), not by the session that queued it: the command is refused in
    # that folder for a day, so a session does not quietly queue again what the user stopped (2026-12-17).
    # Only a cancel a person typed sticks: the command line or the window (`from_cli`), outside any Claude Code
    # session. Session-end clean-up calls this function too, and a session's id changes on /clear or resume, so
    # "not the session that queued it" recorded the session's own leftovers as the user's (consult round 15 #1).
    me = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    by_user = bool(getattr(a, "from_cli", False)) and not me
    what = " ".join(map(str, st.get("cmd") or []))[:80]
    recorded = False
    n = None
    for attempt in range(6):
        try:
            c = db()
            try:
                if n is None:
                    n = reap_now(c)
                if by_user and st.get("cwd") and st.get("cmd"):
                    c.execute("DELETE FROM cancelled WHERE t<?", (time.time() - CANCEL_STICK_S,))
                    c.execute("INSERT OR REPLACE INTO cancelled(ckey, t, ticket, what) VALUES(?,?,?,?)",
                              (cancel_key(st["cwd"], st["cmd"]), time.time(), tid, what))
                    recorded = True
            finally:
                c.close()  # closed explicitly, never left to garbage collection (ResourceWarning, 2026-12-01)
            break
        except sqlite3.Error as e:
            # the stopped runner had the state file open: a write just after can fail once with "disk I/O error"
            # (measured 2026-12-17); the record is what makes the cancel stick, so it is retried, then traced
            if attempt == 5:
                trace("cancel_record_fail", ticket=tid, error=str(e)[:160])
            else:
                time.sleep(0.2 * (attempt + 1))
    trace("cancel", ticket=tid, was=st.get("state"), stopped=stopped, leases_removed=n, by_user=by_user)
    if recorded:
        post_notice(st.get("session") or "", f"ticket {tid} ({what}) was cancelled by {actor()} while "
                    f"{st.get('state')}; it did not finish. Do not queue it again unless the user asks: loadq refuses "
                    f"the same command in this folder for 24 h (add --after-cancel once the user has agreed).")
    else:
        post_notice(st.get("session") or "", f"ticket {tid} ({what}) was cancelled by {actor()} while "
                    f"{st.get('state')}; it did not finish. Do not queue it again unless it is still needed.")
    print(f"loadq: ticket {tid} cancelled (it was {st.get('state')}" + ("" if stopped else "; its runner had already stopped") + ")")
    return 0


STATUS_SAMPLE_S = 1.0  # `status` measures CPU use over this long (two kernel process lists, no command lines)
STATUS_TOP = 5         # busiest trees outside the queue that `status` lists
STATUS_MIN_CORES, STATUS_MIN_MB = 0.25, 1024  # ...and only those using at least this much CPU or memory
NOT_PROGRAMS = {"system idle process", "system", "memory compression", "registry", "secure system"}


def dur(s: float) -> str:
    """Seconds as 42s / 22m28s / 1h05m (the owner reads status by eye)."""
    s = max(0, int(s))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m{s % 60:02d}s"
    return f"{s // 3600}h{s % 3600 // 60:02d}m"


_SES_OF: dict = {}


def lease_session(r: dict) -> str:
    """The session that started a queue entry: its runner's birth tag, else the group when it is a session id."""
    key = (r.get("pid"), r.get("ctime"))
    if key not in _SES_OF:
        sid = (proc_env(int(r["pid"])).get("CLAUDE_CODE_SESSION_ID", "") if r.get("pid") else "")
        if not sid and UUID.fullmatch(str(r.get("grp") or "")):
            sid = str(r["grp"])
        _SES_OF[key] = sid
    return _SES_OF[key]


def transcript_title(path: str, chunk: int = 512 << 10) -> str | None:
    """The session's latest title (Claude Code writes `custom-title` records into its transcript): the end of the
    file first, then its start; never the whole file (a transcript can be hundreds of MB)."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            for off in ([max(0, size - chunk)] + ([0] if size > chunk else [])):
                fh.seek(off)
                lines = fh.read(chunk).decode("utf-8", "replace").splitlines()
                for ln in reversed(lines):
                    if '"custom-title"' in ln or '"ai-title"' in ln:
                        try:
                            rec = json.loads(ln)
                        except ValueError:
                            continue  # a line cut by the chunk edge
                        t = rec.get("customTitle") or rec.get("aiTitle") or rec.get("title")
                        if t:
                            return str(t)
    except OSError:
        pass
    return None


def session_info(sids: set) -> dict:
    """{session id: (title, project folder)} for the given ids: one listing of ~/.claude/projects, one existence
    check per folder and id, and a bounded read of each transcript found."""
    out: dict = {}
    sids = {s for s in sids if s and UUID.fullmatch(s)}
    root = os.path.join(claude_dir(), "projects")
    if not sids or not os.path.isdir(root):
        return out
    pr = projects_root()
    proot = project_folder_name(pr) if pr else "\0"  # no projects root set: folder names are shown as they are
    try:
        folders = [d.name for d in os.scandir(root) if d.is_dir(follow_symlinks=False)]
    except OSError:
        return out
    for d in folders:
        for s in sids - set(out):
            p = os.path.join(root, d, s + ".jsonl")
            if os.path.isfile(p):
                proj = d[len(proot) + 1:] if d.lower().startswith(proot + "-") else (os.path.basename(pr) if d.lower() == proot else d)
                out[s] = (transcript_title(p), proj)
    return out


def live_usage(rows: list[dict], sample_s: float = STATUS_SAMPLE_S, top: int = STATUS_TOP) -> tuple[dict, list]:
    """What each running queue entry's process tree really uses now, and the busiest trees outside the queue.
    Two kernel process lists `sample_s` apart (no command lines): CPU now = CPU seconds used between them; avg =
    CPU seconds of the tree's programs still running / the run's time so far (programs that already exited are
    not in it, so it can read low). ({}, []) off Windows or when a list fails (traced)."""
    if not IS_WIN:
        return {}, []
    try:
        p1 = native_procs(cmds=False)
        t1 = time.perf_counter()
        time.sleep(sample_s)
        p2 = native_procs(cmds=False)
        sample_s = max(0.05, time.perf_counter() - t1)  # the interval measured, not the one asked for (consult r13)
    except Exception as e:
        trace("status_scan", error=f"{type(e).__name__}: {e}"[:200])
        return {}, []
    before = {(p["pid"], round(p["ctime"], 1)): p["cpu"] for p in p1}
    now, aw_now, clock = time.time(), awake(), clock_pairs()

    def used(members):  # a program started inside the window used all its CPU inside it
        return sum(m["cpu"] - before.get((m["pid"], round(m["ctime"], 1)), 0.0) for m in members)
    out, claimed = {}, set()
    for r in rows:
        if r["parent"] or r["state"] != "run":
            continue
        mem = safe_tree(p2, int(r["pid"]))
        if not mem or (r.get("ctime") and abs(ticks_of(mem[0]["ctime"]) - int(r["ctime"])) > 10_000_000):
            continue  # no runner, or its number now belongs to another program (consult r13)
        claimed |= {m["pid"] for m in mem}
        cpu_s = sum(m["cpu"] for m in mem)
        # awake time, like the run time shown beside it (consult r13: wall time made a run that slept look idle)
        run_s = max(1.0, (aw_now - r["a_start"]) if r.get("a_start") is not None
                    else now - (r["t_start"] if r["t_start"] else now))
        out[r["id"]] = {"mem_mb": round(sum(m["priv"] for m in mem) / 2**20), "procs": len(mem),
                        "cores_now": round(max(0.0, used(mem)) / sample_s, 2), "cores_avg": round(cpu_s / run_s, 2),
                        "cpu_s": round(cpu_s, 1)}
    others = []
    for u in tree_units(p2).values():
        r0 = u["root"]
        ms = [m for m in u["members"] if m["pid"] not in claimed]
        if not ms or r0["pid"] in claimed or r0["name"].lower() in NOT_PROGRAMS:
            continue
        cores, mb = max(0.0, used(ms)) / sample_s, sum(m["priv"] for m in ms) / 2**20
        if cores < STATUS_MIN_CORES and mb < STATUS_MIN_MB:
            continue
        others.append({"pid": r0["pid"], "name": r0["name"], "cores_now": round(cores, 2), "mem_mb": round(mb),
                       "procs": len(ms), "age_s": awake_age(r0["ctime"], now, aw_now, clock)})
    others.sort(key=lambda o: (-o["cores_now"], -o["mem_mb"]))
    others = others[:top]
    for o in others:  # command line and owner only for the few shown
        o["cmd"] = proc_cmdline(o["pid"])
        o["sid"] = proc_env(o["pid"]).get("CLAUDE_CODE_SESSION_ID", "")
    info = session_info({o["sid"] for o in others})
    for o in others:
        o["title"], o["project"] = info.get(o["sid"], (None, None))
    return out, others


# ---------------------------------------------------------------- queue controls: pause, start-now, bump
def write_json_atomic(path: str, obj) -> None:
    """Write whole or not at all: a .tmp first, then a rename (a reader never sees half a file)."""
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh)
    replace_retry(tmp, path)


def pause_path() -> str:
    return os.path.join(home(), "pause.json")


def pause_state(now: float) -> str | None:
    """Why the queue is paused ('by <who> until HH:MM' or 'by <who>'), or None. An expired pause is no pause."""
    try:
        with open(pause_path(), encoding="utf-8") as fh:
            st = json.load(fh)
    except (OSError, ValueError):
        return None
    until = st.get("until")
    if until and now >= until:
        return None
    who = st.get("by") or "a user"
    return f"by {who}" + (time.strftime(" until %H:%M", time.localtime(until)) if until else "")


def apply_controls(go: list, cands: list[dict], why: dict, paused: str | None) -> list:
    """The ids to start this round, after the owner's controls (pure). A pause holds every new start, running work
    goes on; a request marked start-now (force) starts at once, paused or not, whatever the rule said. A round
    that starts a forced request starts nothing else: the rule decided without counting it, so an ordinary start
    admitted beside it could take the memory the forced one uses (consult round 14). The next round decides again
    with the forced run counted as running."""
    forced = [r["id"] for r in cands if force_honoured(r)]
    if paused:
        for r in cands:
            if r["id"] not in forced:
                why[r["id"]] = f"queue paused ({paused}); `loadq resume` starts it again"
        go = []
    if forced:
        for gid in go:
            if gid not in forced:
                why[gid] = "next round: a start-now run starts first and is counted before anything else"
        for gid in forced:
            why[gid] = "admitted: start-now"
        return forced
    return go


def find_lease(c, ident: str) -> tuple[dict | None, str | None]:
    """The waiting or running top-level queue entry an id means: its ticket, its lease id (or a unique 6+
    character prefix) or the '#xxxxxxxx' at the end of its label. (row, None) or (None, why not)."""
    key = (ident or "").strip().lstrip("#")
    if not key:
        return None, "no id given"
    rows = [dict(r) for r in c.execute("SELECT * FROM lease WHERE parent IS NULL")]
    hit = [r for r in rows if r.get("ticket") == key]
    if not hit and re.fullmatch(r"[0-9a-f]{6,}", key):
        hit = [r for r in rows if r["id"].startswith(key) or (r.get("label") or "").endswith("#" + key)
               or (r.get("ticket") or "").startswith(key)]
    if not hit:
        return None, f"no queued or running entry matches {ident!r} (ids are shown by `loadq status`)"
    if len(hit) > 1:
        return None, f"{len(hit)} entries match {ident!r}; give more characters"
    return hit[0], None


# ---------------------------------------------------------------- project and session priority
# (owner request 2026-12-14) A priority set on a whole project or session applies to every queued run in it,
# including runs from sessions started there later: it is looked up when the line is ordered, never copied onto
# the runs. Effective priority = the run's own (task) priority shifted by the level: a project at "interactive"
# lifts each of its runs one step, at "batch" drops each one step, clamped to the three levels. A session's own
# setting wins over its project's; of nested project folders the deepest wins.
LEVEL_KINDS = ("project", "session")
LEVEL_SESSION_DAYS = 30  # a session setting older than this is dropped the next time any level is set


def norm_folder(p: str) -> str:
    return os.path.normcase(os.path.abspath(p)).rstrip("\\/")


def load_levels(c, now: float | None = None) -> list[dict]:
    """The project and session priorities in force (an expired --hours setting is not)."""
    now = time.time() if now is None else now
    try:
        rows = [dict(r) for r in c.execute("SELECT kind, key, name, prio, t, until FROM level")]
    except sqlite3.OperationalError:  # a state file from before this table: no levels
        return []
    return [r for r in rows if r["kind"] in LEVEL_KINDS and (r.get("until") is None or r["until"] > now)]


def row_session(r: dict) -> str:
    """The session a queue entry came from, without reading any process: the id stored at enqueue, else the
    group when it is a session id (entries queued before the sid column)."""
    sid = str(r.get("sid") or "")
    if not sid and UUID.fullmatch(str(r.get("grp") or "")):
        sid = str(r["grp"])
    return sid


def entry_folder(r: dict) -> str | None:
    """The folder a queue entry runs in: its own record, else its ticket's (an older loadq copy wrote the folder
    only into the ticket: `bump --project` on such an entry failed, 2026-12-17)."""
    if r.get("cwd"):
        return r["cwd"]
    t = ticket_read(r["ticket"]) if r.get("ticket") else None
    return (t or {}).get("cwd") or None


def level_of(r: dict, levels: list[dict]) -> dict | None:
    """The project or session priority that applies to a queue entry, or None."""
    sid = row_session(r)
    if sid:
        for lv in levels:
            if lv["kind"] == "session" and lv["key"] == sid:
                return lv
    cwd = r.get("cwd")
    if not cwd:
        return None
    n, best = norm_folder(cwd), None
    for lv in levels:
        if lv["kind"] == "project" and (n == lv["key"] or n.startswith(lv["key"] + os.sep)):
            if best is None or len(lv["key"]) > len(best["key"]):
                best = lv
    return best


def eff_prio(task_prio, level: dict | None) -> int:
    p = PRIO["normal"] if task_prio is None else int(task_prio)
    if level is None:
        return p
    return min(max(p + int(level["prio"]) - PRIO["normal"], min(PRIO.values())), max(PRIO.values()))


def with_levels(rows: list[dict], levels: list[dict]) -> list[dict]:
    """Copies of the rows whose `prio` is the effective priority (what the admission rule orders by); the rows
    themselves keep their own task priority. No levels: the rows as they are."""
    if not levels:
        return rows
    return [dict(r, prio=eff_prio(r.get("prio"), level_of(r, levels))) for r in rows]


def mark_levels(rows: list[dict], levels: list[dict]) -> None:
    """For status and the window: each row's `level` (the project or session priority that applies) and
    `eff_prio` (the priority it is ordered by)."""
    for r in rows:
        lv = level_of(dict(r, cwd=entry_folder(r)) if levels else r, levels)
        # an entry an older loadq copy queued keeps that copy's own order: the setting is shown, marked not applied
        applied = (r.get("ver") or 0) >= PROTO or r.get("state") == "run"
        r["level"] = None if lv is None else {"kind": lv["kind"], "name": lv["name"], "prio": lv["prio"],
                                              "until": lv.get("until"), "applied": applied}
        r["eff_prio"] = eff_prio(r.get("prio"), lv if applied else None)


def project_folder(path: str) -> str:
    """The project a folder belongs to: the nearest folder above it (or itself) holding a .git folder, so a
    worktree (whose .git is a file) and any sub-folder count as their repository; without one, the first
    folder below the projects root; else the folder itself."""
    start = os.path.abspath(path)
    root = projects_root()
    nroot = norm_folder(root) if root else None
    p = start
    while True:
        if os.path.isdir(os.path.join(p, ".git")):
            return p
        up = os.path.dirname(p)
        if up == p or (nroot and norm_folder(p) == nroot):
            break
        p = up
    if nroot and norm_folder(start).startswith(nroot + os.sep):
        first = os.path.relpath(start, root).split(os.sep)[0]
        return os.path.join(root, first)
    return start


def project_label(folder: str) -> str:
    root = projects_root()
    if root and norm_folder(folder).startswith(norm_folder(root) + os.sep):
        return os.path.relpath(folder, root).replace(os.sep, "/")
    return os.path.basename(folder.rstrip("\\/")) or folder


def bad_hours(h) -> bool:
    """An --hours value that is given but is not a finite number above 0 (0 used to mean "for good")."""
    return h is not None and not (h == h and 0 < h < float("inf"))


def cmd_level(a, c) -> int:
    """`loadq bump --project/--session/--list`: set, clear or list a whole project's or session's priority."""
    now = time.time()
    if a.list:
        lv = load_levels(c, now)
        if not lv:
            print("no project or session priority set (`loadq bump --project` or `--session` sets one)")
        for r in sorted(lv, key=lambda r: (r["kind"], r["name"] or "")):
            name = {v: k for k, v in PRIO.items()}.get(r["prio"], str(r["prio"]))
            left = f"  (until {time.strftime('%d %b %H:%M', time.localtime(r['until']))})" if r.get("until") else ""
            print(f"{r['kind']:8} {name:12} {r['name']}{left}")
        return 0
    kind = "project" if a.project is not None else "session"
    val = a.project if kind == "project" else a.session
    entry = None
    if a.id:
        if val not in (".", "this"):
            print(f"loadq bump: give either an entry id or a {kind}, not both", file=sys.stderr)
            return 2
        entry, err = find_lease(c, a.id)
        if entry is None:
            print(f"loadq bump: {err}", file=sys.stderr)
            return 2
    if kind == "project":
        src = entry_folder(entry) if entry else (os.getcwd() if val == "." else val)
        if not src:
            # an entry from an older loadq copy without a ticket (a foreground `run`): nothing names its folder
            print("loadq bump: that entry has no recorded folder (a foreground run queued by an older loadq); "
                  "give the project instead: loadq bump --project <folder>", file=sys.stderr)
            return 2
        set_lv = [x for x in load_levels(c, now) if x["kind"] == "project"] if a.clear and not entry else []
        gone = [x for x in set_lv if x["key"] == norm_folder(os.path.abspath(src)) or x["name"] == val]
        if gone and not os.path.isdir(src):  # --clear of a setting whose folder was moved or removed
            src = None
        elif not entry and val != "." and not os.path.isdir(src):
            root = projects_root()
            cand = os.path.join(root, val) if root else ""
            if not (cand and os.path.isdir(cand)):
                print(f"loadq bump: no folder {val!r}" + (f" here or under {root}" if root else ""), file=sys.stderr)
                return 2
            src = cand
        if src is None:
            key, name = gone[0]["key"], gone[0]["name"]
        else:
            folder = project_folder(src) if (entry or val == ".") else os.path.abspath(src)
            key, name = norm_folder(folder), project_label(folder)
            same = [x for x in load_levels(c, now) if x["kind"] == "project" and x["key"] == key]
            if same:
                name = same[0]["name"]  # the window passes a stored key in lower case: the name stays (round 15 #8)
    else:
        sid = row_session(entry) if entry else (os.environ.get("CLAUDE_CODE_SESSION_ID", "") if val == "this" else val)
        if not sid:
            print("loadq bump: no session id (not run inside a Claude Code session; give the id)", file=sys.stderr)
            return 2
        if not UUID.fullmatch(sid):
            known = {row_session(dict(r)) for r in c.execute("SELECT * FROM lease")} - {""}
            hit = sorted(s for s in known if s.startswith(sid.lower()))
            if len(hit) != 1:
                print(f"loadq bump: {len(hit)} queued sessions start with {sid!r}; give more characters or the full id",
                      file=sys.stderr)
                return 2
            sid = hit[0]
        key = sid
        title = (session_info({sid}).get(sid) or (None, None))[0]
        name = sid[:8] + (f" \"{title[:50]}\"" if title else "")
    if entry and a.clear:  # the setting that applies to this entry, wherever it was set (a parent folder, say)
        cur = level_of(dict(entry, cwd=entry_folder(entry)), [x for x in load_levels(c, now) if x["kind"] == kind])
        if cur:
            key, name = cur["key"], cur["name"]
    n = 0
    txn_begin(c)
    try:
        if a.clear:
            n = c.execute("DELETE FROM level WHERE kind=? AND key=?", (kind, key)).rowcount
        else:
            until = now + a.hours * 3600 if a.hours is not None else None
            c.execute("DELETE FROM level WHERE kind='session' AND t<?", (now - LEVEL_SESSION_DAYS * 86400,))
            c.execute("INSERT OR REPLACE INTO level(kind, key, name, prio, t, until) VALUES(?,?,?,?,?,?)",
                      (kind, key, name, PRIO[a.prio or "interactive"], now, until))
        rows = [dict(r) for r in c.execute("SELECT * FROM lease WHERE parent IS NULL AND state='wait'")]
        txn_commit(c)
    except Exception:
        txn_rollback(c)
        raise
    probe = [{"kind": kind, "key": key, "name": name, "prio": PRIO["normal"]}]
    matched = [r for r in rows if level_of(dict(r, cwd=entry_folder(r)), probe) is not None]
    hit = len(matched)
    # A waiting entry an older loadq copy queued runs that copy's own waiting loop, which orders only by its task
    # priority: the setting cannot move it, and saying "N waiting now" alone read as if it had (2026-12-17).
    older = sum(1 for r in matched if (r.get("ver") or 0) < PROTO)
    if a.clear:
        trace("level", kind=kind, name=name, cleared=bool(n))
        print(f"loadq: {kind} {name} " + ("back to each run's own priority" if n else "had no priority set"))
        return 0
    pname = a.prio or "interactive"
    trace("level", kind=kind, name=name, prio=pname, hours=a.hours)
    step = {"interactive": "one step higher", "normal": "at their own priority", "batch": "one step lower"}[pname]
    later = " by any session" if kind == "project" else ""
    end = f", for {a.hours:g} h" if a.hours is not None else f", until `loadq bump --{kind} ... --clear`"
    print(f"loadq: {kind} {name} priority {pname}: its runs rank {step} - {hit} waiting now, "
          f"and every run queued there later{later}{end}")
    if older:
        print(f"loadq: {older} of the {hit} waiting were queued by an older loadq copy, which keeps its own order; "
              f"they start as before, and the priority applies to everything queued by this version")
    return 0


def cmd_bump(a) -> int:
    """Raise (or set) the priority of a waiting entry. Priority orders the line; it never stops a running job.
    With --project / --session / --list: a whole project's or session's priority (cmd_level)."""
    if bad_hours(getattr(a, "hours", None)):
        print("loadq bump: --hours must be a number above 0", file=sys.stderr)
        return 2
    c = db()
    if getattr(a, "project", None) is not None or getattr(a, "session", None) is not None or getattr(a, "list", False):
        try:
            return cmd_level(a, c)
        finally:
            c.close()
    if not a.id or getattr(a, "clear", False) or getattr(a, "hours", None) is not None:
        c.close()
        print("loadq bump: give an entry id (--clear and --hours go with --project or --session)", file=sys.stderr)
        return 2
    try:
        txn_begin(c)
        r, err = find_lease(c, a.id)
        if r is None or r["state"] != "wait":
            txn_rollback(c)
            print(f"loadq bump: {err or 'that entry is already running; priority only orders the waiting line'}",
                  file=sys.stderr)
            return 2
        new = PRIO[a.prio] if a.prio else max(0, int(r["prio"]) - 1)
        c.execute("UPDATE lease SET prio=? WHERE id=? AND state='wait'", (new, r["id"]))
        txn_commit(c)
    finally:
        c.close()
    name = {v: k for k, v in PRIO.items()}.get(new, str(new))
    trace("bump", lease=r["id"], label=r.get("label"), was=r["prio"], prio=new, older_waiter=(r.get("ver") or 0) < PROTO or None)
    if (r.get("ver") or 0) < PROTO:  # its waiter decides only for itself and never ranks by others' priority
        print("loadq bump: this entry waits inside an older loadq, which does not order its line by the new "
              "priority; `loadq start-now` starts it at once instead", file=sys.stderr)
    print(f"loadq: {r.get('label') or r['id']} priority {name}" + (" (already highest)" if new == r["prio"] else ""))
    return 0


def cmd_start_now(a) -> int:
    """Start a waiting entry at once, past the queue's rules (the owner's override). Says first how much memory
    would be left, since that is what the rules protect; traced either way."""
    cfg = config()
    c = db()
    try:
        r, err = find_lease(c, a.id)
        if r is None or r["state"] != "wait":
            print(f"loadq start-now: {err or 'that entry is already running'}", file=sys.stderr)
            return 2
        try:
            pres = pressure()
        except Exception as e:  # never starts past the rules blind: the warning is what the override is judged by
            print(f"loadq start-now: free memory cannot be read ({type(e).__name__}); not started", file=sys.stderr)
            return 1
        left = int(pres.get("avail_mb", 0)) - int(r.get("mem") or 0)
        floor = int(cfg.get("mem_floor_mb", 3072))
        warn = left < floor
        print(f"loadq: starting {r.get('label') or r['id']} now - it asked {r.get('mem')} MB; about {left} MB of RAM "
              f"would stay free (the queue keeps {floor} MB)" + (". WARNING: below the floor; the machine may page "
              "and slow down" if warn else ""), file=sys.stderr)
        old = (r.get("ver") or 0) < FORCE_VER
        txn_begin(c)
        if old:
            # A run waiting inside an older loadq never reads the start-now mark (2026-12-14: two runs sat
            # "Starting" for hours). Every version's waiter does pick up a row another client admitted (state
            # 'run', ack 0) on its next round, so it is admitted the way any client admits it.
            # as an ordinary task: a --quick row started this way holds a lane place (consult round 14 L1)
            n = c.execute("UPDATE lease SET state='run', t_start=?, ack=0, force=0, kind=? WHERE id=? AND state='wait'",
                          (time.time(), admitted_kind(r.get("kind"), "admitted: start-now"), r["id"])).rowcount
        else:
            n = c.execute("UPDATE lease SET force=1 WHERE id=? AND state='wait'", (r["id"],)).rowcount
        txn_commit(c)
        picked = None
        if n and old:  # say whether its waiting program took it (it acks within a round; an unacked start is undone)
            end = time.time() + float(getattr(a, "confirm_s", 8.0))
            while time.time() < end:
                row = c.execute("SELECT state, ack FROM lease WHERE id=?", (r["id"],)).fetchone()
                if row is None:  # gone: it ran and ended, or its waiter died - not proof it started
                    picked = "gone"
                    break
                if row["state"] == "run" and row["ack"] == 1:
                    picked = True
                    break
                time.sleep(0.25)
    finally:
        c.close()
    trace("start_now", lease=r["id"], label=r.get("label"), mem=r.get("mem"), left_mb=left, below_floor=warn or None,
          older_waiter=old or None, picked_up=picked)
    if n:  # to the session that queued it (its runner's birth tag), not its group (consult round 14)
        post_notice(lease_session(r), f"your queued run '{r.get('label') or r['id']}'"
                    + (f" (ticket {r['ticket']})" if r.get("ticket") else "") + f" was started early by {actor()}.")
    if not n:
        print("loadq start-now: it started meanwhile", file=sys.stderr)
    elif picked == "gone":
        print("loadq start-now: admitted; the entry has since left the queue (it ran and ended, or its waiting "
              "program stopped) - `loadq history` shows which", file=sys.stderr)
    elif old and not picked:
        print("loadq start-now: admitted, but its waiting program (an older loadq) has not picked it up yet; "
              "`loadq status` shows whether it runs", file=sys.stderr)
    return 0


def older_waiters() -> int:
    """How many waiting entries run inside a loadq older than this protocol (they ignore pause, bump and set-floor
    changes made here, until they finish)."""
    c = db()
    try:
        return c.execute("SELECT COUNT(*) FROM lease WHERE parent IS NULL AND state='wait' AND COALESCE(ver,0)<?",
                         (PROTO,)).fetchone()[0]
    except Exception:
        return 0
    finally:
        c.close()


def cmd_pause(a) -> int:
    if a.cmd == "resume":
        try:
            os.remove(pause_path())
            print("loadq: queue resumed")
        except FileNotFoundError:
            print("loadq: queue was not paused")
        trace("resume")
        return 0
    if bad_hours(a.hours):
        print("loadq pause: --hours must be a number above 0", file=sys.stderr)
        return 2
    until = time.time() + a.hours * 3600 if a.hours is not None else None
    who = os.environ.get("CLAUDE_CODE_SESSION_ID", "")[:8] or os.environ.get("USERNAME") or "a user"
    write_json_atomic(pause_path(), {"t": time.time(), "until": until, "by": who})
    trace("pause", until=until, by=who)
    old = older_waiters()
    if old:  # an older loadq never reads the pause (consult round 14)
        print(f"loadq pause: {old} waiting run(s) belong to an older loadq that does not know about pausing; "
              "they can still start. `loadq status` lists them; cancel them if they must not run.", file=sys.stderr)
    print("loadq: queue paused" + (time.strftime(" until %H:%M", time.localtime(until)) if until else "") +
          " - running jobs go on; nothing new starts until `loadq resume` (or `loadq start-now ID`)")
    return 0


def cmd_version(a) -> int:
    print(f"loadq {VERSION}")
    return 0


def run_estimate(c, ckey: str | None, label: str | None) -> float | None:
    """Median run seconds of the last 5 finished runs of this exact folder+command (else this label); None
    without history."""
    if not ckey and not label:
        return None
    rows = c.execute("SELECT run_s FROM history WHERE " + ("ckey=?" if ckey else "label=?") +
                     " AND run_s IS NOT NULL ORDER BY t_end DESC LIMIT 5", (ckey or label,)).fetchall()
    if not rows and ckey and label:
        rows = c.execute("SELECT run_s FROM history WHERE label=? AND run_s IS NOT NULL ORDER BY t_end DESC LIMIT 5",
                         (label,)).fetchall()
    xs = sorted(float(r[0]) for r in rows)
    return xs[len(xs) // 2] if xs else None


def wait_estimates(rows: list[dict], est, now: float) -> dict:
    """A rough start estimate for each waiting entry (pure): every running entry frees its place when its usual
    run time (est(row) -> seconds or None) is over; the waiting line, in priority then arrival order, takes the
    places as they free. Memory and the lane rules are not modelled, so it is a guide, never a promise. An
    unknown run time ahead makes the rest unknown. Returns id -> {"start_in_s": s or None, "run_s": s or None}."""
    import heapq
    ends = []
    for r in rows:
        if r["state"] == "run" and not r.get("parent") and r.get("kind") != "service":
            e = est(r)
            started = first_time(r.get("t_start"), default=now)
            ends.append(max(0.0, started + e - now) if e is not None else float("inf"))
    heapq.heapify(ends)
    out = {}
    # the runner's order: an entry an older copy queued decides for itself and comes after the ordered line
    # (consult round 15 #6: the estimates and analyze ranked it by its own priority among the rest)
    waiting = sorted((r for r in rows if r["state"] == "wait" and not r.get("parent")),
                     key=lambda r: ((r.get("ver") or 0) < PROTO,
                                    r["eff_prio"] if r.get("eff_prio") is not None else (r.get("prio") or 0),
                                    r.get("t_enq") or 0))
    for r in waiting:
        e = est(r)
        start = 0.0 if force_honoured(r) else (heapq.heappop(ends) if ends else 0.0)
        out[r["id"]] = {"start_in_s": None if start == float("inf") else round(start),
                        "run_s": None if e is None else round(e)}
        heapq.heappush(ends, start + e if (e is not None and start != float("inf")) else float("inf"))
    return out


def prio_text(r: dict) -> str:
    """`prio normal` or, under a project or session priority, `prio normal -> interactive (project X)`."""
    names = {v: k for k, v in PRIO.items()}
    own = names.get(r.get("prio"), str(r.get("prio")))
    lv = r.get("level")
    if not lv:
        return f"prio {own}"
    return f"prio {own} -> {names.get(r.get('eff_prio'), '?')} ({lv['kind']} {lv['name']} {names.get(lv['prio'], '?')})"


def priorities_view(rows: list[dict], levels: list[dict]) -> dict:
    """The window's Priorities tab (2026-12-17: a project's priority could only be seen and set through one of its
    runs): every project and session with work in the queue, and every one with a priority set, with what is set
    and how many of its runs wait and run. A project is the project folder of the run's folder."""
    projects: dict = {}
    sessions: dict = {}
    for r in rows:
        if r.get("parent") or r.get("state") not in ("wait", "run"):
            continue
        f = entry_folder(r)
        if f:
            pf = project_folder(f)
            p = projects.setdefault(norm_folder(pf), {"key": norm_folder(pf), "folder": pf, "name": project_label(pf),
                                                      "waiting": 0, "running": 0, "level": None, "ids": []})
            p["waiting" if r["state"] == "wait" else "running"] += 1
            p["ids"].append(r["id"])
        sid = row_session(r)
        if sid:
            se = sessions.setdefault(sid, {"key": sid, "name": ((r.get("session") or {}).get("title") or sid[:8]),
                                           "project": project_label(project_folder(f)) if f else "",
                                           "waiting": 0, "running": 0, "level": None, "ids": []})
            se["waiting" if r["state"] == "wait" else "running"] += 1
            se["ids"].append(r["id"])  # the window acts on a project's or session's runs by these (2026-12-17)
    for lv in levels:
        box = projects if lv["kind"] == "project" else sessions
        it = box.setdefault(lv["key"], {"key": lv["key"], "folder": None, "name": lv["name"], "waiting": 0,
                                        "running": 0, "level": None, "ids": []})
        it["level"] = {"prio": lv["prio"], "until": lv.get("until"), "name": lv["name"]}
        if lv["kind"] == "project":
            it["name"] = lv["name"]
    order = lambda d: sorted(d.values(), key=lambda x: (x["level"] is None, -(x["waiting"] + x["running"]), x["name"].lower()))
    return {"projects": order(projects), "sessions": order(sessions)}


def cmd_status(a) -> int:
    cfg, c = config(), db()
    try:
        return _cmd_status(a, cfg, c)
    finally:
        c.close()  # closed explicitly, never left to garbage collection (ResourceWarning, 2026-12-01)


def _cmd_status(a, cfg, c) -> int:
    reap_now(c)
    rows = [dict(r) for r in c.execute("SELECT * FROM lease ORDER BY state, t_enq")]
    levels = load_levels(c)
    mark_levels(rows, levels)
    for r in rows:  # a start-now mark on a row whose (older) waiter never reads it is shown as what it is
        if r.get("force") and not force_honoured(r):
            r["force"], r["force_ignored"] = 0, 1
    pres = pressure()
    pmode = presenting(cfg, time.time())
    paused = pause_state(time.time())
    hist = {r["id"]: run_estimate(c, r.get("ckey"), r.get("label")) for r in rows}
    ests = wait_estimates(rows, lambda r: hist.get(r["id"]) if hist.get(r["id"]) is not None else r.get("expect_s"),
                          time.time())
    for r in rows:
        r["estimate"] = ests.get(r["id"])
        if r["estimate"] is not None:
            r["estimate"]["basis"] = ("history" if hist.get(r["id"]) is not None
                                      else "declared" if r.get("expect_s") else None)
    if a.json:
        enrich_entries(rows, cfg, dict(pres, presenting=pmode), paused, levels)
        if not getattr(a, "fast", False):
            live, others = live_usage(rows)
            sinfo = session_info({lease_session(r) for r in rows if not r["parent"]} - {""})
            for r in rows:
                r["live"] = live.get(r["id"])
                r["session"] = dict(zip(("title", "project"), sinfo.get(lease_session(r), (None, None))))
        else:
            others = []
        print(json.dumps({"version": VERSION, "ncpu": NCPU, "config": cfg, "pressure": pres, "presenting": pmode, "paused": paused,
                          "levels": [{k: v for k, v in lv.items() if k != "t"} for lv in levels],
                          "priorities": priorities_view(rows, levels), "leases": rows, "others": others, "recent": recent_finished(c)}, indent=1))
        return 0
    used = sum(r["cpu"] for r in rows if r["state"] == "run" and not r["parent"])
    print(f"budget {used}/{cfg['cpu_tokens']} CPU tokens | RAM free {pres['avail_mb']} MB "
          f"(floor {cfg['mem_floor_mb']}) | commit {pres['commit_ratio']}x RAM, headroom {pres.get('headroom_mb')} MB "
          f"(keeps {cfg.get('commit_reserve_mb')}) | big slot after {cfg.get('big_after_s', 3600) // 60} min waiting")
    if paused:
        print(f"PAUSED {paused}: running jobs go on, nothing new starts - `loadq resume` (or `loadq start-now ID`)")
    if pmode:
        print(present_note(cfg, pmode))
        nheld = sum(1 for r in rows if r["state"] == "wait" and not r["parent"]
                    and (r["mem"] > cfg.get("present_mem_mb", 512) or r["cpu"] > cfg.get("present_cpu", 1)))
        print(f"held by presenting mode: {nheld} waiting request(s)")
    now, anow = time.time(), awake()
    fast = getattr(a, "fast", False)
    live, others = ({}, []) if fast else live_usage(rows)
    sinfo = {} if fast else session_info({lease_session(r) for r in rows if not r["parent"]} - {""})
    if rows and not fast:
        print("booked = what the queue reserved; real = private memory the run's process tree holds now; CPU = cores used over the "
              "last second (avg: over the whole run); times are awake time")
    for r in rows:
        # awake seconds when the row has them (d-67513d); an older loadq's row has wall time only
        ak = "a_start" if r["t_start"] is not None else "a_enq"  # 0.0 is a time (consult round 5)
        age = (anow - r[ak]) if r.get(ak) is not None else now - (r["t_start"] if r["t_start"] is not None else r["t_enq"])
        tag = "  └ child" if r["parent"] else r["state"]
        if tag == "run" and not r["cpu"] and r.get("kind") != "service":
            tag = "run-idle"  # idle RUN_IDLE_S: gave its CPU tokens back, takes them again when it wakes (d-47aa6c)
        lv = live.get(r["id"])
        use = (f"real {lv['mem_mb']:>6} MB  CPU {lv['cores_now']:4.2f} now {lv['cores_avg']:4.2f} avg  {lv['procs']:>3} procs  "
               if lv else "")
        tk = f"  ticket {r['ticket']}" if r.get("ticket") else ""  # what `loadq cancel` takes (d-4fbe45)
        es = r.get("estimate") or {}
        if r["state"] == "wait" and es:
            tk += ("  starts ~" + (dur(es["start_in_s"]) if es["start_in_s"] is not None else "?")) + \
                  (" (start-now)" if r.get("force") else " (start-now not read by its older loadq: run start-now again)" if r.get("force_ignored") else "")
        print(f"{tag:9} {r['cpu']:>2} cpu {r['mem']:>6} MB booked  {dur(age):>7}  {use}grp {str(r['grp'])[:8]}  "
              f"{prio_text(r)}  {r['label']}{tk}")
        if not r["parent"] and not fast:  # --fast reads no process memory (consult r13)
            sid = lease_session(r)
            title, proj = sinfo.get(sid, (None, None))
            if sid and (title or proj):
                print(f"{'':9} session {sid[:8]}  \"{(title or '?')[:60]}\"" + (f"  ({proj})" if proj else ""))
        r["live"] = lv  # for --json
        r["session"] = None if fast else dict(zip(("title", "project"), sinfo.get(lease_session(r), (None, None))))
    if not rows:
        print("(nothing running or waiting)")
    if others:
        print("busiest programs outside the queue now (CPU cores over the last second, memory, awake age):")
        for o in others:
            title, proj = o.get("title"), o.get("project")
            who = (f"  session {o['sid'][:8]} \"{(title or '?')[:40]}\"" + (f" ({proj})" if proj else "")) if o.get("sid") else ""
            print(f"  {o['cores_now']:4.2f} cores {o['mem_mb']:>6} MB {dur(o['age_s']):>7}  {o['procs']:>3} procs  "
                  f"{o['name']}{who}  {o['cmd'][:70]}")
    lw = long_waiters(rows, cfg, now, anow)
    if lw:
        print(f"queued {cfg.get('notice_long_wait_min', 120):g}+ min (awake): {len(lw)}; longest "
              f"{lw[0]['age_s'] / 60:.0f} min ({str(lw[0]['label'])[:50]}) - `loadq trace --ev long_wait` shows what held them")
    # Cheap: the latest hog-watch sample and self-check result, no process scan here.
    hogs = [h for h in find_hogs(load_samples(now, 6), cfg) if h["now"] and h["kind"] not in ("session", "app")]
    if hogs:
        print(f"hogs (> {cfg['hog_min']} min at >= {cfg['hog_cores']} cores or {cfg['hog_mb']} MB): " +
              "; ".join(f"{h['name']} {h['hours']}h {h['avg_cores']}c {h['max_mem_mb']}MB" for h in hogs[:4]))
    hp = os.path.join(home(), "health.json")
    if os.path.exists(hp):
        with open(hp, encoding="utf-8") as fh:
            hl = json.load(fh)
        age = health_age_min(hl, time.time(), awake())
        stale = f" - STALE ({age:.0f} min old; is the loadq-tick task running?)" if age > 35 else ""
        print(f"self-check {time.strftime('%H:%M', time.localtime(hl['t']))}{stale}: " +
              ("ok" if not hl["issues"] else "; ".join(hl["issues"])[:300]))
    return 0

def shown_cmd(command: list | None) -> str:
    """The command as a person would type it, cut to 400 characters (status and the window show it)."""
    try:
        return subprocess.list2cmdline([str(x) for x in (command or [])])[:400]
    except Exception:
        return " ".join(map(str, command or []))[:400]


def expect_seconds(a) -> float | None:
    v = getattr(a, "expect_min", None)
    return round(v * 60, 1) if isinstance(v, (int, float)) and v == v and 0 < v < 7 * 24 * 60 else None


def enrich_entries(rows: list[dict], cfg: dict, pres: dict, paused, levels: list[dict] | None) -> None:
    """Adds to each top-level entry what the window shows: `why` (the admission rule's own reason this entry
    waits, computed the same way a waiting client does), and for a ticket its command, folder and log file.
    A rule error leaves `why` empty, never a made-up reason."""
    tops = [r for r in rows if not r.get("parent")]
    why: dict = {}
    line: list = []
    try:
        waiting = [r for r in tops if r["state"] == "wait" and (r.get("ver") or 0) >= PROTO]
        go = decide(with_levels(waiting, levels or []), [r for r in tops if r["state"] == "run"], cfg, pres,
                    time.time(), why, anow=awake(), order_out=line)
        go = apply_controls(list(go), waiting, why, paused)
        for lid in go:
            why.setdefault(lid, "starting now")
    except Exception as e:
        trace("status_why", error=f"{type(e).__name__}: {e}"[:200])
    aw_now = awake()
    pos = {lid: i for i, lid in enumerate(line)}
    rest = sorted((r for r in tops if r["state"] == "wait" and r["id"] not in pos), key=lambda r: r.get("t_enq") or 0)
    for r in rest:  # held by presenting mode, or decided by an older copy: after the ordered line, oldest first
        pos[r["id"]] = len(pos)
    for r in tops:
        if r["state"] == "wait" and line:
            r["queue_pos"] = pos[r["id"]]
        t = ticket_read(r["ticket"]) if r.get("ticket") else None
        r["why"] = why.get(r["id"]) or ((t or {}).get("why") if r["state"] == "wait" else None)
        if r["state"] == "wait" and (r.get("ver") or 0) < PROTO:
            r["why"] = r["why"] or "started by an older loadq copy: it decides for itself"
        if t:
            r["cmd"] = r.get("cmd") or shown_cmd(t.get("cmd"))
            r["cwd"] = r.get("cwd") or t.get("cwd")
            r["log"] = os.path.join(tickets_dir(), r["ticket"] + ".log")
        # what the 60-minute limit counts: awake time, not clock time (a run "21 h" old had run 53 awake minutes
        # across a night of sleep, and the window showed only the 21 h, 2026-12-17)
        if r["state"] == "run" and r.get("a_start") is not None:
            r["awake_s"] = round(max(0.0, aw_now - r["a_start"]), 1)


def recent_finished(c, within_s: float = 900) -> list[dict]:
    """Runs that ended in the last `within_s` seconds (the window's finish alerts)."""
    cut = time.time() - within_s
    return [dict(r) for r in c.execute("SELECT id, grp, label, rc, run_s, wait_s, stop, t_end FROM history "
                                       "WHERE t_end >= ? ORDER BY t_end DESC LIMIT 50", (cut,))]


def tail_text(path: str, max_bytes: int = 12000, lines: int = 60) -> str:
    """The end of a log file, read by offset (never the whole file)."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - max_bytes))
            data = fh.read()
    except OSError:
        return ""
    return "\n".join(data.decode("utf-8", "replace").splitlines()[-lines:])


def cmd_detail(a) -> int:
    """Everything about one entry: its row, why it waits, its command and folder, the end of its output (tickets),
    and its live process tree with each program's command line, memory and CPU seconds."""
    cfg, c = config(), db()
    try:
        r, err = find_lease(c, a.id)
        if r is None:
            print(f"loadq detail: {err}", file=sys.stderr)
            return 2
        rows = [dict(x) for x in c.execute("SELECT * FROM lease")]
        levels = load_levels(c)  # the same project/session priorities the runner applies (review 2026-12-14)
        mark_levels(rows, levels)
        enrich_entries(rows, cfg, dict(pressure(), presenting=presenting(cfg, time.time())), pause_state(time.time()),
                       levels)
        r = next((x for x in rows if x["id"] == r["id"]), r)
        r["estimate_run_s"] = run_estimate(c, r.get("ckey"), r.get("label"))
        past = [dict(x) for x in c.execute(
            "SELECT run_s, wait_s, rc, peak_mb, t_end FROM history WHERE " + ("ckey=?" if r.get("ckey") else "label=?") +
            " ORDER BY t_end DESC LIMIT 10", (r.get("ckey") or r.get("label"),))]
    finally:
        c.close()
    tree = []
    if r["state"] == "run" and IS_WIN:
        try:
            procs = native_procs(cmds=True)
            for m in safe_tree(procs, int(r["pid"])):
                tree.append({"pid": m["pid"], "ppid": m["ppid"], "name": m["name"], "mem_mb": round(m["priv"] / 2**20),
                             "cpu_s": round(m["cpu"], 1), "cmd": (m.get("cmd") or "")[:300]})
        except Exception as e:
            tree = [{"error": f"{type(e).__name__}: {e}"[:200]}]
    out = {"entry": r, "tree": tree, "history": past,
           "log_tail": tail_text(r["log"]) if r.get("log") else None}
    if a.json:
        print(json.dumps(out, indent=1, default=str))
        return 0
    print(f"{r['label']}  [{r['state']}]  ticket {r.get('ticket') or '(foreground)'}")
    for k in ("cmd", "cwd", "why"):
        if r.get(k):
            print(f"  {k}: {r[k]}")
    for m in tree:
        print(f"  pid {m.get('pid')} {m.get('name')} {m.get('mem_mb')} MB {m.get('cpu_s')} cpu-s  {m.get('cmd', '')[:120]}")
    if out["log_tail"]:
        print("  --- output (end) ---\n" + out["log_tail"])
    return 0


def analyze(status: dict, now: float) -> list[dict]:
    """What is slowing the queue down and what would help (pure: reads one `status --json` snapshot). Every
    finding names the entries, says what was measured, and offers a fix the user applies - never applied here.
    Kinds: blocked, idle_holder, over_booked, long_wait, blocked_session, pileup, duplicate, outside_hog,
    old_copy, floor."""
    cfg, pres = status.get("config") or {}, status.get("pressure") or {}
    tops = [r for r in status.get("leases") or [] if not r.get("parent")]
    run = [r for r in tops if r["state"] == "run"]
    # the order status computed (queue_pos) when it has one, else the same rule: older-copy entries last
    wait = sorted((r for r in tops if r["state"] == "wait"),
                  key=lambda r: (r["queue_pos"] if r.get("queue_pos") is not None else 10 ** 6,
                                 (r.get("ver") or 0) < PROTO,
                                 r["eff_prio"] if r.get("eff_prio") is not None else (r.get("prio") or 0), r.get("t_enq") or 0))
    out = []

    def add(kind, sev, text, ids=(), fix=None, fix_label=None):
        out.append({"kind": kind, "severity": sev, "text": text, "ids": list(ids), "fix": fix, "fix_label": fix_label})
    floor, avail = cfg.get("mem_floor_mb", 3072), pres.get("avail_mb")
    if wait:
        head = wait[0]
        add("blocked", "info", f"Next in line: {head.get('label')} - {head.get('why') or 'reason unknown'}", [head["id"]])
    if avail is not None and avail < floor and wait:
        add("floor", "high", f"Free memory {avail} MB is below the {floor} MB the queue keeps free, so nothing "
            f"that books memory can start. Closing programs outside the queue, ending an idle run, or lowering the "
            f"floor would let work start.", fix="floor", fix_label="Change the free-memory floor")
    for r in run:
        L = r.get("live") or {}
        mins = (now - first_time(r.get("t_start"), default=now)) / 60
        if mins >= 10 and L.get("cores_avg") is not None and L["cores_avg"] < 0.05 and (L.get("cores_now") or 0) < 0.05:
            add("idle_holder", "high", f"{r.get('label')} has run {mins:.0f} min at almost no CPU "
                f"(avg {L['cores_avg']:.2f} cores) while holding {r.get('cpu')} CPU token(s) and {r.get('mem')} MB. "
                f"It may be waiting on something. Open its details before cancelling.", [r["id"]],
                fix="cancel" if r.get("ticket") else None, fix_label="Cancel it" if r.get("ticket") else None)
        if mins >= 5 and L.get("mem_mb") is not None and (r.get("mem") or 0) >= 512 and L["mem_mb"] * 3 < r["mem"]:
            add("over_booked", "med", f"{r.get('label')} booked {r['mem']} MB but uses {L['mem_mb']} MB now "
                f"(it may still grow). Booking less next time lets more work start.", [r["id"]])
    olds = [r for r in wait if now - first_time(r.get("t_enq"), default=now) > 2 * 3600]
    if olds:
        add("long_wait", "high", f"{len(olds)} entries have waited over 2 hours (longest "
            f"{max(now - r['t_enq'] for r in olds) / 3600:.1f} h). If their sessions no longer need them, cancel them; "
            f"if they matter, raise their priority.", [r["id"] for r in olds], fix="bump", fix_label="Raise priority")
    fg = [r for r in wait if not r.get("ticket") and now - first_time(r.get("t_enq"), default=now) > 600]
    if fg:
        add("blocked_session", "high", f"{len(fg)} Claude session(s) are blocked in a foreground run for over 10 "
            f"minutes. A blocked session's prompt cache expires after about an hour, so its next turn re-reads its whole "
            f"context. Starting them now, or having the session use `loadq submit`, avoids that.",
            [r["id"] for r in fg], fix="start-now", fix_label="Start them now")
    by: dict = {}
    for r in wait:
        by.setdefault(r.get("grp") or "", []).append(r)
    for g, rs in by.items():
        if len(rs) >= 8:
            t = ((rs[0].get("session") or {}).get("title")) or g[:8]
            add("pileup", "med", f"{len(rs)} waiting entries come from one session ({t}). Lowering them to batch "
                f"lets other sessions' work go first.", [r["id"] for r in rs], fix="batch", fix_label="Lower them to batch")
    seen: dict = {}
    for r in wait:
        k = (r.get("cmd"), r.get("cwd"))
        if r.get("cmd"):
            seen.setdefault(k, []).append(r)
    for k, rs in seen.items():
        if len(rs) > 1:
            add("duplicate", "med", f"{len(rs)} waiting entries run the same command in the same folder "
                f"({(k[0] or '')[:80]}). One may be enough.", [r["id"] for r in rs[1:]],
                fix="cancel", fix_label="Cancel the later copies")
    for o in status.get("others") or []:
        if (o.get("cores_now") or 0) >= 1.0 or (o.get("mem_mb") or 0) >= 1500:
            add("outside_hog", "info", f"Outside the queue: {o.get('name')} uses {o.get('cores_now', 0):.1f} cores "
                f"and {o.get('mem_mb')} MB (not queued, so the queue cannot pause it).")
    olds = [r for r in wait if (r.get("ver") or 0) < PROTO]
    if olds:
        add("old_copy", "med", f"{len(olds)} waiting entries were started by an older loadq copy; they decide for "
            f"themselves and ignore the window's actions until they restart.", [r["id"] for r in olds])
    return out


def cmd_analyze(a) -> int:
    import io
    import contextlib
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = cmd_status(argparse.Namespace(json=True, fast=False))
    if rc != 0:
        return rc
    found = analyze(json.loads(buf.getvalue()), time.time())
    if a.json:
        print(json.dumps(found, indent=1))
    else:
        for f in found:
            print(f"[{f['severity']}] {f['text']}")
        if not found:
            print("loadq analyze: nothing to improve right now")
    return 0


def cmd_set_floor(a) -> int:
    """Set how much memory the queue keeps free (config.json mem_floor_mb)."""
    total = (pressure() or {}).get("total_mb") or 0
    mb = int(round(a.gb * 1024))
    if not (512 <= mb and (not total or mb <= total - 1024)):
        print(f"loadq set-floor: {a.gb} GB is outside 0.5 GB .. {max(0.5, (total - 1024) / 1024):.1f} GB "
              f"(this machine has {total / 1024:.1f} GB)", file=sys.stderr)
        return 2
    p = os.path.join(home(), "config.json")
    try:
        with open(p, encoding="utf-8") as fh:
            cur = json.load(fh)
        if not isinstance(cur, dict):
            raise ValueError("not an object")
    except FileNotFoundError:
        cur = {}
    except (OSError, ValueError) as e:
        print(f"loadq set-floor: config.json unreadable ({e}); not changed", file=sys.stderr)
        return 1
    old = cur.get("mem_floor_mb", DEFAULTS["mem_floor_mb"])
    cur["mem_floor_mb"] = mb
    write_json_atomic(p, cur)
    trace("set_floor", old=old, new=mb)
    print(f"loadq: the queue now keeps {mb} MB free (was {old} MB)")
    return 0


def cmd_set_tokens(a) -> int:
    """Set the CPU-token limit (config.json cpu_tokens): 1 .. the logical processors (owner 2026-12-17; consult
    round 16: more tokens than processors only hides idle bookings, which the live charge now counts)."""
    n = a.n
    if not (1 <= n <= NCPU):
        print(f"loadq set-tokens: {n} is outside 1 .. {NCPU} (this machine has {NCPU} logical processors)",
              file=sys.stderr)
        return 2
    p = os.path.join(home(), "config.json")
    try:
        with open(p, encoding="utf-8") as fh:
            cur = json.load(fh)
        if not isinstance(cur, dict):
            raise ValueError("not an object")
    except FileNotFoundError:
        cur = {}
    except (OSError, ValueError) as e:
        print(f"loadq set-tokens: config.json unreadable ({e}); not changed", file=sys.stderr)
        return 1
    old = cur.get("cpu_tokens", DEFAULTS["cpu_tokens"])
    cur["cpu_tokens"] = n
    write_json_atomic(p, cur)
    trace("set_tokens", old=old, new=n)
    spare = NCPU - n
    print(f"loadq: queued runs may now use {n} CPU tokens (was {old}); {spare} of {NCPU} logical processors stay"
          f" for Windows, the sessions and your own programs" + (" - none: the laptop may feel slow under load"
                                                                    if spare == 0 else ""))
    return 0



def self_cmd() -> list:
    """How to start this same loadq again: the standalone loadq.exe when frozen (PyInstaller), else this
    Python with this file. Every re-launch (a submitted ticket's runner, the session-end worker, the hooks and the
    scheduled task that `setup` writes) goes through here, so a frozen build never tries to run a .py it lacks.
    An installed loadq.exe lives in <root>/app-<version>.../ and <root>/bin points at it: the stable bin path is
    what gets written, so an update that removes the old app folder leaves hooks and the task working (consult
    round 14: hooks set up by hand after install kept a dead app-1.0.0 path)."""
    if getattr(sys, "frozen", False):
        exe = os.path.abspath(sys.executable)
        here = os.path.dirname(exe)
        if os.path.basename(here).lower().startswith("app-"):
            stable = os.path.join(os.path.dirname(here), "bin", os.path.basename(exe))
            try:
                if os.path.samefile(stable, exe):
                    return [stable]
            except OSError:
                pass
        return [exe]
    return [sys.executable, os.path.abspath(__file__)]


HOOK_TAG = "# loadq-hook"
# Commands worth sending through loadq's check; anything else never starts the check at all (the PreToolUse
# hook runs on every tool call, so the shell filters first and loadq starts only for these).
def _ci(word: str) -> str:
    """A bash glob matching `word` in any letter case."""
    return "".join(f"[{ch.upper()}{ch.lower()}]" if ch.isalpha() else ch for ch in word)


# powershell/pwsh handed a script as -EncodedCommand, in every spelling PowerShell accepts and ENCODED decodes: -e,
# -ec and -en... (review 2026-12-14: `*-enc*` let -e/-ec through and caught every -Encoding / --encoding).
# The program name must not be followed by a bare `"` (inside the command JSON writes a quote as `\"`): the hook's
# input names the PowerShell tool as `"tool_name": "PowerShell"`, and that alone must not send every `-Encoding`
# through loadq. No `'` in the pattern: Git Bash's own command-line parsing breaks `\'` under `bash -c` (measured
# 2026-12-14: the pattern matched from a script file, not from `bash -c`). Written as the shell reads it, then doubled.
ENC_PATTERNS = "|".join(f"*{_ci(p)}[!\\\"]*-{f}" for p in ("powershell", "pwsh")
                        for f in (_ci("e") + "\\ *", _ci("ec") + "\\ *", _ci("en") + "*")).replace("\\", "\\\\")
HEAVY_PATTERNS = ("*pytest*|*Rscript*|*\"R CMD\"*|*tox\\\\ *|*nox\\\\ *|*cargo*|*npm*|*pnpm*|*yarn*|*npx*|*vitest*|*jest*|"
                  "*playwright*|*docker*|*make\\\\ *|*--workers*|*bench*|*harness*|*endtoend*|*run_all*|*batch*|*uvicorn*|"
                  "*gunicorn*|*hypercorn*|*streamlit*|*flask*|*fastapi*|*runserver*|*http.server*|*vite*|*next\\\\ *|*nuxt*|"
                  "*astro*|*wrangler*|*vercel\\\\ dev*|*netlify\\\\ dev*|*hugo*|*jekyll*|*live-server*|*http-server*|*bunx*|"
                  "*\"bun \"*|*\"go test\"*|*\"go build\"*|*unittest*|*--jobs*|*--numprocesses*|*py.test*|"
                  "*release_value_diff*|*make\\\\\"*|" + ENC_PATTERNS)


def _bash_quote_cmd(argv: list) -> str:
    return " ".join("'" + str(x).replace("\\", "/").replace("'", "'\\''") + "'" for x in argv)


def hook_entries(argv: list, notices: str | None = None, me: str | None = None) -> dict:
    """The two Claude Code hook entries loadq adds (pure). Each command carries HOOK_TAG so `--remove` and a
    re-run find exactly loadq's own entries and never touch anyone else's. `notices`: the notes folder; a
    session with a note waiting there reaches loadq on any shell command (a file test, no program start).
    `me`: the program part already quoted (the doctor rebuilds an installed hook around its own program)."""
    me = me if me is not None else _bash_quote_cmd(argv)
    run = f"printf '%s' \"$in\" | {me} hook pre-tool --enforce-servers"
    filt = f"case \"$in\" in {HEAVY_PATTERNS.replace(chr(92) * 2, chr(92))}) {run};; esac"
    if notices:
        nd = _bash_quote_cmd([notices.rstrip("\\/") + "/"])
        # any notes/<session id>.* file (one file per note); the id is quoted, only the `.*` suffix is a glob
        pre = (f"IFS= read -r -d '' in; s=${{in#*\\\"session_id\\\"}}; s=${{s#*\\\"}}; s=${{s%%\\\"*}}; h=; "
               f"if [ -n \"$s\" ]; then for f in {nd}\"$s\".*; do [ -e \"$f\" ] && h=1; break; done; fi; "
               f"if [ -n \"$h\" ]; then {run}; else {filt}; fi; exit 0 {HOOK_TAG}")
    else:
        pre = f"IFS= read -r -d '' in; {filt}; exit 0 {HOOK_TAG}"
    end = f"{me} session-end; exit 0 {HOOK_TAG}"
    return {"PreToolUse": {"matcher": "Bash|PowerShell", "hooks": [{"type": "command", "command": pre, "timeout": 15}]},
            "SessionEnd": {"hooks": [{"type": "command", "command": end, "timeout": 15}]}}


def stale_hooks(settings: dict, notices: str | None) -> list[str]:
    """loadq's own (tagged) hook commands in `settings` that differ from what this version writes for the same
    program (pure). A re-run of `setup hooks` replaces them; until then an old filter keeps running (review
    2026-12-14: a filter from an earlier build was never rewritten). The program path is taken from the installed
    command, so a hook naming another copy of loadq is not reported for that alone."""
    out = []
    hooks = settings.get("hooks") if isinstance(settings, dict) else None
    if not isinstance(hooks, dict):
        return out
    pats = {"PreToolUse": re.compile(r"\| (.+?) hook pre-tool --enforce-servers"),
            "SessionEnd": re.compile(r"^(.+?) session-end; exit 0")}
    for ev, pat in pats.items():
        for ent in hooks.get(ev) or []:
            for h in (ent.get("hooks") if isinstance(ent, dict) else None) or []:
                cmd = str(h.get("command", "")) if isinstance(h, dict) else ""
                if HOOK_TAG not in cmd:
                    continue
                m = pat.search(cmd)
                want = hook_entries([], notices, me=m.group(1))[ev]["hooks"][0]["command"] if m else None
                if cmd != want:
                    out.append(ev)
    return out


def apply_hooks(settings: dict, argv: list, remove: bool = False) -> tuple[dict, int, int]:
    """settings.json with loadq's hook entries added (replacing older loadq entries) or removed (pure).
    Returns (new settings, hook commands removed, entries added). Only loadq's own commands (tagged HOOK_TAG) are
    taken out: a user's command in the same entry stays, and an entry is dropped only when nothing else is left in
    it (consult round 14: the whole entry went, the user's hook with it). Anything not shaped like Claude Code's
    hooks (a list of entries holding a list of hooks) is left exactly as it was."""
    out = json.loads(json.dumps(settings))
    hooks = out.get("hooks")
    if hooks is None:
        hooks = out["hooks"] = {}
    if not isinstance(hooks, dict):
        raise ValueError("settings.json: \"hooks\" is not an object; not changed")
    removed = 0
    for ev in ("PreToolUse", "SessionEnd"):
        ents = hooks.get(ev)
        if ents is None:
            continue
        if not isinstance(ents, list):
            raise ValueError(f"settings.json: hooks.{ev} is not a list; not changed")
        keep = []
        for ent in ents:
            inner = ent.get("hooks") if isinstance(ent, dict) else None
            if not isinstance(inner, list):
                keep.append(ent)
                continue
            mine = [h for h in inner if isinstance(h, dict) and HOOK_TAG in str(h.get("command", ""))]
            if not mine:
                keep.append(ent)
                continue
            removed += len(mine)
            rest = [h for h in inner if h not in mine]
            if rest:
                ent = dict(ent)
                ent["hooks"] = rest
                keep.append(ent)
        hooks[ev] = keep
    added = 0
    if not remove:
        for ev, ent in hook_entries(argv, notice_dir()).items():
            hooks.setdefault(ev, []).append(ent)
            added += 1
    for ev in ("PreToolUse", "SessionEnd"):
        if ev in hooks and not hooks[ev]:
            del hooks[ev]
    if not hooks:
        del out["hooks"]
    return out, removed, added


def tick_task_ps(argv: list, remove: bool = False) -> str:
    """The PowerShell that registers (or removes) the `loadq-tick` scheduled task: every 15 minutes and 5 minutes
    after logon, never two at once, stopped after 30 minutes, no window - a frozen loadq.exe runs under
    `conhost.exe --headless`, a Python install under pythonw.exe (pure: returns the script text). A task of that
    name that is not loadq's (its description does not start with "loadq:") is neither replaced nor removed, and a
    removal that fails says so (consult round 14: -Force replaced any task of that name, and removal hid errors)."""
    q = lambda x: str(x).replace("'", "''")
    name = q(task_name())
    guard = (f"$old = Get-ScheduledTask -TaskName '{name}' -ErrorAction SilentlyContinue\n"
             f"if ($old -and -not (\"$($old.Description)\".StartsWith('loadq:'))) "
             f"{{ [Console]::Error.WriteLine(\"a scheduled task named '{name}' exists and is not loadq's; left as it "
             "is\"); exit 3 }\n")
    if remove:  # exit 0 at the end: the silenced lookup of a missing task would otherwise make the exit code 1
        return ("$ErrorActionPreference='Stop'\n" + guard +
                f"if ($old) {{ Unregister-ScheduledTask -TaskName '{name}' -Confirm:$false }}\nexit 0")
    if getattr(sys, "frozen", False) or len(argv) == 1:
        exe, arg = "conhost.exe", "--headless \"" + argv[0] + "\" tick"
    else:
        pyw = os.path.join(os.path.dirname(argv[0]), "pythonw.exe")
        exe, arg = (pyw if os.path.exists(pyw) else argv[0]), "\"" + argv[1] + "\" tick"
    return ("$ErrorActionPreference='Stop'\n" + guard +
            f"$a = New-ScheduledTaskAction -Execute '{q(exe)}' -Argument '{q(arg)}'\n"
            "$t1 = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 15)\n"
            "$t2 = New-ScheduledTaskTrigger -AtLogOn -User \"$env:USERDOMAIN\\$env:USERNAME\"; $t2.Delay = 'PT5M'\n"
            "$s = New-ScheduledTaskSettingsSet -StartWhenAvailable -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 5) "
            "-ExecutionTimeLimit (New-TimeSpan -Minutes 30) -MultipleInstances IgnoreNew -AllowStartIfOnBatteries "
            "-DontStopIfGoingOnBatteries\n"
            "$p = New-ScheduledTaskPrincipal -UserId \"$env:USERDOMAIN\\$env:USERNAME\" -LogonType Interactive -RunLevel Limited\n"
            f"Register-ScheduledTask -TaskName '{name}' -Action $a -Trigger @($t1, $t2) -Settings $s -Principal $p "
            "-Description 'loadq: hog watch, leftover report, self-check' -Force | Out-Null\nexit 0")


def _read_settings(path: str) -> tuple:
    """(settings dict, (mtime_ns, size) or None when absent). Raises OSError/ValueError when unreadable."""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return {}, None
    with open(path, encoding="utf-8") as fh:
        cur = json.load(fh)
    if not isinstance(cur, dict):
        raise ValueError("not a JSON object")
    return cur, (st.st_mtime_ns, st.st_size)


def cmd_setup(a) -> int:
    """`loadq setup hooks`: add loadq's two Claude Code hooks to ~/.claude/settings.json (a dated backup is
    written first; a re-run replaces loadq's own commands, never duplicates them, and leaves everything else as it
    was). `loadq setup tick`: register the 15-minute background task. `--remove` undoes either."""
    argv = self_cmd()
    if getattr(a, "show", False):  # what would be written, and nothing written (the installer shows this first)
        print(json.dumps(hook_entries(argv, notice_dir()), indent=1) if a.what == "hooks" else tick_task_ps(argv, a.remove))
        return 0
    if a.what == "hooks":
        path = a.settings or os.path.join(claude_dir(), "settings.json")
        # a settings.json that is a link (dotfiles kept elsewhere) is written where it points, so the link stays
        path = os.path.realpath(path) if os.path.islink(path) else path
        for attempt in range(3):
            try:
                cur, seen = _read_settings(path)
                new, removed, added = apply_hooks(cur, argv, remove=a.remove)
            except (OSError, ValueError) as e:
                print(f"loadq setup hooks: {path} could not be read or is not shaped as expected ({e}); nothing changed",
                      file=sys.stderr)
                return 1
            if new == cur:
                print("loadq setup hooks: nothing to change")
                return 0
            bak = None
            if seen is not None:
                import shutil
                stem, n = path + time.strftime(".bak-%Y%m%d-%H%M%S"), 1
                bak = stem + "-loadq"
                while os.path.exists(bak):  # two runs in one second must not overwrite the first backup
                    n += 1
                    bak = f"{stem}-{n}-loadq"
                shutil.copy2(path, bak)
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            tmp = f"{path}.{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(new, fh, indent=2, ensure_ascii=False)  # readable, as people and Claude Code write it
                fh.write("\n")
            # another program (Claude Code, an editor) saved the file since it was read: start again from its
            # version instead of putting back the old one (consult round 14)
            try:
                st = os.stat(path)
                now_seen = (st.st_mtime_ns, st.st_size)
            except FileNotFoundError:
                now_seen = None
            if now_seen != seen:
                os.remove(tmp)
                if bak:
                    os.remove(bak)
                continue
            replace_retry(tmp, path)
            if bak:
                print(f"loadq: backup of your settings: {bak}")
            trace("setup_hooks", removed=removed, added=added, attempt=attempt or None)
            print(f"loadq: hooks {'removed' if a.remove else 'installed'} in {path} ({removed} old, {added} new "
                  "hook commands)" + ("" if a.remove else "; new Claude Code sessions pick them up"))
            return 0
        print(f"loadq setup hooks: {path} kept changing while loadq tried to update it; nothing changed, run it again",
              file=sys.stderr)
        return 1
    if not IS_WIN:
        print("loadq setup tick: Windows only", file=sys.stderr)
        return 2
    r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", tick_task_ps(argv, a.remove)],
                       capture_output=True, text=True, creationflags=0x08000000, timeout=120)
    if r.returncode != 0:
        print(f"loadq setup tick: failed: {(r.stderr or r.stdout).strip()[:300]}", file=sys.stderr)
        return 1
    trace("setup_tick", removed=a.remove or None)
    print(f"loadq: scheduled task {task_name()} " + ("removed" if a.remove else "registered (every 15 min, no window)"))
    return 0


def cmd_history(a) -> int:
    c = db()
    try:
        rows = c.execute("SELECT * FROM history ORDER BY t_end DESC LIMIT ?", (a.n,)).fetchall()
    finally:
        c.close()  # closed explicitly, never left to garbage collection (ResourceWarning, 2026-12-01)
    if getattr(a, "json", False):
        print(json.dumps([dict(r) for r in rows], indent=1))
        return 0
    for r in rows:
        keys = r.keys()
        cs = r["cpu_s"] if "cpu_s" in keys else None
        pk = r["peak_mb"] if "peak_mb" in keys else None
        # measured use: CPU seconds of the whole tree (and cores on average over the run), peak memory
        use = (f" used {cs:7.0f} cpu-s ({cs / max(1.0, r['run_s'] or 0):4.2f} cores)" if cs is not None else " used       ? cpu-s            ") \
            + (f" peak {pk:>6} MB" if pk is not None else " peak      ? MB")
        print(f"{time.strftime('%m-%d %H:%M', time.localtime(r['t_end']))} wait {r['wait_s']:7.1f}s "
              f"run {r['run_s']:8.1f}s rc {r['rc']:>3} cpu {r['cpu']}{use} grp {str(r['grp'] or '')[:8]} {r['label']}")
    return 0


def cmd_width(a) -> int:
    print(os.environ.get("LOADQ_WIDTH", "1"))
    return 0


def cmd_reap(a) -> int:
    c = db()
    try:
        n = reap_now(c)
    finally:
        c.close()  # closed explicitly, never left to garbage collection (ResourceWarning, 2026-12-01)
    print(f"reaped {n} dead lease(s)")
    return 0


# ---------------------------------------------------------------- orphans
# A process tree is an orphan candidate when its root's parent is gone, the root is a worker-type
# program, and it is older than --min-age. Claude Code shells name their session's shell snapshot
# (snapshot-bash-<ms since epoch>-xxxx.sh); a snapshot created within 10 min after a still-running
# session process started means that session is alive. Measured 2026-11-16: background tasks of live
# sessions also have dead parents, so "parent gone" alone is NOT enough to call something an orphan.
WORKERS = {"python.exe", "pythonw.exe", "node.exe", "bash.exe", "sh.exe", "rscript.exe", "r.exe", "rterm.exe",
           "powershell.exe", "pwsh.exe", "cmd.exe", "nohup.exe", "uvicorn.exe", "java.exe", "deno.exe",
           "bun.exe", "timeout.exe", "tail.exe", "sleep.exe", "npm.exe", "npx.exe", "uv.exe",
           "py.exe", "git.exe"}  # py launcher and git roots too (d-5facef, consult round 13)
SNAP = re.compile(r"snapshot-bash-(\d{13})-")
# Background-task output paths carry the session id: .../Temp/claude/<project hash>/<session uuid>/tasks/...
TASKDIR = re.compile(r"[Tt]emp[/\\]claude[/\\][0-9a-f]+[/\\]([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})[/\\]")
QUEUED_RUN = re.compile(r"(?<![\w.-])loadq(?:\.py|\.exe)?[\"']?\s+run\b", re.I)  # a loadq runner (ticket or direct): never an orphan
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
TAG_MEMBERS = 40  # tree members whose birth tags are read
IDLE_S = 2 * 3600  # a session whose transcript has not been written for 2 h counts as idle/ended


_TINDEX: dict = {}


def transcript_dirs() -> dict:
    """{session id: {its records folder name, lower case}} from the same walk as transcript_mtimes."""
    if "dirs" not in _TINDEX:
        transcript_mtimes()
    return _TINDEX.get("dirs", {})


def project_folder_name(cwd: str) -> str:
    """The records folder Claude Code keeps for a working folder: every character that is not a letter or
    digit becomes '-' (checked 2026-11-18 on 11 of 11 running sessions that show their id; the drive
    letter's case varies, so compare lower case)."""
    return re.sub(r"[^A-Za-z0-9]", "-", cwd.rstrip("\\/")).lower()


def transcript_mtimes() -> dict:
    root = os.path.join(claude_dir(), "projects")
    # os.scandir gets each file's time from the directory listing itself; listdir + getmtime cost one extra
    # lookup per file (measured 2026-11-18, 6,591 transcripts: 2.4 s CPU before, 0.7 s now, same result)
    out, dirs = {}, {}
    if not os.path.isdir(root):
        return out
    with os.scandir(root) as it:
        for d in it:
            if not d.is_dir(follow_symlinks=False):
                continue
            try:
                with os.scandir(d.path) as it2:
                    for f in it2:
                        if f.name.endswith(".jsonl"):
                            out[f.name[:-6]] = max(out.get(f.name[:-6], 0), f.stat(follow_symlinks=False).st_mtime)
                            dirs.setdefault(f.name[:-6], set()).add(d.name.lower())
            except OSError:
                pass
    _TINDEX["dirs"] = dirs
    return out


# ---------------------------------------------------------------- who: which session starts all the programs
# Task Manager cannot show it: most of the machine's process starts live under a second (measured 2026-11-18:
# 24 starts/s, bash 619/min, git 209/min), each costing kernel time and a Defender scan. `who` lists every new
# process for N seconds from the kernel's process list (`proc_ids`, one call; no PowerShell, no WMI) and charges
# it to the Claude Code session or app process it descends from. It prints its own CPU cost; it starts no program.
# (2026-11-27: the older Toolhelp walk, `proc_snapshot`, had no caller left and was removed, debt d-5e15ae.)
_SPI_BUF = [None]
_SPI_DENIED = [None]  # proc_look's own buffer for processes it may not open


def proc_ids(holder: list | None = None) -> dict:
    """pid -> (creation time, parent pid, buffer offset of its name) in ONE kernel call
    (NtQuerySystemInformation, SystemProcessInformation), read with struct, not one ctypes call per process:
    measured 2026-11-18, the Toolhelp walk cost ~40 ms CPU per look, which made `who` use a third of a core.
    `holder` keeps the buffer (default _SPI_BUF, whose name offsets proc_name_at reads)."""
    import struct
    nt = ctypes.WinDLL("ntdll")
    if holder is None:
        holder = _SPI_BUF
    buf = holder[0]
    for _ in range(6):
        if buf is None:
            buf = ctypes.create_string_buffer(8 << 20)
        n = wintypes.ULONG()
        st = nt.NtQuerySystemInformation(5, buf, len(buf), ctypes.byref(n)) & 0xFFFFFFFF
        if st == 0:
            break
        if st != 0xC0000004:  # STATUS_INFO_LENGTH_MISMATCH: grow and try again
            raise OSError(st, "NtQuerySystemInformation")
        buf = ctypes.create_string_buffer(max(n.value, len(buf)) * 2)
    holder[0] = buf
    raw = memoryview(buf).cast("B")
    base = ctypes.addressof(buf)
    out, off = {}, 0
    while True:
        nxt, = struct.unpack_from("<I", raw, off)
        ct, = struct.unpack_from("<q", raw, off + 0x20)
        nlen, = struct.unpack_from("<H", raw, off + 0x38)
        nptr, = struct.unpack_from("<Q", raw, off + 0x40)
        pid, ppid = struct.unpack_from("<QQ", raw, off + 0x50)
        out[pid] = (ct, ppid, (nptr - base, nlen) if nptr else (0, 0))
        if not nxt:
            return out
        off += nxt


def proc_name_at(name_ref) -> str:
    o, ln = name_ref
    if not ln:
        return "system idle"
    return bytes(memoryview(_SPI_BUF[0]).cast("B")[o:o + ln]).decode("utf-16-le", "replace").lower()


def proc_cmdline(pid: int) -> str:
    """A process's command line without WMI (NtQueryInformationProcess, ProcessCommandLineInformation)."""
    h = k32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
    if not h:
        return ""
    try:
        buf = ctypes.create_string_buffer(65536)
        n = wintypes.ULONG()
        if ctypes.WinDLL("ntdll").NtQueryInformationProcess(h, 60, buf, len(buf), ctypes.byref(n)) != 0:
            return ""
        ln = ctypes.c_ushort.from_buffer(buf, 0).value
        ptr = ctypes.c_void_p.from_buffer(buf, 8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 4).value
        # an embedded NUL (Word's command line has one) becomes a space; WMI cut the line there instead
        return ctypes.wstring_at(ptr, ln // 2).replace("\x00", " ") if ptr else ""
    finally:
        k32.CloseHandle(h)


def proc_cwd(pid: int) -> str:
    """A process's current folder, read from its own memory (PEB -> process parameters), no WMI and no
    transcript scan (walking ~/.claude/projects cost 2.8 s CPU on 2026-11-18, 2,565 folders)."""
    import struct
    h = k32.OpenProcess(0x0400 | 0x0010, False, pid)  # QUERY_INFORMATION | VM_READ
    if not h:
        return ""
    try:
        pbi = ctypes.create_string_buffer(48)
        if ctypes.WinDLL("ntdll").NtQueryInformationProcess(h, 0, pbi, 48, None) != 0:
            return ""
        peb, = struct.unpack_from("<Q", pbi.raw, 8)
        got = ctypes.c_size_t()

        def rd(addr, n):
            buf = ctypes.create_string_buffer(n)
            if not k32.ReadProcessMemory(h, ctypes.c_void_p(addr), buf, n, ctypes.byref(got)):
                raise OSError("read")
            return buf.raw
        params, = struct.unpack_from("<Q", rd(peb + 0x20, 8))
        ln, _mx, _pad, ptr = struct.unpack_from("<HHIQ", rd(params + 0x38, 16))
        return rd(ptr, ln).decode("utf-16-le", "replace").rstrip("\\") if ptr and ln else ""
    except Exception:
        return ""
    finally:
        k32.CloseHandle(h)


OWNER_VARS = ("CLAUDE_PID", "CLAUDE_CODE_SESSION_ID", "LOADQ_LEASE")
MSYS_BASH = [os.path.join(os.environ.get(v, ""), "Git", "usr", "bin", "bash.exe") for v in ("ProgramFiles", "ProgramW6432")]
MSYS_NAMES = {"bash.exe", "sh.exe", "tail.exe", "sleep.exe", "nohup.exe", "timeout.exe", "cat.exe", "tee.exe"}
# Builtins only (no program start per process): each MSYS process's Windows pid and owner tags, one line each.
# 0.6 s for 86 processes, measured 2026-11-30; a version starting a subshell per process took 57 s.
# Each entry is announced (AT) before it is read, and the scan ends with END: opening one process's environ can
# kill the reading bash ("cmalloc would have returned NULL", 2026-11-30: any reader of /proc/106570/environ died,
# `wc` included), and the scan then stopped there with everything after it unread. msys_env restarts it, skipping
# the entries named as arguments.
MSYS_ENV_SCRIPT = r"""cd /proc || exit 1
skip=" $* "
for p in [0-9]*; do
  case "$skip" in *" $p "*) continue;; esac
  printf 'AT %s\n' "$p"
  read -r w < "$p/winpid" 2>/dev/null || continue
  mapfile -d '' -t e < "$p/environ" 2>/dev/null || continue
  o=""
  for v in "${e[@]}"; do case "$v" in CLAUDE_PID=*|CLAUDE_CODE_SESSION_ID=*|LOADQ_LEASE=*) o+="	$v";; esac; done
  [ -n "$o" ] && printf '%s%s\n' "$w" "$o"
done
echo END
"""
MSYS_SCAN_BUDGET_S = 20.0  # seconds for the whole MSYS scan in one look (d-7e1020)
MSYS_SCAN_RESTARTS = 8  # entries that kill the reader, skipped one by one; past this the scan is reported partial


def msys_env(exe: str | None = None, run=None, budget_s: float | None = None, clock=time.monotonic) -> dict[int, dict]:
    """Windows pid -> owner tags of every MSYS program (Git Bash's bash.exe, tail.exe, ...), read through the MSYS
    runtime's own /proc (d-eec6c2): Windows sees only 5 variables of an MSYS program, so proc_env finds no tag on
    a tree of MSYS programs alone and it fell back to the inferred rules. One hidden bash run, one more per entry
    that kills or hangs the reader (that entry is skipped, and traced; at most MSYS_SCAN_RESTARTS entries); {}
    without Git. run: for tests, skip list -> stdout (it may raise subprocess.TimeoutExpired with partial output).
    The whole scan stops at budget_s (MSYS_SCAN_BUDGET_S; d-7e1020: each env read costs 0.05-0.6 s, and 9 passes of
    up to 30 s each could hold a tick for minutes); what was read by then is kept and the cut is traced."""
    budget_s = MSYS_SCAN_BUDGET_S if budget_s is None else budget_s
    deadline = clock() + budget_s
    if run is None:
        if not IS_WIN and exe is None:
            return {}
        exe = exe or next((g for g in MSYS_BASH if os.path.isfile(g)), None)
        if not exe:
            return {}

        def run(skip: list[str]) -> str:
            # utf-8 with replacement: the locale codec (cp1252) raised on a tag byte it does not define, and that
            # error escaped every caller (consult round 9)
            return subprocess.run([exe, "--noprofile", "--norc", "-c", MSYS_ENV_SCRIPT, "bash", *skip],
                                  capture_output=True, text=True, encoding="utf-8", errors="replace",
                                  timeout=max(1.0, min(30.0, deadline - clock())),
                                  stdin=subprocess.DEVNULL,
                                  creationflags=0x08000000 if IS_WIN else 0).stdout  # CREATE_NO_WINDOW
    res: dict[int, dict] = {}
    skip: list[str] = []
    done = False
    hung = []
    over = False
    for n in range(MSYS_SCAN_RESTARTS + 1):
        if n and clock() >= deadline:
            over = True  # out of time: keep what was read, skip the rest of the restarts
            break
        try:
            out = run(skip)
        except subprocess.TimeoutExpired as e:
            # an entry that hangs the reader is skipped like one that kills it: what was read before it is kept
            # (consult round 9: the partial output was dropped and the scan not restarted)
            out = e.stdout or e.output or ""
            out = out.decode("utf-8", "replace") if isinstance(out, bytes) else out
            hung.append(n)
        except (OSError, subprocess.SubprocessError, ValueError) as e:
            trace("msys_scan", error=f"{type(e).__name__}: {str(e)[:120]}", skipped=skip or None, tagged=len(res))
            return res
        last = None
        for ln in out.splitlines():
            if ln == "END":
                done = True
            elif ln.startswith("AT "):
                last = ln[3:].strip()
            else:
                parts = ln.split("\t")
                if parts and parts[0].isdigit():
                    res[int(parts[0])] = dict(x.split("=", 1) for x in parts[1:] if "=" in x)
        if done or last is None or last in skip or n == MSYS_SCAN_RESTARTS:
            break  # the last pass adds no skip it would never re-scan past (consult round 9)
        skip.append(last)  # this entry killed or hung the reader: skip it and read the rest
    if clock() >= deadline and not done:
        over = True
    if skip or not done:
        trace("msys_scan", skipped=skip or None, partial=not done or None, hung=len(hung) or None, tagged=len(res),
              over_budget=over or None)
    return res


def env_reader(procs: list[dict], read=None, msys=None):
    """proc_env, with the MSYS tags as the fallback for an MSYS program that shows none (read once, and only if
    some tree needs it)."""
    read, msys = read or proc_env, msys or msys_env
    names = {p["pid"]: (p.get("name") or "").lower() for p in procs}
    cmds = {p["pid"]: (p.get("cmd") or "").lower() for p in procs}
    cache: dict = {}

    def env(pid: int) -> dict:
        e = read(pid)
        if e or not (names.get(pid) in MSYS_NAMES or "\\usr\\bin\\" in cmds.get(pid, "")):
            return e
        if "m" not in cache:
            cache["m"] = msys()
        return cache["m"].get(pid, {})
    return env


def proc_env(pid: int, names=OWNER_VARS) -> dict:
    """The named variables from a process's environment block, read from its own memory (PEB -> process
    parameters -> Environment, size at +0x3F0 on 64-bit Windows). Claude Code puts CLAUDE_PID (its own process)
    and CLAUDE_CODE_SESSION_ID into every command it starts, and children inherit them: ownership tagged at
    birth (d-997357). {} when the process cannot be read. MSYS programs (Git Bash's bash.exe, tail.exe) keep
    their environment inside the MSYS runtime and show Windows only 5 variables (checked 2026-11-27), so a tree
    of MSYS programs alone is untagged and keeps the inferred rules; the Windows programs they start are tagged."""
    import struct
    if not IS_WIN:
        return {}
    h = k32.OpenProcess(0x0400 | 0x0010, False, pid)  # QUERY_INFORMATION | VM_READ
    if not h:
        return {}
    try:
        pbi = ctypes.create_string_buffer(48)
        if ctypes.WinDLL("ntdll").NtQueryInformationProcess(h, 0, pbi, 48, None) != 0:
            return {}
        peb, = struct.unpack_from("<Q", pbi.raw, 8)
        got = ctypes.c_size_t()

        def rd(addr, n):
            buf = ctypes.create_string_buffer(n)
            if not k32.ReadProcessMemory(h, ctypes.c_void_p(addr), buf, n, ctypes.byref(got)):
                raise OSError("read")
            return buf.raw
        params, = struct.unpack_from("<Q", rd(peb + 0x20, 8))
        env_ptr, = struct.unpack_from("<Q", rd(params + 0x80, 8))
        size, = struct.unpack_from("<Q", rd(params + 0x3F0, 8))
        if not env_ptr or not 0 < size <= 1 << 20:
            return {}
        text = rd(env_ptr, size).decode("utf-16-le", "replace")
        want = {n.upper(): n for n in names}
        out = {}
        for item in text.split("\0"):
            k, sep, v = item.partition("=")
            if sep and k.upper() in want:
                out[want[k.upper()]] = v
        return out
    except Exception:
        return {}
    finally:
        k32.CloseHandle(h)


WHO_GAP_S = 0.25    # `who`: seconds between looks while a look is cheap
WHO_GAP_MAX_S = 2.0  # `who`: the slowest pace it falls back to on a very busy machine
WHO_BUDGET = 0.06   # `who`: share of one core it steers to (its report promises under 10%; starting it costs ~2% more)


def cmd_who(a) -> int:
    import collections
    if not IS_WIN:
        print("loadq who: Windows only")
        return 2
    cpu0, t0 = time.process_time(), time.time()
    dur = max(5.0, min(a.seconds, 300.0))
    try:  # below-normal: the look itself must never compete with the work it is looking at
        k32.SetPriorityClass(k32.GetCurrentProcess(), 0x4000)
    except Exception:
        pass
    known: dict = {}
    for pid, (ct, pp, nref) in proc_ids().items():
        known[pid] = (pp, proc_name_at(nref), ct)
    new: list[int] = []
    looks = 0
    gap = WHO_GAP_S
    while time.time() - t0 < dur:
        # most of these programs live 0.2-0.8 s; a slower look misses most (0.5 s saw a third). One look is one
        # kernel snapshot of every process and thread, ~12-20 ms CPU with ~620 processes (measured 2026-11-27,
        # 5.6-8.4% of a core at 0.25 s): on a busier machine the same pace passed the 10% budget (d-11a1f2), so
        # the gap grows while this command's whole measured share is above WHO_BUDGET and shrinks back after.
        # The gap also follows the cost of the last look itself (cost / budget), so a machine where one look costs
        # 50-60 ms is paced at once instead of after several looks over budget (QA 2026-12-17 measured 10.0%).
        time.sleep(gap)
        looks += 1
        c_look = time.process_time()
        for pid, (ct, pp, nref) in proc_ids().items():
            old = known.get(pid)
            if old is None or old[2] != ct:  # a new process, or a reused process number
                known[pid] = (pp, proc_name_at(nref), ct)
                new.append(pid)
        paced = (time.process_time() - c_look) / WHO_BUDGET
        share = (time.process_time() - cpu0) / max(0.001, time.time() - t0)
        gap = min(WHO_GAP_MAX_S, gap * 1.3) if share > WHO_BUDGET else max(WHO_GAP_S, gap / 1.15)
        gap = min(WHO_GAP_MAX_S, max(gap, paced))
    starters: dict = {}

    def starter(pid):
        for _ in range(40):
            if pid not in known:
                return "parent gone"
            pp, _n = known[pid][0], known[pid][1]
            if pp in known and known[pp][1] == "claude.exe":
                if pp not in starters:
                    cl = proc_cmdline(pp)
                    m = re.search(r"--resume[= ]([0-9a-f-]{36})", cl)
                    sid = m.group(1)[:8] if m else ""
                    if "--type=" in cl or "AnthropicClaude" in cl:
                        starters[pp] = "Claude desktop app"
                    else:
                        folder = os.path.basename(proc_cwd(pp)) or "?"
                        starters[pp] = f"session in {folder}" + (f" ({sid})" if sid else f" (pid {pp})")
                return starters[pp]
            if pp in known and known[pp][1] in ("svchost.exe", "services.exe", "explorer.exe", "wininit.exe"):
                return f"{known[pp][1]} > {_n}"
            pid = pp
        return "deep tree"

    by = collections.defaultdict(collections.Counter)
    for pid in new:
        by[starter(pid)][known[pid][1]] += 1
    print(f"{len(new)} programs started in {dur:.0f} s ({len(new) / dur * 60:.0f} per minute), by who started them:")
    for who_, cnt in sorted(by.items(), key=lambda kv: -sum(kv[1].values()))[:a.top]:
        tot = sum(cnt.values())
        print(f"  {tot / dur * 60:6.0f}/min  {who_[:60]:60}  " + ", ".join(f"{n} {k}" for k, n in cnt.most_common(4)))
    cost = time.process_time() - cpu0
    print(f"(this look used {cost:.2f} s CPU over {time.time() - t0:.0f} s = {cost / (time.time() - t0) * 100:.1f}% "
          f"of one core, {looks} looks, last gap {gap:.2f} s; it started no program)")
    trace("who", seconds=dur, starts=len(new), cpu_s=round(cost, 2), gap_s=round(gap, 2),
          looks=looks, top={k[:40]: sum(v.values()) for k, v in sorted(by.items(), key=lambda kv: -sum(kv[1].values()))[:8]})
    return 0


# ---------------------------------------------------------------- reading the trace
def trace_files(since: float = 0.0) -> list[str]:
    """trace.jsonl and the rotated files in trace-archive/ that may hold events at or after `since`, oldest first.
    A file moves to the archive when it passes 20 MB (every 7 h to 3 days, measured 19-27 Nov), so a look back
    over a day can span several files; readers that used trace.jsonl alone undercounted after each rotation and
    `loadq trace` lost a ticket's earlier events (d-cfb817). An archived file's last write is its rotation time."""
    out = []
    d = os.path.join(home(), "trace-archive")
    try:
        listed = set(os.listdir(d))
    except OSError:
        listed = set()
    # a compressed file reads the same; while both exist (the moment between writing the .gz and removing the
    # original) the original is read, never both
    names = sorted(f for f in listed if f.startswith("trace-") and
                   (f.endswith(".jsonl") or (f.endswith(".jsonl.gz") and f[:-3] not in listed)))
    for f in names:
        p = os.path.join(d, f)
        try:
            if os.path.getmtime(p) >= since:
                out.append(p)
        except OSError:
            pass
    out.append(os.path.join(home(), "trace.jsonl"))
    return out


def _plain_size(p: str) -> int:
    """Bytes of the text in p; for a .gz, the size its trailer records (exact below 4 GB; rotated files are 20 MB)."""
    if not p.endswith(".gz"):
        return os.path.getsize(p)
    with open(p, "rb") as fh:
        fh.seek(-4, 2)
        return int.from_bytes(fh.read(4), "little")


def read_small(p: str) -> str:
    """A small text file's content, the file closed; '' when it cannot be read."""
    try:
        with open(p, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return ""


def _open_plain(p: str):
    if p.endswith(".gz"):
        import gzip
        return gzip.open(p, "rb")
    return open(p, "rb")


def iter_trace(since: float = 0.0, max_bytes: int | None = 8 << 20, needle: str | None = None,
               info: dict | None = None) -> Iterator[dict]:
    """Events at or after `since`, oldest first, from the newest `max_bytes` of trace.jsonl and the archive (None:
    no limit). `needle` is a plain-text pre-filter applied before a line is parsed. `info`, if given, receives
    whether the byte limit cut older events off (`cut`)."""
    plan = []  # (path, offset) newest first until the budget is spent
    budget = max_bytes
    for p in reversed(trace_files(since)):
        try:
            size = _plain_size(p)
        except OSError:
            continue
        if budget is None:
            plan.append((p, 0))
            continue
        if budget <= 0:
            if info is not None:
                info["cut"] = True
            break
        off = max(0, size - budget)
        plan.append((p, off))
        budget -= size - off
        if off and info is not None:
            info["cut"] = True
    nb = needle.encode() if needle else None
    for p, off in reversed(plan):
        try:
            fh = _open_plain(p)
        except OSError:
            continue
        with fh:
            if off:
                fh.seek(off - 1)
                if fh.read(1) != b"\n":
                    fh.readline()  # the first line may be cut
            for ln in fh:
                if not ln.strip() or (nb and nb not in ln):
                    continue
                try:
                    e = json.loads(ln)
                except ValueError:
                    continue
                if isinstance(e, dict) and e.get("t", 0) >= since:
                    yield e


def read_trace(since: float = 0.0, max_bytes: int | None = 8 << 20, needle: str | None = None) -> list[dict]:
    """iter_trace as a list (at most max_bytes read, so a look never parses a huge file)."""
    return list(iter_trace(since, max_bytes, needle))


def reasks(events: list[dict], ticket: str) -> int:
    """How many times a ticket was asked about AGAIN after its result had been handed back: `wait` calls that
    started after the first answer other than "still queued/running" (3). Waits that were already running when
    the command finished each get the result at that same moment; they are parallel waits, not a loop (2026-11-27:
    three waits begun 23:52-23:53 all answered 0 at 23:59:16 were flagged as a polling loop, d-753df1)."""
    a0 = min((e for e in events if e.get("ev") == "waited" and e.get("ticket") == ticket
              and e.get("rc") not in (3, None)), key=lambda e: e["t"], default=None)
    if a0 is None:
        return 0
    waits = [e for e in events if e.get("ev") == "wait" and e.get("ticket") == ticket]
    # the call that got the first answer is not a re-ask: its own `wait` (same process when pids are recorded)
    own = max((w for w in waits if w["t"] <= a0["t"] and (a0.get("pid") is None or w.get("pid") == a0["pid"])),
              key=lambda w: w["t"], default=None)
    return sum(1 for w in waits if w["t"] >= a0["t"] and w is not own)


def find_spins(events: list[dict], now: float, window_s: float = 600, max_calls: int = 20) -> list[dict]:
    """Polling loops around `wait`: the same ticket asked about more than max_calls times in the window (the
    advice is one 110-second wait per shell call, i.e. at most ~6 in 10 min), or asked again 3+ times after
    its result was already handed back (a loop that does not stop on the command's own exit code)."""
    calls: dict = {}
    mine: dict = {}
    for e in events:
        if e.get("t", 0) < now - window_s or not e.get("ticket"):
            continue
        k = e["ticket"]
        mine.setdefault(k, []).append(e)
        if e["ev"] == "wait":
            calls.setdefault(k, []).append(e)
    out = []
    for k, cs in calls.items():
        again = reasks(mine[k], k)
        if len(cs) > max_calls or again >= 3:
            out.append({"ticket": k, "calls": len(cs), "after_result": again,
                        "ses": cs[-1].get("ses"), "ppid": cs[-1].get("ppid"),
                        "per_min": round(len(cs) / (window_s / 60), 1)})
    return sorted(out, key=lambda s: -s["calls"])


def cmd_trace(a) -> int:
    now = time.time()
    since = now - a.since * 60
    ev = read_trace(since, needle=a.ticket or a.session or a.lease)
    if a.spin:
        sp = find_spins(read_trace(now - 600), now)
        for s_ in sp:
            print(f"SPIN ticket {s_['ticket']}: {s_['calls']} wait calls in 10 min ({s_['per_min']}/min), "
                  f"{s_['after_result']} after its result was given; session {str(s_['ses'])[:8]}, caller pid {s_['ppid']}")
        if not sp:
            print("no polling loops in the last 10 min")
        return 1 if sp else 0
    if a.ticket:  # a ticket's own events, plus every event of the queue entry (lease) it ran as
        leases = {e["lease"] for e in ev if e.get("ticket") == a.ticket and e.get("lease")}
        allev = read_trace(since)
        ev = [e for e in allev if e.get("ticket") == a.ticket or e.get("lease") in leases]
    if a.session:
        mine = [e for e in ev if str(e.get("ses") or "").startswith(a.session)]
        leases = {e["lease"] for e in mine if e.get("lease")}
        ev = [e for e in read_trace(since) if str(e.get("ses") or "").startswith(a.session) or e.get("lease") in leases]
    if a.lease:
        ev = [e for e in ev if e.get("lease") == a.lease or e.get("by") == a.lease]
    if a.ev:
        ev = [e for e in ev if e["ev"] in a.ev.split(",")]
    ev = ev[-a.last:]
    if a.json:
        for e in ev:
            print(json.dumps(e))
        return 0
    skip = {"t", "ev", "pid", "ses", "ppid", "sub"}
    for e in ev:
        rest = " ".join(f"{k}={v}" for k, v in e.items() if k not in skip)
        print(f"{time.strftime('%H:%M:%S', time.localtime(e['t']))} {e['ev']:8} {str(e.get('ses') or '-')[:8]:8} "
              f"pid {e.get('pid')}  {rest[:400]}")
    if not ev:
        print("(no events match)")
    return 0


SCAN_COST: dict = {}


def proc_cpu_s(handle) -> float | None:
    """CPU seconds (user + kernel) a process used, from its handle (valid after it exits)."""
    f = [wintypes.FILETIME() for _ in range(4)]
    if not k32.GetProcessTimes(wintypes.HANDLE(handle), *[ctypes.byref(x) for x in f]):
        return None
    return round(sum((x.dwHighDateTime << 32 | x.dwLowDateTime) for x in f[2:]) / 1e7, 2)


def native_procs(cmds: bool = True) -> list[dict]:
    """Every process with parent, start time, private memory, CPU seconds and command line, read from the kernel
    directly: one NtQuerySystemInformation call plus one command-line query per process. No PowerShell and no
    WMI: on 2026-11-18 the PowerShell/WMI scan took over 100 s on the loaded machine, every 15 minutes, and
    most of its cost ran inside the WMI service, invisible to any per-process view. cmds=False skips the
    command lines (`status` reads them only for the few trees it shows)."""
    import struct
    proc_ids()  # fills _SPI_BUF
    raw = memoryview(_SPI_BUF[0]).cast("B")
    base = ctypes.addressof(_SPI_BUF[0])
    out, off = [], 0
    while True:
        nxt, = struct.unpack_from("<I", raw, off)
        ct, ut, kt = struct.unpack_from("<qqq", raw, off + 0x20)
        nlen, = struct.unpack_from("<H", raw, off + 0x38)
        nptr, = struct.unpack_from("<Q", raw, off + 0x40)
        pid, ppid = struct.unpack_from("<QQ", raw, off + 0x50)
        pagefile, = struct.unpack_from("<Q", raw, off + 0xB8)
        name = (bytes(raw[nptr - base:nptr - base + nlen]).decode("utf-16-le", "replace") if nptr and nlen
                else "System Idle Process")
        out.append({"pid": pid, "ppid": ppid, "name": name,
                    "ctime": max(0.0, (ct - 116444736000000000) / 1e7) if ct else 0.0,
                    "priv": pagefile, "cpu": (ut + kt) / 1e7, "cmd": ""})
        if not nxt:
            break
        off += nxt
    for p in out:  # after the walk: the buffer is not touched again while it is read
        if cmds and p["pid"] > 4:
            p["cmd"] = proc_cmdline(p["pid"])
    return out


def list_procs() -> list[dict]:
    if IS_WIN:
        try:
            t0, c0 = time.time(), time.process_time()
            procs = native_procs()
            if len(procs) >= 20:
                SCAN_COST.update(wall_s=round(time.time() - t0, 2), ps_cpu_s=None, how="native",
                                 self_cpu_s=round(time.process_time() - c0, 2))
                return procs
        except Exception as e:  # fall back to the PowerShell scan, and say so in the trace
            trace("scan_fallback", error=f"{type(e).__name__}: {e}"[:200])
    return list_procs_ps()


def list_procs_ps() -> list[dict]:
    # One tab-separated line per process: ConvertTo-Json on ~1,300 objects was the slow part under load.
    ps = ("$OutputEncoding=[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
          "foreach ($p in Get-CimInstance Win32_Process -Property ProcessId,ParentProcessId,Name,CreationDate,"
          "CommandLine,WorkingSetSize,PageFileUsage,KernelModeTime,UserModeTime) { $c = if ($p.CreationDate) { "
          "([DateTimeOffset]$p.CreationDate).ToUnixTimeMilliseconds() } else { 0 }; "
          "\"$($p.ProcessId)`t$($p.ParentProcessId)`t$($p.Name)`t$c`t$($p.PageFileUsage)`t"
          "$([uint64]$p.KernelModeTime + [uint64]$p.UserModeTime)`t\" + "
          "(\"$($p.CommandLine)\" -replace '[\t\r\n]',' ') }")
    # stdin=DEVNULL so PowerShell never waits on an inherited stdin under Task Scheduler.
    t0 = time.time()
    p = subprocess.Popen(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                         stdin=subprocess.DEVNULL, creationflags=0x08000000 | 0x00004000)  # NO_WINDOW | BELOW_NORMAL
    try:
        out, err = p.communicate(timeout=240)
    except subprocess.TimeoutExpired:
        p.kill()
        out, err = p.communicate()
    # its own cost, for the trace (the WMI service's share runs in another process and is not counted)
    SCAN_COST.update(wall_s=round(time.time() - t0, 2), ps_cpu_s=proc_cpu_s(int(p._handle)) if IS_WIN else None)
    r = subprocess.CompletedProcess(p.args, p.returncode, out, err)
    procs = []
    for line in out.splitlines():
        f = line.split("\t", 6)
        if len(f) == 7 and f[0].isdigit():
            procs.append({"pid": int(f[0]), "ppid": int(f[1] or 0), "name": f[2], "ctime": int(f[3] or 0) / 1000,
                          "priv": int(f[4] or 0) * 1024, "cpu": int(f[5] or 0) / 1e7, "cmd": f[6]})
    if r.returncode != 0 or len(procs) < 20:  # a machine always has more; empty = the scan failed
        raise RuntimeError(f"process scan failed (exit {r.returncode}, {len(procs)} rows): {(r.stderr or '')[-200:]}")
    return procs


# ---------------------------------------------------------------- safe stopping
# Never `taskkill /T`: it walks recorded parent numbers, and Windows reuses process numbers. A program whose
# parent died long ago (the desktop app's own parent is gone, measured 2026-11-17) is then "a child" of
# whatever new process got that number, and a tree kill of that new process kills it too. Every stop here
# lists the tree itself, keeps only children started after their parent, and stops each listed pid alone.
def safe_tree(procs: list[dict], root_pid: int) -> list[dict]:
    by = {p["pid"]: p for p in procs}
    root = by.get(root_pid)
    if not root or not root.get("ctime"):
        return []  # without a creation time, ancestry cannot be checked
    kids: dict[int, list[dict]] = {}
    for p in procs:
        kids.setdefault(p["ppid"], []).append(p)
    out, todo, seen = [], [root], {root_pid}
    while todo:
        q = todo.pop()
        out.append(q)
        for k in kids.get(q["pid"], []):
            if k["pid"] not in seen and k["pid"] not in (0, 4) and k["ctime"] >= q["ctime"]:
                seen.add(k["pid"])
                todo.append(k)
    return out


def stop_procs(members: list[dict]) -> int:
    """Stop listed processes, each only if it is still the process the listing saw (creation time
    checked through the same handle that stops it)."""
    return sum(terminate_if(m["pid"], int(round(m["ctime"] * 1e7)) + FILETIME_UNIX0, tol=20000)
               for m in members if m.get("ctime"))


def stop_tree(root_pid: int, procs: list[dict] | None = None) -> int:
    """Stop a process and its real descendants (children last-started first). Returns how many stopped."""
    members = safe_tree(procs if procs is not None else list_procs(), root_pid)
    return stop_procs(sorted(members, key=lambda m: -m["ctime"]))


# ---------------------------------------------------------------- hog watch
# Every 15-min orphan run also samples every process tree, queued or not, and records which ones keep
# using CPU or memory. A "hog" is a tree that has stayed above hog_cores or hog_mb for longer than
# hog_min (owner, 2026-11-17: "keep track of processes overtaking the system for hours").
# A tree = a process and its descendants, cut at Claude sessions, the desktop app and Windows itself,
# so a session's tool calls, its MCP servers and the session process each count separately.
BOUNDARY = {"claude.exe", "explorer.exe", "services.exe", "svchost.exe", "wininit.exe", "winlogon.exe",
            "smss.exe", "csrss.exe", "system", "docker desktop.exe", "com.docker.backend.exe", "taskeng.exe"}


def tree_units(procs: list[dict]) -> dict:
    by = {p["pid"]: p for p in procs}
    root_cache: dict[int, dict] = {}

    def root_of(p):
        chain, q = [], p
        while True:
            if q["pid"] in root_cache:
                r = root_cache[q["pid"]]
                break
            chain.append(q)
            par = by.get(q["ppid"])
            if (not par or par["pid"] in (0, 4) or par["pid"] == q["pid"] or par["ctime"] > q["ctime"]
                    or par["name"].lower() in BOUNDARY or len(chain) > 64):
                r = q
                break
            q = par
        for x in chain:
            root_cache[x["pid"]] = r
        return r

    units: dict[str, dict] = {}
    for p in procs:
        if p["pid"] in (0, 4):
            continue
        r = root_of(p)
        key = f"{r['pid']}:{int(r['ctime'])}"
        units.setdefault(key, {"root": r, "members": []})["members"].append(p)
    return units


def unit_kind(u: dict) -> str:
    r = u["root"]
    n = r["name"].lower()
    if is_session(r):
        return "session"
    if n.startswith("vmmem"):
        return "vm"
    if any("loadq.py" in (m.get("cmd") or "") and " run " in (m.get("cmd") or "") for m in u["members"]):
        return "queued"
    return "tool" if n in WORKERS else "app"


def watch_sample(procs: list[dict], now: float, prev: dict, clock: list | None = None) -> tuple[list[dict], dict]:
    """One sample: CPU cores each tree used since the previous sample, and its private memory now. A tree's
    age is awake time when `clock` is given (d-2f7f0e)."""
    dt = max(1.0, now - prev.get("t", now - 900))  # wall span: which processes started inside it
    aw = awake()
    rate_dt = max(1.0, aw - prev["a"]) if prev.get("a") is not None and aw > prev["a"] else dt
    cpu_prev = prev.get("cpu", {})
    cpu_now = {}
    rows = []
    for key, u in tree_units(procs).items():
        used = 0.0
        for m in u["members"]:
            k = f"{m['pid']}:{int(m['ctime'])}"
            cpu_now[k] = m.get("cpu") or 0
            if k in cpu_prev:
                used += max(0.0, cpu_now[k] - cpu_prev[k])
            elif m["ctime"] >= now - dt:
                used += cpu_now[k]  # started inside this interval: all its CPU belongs here
        mem = round(sum(m.get("priv") or 0 for m in u["members"]) / 2**20)
        cores = round(used / rate_dt, 2) if cpu_prev else None  # first sample: no interval to measure
        if (cores or 0) < 0.1 and mem < 300:
            continue
        uu = {mm.group(1) for m in u["members"] for mm in [TASKDIR.search(m.get("cmd") or "")] if mm}
        r = u["root"]
        rows.append({"key": key, "name": r["name"], "kind": unit_kind(u), "age_h": round(awake_age(r["ctime"], now, aw, clock) / 3600, 1),
                     "procs": len(u["members"]), "mem_mb": mem, "cores": cores,
                     "session": sorted(uu)[0] if uu else None, "cmd": (r.get("cmd") or "")[:160]})
    return rows, {"t": now, "a": aw, "cpu": cpu_now}


def jsonl(fh) -> list[dict]:
    """Lines of a JSON-lines file; a torn or foreign line is skipped, never fatal."""
    out = []
    for line in fh:
        try:
            x = json.loads(line)
            if isinstance(x, dict) and "t" in x:
                out.append(x)
        except ValueError:
            pass
    return out


def find_hogs(samples: list[dict], cfg: dict) -> list[dict]:
    """Trees above hog_cores or hog_mb in every sample of an unbroken stretch at least hog_min long.
    samples: [{"t": ..., "units": [...]}] oldest first. A tree missing from a sample, or below both
    thresholds in it, breaks its stretch."""
    runs: dict[str, dict] = {}
    done: list[dict] = []
    prev_t, prev_a = None, None
    for s in samples:
        # awake time between samples when both recorded it (d-2f7f0e): standby neither adds hours to a stretch
        # nor counts as a gap in the sampling; an older sample has wall time only
        a = s.get("a")
        if a is not None and prev_a is not None and a >= prev_a:
            step = a - prev_a
        else:
            step = s["t"] - prev_t if prev_t is not None else 0
        for u in s["units"]:
            hot = (u.get("cores") or 0) >= cfg["hog_cores"] or u["mem_mb"] >= cfg["hog_mb"]
            if not hot:
                continue
            r = runs.get(u["key"])
            gap = prev_t is not None and step > cfg["hog_gap_min"] * 60
            if r is None or r["t_last"] != prev_t or gap:  # not hot just before, or no sample for a while
                if r is not None:
                    done.append(r)
                r = runs[u["key"]] = {"t_first": s["t"], "n": 0, "cores": [], "mem": [], "span": 0.0}
            elif r["n"]:
                r["span"] += step
            r["t_last"] = s["t"]; r["n"] += 1; r["u"] = u
            r["cores"].append(u.get("cores") or 0); r["mem"].append(u["mem_mb"])
        prev_t, prev_a = s["t"], a
    last_t = samples[-1]["t"] if samples else 0
    out = []
    for r in done + list(runs.values()):
        span = r["span"]
        if span >= cfg["hog_min"] * 60 and r["n"] >= 3:
            u = r["u"]
            out.append({**u, "hours": round(span / 3600, 1), "avg_cores": round(sum(r["cores"]) / len(r["cores"]), 2),
                        "max_mem_mb": max(r["mem"]), "now": r["t_last"] == last_t})
    return sorted(out, key=lambda h: (not h["now"], -h["hours"]))


def watch_path(t: float) -> str:
    return os.path.join(home(), "watch", time.strftime("%Y-%m-%d", time.localtime(t)) + ".jsonl")


def load_samples(now: float, hours: float) -> list[dict]:
    out = []
    for d in range(int(hours // 24) + 2):
        p = watch_path(now - d * 86400)
        if os.path.exists(p):
            with open(p, encoding="utf-8") as fh:
                for line in fh:
                    try:
                        s = json.loads(line)
                    except ValueError:
                        continue
                    if s["t"] >= now - hours * 3600:
                        out.append(s)
    out.sort(key=lambda s: s["t"])
    return out


def record_watch(procs: list[dict], now: float) -> list[dict]:
    sp = os.path.join(home(), "watch_state.json")
    try:
        with open(sp, encoding="utf-8") as fh:
            prev = json.load(fh)
    except Exception:
        prev = {}
    rows, state = watch_sample(procs, now, prev, clock_pairs(prev))
    if state.get("a") is not None:  # the wall->awake map for awake ages (d-2f7f0e), one pair per sample
        state["clock"] = [p for p in prev.get("clock") or [] if now - p[0] <= CLOCK_KEEP_S] + [[now, state["a"]]]
    if prev.get("t") is not None:  # how long since the previous sample, in awake time when both have it
        pa, na = prev.get("a"), state.get("a")
        state["prev_gap"] = ((na - pa) if na >= pa else None) if (pa is not None and na is not None) else now - prev["t"]
    os.makedirs(os.path.dirname(watch_path(now)), exist_ok=True)
    with open(watch_path(now), "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"t": now, "a": state.get("a"), "units": rows}) + "\n")
    tmp = sp + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh)
    replace_retry(tmp, sp)
    return rows


def cmd_hogs(a) -> int:
    cfg = config()
    hogs = find_hogs(load_samples(time.time(), a.hours), cfg)
    print(f"Process trees above {cfg['hog_cores']} cores or {cfg['hog_mb']} MB for over {cfg['hog_min']} min "
          f"(last {a.hours:g} h, sampled every 15 min):")
    for h in hogs:
        if a.all or h["kind"] not in ("session", "app"):
            print(f"  {'NOW ' if h['now'] else 'past'} {h['kind']:7} {h['hours']:5}h  {h['avg_cores']:5} cores  "
                  f"{h['max_mem_mb']:6} MB  {h['name']} pid {h['key'].split(':')[0]}  {h['cmd'][:90]}")
    ses = [h for h in hogs if h["now"] and h["kind"] == "session"]
    if ses and not a.all:
        print(f"  (+ {len(ses)} Claude sessions over {cfg['hog_mb']} MB for over {cfg['hog_min']} min, "
              f"{sum(h['max_mem_mb'] for h in ses)} MB; --all lists them and desktop apps)")
    if not hogs:
        print("  none")
    return 0


def is_session(p: dict) -> bool:
    c = p.get("cmd") or ""
    return p["name"].lower() == "claude.exe" and "--type=" not in c and "AnthropicClaude" not in c


def classify(procs: list[dict], now: float, min_age_s: float, tmt=None, tdir=None, clock=None, env=None,
             leases=None) -> list[dict]:
    """`tmt`: transcript times as a dict, or a function returning that dict, called only if some tree
    actually needs it (walking ~/.claude/projects costs ~2.8 s CPU; most ticks need none of it).
    `tdir`: {session id: {records folder names}} (or a function), to narrow which id-less sessions could
    own a tree. "session gone" is proof enough to stop a tree (owner, 2026-11-18): a session can only have
    started a tree if its own process was already running when the tree started, so a tree older than
    every session that could own it was left behind (a resumed conversation runs in a new process, which
    does not inherit the old one's background tasks). `clock`: (wall, awake) pairs (clock_pairs()); ages and
    quiet times are then awake time, while "was it running when the tree started" compares wall instants.
    `env`: pid -> {CLAUDE_PID, CLAUDE_CODE_SESSION_ID, LOADQ_LEASE} (proc_env), the owner tagged at birth
    (d-997357): a tagged tree belongs to the session process it names while that process runs, and was left
    behind once it has ended. `leases`: lease ids in the queue now. A tree holding a claude.exe is never a
    candidate: stopping it would end a session."""
    cache: dict = {}
    aw_now = awake()

    def tmt_get() -> dict:
        if "v" not in cache:
            cache["v"] = tmt() if callable(tmt) else tmt
        return cache["v"]
    by = {p["pid"]: p for p in procs}
    kids: dict[int, list[dict]] = {}
    for p in procs:
        kids.setdefault(p["ppid"], []).append(p)
    sessions = [p["ctime"] for p in procs if is_session(p)]
    sess_procs = [p for p in procs if is_session(p)]

    def cwd_of(q):
        key = ("cwd", q["pid"])
        if key not in cache:
            cache[key] = proc_cwd(q["pid"]) if IS_WIN else None
        return cache[key]

    def tdir_get() -> dict:
        if "tdir" not in cache:
            cache["tdir"] = (tdir() if callable(tdir) else tdir) or {}
        return cache["tdir"]

    def any_older(cands, root_ct) -> bool:
        """True if some candidate session was already running when the tree started (it could own it)."""
        return any(q["ctime"] <= root_ct + 1 for q in cands)
    sess_ids = [set(UUID.findall(p.get("cmd") or "")) for p in procs if is_session(p)]
    live_ids = set().union(*sess_ids) if sess_ids else set()

    def sess_cwds() -> list[str]:
        """Working folders of the running sessions, read only when a tree needs attributing."""
        if "cwds" not in cache:
            cache["cwds"] = [c.rstrip("\\/").lower() for q in sess_procs for c in [cwd_of(q)] if c]
        return cache["cwds"]

    def parent(p):
        q = by.get(p["ppid"])
        return q if q and q["ctime"] <= p["ctime"] and q["pid"] != p["pid"] else None

    def tree(p, seen):
        out = [p]
        for k in kids.get(p["pid"], []):
            if k["pid"] not in seen and k["ctime"] >= p["ctime"]:
                seen.add(k["pid"])
                out += tree(k, seen)
        return out

    res = []
    for p in procs:
        if parent(p) is not None or p["name"].lower() not in WORKERS or p["pid"] in (0, 4):
            continue
        age = awake_age(p["ctime"], now, aw_now, clock)  # awake time (d-2f7f0e): standby does not age a tree
        if age < min_age_s:
            continue
        members = tree(p, {p["pid"]})
        # tags of up to TAG_MEMBERS members (d-5facef: a tag held only past the 10th member was missed); a proc_env
        # read is ~0.4 ms, so a 40-member tree costs ~16 ms
        tags = [e for q in members[:TAG_MEMBERS] for e in [env(q["pid"]) if callable(env) else {}] if e]
        tag_pids = {int(e["CLAUDE_PID"]) for e in tags if str(e.get("CLAUDE_PID", "")).isdigit()}
        tag_ids = {e["CLAUDE_CODE_SESSION_ID"] for e in tags if e.get("CLAUDE_CODE_SESSION_ID")}
        tag_lease = next((e["LOADQ_LEASE"] for e in tags if e.get("LOADQ_LEASE")), None)
        marks = [int(m.group(1)) / 1000 for q in members for m in [SNAP.search(q.get("cmd") or "")] if m]
        uuids = {m.group(1) for q in members for m in [TASKDIR.search(q.get("cmd") or "")] if m}
        # A session also marks a tree through the folder it runs in: its scratchpad and task folders hold its
        # id (2026-11-19 04:17: a bash in session 0c2bec5f's scratchpad, cwd only, was stopped as "session
        # gone" while that session was working). Read the working folder of the first members for the id.
        cwds = [c for q in members[:10] for c in [cwd_of(q)] if c]
        uuids |= {m.group(1) for c in cwds for m in [TASKDIR.search(c.rstrip("\\/") + "\\")] if m}
        older_any = any_older(sess_procs, p["ctime"])
        how = "inferred"
        if any(q["name"].lower() == "claude.exe" for q in members):
            owner = "holds a session"  # never stopped: a session (or `claude -p`) runs inside this tree
        elif any(QUEUED_RUN.search(q.get("cmd") or "") for q in members) or (tag_lease and leases is not None
                                                                              and tag_lease in leases):
            # a loadq ticket runner is detached on purpose and stopped by its own time limit (2026-11-18:
            # three waiting runners were listed as orphans; one carried a session task-folder path)
            owner = "queued run"
        elif tag_pids or tag_ids:
            # tagged at birth: the session process named in the environment, if it still runs and was already
            # running when the tree started (a reused process number is a different process), owns the tree
            how = "tag"
            mine = [by[x] for x in tag_pids if x in by and is_session(by[x]) and by[x]["ctime"] <= p["ctime"] + 1]
            if mine or (tag_ids & live_ids):
                owner = "session alive"
            elif tag_pids:
                owner = "session gone"
            else:  # an id with no process number: only a running session showing no id could still be it
                owner = "probably gone" if any_older([q for q in sess_procs if not UUID.search(q.get("cmd") or "")],
                                                     p["ctime"]) else "session gone"
        elif marks and any(s - 5 <= t <= s + 600 for t in marks for s in sessions):
            owner = "session alive"
        elif uuids and tmt is not None:
            # "Ended" needs positive proof (consult r2, Sol #12: a long job in a session quiet for 2 h is
            # not an orphan). Session processes carry their id (`--resume=<id>`), so: a running session
            # with this id -> alive, however quiet; none, and its transcript quiet for 2 h -> ended. If
            # some running session shows no id, it could be this one -> "probably ended", never killed.
            # a transcript the walk did not find is not proof of quiet: an unreadable project folder, or a
            # transcript not written yet, read as mtime 0 = quiet for decades (consult round 7). The walk runs
            # only when no running session carries the id.
            seen = None if uuids & live_ids else [m for m in (tmt_get().get(u) for u in uuids) if m is not None]
            if seen is None:
                owner = "session alive"
            elif not seen:
                owner = "probably gone"
            elif awake_age(max(seen), now, aw_now, clock) < IDLE_S:
                owner = "session alive"
            else:
                # Could an id-less running session own it? Only one working in the folder this id's records
                # live in (any id-less session if that folder is unknown), and only if it was already running
                # when the tree started.
                folders = {f for u in uuids for f in tdir_get().get(u, ())}
                cands = [q for q in sess_procs if not UUID.search(q.get("cmd") or "")
                         and (not folders or not cwd_of(q) or project_folder_name(cwd_of(q)) in folders)]
                owner = "probably gone" if any_older(cands, p["ctime"]) else "session gone"
        elif marks:
            # A shell snapshot mark not near any running session's start is not proof: live sessions carry
            # marks made hours after they started (measured 2026-11-19: 4 of 42 live trees, up to 14.6 h).
            # Proof is only that no session at all was running when the tree started.
            owner = "probably gone" if older_any else "session gone"
        else:
            # Attribute by working folder (d-de20e5): a tree whose folder is, or lies inside, a running
            # session's folder belongs to a live session; otherwise no running session works there.
            cwd = proc_cwd(p["pid"]) if IS_WIN else None
            folder = (cwd or "").rstrip("\\/").lower()
            # A session at the projects root or home folder (6 of 36 on 2026-11-18) would claim every project
            # beneath it: for those only the same folder counts.
            broad = {os.path.expanduser("~").rstrip("\\/").lower(), projects_root().lower()} - {""}
            if folder and any(folder == s or (s not in broad and folder.startswith(s + "\\")) for s in sess_cwds()):
                owner = "session alive"
            elif folder:
                # A folder is not proof of ownership: a session can start work in any folder (`cd` to a temp
                # or scratch folder; 2026-11-19 04:17). Proof is only that no session at all was running then.
                owner = "probably gone" if older_any else "session gone"
            else:
                owner = "unknown"
        res.append({"pid": p["pid"], "name": p["name"], "age_h": round(age / 3600, 1), "owner": owner, "how": how,
                    "procs": len(members), "priv_mb": round(sum(q.get("priv") or 0 for q in members) / 2**20),
                    "cmd": (p.get("cmd") or "")[:300], "cwd": (cwds[0] if cwds else None),
                    # the birth tags, so `session-end` stops only the trees of the session that ended
                    "tag_ids": sorted(tag_ids), "tag_pids": sorted(tag_pids), "ctime": p.get("ctime") or 0.0})
    return sorted(res, key=lambda r: -r["priv_mb"])


def cmd_orphans(a) -> int:
    now = time.time()
    procs = list_procs()
    if a.log:  # the same process list feeds the hog watch: no second scan
        record_watch(procs, now)
    try:  # lease ids in the queue: a tree tagged with one of them is that run's own work
        c = db()
        try:
            leases = {r[0] for r in c.execute("SELECT id FROM lease").fetchall()}
        finally:
            c.close()
    except Exception:
        leases = None
    rows = classify(procs, now, a.min_age * 60, transcript_mtimes, transcript_dirs, clock_pairs(), env_reader(procs),
                    leases)
    gone = [r for r in rows if r["owner"] == "session gone"]
    unk = [r for r in rows if r["owner"] == "unknown"]
    line = (f"{time.strftime('%Y-%m-%d %H:%M')} orphan candidates >= {a.min_age} min: "
            f"{len(gone)} trees from ended sessions ({sum(r['priv_mb'] for r in gone)} MB), "
            f"{sum(r['owner'] == 'probably gone' for r in rows)} probably ended, "
            f"{len(unk)} with no session marker ({sum(r['priv_mb'] for r in unk)} MB)")
    killed = 0
    if a.kill:
        # Manual only since 2026-11-19 (consult round 4, Fable 5.2 + Sol 6.2): "session gone" is an inference,
        # not proof (04:17 a live session's scratchpad bash was stopped; stops freed ~101 MB in 2 days), so the
        # scheduled tick reports and never stops. `--kill` stays for a person who has read the list.
        for r in gone:
            if any(m["name"].lower() == "claude.exe" for m in safe_tree(procs, r["pid"])):
                continue  # a session runs inside: never stopped (d-997357; classify already says so)
            n = stop_tree(r["pid"], procs)
            killed += n > 0
            if n <= 0:
                continue  # nothing was stopped (already gone, or identity changed): not a stop
            trace("orphan_stop", root=r["pid"], stopped=n, how=r.get("how"), age_h=r["age_h"], mb=r["priv_mb"], cmd=r["cmd"][:300],
                  cwd=r.get("cwd"))
        line += f"; stopped {killed} trees left behind by ended sessions"
    if a.log:
        with open(os.path.join(home(), "orphans.jsonl"), "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"t": now, "summary": line, "rows": rows, "killed": killed}) + "\n")
    if not a.quiet:
        print(line)
        for r in rows:
            if r["owner"] not in ("session alive", "queued run"):
                print(f"  {r['owner']:15} {r['age_h']:6}h {r['priv_mb']:6} MB {r['procs']:3} procs  pid {r['pid']:<6} {r['cmd'][:110]}")
    return 0


# ---------------------------------------------------------------- session end
# Owner 2026-12-10 ("build A"): work a session leaves behind is cleared when the session ends. Measured that day: the
# 15-min orphan scan only reports (manual since 2026-11-19: "session gone" was an inference), and trees from ended
# sessions stayed up to 16 h (two R runs) and 1.9 GB at once; queued runs of ended sessions held their place until
# their 60-min limit.
# Ownership is the session PROCESS, never the session id alone (consult round 13, Sonnet + Sol: an id is shared by a
# resumed session in a new process, a /clear generation, a `claude -p` child; a bare process number can be reused):
# a runner or tree is the ended session's only if it carries CLAUDE_PID = that process and was born after that
# process started. Two parts:
#   - every queue runner watches its own session process (runner_owner / owner_gone) and leaves the queue, or stops
#     its run, once that process is gone - this also covers a session that crashed or was killed, when no hook runs;
#   - Claude Code's SessionEnd hook (cmd_session_end) starts a hidden worker that waits until the session process has
#     exited, then cancels its tickets at once and stops the leftover trees tagged with its process.
# Never a tree holding a claude.exe, never a ticket submitted --keep-after-session, never while another running
# session process shows the same session id (a resume).
SESSION_END_WAIT_S = 3600.0  # how long the worker waits for the session process to exit (a slow or kept exit)
SESSION_END_POLL_S = 2.0
# how often a runner checks that its session process still runs (LOADQ_OWNER_CHECK_S only for the checks)
OWNER_CHECK_S = float(os.environ.get("LOADQ_OWNER_CHECK_S") or 60.0)
TICK_TOL = 20000             # creation times compared to 2 ms (a seconds-float listing vs 100-ns ticks)


class OwnerGone(Exception):
    """The session process that asked for a run has ended (raised inside the runner's wait loop)."""


def ticks_of(ct_s: float) -> int:
    """A creation time in Unix seconds (process lists) as Windows 100-ns ticks (proc_ctime, leases)."""
    return int(round(ct_s * 1e7)) + FILETIME_UNIX0


def session_exe() -> str:
    """The session program name (LOADQ_SESSION_EXE only for the checks, whose fake sessions are python.exe)."""
    return os.environ.get("LOADQ_SESSION_EXE", "claude.exe").lower()


def claude_procs() -> list[tuple[int, int]]:
    """(pid, creation ticks) of every running claude.exe, from one kernel list (no command lines)."""
    if not IS_WIN:
        return []
    try:
        ids = proc_ids()
    except OSError:
        return []
    exe = session_exe()
    return [(pid, rec[0]) for pid, rec in ids.items() if rec[2][1] and proc_name_at(rec[2]) == exe]


def session_resumed(sid: str, gone_pid: int | None) -> bool:
    """True if another running claude.exe names this session id on its command line (a resume in a new process):
    the session's work is then still wanted. Reads command lines of claude.exe processes only."""
    if not sid or not UUID.fullmatch(sid):
        return False
    me = os.getpid()
    for pid, _ in claude_procs():
        if pid in (gone_pid, me):
            continue
        cl = proc_cmdline(pid)
        # a loadq runner or worker names the id too (--group, --sid): never read as the session (r13 checks)
        if sid in cl and "loadq" not in cl.lower():
            return True
    return False


_OWNER: dict = {}


def runner_owner() -> tuple | None:
    """This runner's session process: (pid, creation ticks, session id), read once. Only a claude.exe that was
    already running when this runner started counts (a reused number is someone else). None without a session."""
    if "v" in _OWNER:
        return _OWNER["v"]
    v = None
    env_pid = os.environ.get("CLAUDE_PID", "")
    if env_pid.isdigit() and IS_WIN:
        pid = int(env_pid)
        me = proc_ctime(os.getpid())
        mine = dict(claude_procs())
        if pid in mine and me and mine[pid] <= me + TICK_TOL:
            v = (pid, mine[pid], os.environ.get("CLAUDE_CODE_SESSION_ID", ""))
    _OWNER["v"] = v
    return v


def owner_gone(owner: tuple | None, ticket: str | None, keep: bool = False) -> str | None:
    """Why this runner should stop because its session ended, or None. Never on an unreadable look (None from
    proc_alive), never for a --keep-after-session ticket, never while the session runs on in a resumed process."""
    if not owner or keep:  # keep: a foreground run --keep-after-session (d-e9c653)
        return None
    pid, ct, sid = owner
    if proc_alive(pid, ct) is not False:
        return None
    if ticket and (ticket_read(ticket) or {}).get("keep"):
        return None
    if session_resumed(sid, pid):
        return None
    return f"its session ended (session process {pid} exited; submit with --keep-after-session to keep a run)"


def session_leases(leases: list[dict], cpid: int, cpid_ct: int, env) -> list[dict]:
    """The queue entries the ended session started (pure; env: pid -> birth tags): the runner carries CLAUDE_PID =
    the session process and was born after it started. Child entries go with their parent. A runner with no
    readable tag is never taken (consult round 13: the group and the id alone are shared by other processes)."""
    out = []
    for le in leases:
        if le.get("parent") or not le.get("ctime"):
            continue
        e = env(le["pid"]) or {}
        if e.get("CLAUDE_PID") == str(cpid) and int(le["ctime"]) >= cpid_ct - TICK_TOL:
            out.append(le)
    return out


def session_trees(rows: list[dict], cpid: int, cpid_ct: int) -> list[dict]:
    """The orphan rows (classify) the ended session left (pure): tagged at birth, classified "session gone", every
    process tag in the tree is this session process (a tree mixing two sessions' tags is left to the report), and the
    tree was born after the session process started."""
    out = []
    for r in rows:
        if r.get("how") != "tag" or r.get("owner") != "session gone":
            continue
        if set(r.get("tag_pids") or []) != {cpid} or not r.get("ctime"):
            continue
        if ticks_of(r["ctime"]) >= cpid_ct - TICK_TOL:
            out.append(r)
    return out


def claude_ancestor(pid: int | None = None) -> int | None:
    """The nearest claude.exe above this process (the session whose hook this is). Read from the process list, not
    from CLAUDE_PID, which a nested launch could carry from another session (consult round 13)."""
    if not IS_WIN:
        return None
    try:
        ids = proc_ids()
    except OSError:
        return None
    q = pid or os.getpid()
    for _ in range(32):
        rec = ids.get(q)
        if not rec:
            return None
        par = ids.get(rec[1])
        if not par or par[0] > rec[0]:  # a parent created after its child is a reused number
            return None
        if par[2][1] and proc_name_at(par[2]) == "claude.exe":
            return rec[1]
        q = rec[1]
    return None


def _under(path: str, root: str) -> bool:
    a = os.path.normcase(os.path.normpath(path or "")).rstrip("\\/")
    b = os.path.normcase(os.path.normpath(root or "")).rstrip("\\/")
    return bool(a and b) and (a == b or a.startswith(b + os.sep))


def docker_leftovers(containers: list[dict], started: float, cwd: str, other_cwds: list[str]) -> tuple[list, list]:
    """Which running containers an ended session started (pure; d-c306ac). Stopped only when all hold: a Compose
    project folder (label com.docker.compose.project.working_dir) inside the session's folder, created after the
    session process started, and that folder shared with no other live session. A plain `docker run` container
    names no folder, so it is only reported (2026-12-13: the 10 running ones were long-lived proxies other work
    uses). Returns (stop, left): stop = container dicts, left = (name, why) for what was new but not stopped."""
    stop, left = [], []
    for k in containers:
        if not k.get("created") or k["created"] < started:
            continue  # older than the session: not its own
        wd = k.get("wd") or ""
        if not wd:
            left.append((k.get("name"), "no project folder (plain docker run)"))
        elif not cwd or not _under(wd, cwd):
            left.append((k.get("name"), "project folder outside the session's folder"))
        elif any(_under(wd, o) or _under(o, wd) for o in other_cwds):
            left.append((k.get("name"), "project folder shared with another live session"))
        else:
            stop.append(k)
    return stop, left


def docker_containers(run=None) -> list[dict] | None:
    """Running containers as {id, name, created (epoch), wd}; None when Docker is not running or cannot be read.
    Never starts Docker: without its engine pipe nothing is called."""
    if run is None:
        import shutil
        exe = shutil.which("docker")
        if not exe:
            return None
        if IS_WIN:  # os.path.exists is always False for a named pipe (measured 2026-12-13): list the pipe folder
            try:
                if "docker_engine" not in os.listdir("\\\\.\\pipe\\"):
                    return None
            except OSError:
                return None

        def run(args: list[str]) -> str:
            return subprocess.run([exe, *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
                                  timeout=30, stdin=subprocess.DEVNULL,
                                  creationflags=0x08000000 if IS_WIN else 0).stdout  # CREATE_NO_WINDOW
    try:
        ids = run(["ps", "-q", "--no-trunc"]).split()
        if not ids:
            return []
        out = run(["inspect", "--format", '{{json .Id}}\t{{json .Name}}\t{{json .Created}}\t'
                   '{{json (index .Config.Labels "com.docker.compose.project.working_dir")}}', *ids])
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    res = []
    for ln in out.splitlines():
        try:
            cid, name, created, wd = (json.loads(x) for x in ln.split("\t"))
            t = calendar.timegm(time.strptime(created[:19], "%Y-%m-%dT%H:%M:%S"))
        except (ValueError, TypeError):
            continue
        res.append({"id": cid, "name": (name or "").lstrip("/"), "created": float(t), "wd": wd or ""})
    return res


def session_cleanup(sid: str, cpid: int | None, cpid_ct: int | None, wait_s: float = SESSION_END_WAIT_S,
                    cwd: str = "") -> dict:
    """The worker: wait for the session process to exit, then clear what it left. Returns what it did (traced)."""
    import argparse
    import contextlib
    import io
    res = {"sid": sid, "cpid": cpid, "cancelled": [], "cancel_failed": [], "kept": [], "runs_stopped": 0,
           "trees": 0, "procs": 0, "mb": 0, "trees_failed": 0}
    if not cpid or not cpid_ct:  # no process to watch is no proof the session ended: stop nothing
        res["skipped"] = "no session process to watch"
        trace("session_end", **res)
        return res
    end = time.time() + wait_s
    while True:
        alive = proc_alive(cpid, cpid_ct)
        if alive is False:
            break
        if time.time() >= end:
            res["skipped"] = "session process still running" if alive else "session process could not be read"
            trace("session_end", **res)
            return res
        time.sleep(SESSION_END_POLL_S)
    if session_resumed(sid, cpid):
        res["skipped"] = "session resumed in another process"
        trace("session_end", **res)
        return res
    c = db()
    try:
        reap_now(c)
        leases = [dict(r) for r in c.execute("SELECT * FROM lease").fetchall()]
    finally:
        c.close()
    for le in session_leases(leases, cpid, cpid_ct, proc_env):
        tk = le.get("ticket")
        if tk:
            st = ticket_read(tk) or {}
            if st.get("keep"):
                res["kept"].append(tk)
                continue
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc = cmd_cancel(argparse.Namespace(ticket=tk))
            res["cancelled" if rc == 0 else "cancel_failed"].append(tk)
        elif le.get("keep"):  # a foreground run --keep-after-session (d-e9c653)
            res["kept"].append(le.get("label") or le["id"])
        elif terminate_if(le["pid"], le["ctime"]):  # a foreground `loadq run` its shell left behind
            res["runs_stopped"] += 1
    if res["runs_stopped"]:
        c = db()
        try:
            reap_now(c)
        finally:
            c.close()
    procs = list_procs()
    c = db()
    try:
        lease_ids = {r[0] for r in c.execute("SELECT id FROM lease").fetchall()}
    finally:
        c.close()
    rows = classify(procs, time.time(), 0, None, None, clock_pairs(), env_reader(procs), lease_ids)
    me = os.getpid()
    mine = session_trees(rows, cpid, cpid_ct)
    for r in mine:
        members = safe_tree(procs, r["pid"])
        if any(m["pid"] == me or m["name"].lower() == "claude.exe" for m in members):
            continue  # this worker itself, or a session running inside: never stopped
        n = stop_tree(r["pid"], procs)
        if n <= 0:
            res["trees_failed"] += 1
            continue
        res["trees"] += 1
        res["procs"] += n
        res["mb"] += r["priv_mb"]
        trace("orphan_stop", root=r["pid"], stopped=n, how="session-end", age_h=r["age_h"], mb=r["priv_mb"],
              cmd=r["cmd"][:300], cwd=r.get("cwd"), sid=sid)
    # what is still tagged with this session process and was not stopped (an inferred owner, a mixed tree): named,
    # so "0 trees" is never read as "nothing was left" (consult round 13)
    res["left"] = [{"pid": r["pid"], "owner": r["owner"], "how": r["how"], "cmd": r["cmd"][:120]} for r in rows
                   if cpid in (r.get("tag_pids") or []) and r not in mine][:10] or None
    trace("session_end", **res)  # recorded before the Docker step, which can take seconds (docker ps + inspect)
    mode = config().get("session_end_docker", "stop")
    if mode in ("stop", "report"):
        try:
            d = session_docker(cpid, cpid_ct, cwd, mode)
        except Exception as e:  # a Docker failure is recorded, never raised into the worker
            d = {"docker_error": f"{type(e).__name__}: {str(e)[:120]}"}
        if d:
            trace("session_end_docker", sid=sid, mode=mode, **d)
        res.update(d)
    return res


def session_docker(cpid: int, cpid_ct: int, cwd: str, mode: str, running=None, stop=None, others=None) -> dict:
    """Stop (mode 'stop') or only name the containers the ended session started (docker_leftovers). `docker stop`,
    never rm: a stopped container and its volumes stay, and `docker start` brings it back."""
    ks = (running or docker_containers)()
    if ks is None:
        return {}
    started = (cpid_ct - FILETIME_UNIX0) / 1e7
    if others is None:
        others = [c for pid, _ in claude_procs() if pid != cpid for c in [proc_cwd(pid)] if c]
    go, left = docker_leftovers(ks, started, cwd, others)
    out: dict = {"docker_left": [f"{n}: {w}" for n, w in left][:10] or None}
    if go and mode == "stop":
        def _stop(ids):
            import shutil
            return subprocess.run([shutil.which("docker") or "docker", "stop", "-t", "10", *ids], capture_output=True,
                                  text=True, timeout=120, stdin=subprocess.DEVNULL,
                                  creationflags=0x08000000 if IS_WIN else 0).returncode
        rc = (stop or _stop)([k["id"] for k in go])
        out["docker_stopped" if rc == 0 else "docker_stop_failed"] = [k["name"] for k in go]
    elif go:
        out["docker_would_stop"] = [k["name"] for k in go]
    return out


def cmd_session_end(a) -> int:
    """SessionEnd hook: hand the clean-up to a hidden worker that outlives the session, and return at once."""
    if a.worker:
        session_cleanup(a.sid or "", a.cpid or None, a.cpid_ctime or None, a.wait_s, a.cwd or "")
        return 0
    try:
        ev = read_stdin_json()
    except Exception:
        ev = {}
    sid = str(ev.get("session_id") or os.environ.get("CLAUDE_CODE_SESSION_ID") or "")
    if sid and not UUID.fullmatch(sid):
        sid = ""
    reason = ev.get("reason")
    if sid and reason != "clear":
        take_notices(sid)  # undelivered notes go with the session
    if reason == "clear":  # the session process keeps running under a new id; its runners watch the process
        trace("session_end", sid=sid, skipped="clear")
        return 0
    # the session process is the claude.exe this hook runs under (LOADQ_SESSION_PID only for the checks, which
    # have no claude.exe above them)
    test_pid = os.environ.get("LOADQ_SESSION_PID", "")
    cpid = int(test_pid) if test_pid.isdigit() else claude_ancestor()
    ct = proc_ctime(cpid) if cpid else None
    if not cpid or not ct:  # the process proves the end; without it nothing is stopped
        trace("session_end", sid=sid, cpid=cpid, skipped="no session process above this hook")
        return 0
    argv = self_cmd() + ["session-end", "--worker", "--sid", sid,
            "--cpid", str(cpid), "--cpid-ctime", str(ct)]
    cwd = ev.get("cwd")
    if isinstance(cwd, str) and cwd and os.path.isdir(cwd):
        argv += ["--cwd", cwd]
    flags = 0x00000200 | 0x08000000  # NEW_PROCESS_GROUP | CREATE_NO_WINDOW (never DETACHED_PROCESS, see submit)
    try:  # leave the session's job, so the worker outlives the session it waits for
        p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             creationflags=(flags | 0x01000000) if IS_WIN else 0)
        broke_away = True
    except OSError:
        p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             creationflags=flags if IS_WIN else 0)
        broke_away = False  # the worker may die with the session; the runners' own watch still covers the queue
    trace("session_end_hook", sid=sid, cpid=cpid, reason=reason, worker=p.pid, broke_away=broke_away)
    return 0


# ---------------------------------------------------------------- self-check, tick, daily report
# Owner, 2026-11-17: "ensure that this workflow survives restarts and crashes, and that it's self-improving
# and rechecking itself regularly ... fixing any issues that arise". `tick` is what the scheduled task runs
# every 15 min (and at logon): hog watch + orphan report + self-check with safe fixes + once a day a report.
# Each part is isolated, so one failing part never stops the others.
def archive_old(src_dir: str, pattern: str, max_age_d: float, now: float) -> int:
    """Move (never delete) files older than max_age_d into archive/<name>-YYYY-MM/."""
    if not os.path.isdir(src_dir):
        return 0
    n, old = 0, []
    # os.scandir carries each file's type and time in the directory listing: no extra lookup per file, which on a
    # ~4,900-file tickets folder ran each tick (d-eb817f, the same class as the ticket reads in the self-check)
    try:
        with os.scandir(src_dir) as it:
            for e in it:
                try:
                    if re.search(pattern, e.name) and e.is_file(follow_symlinks=False) and \
                            now - e.stat(follow_symlinks=False).st_mtime > max_age_d * 86400:
                        old.append(e.name)
                except OSError:
                    pass
    except OSError:
        return 0
    for f in old:
        dst = os.path.join(home(), "archive", os.path.basename(src_dir) + time.strftime("-%Y-%m", time.localtime(now)))
        os.makedirs(dst, exist_ok=True)
        try:
            replace_retry(os.path.join(src_dir, f), os.path.join(dst, f))
            n += 1
        except OSError:
            pass
    return n


ARCHIVE_SETTLE_S = 3600     # a moved file is left alone this long first (a writer may still hold it open)
ARCHIVE_BUDGET = 64 << 20   # bytes compressed per self-check, so one tick never stalls on a backlog


def gzip_verified(p: str) -> int:
    """Replace p with p.gz, the compressed copy read back and compared byte for byte before the original goes; the
    copy keeps p's modification time (trace_files filters on it). Returns the bytes compressed. Raises OSError, and
    leaves p untouched, if the copy differs or p changed meanwhile (d-2d6c52: 121 MB of trace-archive in 10 days)."""
    import gzip
    import hashlib
    st = os.stat(p)
    gz, h1, h2 = p + ".gz", hashlib.sha256(), hashlib.sha256()
    tmp = gz + ".tmp"
    try:
        with open(p, "rb") as src, gzip.open(tmp, "wb", compresslevel=6) as dst:
            for b in iter(lambda: src.read(1 << 20), b""):
                h1.update(b)
                dst.write(b)
        with gzip.open(tmp, "rb") as fh:
            for b in iter(lambda: fh.read(1 << 20), b""):
                h2.update(b)
        now_st = os.stat(p)
        if h1.digest() != h2.digest() or (now_st.st_size, now_st.st_mtime) != (st.st_size, st.st_mtime):
            raise OSError(f"compressed copy of {os.path.basename(p)} does not match it")
        os.utime(tmp, (st.st_atime, st.st_mtime))
        os.replace(tmp, gz)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)  # only our own unfinished copy; the original is never touched on failure
    os.remove(p)  # the verified .gz now holds every byte of it
    return st.st_size


def zip_verified(d: str, limit: int | None = None) -> int:
    """Move folder d's files into d.zip (d-<hex>.zip for a later batch); the zip is CRC-tested and its listing
    (names and sizes) compared before any file goes. With `limit`, one call stores files only up to about that many
    bytes (at least one file), oldest first, and the rest wait for the next call (d-e33c03: a whole past-month folder
    was zipped in one tick whatever its size). The folder goes once empty. Returns bytes stored. Raises OSError."""
    import shutil
    import zipfile
    base = os.path.dirname(d)
    files_all, dirs = [], []
    for root, _dirs, files in os.walk(d):
        dirs.append(os.path.relpath(root, base).replace(os.sep, "/") + "/")
        for f in files:
            fp = os.path.join(root, f)
            files_all.append((os.path.getmtime(fp), fp, os.path.getsize(fp)))
    want: dict[str, int] = {}
    taken = 0
    for _mt, fp, sz in sorted(files_all):
        if limit is not None and want and taken + sz > limit:
            break
        want[os.path.relpath(fp, base).replace(os.sep, "/")] = sz
        taken += sz
    last = len(want) == len(files_all)
    if last:  # the batch that empties the folder also stores its folders, empty ones too
        want = {**{x: 0 for x in dirs}, **want}
    z = d + ".zip"
    if os.path.exists(z):  # a second batch for the same month: never overwrite the first
        z = d + "-" + uuid.uuid4().hex[:6] + ".zip"
    tmp = z + ".tmp"
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=6, strict_timestamps=False) as zf:
            for name in want:
                zf.write(os.path.join(base, *name.rstrip("/").split("/")), name)
        with zipfile.ZipFile(tmp) as zf:
            bad = zf.testzip()
            got = {i.filename: i.file_size for i in zf.infolist()}
        if bad is not None or got != want:
            raise OSError(f"zip of {os.path.basename(d)} does not match it ({bad or 'listing differs'})")
        os.replace(tmp, z)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    for name in want:  # the verified zip now holds each of these files
        if not name.endswith("/"):
            os.remove(os.path.join(base, *name.split("/")))
    if last:
        shutil.rmtree(d)
    return sum(want.values())


def compress_archive(now: float, budget: int = ARCHIVE_BUDGET) -> list[str]:
    """Shrink what housekeeping moved aside, oldest first, at most `budget` bytes per call (a backlog clears over a
    few ticks): rotated trace files and rolled logs to .gz, a past month's archive/<name>-YYYY-MM/ folder to .zip.
    Nothing is dropped: each original goes only after its compressed copy is verified."""
    done, used = [], 0
    jobs = []  # (mtime, kind, path)
    month = time.strftime("%Y-%m", time.localtime(now))
    for d in (os.path.join(home(), "trace-archive"), os.path.join(home(), "archive")):
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for f in names:
            p = os.path.join(d, f)
            try:
                mt = os.path.getmtime(p)
            except OSError:
                continue
            if f.endswith((".gz", ".zip", ".tmp")):
                continue
            if os.path.isdir(p):
                # a past month only: the current month's folder still receives files
                m = re.search(r"-(\d{4})-(\d{2})$", f)
                if m and f"{m.group(1)}-{m.group(2)}" < month:
                    jobs.append((mt, "zip", p))
            elif os.path.isfile(p) and now - mt >= ARCHIVE_SETTLE_S and not os.path.exists(p + ".gz"):
                jobs.append((mt, "gz", p))
    for _, kind, p in sorted(jobs):
        if used >= budget:
            break
        try:
            used += zip_verified(p, budget - used) if kind == "zip" else gzip_verified(p)
            done.append(os.path.basename(p))
        except (OSError, ValueError) as ex:  # ValueError: a bad timestamp or name (2026-12-13)
            trace("compress_fail", path=os.path.basename(p), err=str(ex)[:160])
    return done


def doctor(fix: bool, now: float | None = None, fix_hooks: bool = False) -> dict:
    c = None
    try:
        now = time.time() if now is None else now  # 0.0 is a time (review 2026-12-17)
        cfg = config()
        issues, fixed = [], []
        # Wall seconds per part (d-eb817f): a slow scheduled tick said only "self-check" (up to 1,393 s on
        # 2026-12-02 with 7-10 s of CPU), so which part waited could not be told.
        secs: dict[str, float] = {}
        mark_t = [time.perf_counter(), "1 state file"]

        def lap(nxt: str | None) -> None:
            secs[mark_t[1]] = round(time.perf_counter() - mark_t[0], 1)
            mark_t[0], mark_t[1] = time.perf_counter(), nxt
        # 1. State file readable and consistent; a corrupt one is moved aside (the queue restarts empty,
        #    which is safe: running commands keep running and only lose their queue entry).
        try:
            c = db()
            ok = c.execute("PRAGMA quick_check").fetchone()[0]
            if ok != "ok":
                raise sqlite3.DatabaseError(ok)
            n = reap_now(c)
            if n:
                fixed.append(f"removed {n} queue entries of processes that no longer exist")
            if fix:
                n = recover_pending(c, now)
                if n:
                    fixed.append(f"wrote {n} trace event(s) a stopped process had committed but not written")
                prune_samples(c, now)  # graph points older than SAMPLE_KEEP_S (routine, not reported as a fix)
            c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.OperationalError as e:
            if "locked" not in str(e) and "busy" not in str(e):
                raise
            # busy, not broken: a state file is never moved aside because another client held it
            issues.append(f"state file busy ({e})")
            return {"t": now, "issues": issues, "fixed": fixed}
        except sqlite3.DatabaseError as e:
            issues.append(f"state file unreadable ({e})")
            if c is not None:
                c.close()
            if fix:
                dst = os.path.join(home(), "archive", f"state-corrupt-{int(now)}.db")
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                try:
                    replace_retry(os.path.join(home(), "state.db"), dst)
                    fixed.append(f"moved the unreadable state file to {dst}; queue restarted empty")
                except OSError as e2:
                    issues.append(f"could not move the state file aside ({e2})")
            return {"t": now, "issues": issues, "fixed": fixed}
        rows = [dict(r) for r in c.execute("SELECT * FROM lease WHERE parent IS NULL")]
        lap("2 overdue runs")
        # 2. Runs past their time limit: the runner should have stopped them; if it is hung, stop it
        #    (closing its job stops the whole tree). A runner loaded from an older version has no limit of
        #    its own (one Rscript ran 181 min on 2026-11-17, debt d-87ccbc); every version's job has
        #    kill-on-close, so stopping its runner applies the same 60-minute rule to it.
        limit = (cfg["max_ttl_min"] + 10) * 60
        aw = awake()
        for r in rows:
            # awake time since start when the runner recorded it; an older-version run has only wall time
            el = ((aw - r["a_start"]) if r.get("a_start") is not None else
                  (now - r["t_start"]) if r["t_start"] is not None else 0)  # 0.0 is a time (consult round 5)
            if r["state"] == "run" and r["t_start"] is not None and el > limit:
                mins = el / 60
                old = "older-version " if (r.get("ver") or 0) < PROTO else ""
                issues.append(f"{old}run {r['id']} at {mins:.0f} min, past the limit: {r['label'][:60]}")
                if fix and terminate_if(r["pid"], r["ctime"]):  # its job then stops the tree
                    fixed.append(f"stopped overdue {old}run {r['id']} ({mins:.0f} min)")
                    # its own event: the reaper's later `gone` alone reads like a crash (consult round 7)
                    trace("overdue_stop", lease=r["id"], pid=r["pid"], label=r["label"], run_min=round(mins, 1),
                          ticket=r.get("ticket"))
        lap("3 stall")
        # 3. Stall: a request the admission rule would start right now has been waiting 15+ min -> nobody is
        #    promoting it (a bug), not load. A request waiting for CPU tokens or memory is the queue working.
        waiters = [r for r in rows if r["state"] == "wait" and (r.get("ver") or 0) >= PROTO]
        if waiters:
            startable = set(decide(with_levels(waiters, load_levels(c)), [r for r in rows if r["state"] == "run"], cfg,
                                   dict(pressure(), presenting=presenting(cfg, now)), now, anow=awake()))
            for r in waiters:
                if r["id"] in startable and now - r["t_enq"] > 900:
                    issues.append(f"STALL: {r['id']} waiting {(now - r['t_enq']) / 60:.0f} min although it could start now")
        lap("4 hook")
        # 4. Hook still installed (Claude Code settings can be rewritten by other tools).
        sp = os.path.join(claude_dir(), "settings.json")
        try:
            with open(sp, encoding="utf-8") as fh:
                st = fh.read()
                # either form: the hook `loadq setup hooks` writes (tagged) or a hand-written one naming loadq.py
                if "hook pre-tool" not in st or (HOOK_TAG not in st and "loadq/loadq.py" not in st):
                    issues.append("loadq hook missing from ~/.claude/settings.json (run `loadq setup hooks`)")
            try:
                old = stale_hooks(json.loads(st), notice_dir()) if HOOK_TAG in st else []
            except ValueError:
                old = []
            if old and fix_hooks:  # `loadq doctor --fix` only; the 15-minute tick never rewrites settings.json
                rc = cmd_setup(argparse.Namespace(what="hooks", remove=False, show=False, settings=sp))
                if rc == 0:
                    fixed.append(f"rewrote loadq's out-of-date {'/'.join(sorted(set(old)))} hook in settings.json")
                else:
                    issues.append("loadq hook in ~/.claude/settings.json is out of date and could not be rewritten")
            elif old:
                issues.append(f"loadq's {'/'.join(sorted(set(old)))} hook in ~/.claude/settings.json is from an "
                              "older loadq (run `loadq doctor --fix` or `loadq setup hooks`)")
        except OSError as e:
            issues.append(f"cannot read ~/.claude/settings.json ({e})")
        lap("5 sampling")
        # 5. Scheduled sampling alive: the previous watch sample should be <= 45 min old (sleep excepted).
        try:
            with open(os.path.join(home(), "watch_state.json"), encoding="utf-8") as fh:
                ws = json.load(fh)
            gap = now - ws["t"]
            up = awake()
            if ws.get("a") is not None:  # awake time since the last sample: standby is not a stopped task
                ag = up - ws["a"]
                gap = ag if ag >= 0 else min(gap, up)  # negative: rebooted since, the awake counter restarted
            if gap > 45 * 60 and up > 45 * 60:
                issues.append(f"no hog-watch sample for {gap / 60:.0f} min (scheduled task not running?)")
            elif (ws.get("prev_gap") or 0) > 45 * 60:
                # the tick records a fresh sample before this check runs, so a late tick shows only here
                issues.append(f"hog-watch samples {ws['prev_gap'] / 60:.0f} awake min apart (scheduled task late?)")
        except (OSError, ValueError, KeyError):
            issues.append("no hog-watch sample yet")
        lap("6 unattended errors")
        # 6. New errors from unattended runs.
        ep = os.path.join(home(), "pythonw.err")
        mark = os.path.join(home(), "pythonw.err.seen")
        if os.path.exists(ep):
            size = os.path.getsize(ep)
            try:  # read and closed; a damaged mark reads the file from its start, never stops the self-check
                with open(mark, encoding="utf-8") as fh:
                    seen = int(fh.read().strip() or 0)
            except (OSError, ValueError):
                seen = 0
            if size < seen:  # rolled into the archive or replaced: a new file is read from its start
                seen = 0
            if size > seen:
                with open(ep, encoding="utf-8", errors="replace") as fh:
                    fh.seek(min(seen, size))
                    new = fh.read()
                if "Traceback" in new or "Error" in new:
                    last = [l for l in new.splitlines() if l.strip() and not l.startswith("---")][-1:]
                    issues.append(f"unattended run error: {last[0][:160] if last else '?'}")
                with open(mark, "w") as fh:
                    fh.write(str(size))
        lap("7 polling loops")
        # 7. Polling loops around `wait` (each call is a program start; 18 per 30 s were seen on 2026-11-18).
        for sp in find_spins(read_trace(now - 600, max_bytes=4 << 20, needle='"wait'), now):
            issues.append(f"polling loop: ticket {sp['ticket']} asked {sp['calls']} times in 10 min "
                          f"({sp['after_result']} after its result) by session {str(sp['ses'])[:8]}")
        lap("7b tick duration")
        # 7b. The previous scheduled tick's own duration (d-4350f4): near 15 min the scheduler skips runs (IgnoreNew)
        #     and `status` goes STALE. Awake seconds when recorded, so a tick that spanned standby is not reported.
        last_tick = read_trace(now - 3600, max_bytes=1 << 20, needle='"ev":"tick"')[-1:]
        for e in last_tick:
            took = e.get("awake_s")  # wall time alone (an older tick) cannot tell standby from a slow tick
            if took is not None and took > TICK_SLOW_S:
                issues.append(f"slow scheduled tick: {took:.0f} s awake (over {TICK_SLOW_S} s; steps {e.get('steps')})")
        lap("8 installed copy")
        # 8. The installed copy (d-046f87): present, and not left behind by a source change hours old.
        issues += install_issues(now)
        lap("9 lost tickets")
        # 9. Tickets vs runners (d-79ab9a): a ticket still 'queued'/'running' whose runner is gone can never
        #    finish; mark it lost so `wait` says so at once and the report counts it.
        lost = []
        live, scan = open_tickets()
        for tid, st in live:
            if st.get("runner_pid") and now - first_time(st.get("t_update"), st.get("t_submit"), default=now) > 600 \
                    and not ticket_alive(st):
                lost.append(tid)
        if lost and fix:
            # under the ticket's lock, and only while it is still queued/running: a runner that wrote "done" between
            # the look above and this write finished, it was not lost (d-b68e7c)
            lost = [t for t in lost if ticket_write(t, only_if=("queued", "running"), state="lost",
                                                    why="runner stopped without finishing (self-check)")]
            if lost:
                fixed.append(f"marked {len(lost)} ticket(s) lost")
        if lost:
            issues.append(f"{len(lost)} ticket(s) whose runner stopped without finishing: {listed(lost, 3)}")
        lap("10 housekeeping")
        # 10. Housekeeping: move old tickets and watch files to the archive (never deleted); roll append-only
        #     logs past 5 MB into the archive (d-79ab9a retention).
        if fix:
            for name in ("health.jsonl", "hook.jsonl", "orphans.jsonl", "pythonw.err"):
                p = os.path.join(home(), name)
                try:
                    if os.path.getsize(p) > 5 << 20:
                        dst = os.path.join(home(), "archive", f"{name}.{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}")
                        os.makedirs(os.path.dirname(dst), exist_ok=True)
                        os.rename(p, dst)
                        fixed.append(f"moved {name} (over 5 MB) to the archive")
                except OSError:
                    pass
            n = archive_old(os.path.join(home(), "tickets"), r"\.(json|log|tmp)$", 7, now)  # .tmp: a killed writer's
            n += archive_old(os.path.join(home(), "watch"), r"\.jsonl$", 30, now)
            if n:
                fixed.append(f"archived {n} old ticket/watch files")
            with polite_io():  # bulk reads and writes at the task's low priority (consult round 10)
                packed = compress_archive(now)
            if packed:
                fixed.append(f"compressed {len(packed)} archived file(s)/folder(s), each verified")
        lap(None)
        res = {"t": now, "a": awake(), "issues": issues, "fixed": fixed, "secs": secs, "ticket_scan": scan}
        trace("doctor", fix=fix, issues=issues or None, fixed=fixed or None, secs=secs, ticket_scan=scan)
        tmp = os.path.join(home(), "health.json.tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(res, fh)
        replace_retry(tmp, os.path.join(home(), "health.json"))
        with open(os.path.join(home(), "health.jsonl"), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(res) + "\n")
        return res
    finally:  # closed on every path, the early returns included (ResourceWarning, 2026-12-01)
        if c is not None:
            c.close()


# Trace fields whose text may go into a bug report. Any other text field becomes "<removed>": an allow-list, because
# a drop-list missed `core` (a shortened command) and every field added later would leak until someone noticed.
# Kept text still passes the scrubs below (labels, commands, paths, names); identifiers that a user may choose
# (--group) or that name a session become bundle-local ids (consult round 14).
BUNDLE_KEEP_TEXT = frozenset(("ev", "sub", "state", "was", "prio", "scan", "lease", "ticket", "eid",
                              "why", "fixed", "issues", "secs", "steps", "ticket_scan", "stop", "kind",
                              "fix", "mode", "verdict", "reason", "err", "error"))
BUNDLE_ALIAS = frozenset(("grp", "ses", "hook_session", "by", "to"))
# Settings whose value is a number, switch or one of loadq's own words go in as they are; any other setting (a
# folder, a program, a command) is shown only as set or not (consult round 14: projects_root on another drive left
# the machine verbatim).
_BUNDLE_SETTING_WORDS = re.compile(r"[a-z_]{1,24}")
_LABEL_AFTER_ID = re.compile(r"\b([0-9a-f]{12}) \([^)]*\)")
# A path in any form: drive (also the 8.3 short form, C:\Users\ABCDEF~1), UNC, \\?\ prefix, or a /c/... and
# ~/... one; and JSON-escaped backslashes. The person-naming part is in the path, so all of it goes.
_ANY_PATH = re.compile(r"(?:\\\\\?\\|\\\\\\\\|\\\\)?[A-Za-z]:(?:\\\\|\\|/)[^\s\"'<>|]*"
                       r"|(?<![\w.])(?:\\\\\\\\|\\\\)[\w.$-]+(?:\\\\|\\)[^\s\"'<>|]*"
                       r"|(?<![\w.:])(?:~|/[a-z])/[^\s\"'<>|]*")


def scrub_labels(text: str, labels) -> str:
    """Run labels (and commands) out of a text (pure): every known one, any part of a long one cut at 20 characters
    or more (issue texts shorten labels to 60), short ones (2-3 characters) only as whole words, and the "(label)"
    loadq writes after a run's id."""
    text = _LABEL_AFTER_ID.sub(r"\1 (<label>)", text)
    known = sorted({str(x) for x in labels if x and len(str(x)) >= 2}, key=len, reverse=True)
    for lb in known:
        if len(lb) < 4:
            text = re.sub(r"(?<![\w])" + re.escape(lb) + r"(?![\w])", "<label>", text)
            continue
        if len(lb) < 20:
            text = text.replace(lb, "<label>")
            continue
        head, i = lb[:20], 0
        while True:
            i = text.find(head, i)
            if i < 0:
                break
            k = 20
            while k < len(lb) and i + k < len(text) and text[i + k] == lb[k]:
                k += 1
            text = text[:i] + "<label>" + text[i + k:]
            i += len("<label>")
    return text


def _short_path(p: str) -> str:
    """Windows' 8.3 short form of a folder (C:\\Users\\ABCDEF~1), or '' (not Windows, no short names)."""
    if not (IS_WIN and p):
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        n = ctypes.windll.kernel32.GetShortPathNameW(p, buf, 1024)
        return buf.value if 0 < n < 1024 else ""
    except Exception:
        return ""


def redactor(env: dict | None = None):
    """A function that blanks what names this person or machine in a text (pure given `env`): the home folder (both
    slash styles, JSON-escaped, the 8.3 short form, any case), the user name, the computer name, the user domain,
    any email address, then any path left."""
    env = os.environ if env is None else env
    subs = []
    home_dir = env.get("USERPROFILE") or env.get("HOME") or ""
    forms = set()
    for h in {home_dir, _short_path(home_dir) if env is os.environ else ""}:
        if h:
            forms |= {h, h.replace("\\", "/"), h.replace("\\", "\\\\")}
    for v in sorted(forms, key=len, reverse=True):
        if len(v) > 3:
            subs.append((re.compile(re.escape(v), re.I), "<HOME>"))
    for k, tag in (("USERNAME", "<USER>"), ("USER", "<USER>"), ("COMPUTERNAME", "<PC>"), ("USERDOMAIN", "<PC>")):
        v = env.get(k) or ""
        if len(v) >= 3:
            subs.append((re.compile(r"(?<![^\W_])" + re.escape(v) + r"(?![^\W_])", re.I), tag))
    subs.append((re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "<EMAIL>"))
    subs.append((_ANY_PATH, "<PATH>"))

    def red(s: str) -> str:
        for rx, tag in subs:
            s = rx.sub(tag, s)
        return s
    return red


def _bundle_event(ev: dict, alias=None) -> dict:
    """One trace event for a bug report: numbers kept, text only for BUNDLE_KEEP_TEXT fields, chosen ids replaced by
    `alias` (pure)."""
    out = {}
    for k, v in ev.items():
        if isinstance(v, (int, float, bool)) or v is None:
            out[k] = v
        elif k in BUNDLE_ALIAS and alias is not None:
            out[k] = alias(v)
        elif k in BUNDLE_KEEP_TEXT:
            out[k] = str(v)[:200]
        else:
            out[k] = "<removed>"
    return out


def bundle_settings(cfg: dict) -> dict:
    """The settings as a bug report shows them (pure): numbers, switches and loadq's own one-word values as they
    are; anything else (folders, programs, commands, lists) only as "<set>" or empty."""
    out = {}
    for k, v in cfg.items():
        if k.startswith("_"):
            continue
        if v is None or isinstance(v, (bool, int, float)):
            out[k] = v
        elif isinstance(v, str) and _BUNDLE_SETTING_WORDS.fullmatch(v):
            out[k] = v
        else:
            out[k] = "<set>" if v not in ("", [], {}) else v
    return out


def write_bundle(dest: str, now: float | None = None, env: dict | None = None) -> str:
    """`loadq doctor --bundle`: a zip to attach to a bug report. Holds the version, Windows and machine size, the
    settings (folders and programs shown only as set), the self-check result, the queue as numbers only, and the last
    500 events of the record with commands, folders, labels and names removed; every text then passes through
    `scrub_labels` and `redactor`. Nothing is sent anywhere."""
    import platform
    import zipfile
    now = time.time() if now is None else now  # 0.0 is a time (review 2026-12-17)
    red = redactor(env)
    try:
        pres = pressure()
    except OSError as e:
        pres = {"error": type(e).__name__}
    about = {"loadq": VERSION, "frozen": bool(getattr(sys, "frozen", False)), "python": platform.python_version(),
             "os": platform.platform(), "cores": os.cpu_count(), "total_mb": pres.get("total_mb"),
             "avail_mb": pres.get("avail_mb"), "commit_ratio": pres.get("commit_ratio"),
             "written": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))}
    queue = []  # read before the self-check, which may clear entries: the queue as the user saw it
    labels = set()
    try:
        c = db()
        try:
            labels |= {r[0] for r in c.execute("SELECT label FROM lease UNION SELECT label FROM history")}
            labels |= {r[0] for r in c.execute("SELECT cmd FROM lease")}
            for r in c.execute("SELECT state, cpu, mem, prio, t_enq, t_start, ticket, ver FROM lease ORDER BY t_enq"):
                r = dict(r)
                queue.append({"state": r["state"], "cpu": r["cpu"], "mem_mb": r["mem"], "prio": r["prio"],
                              "waited_s": round(now - r["t_enq"]) if r["t_enq"] else None,
                              "ran_s": round(now - r["t_start"]) if r["t_start"] else None,
                              "ticket": bool(r["ticket"]), "ver": r["ver"]})
        finally:
            c.close()
    except Exception as e:
        queue = [{"error": f"{type(e).__name__}"}]
    try:  # the commands submitted tickets ran (their text names files and folders)
        for fn in os.listdir(tickets_dir()):
            st = _read_json(os.path.join(tickets_dir(), fn)) if fn.endswith(".json") else None
            if not isinstance(st, dict):
                continue
            labels.add(" ".join(map(str, st.get("cmd") or [])))
            labels.add(st.get("label"))
    except Exception:
        pass
    try:
        doc = doctor(fix=False, now=now)
        doc_txt = "\n".join(["ISSUE " + i for i in doc["issues"]] + ["FIXED " + f for f in doc["fixed"]]) or "ok"
    except Exception as e:  # a broken self-check is itself what the report is for
        doc_txt = f"doctor failed: {type(e).__name__}: {e}"
    ids: dict = {}

    def alias(v) -> str:
        return ids.setdefault(str(v), f"id{len(ids) + 1}")
    trail = read_trace(now - 3 * 86400)[-500:]
    for ev in trail:
        labels.add(ev.get("label"))
    # a command's own words that name something (a script, a file, a long argument) go too, wherever they appear
    for cmdline in [x for x in labels if isinstance(x, str) and " " in x]:
        for w in cmdline.split():
            w = w.strip("\"'")
            if len(w) >= 4 and (any(ch in w for ch in "./\\_") or len(w) >= 12):
                labels.add(w)
    events = [_bundle_event(ev, alias) for ev in trail]
    files = {
        "README.txt": ("loadq bug report bundle\n\nWhat is inside: about.json (version, Windows, machine size), "
                       "config.json (your loadq settings; folders and programs only as <set>), doctor.txt (the "
                       "self-check), queue.json (the queue as numbers only), trace-tail.jsonl (the last 500 events, "
                       "with commands, folders, labels and names removed; session and group names replaced by id1, "
                       "id2, ...). Your home folder, user name, computer name, email addresses and any other path are "
                       "replaced with <HOME>, <USER>, <PC>, <EMAIL>, <PATH>.\nOpen each file and check it before you "
                       "attach the zip to an issue. Nothing was sent anywhere.\n"),
        # ensure_ascii=False: a name like José or a Hebrew folder stays as written, so the redactor can find it
        # (escaped as \u00e9 it never matched, consult round 14)
        "about.json": json.dumps(about, indent=1, ensure_ascii=False),
        "config.json": json.dumps(bundle_settings(config()), indent=1, ensure_ascii=False),
        "doctor.txt": doc_txt + "\n",
        "queue.json": json.dumps(queue, indent=1, ensure_ascii=False),
        "trace-tail.jsonl": "\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n",
    }
    os.makedirs(os.path.dirname(os.path.abspath(dest)) or ".", exist_ok=True)
    tmp = dest + ".tmp"
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        for n, body in files.items():
            z.writestr(n, (red(scrub_labels(body, labels)) if n != "README.txt" else body).encode("utf-8"))
    os.replace(tmp, dest)
    trace("bundle", events=len(events))
    return dest


def cmd_doctor(a) -> int:
    if getattr(a, "bundle", None) is not None:
        dest = a.bundle or os.path.join(os.getcwd(), time.strftime("loadq-report-%Y%m%d-%H%M%S.zip"))
        print("loadq: bug report written: " + write_bundle(dest))
        print("Open it and check it before attaching it to an issue; nothing was sent anywhere.")
        return 0
    res = doctor(fix=a.fix, fix_hooks=a.fix)
    for i in res["issues"]:
        print("ISSUE " + i)
    for f in res["fixed"]:
        print("FIXED " + f)
    if not res["issues"] and not res["fixed"]:
        print("ok")
    return 1 if res["issues"] else 0


def pct(xs: list[float], q: float) -> float | None:
    xs = sorted(x for x in xs if x is not None)
    return round(xs[min(len(xs) - 1, int(q * len(xs)))], 1) if xs else None


def peak_time_lines(H: list[dict], window_s: float = 60) -> list[str]:
    """When runs reach their peak memory (d-aef6f1), against the window a new run's asked memory is promised for
    (recent_start_s). Runs of 30 s or more only: a shorter run peaks within it by definition. Measured, not acted on."""
    pts = [(h["peak_at_s"], h.get("peak_mb") or 0) for h in H
           if h.get("peak_at_s") is not None and (h.get("run_s") or 0) >= 30]
    if not pts:
        return []
    late = [x for x in pts if x[0] > window_s]
    return [f"- Time to peak memory (runs of 30 s or more, n={len(pts)}): p50 {pct([x[0] for x in pts], .5)} s, "
            f"p90 {pct([x[0] for x in pts], .9)} s; {len(late)} peaked after the {window_s:g} s promise window"
            + (f" (their peak p50 {pct([x[1] for x in late], .5)} MB)" if late else "")]


def ceiling_evidence(ev: list[dict], reserve_mb: int = 4096) -> list[str]:
    """Evidence for the commit-ceiling decision (d-ff3fe0, d-f6f302): measured paging in each commit-ratio
    band, and how many waits the 1.5x ceiling held that a headroom rule (commit limit minus commit total,
    less the request, at least `reserve_mb` left) would have admitted. Measured, not acted on."""
    ticks = [e for e in ev if e["ev"] == "tick" and e.get("pages_in_s") is not None and e.get("commit") is not None]
    out = []
    if ticks:
        bands = ((0, 1.5), (1.5, 1.8), (1.8, 2.1), (2.1, 99))
        parts = []
        for lo, hi in bands:
            pg = [e["pages_in_s"] for e in ticks if lo <= e["commit"] < hi]
            if pg:
                parts.append(f"{lo}-{hi if hi < 99 else ''}x: n={len(pg)} median {pct(pg, .5)} p90 {pct(pg, .9)}")
        out.append("- Paging (pages read from disk per s) by memory-commit band: " + "; ".join(parts))
    # the same, averaged over each whole interval between ticks (d-c7ef0d), by free RAM (the floor's own gauge)
    avg = [e for e in ev if e["ev"] == "tick" and e.get("pages_in_avg_s") is not None and e.get("avail_mb") is not None]
    if avg:
        parts = []
        for lo, hi in ((0, 2048), (2048, 3072), (3072, 6144), (6144, 1 << 30)):
            b = [e for e in avg if lo <= e["avail_mb"] < hi]
            if b:
                parts.append(f"{lo}-{hi if hi < 1 << 30 else ''} MB: n={len(b)} in median {pct([e['pages_in_avg_s'] for e in b], .5)}"
                             f", out median {pct([e.get('pages_out_avg_s') for e in b], .5)}")
        out.append("- Paging averaged between ticks (pages/s) by free RAM: " + "; ".join(parts))
    held = [e for e in ev if e["ev"] == "waiting" and "memory commit" in str(e.get("why")) and e.get("headroom_mb") is not None]
    if held:
        # each request once (its events repeat while it waits): held, and would a headroom rule have let it in
        # at any of its recorded moments
        by: dict = {}
        for e in held:
            ok = e["headroom_mb"] - (e.get("asked_mb") or 0) >= reserve_mb
            k = e.get("lease") or id(e)
            by[k] = by.get(k, False) or ok
        would = sum(1 for v in by.values() if v)
        out.append(f"- Requests held by the 1.5x commit ceiling: {len(by)}; a headroom rule (>= {reserve_mb} MB left "
                   f"under the commit limit) would have admitted {would}")
    return out


def daily_report(now: float, with_canary: bool = True) -> str:
    """Measured, not judged: queue use, limits hit, hook advice, hogs, self-check issues, and the
    trivial-command canary vs the release's success criteria. Recurring issues become debt items."""
    cfg, c = config(), db()
    try:
        return _daily_report(now, with_canary, cfg, c)
    finally:
        c.close()  # closed explicitly, never left to garbage collection (ResourceWarning, 2026-12-01)


def _daily_report(now: float, with_canary: bool, cfg: dict, c) -> str:
    day = now - 86400
    H = [dict(r) for r in c.execute("SELECT * FROM history WHERE t_end>=?", (day,))]
    lines = [f"# loadq daily report {time.strftime('%Y-%m-%d %H:%M', time.localtime(now))}", ""]
    lines.append(f"- Queued runs finished: {len(H)}; wait p50 {pct([h['wait_s'] for h in H], .5)} s, p90 "
                 f"{pct([h['wait_s'] for h in H], .9)} s; run p90 {pct([h['run_s'] for h in H], .9)} s")
    lim, own, old = limit_stops(H)
    lines.append(f"- Stopped at the time limit: {lim}" + (f" (+{old} exit 124 from older runners, reason not recorded)" if old else "")
                 + f"; commands that exited 124 themselves: {own}; real peak memory p90 {pct([h.get('peak_mb') for h in H], .9)} MB")
    lines += peak_time_lines(H, cfg.get("recent_start_s", 60))
    adv = []
    hp = os.path.join(home(), "hook.jsonl")
    if os.path.exists(hp):
        with open(hp, encoding="utf-8") as fh:
            adv = jsonl(fh)
        adv = [x for x in adv if x["t"] >= day]
    srv = [x for x in adv if x.get("kind") == "server"]  # dev-server starts, advised --service (d-19794a)
    adv = [x for x in adv if x.get("kind") != "server"]
    queued_groups = {h["grp"] for h in H}
    lines.append(f"- Hook flagged {len(adv)} commands in {len({x['session'] for x in adv})} sessions; "
                 f"{len({x['session'] for x in adv} & queued_groups)} of those sessions used the queue; "
                 f"dev-server starts advised --service: {len(srv)}")
    hogs = find_hogs(load_samples(now, 24), cfg)
    tools = [h for h in hogs if h["kind"] not in ("session", "app")]
    lines.append(f"- Hogs (> {cfg['hog_min']} min at >= {cfg['hog_cores']} cores or {cfg['hog_mb']} MB): "
                 f"{len(tools)} tool/queued/VM trees, {len([h for h in hogs if h['kind'] == 'session'])} sessions")
    for h in tools[:8]:
        lines.append(f"  - {h['kind']} {h['name']} {h['hours']} h, {h['avg_cores']} cores, {h['max_mem_mb']} MB: {h['cmd'][:100]}")
    health = []
    hl = os.path.join(home(), "health.jsonl")
    if os.path.exists(hl):
        with open(hl, encoding="utf-8") as fh:
            health = jsonl(fh)
        health = [x for x in health if x["t"] >= day]
    kinds: dict[str, int] = {}
    shown: dict[str, str] = {}  # the latest real text of each kind, so the report keeps its numbers
    for x in health:
        for i in x["issues"]:
            k = reason_kind(i.split(":")[0], 80)
            kinds[k] = kinds.get(k, 0) + 1
            shown[k] = i.split(":")[0][:80]
    # One pass over the whole day, trace.jsonl and the archive (d-cfb817), keeping only the event kinds the
    # lines below use: `waiting` (most of the trace) and `wait` calls are counted as they stream past.
    keep_ev = {"tick", "long_wait", "idle", "limit_warn", "orphan_stop", "cancel", "gone", "giveup", "runner_error",
               "unacked", "idle_release", "idle_wake"}
    ev, by_ticket, held, n_ev, n_wait, first_t, ended = [], {}, {}, 0, 0, None, set()
    quick = {"queued": 0, "lane": 0, "stopped": 0}  # the quick lane (d-8e9bcc): asked for, used, stopped at its limit
    for e in iter_trace(day, max_bytes=None):
        n_ev += 1
        if first_t is None:
            first_t = e.get("t")
        k_ev = e.get("ev")
        if k_ev == "waiting":
            # requests held by each rule, each request once (counting events counted how often the live figures
            # moved: 16,999 "held by RAM" from ~150 requests on 2026-11-30, d-2d6c52)
            k = reason_kind(str(e.get("why", "")).split(";")[0])
            held.setdefault(k, set()).add(e.get("lease") or id(e))
            if "memory commit" in str(e.get("why")) and e.get("headroom_mb") is not None:
                ev.append({"ev": "waiting", "why": e.get("why"), "headroom_mb": e["headroom_mb"],
                           "asked_mb": e.get("asked_mb"), "lease": e.get("lease")})
        elif k_ev == "wait":
            n_wait += 1
        elif k_ev == "enq":
            if e.get("ticket"):
                by_ticket[e.get("lease")] = e["ticket"]
            quick["queued"] += bool(e.get("quick"))
        elif k_ev == "admit":
            quick["lane"] += str(e.get("path") or "").startswith("admitted: quick")
        elif k_ev == "end":
            if e.get("lease"):
                ended.add(e["lease"])
        elif k_ev in keep_ev:
            ev.append(e)
        if k_ev == "limit" and e.get("quick"):
            quick["stopped"] += 1
    lines += ceiling_evidence(ev)
    lines += long_wait_lines(ev, config())
    idl = [e for e in ev if e["ev"] == "idle"]
    if idl or any(e["ev"] == "limit_warn" for e in ev):
        lines.append(f"- Warned 5 min before the limit: {sum(1 for e in ev if e['ev'] == 'limit_warn')}; runs idle "
                     f"(no CPU) {RUN_IDLE_S // 60:g}+ min: {len(idl)} (not stopped; "
                     f"{sum(e.get('old') or 0 for e in ev if e['ev'] == 'idle_release')} CPU tokens given back, "
                     f"{sum(1 for e in ev if e['ev'] == 'idle_wake')} woke and took them again)")
    stops = [e for e in ev if e["ev"] == "orphan_stop"]
    if stops:
        lines.append(f"- Leftover trees stopped: {len(stops)} ({sum(e.get('mb') or 0 for e in stops)} MB; only trees proven "
                     f"left behind by ended sessions; `loadq trace --ev orphan_stop` lists them)")
    # a cancelled ticket's runner is stopped and then reaped: that one is counted as a cancel, not here
    cancelled = {e.get("ticket") for e in ev if e["ev"] == "cancel" and e.get("ticket")}
    # the ticket on the `gone` event itself first: the `enq` may be older than the window (consult round 5);
    # one entry per lease, so a removal traced by its runner and by a reaper is counted once. An event with no
    # lease is its own entry: keyed on None, every such event collapsed into one (consult round 6, d-2103c3).
    # a run that traced its own `end` and whose entry a reaper then removed (its DELETE had failed) ended once,
    # as itself: never also counted as left-when-its-runner-ended (consult round 7)
    gone_by: dict = {}
    for i, e in enumerate(ev):
        tk = e.get("ticket") or by_ticket.get(e.get("lease"))
        if e["ev"] == "gone" and (tk is None or tk not in cancelled) and not (e.get("lease") in ended):
            gone_by.setdefault(e.get("lease") or ("no-lease", i), e)
    gone = list(gone_by.values())
    gq = [e for e in gone if e.get("state") == "wait"]

    def waited_s(e):  # awake seconds when recorded; 0.0 is a time, not a missing value
        v = e.get("awake_s")
        return v if v is not None else (e.get("age_s") or 0)
    lines.append(f"- Left the queue when its runner ended (stopped from outside, d-5bbc90): {len(gq)} while queued"
                 + (f" (longest {max(waited_s(e) for e in gq) / 60:.0f} min)" if gq else "")
                 + f", {len(gone) - len(gq)} while running")
    cn = [e for e in ev if e["ev"] == "cancel"]
    cq = sum(1 for e in cn if e.get("was") == "queued")
    cr = sum(1 for e in cn if e.get("was") == "running")
    lines.append(f"- Cancelled (`loadq cancel`): {len(cn)}" + (f" ({cq} while queued, {cr} while running"
                 + (f", {len(cn) - cq - cr} other" if len(cn) - cq - cr else "") + ")" if cn else ""))
    # a ticket that was cancelled is counted once, as a cancel (consult round 6, probe F3: cancel + giveup)
    gu = [e for e in ev if e["ev"] == "giveup" and not (e.get("ticket") and e["ticket"] in cancelled)]
    lines.append(f"- Quick lane (--quick): {quick['queued']} queued as quick, {quick['lane']} started by the quick path "
                 f"while memory or a full lane held the line, {quick['stopped']} stopped at the quick limit")
    lines.append(f"- Gave up waiting (--max-wait, exit 75): {len(gu)}" +
                 (f"; longest wait {max(e.get('waited') or 0 for e in gu):.0f} s" if gu else ""))
    # a runner whose own round failed with nothing removed (the entry was already gone or the state file
    # unreadable): on no line before (consult round 6, d-2103c3)
    rerr = [e for e in ev if e["ev"] == "runner_error"]
    lines.append(f"- Runner errors (its own queue round failed, nothing removed): {len(rerr)}" +
                 (f"; latest: {str(rerr[-1].get('why'))[:100]}" if rerr else ""))
    una = [e for e in ev if e["ev"] == "unacked"]
    if una:
        lines.append(f"- Admitted but never picked up by its own client within {cfg['ack_s']} s (sent back to wait): {len(una)}")
    ticks = [e for e in ev if e["ev"] == "tick"]
    tick_cpu = [e["self_cpu_s"] for e in ticks if e.get("self_cpu_s") is not None]  # a missing value is not 0 s

    # awake seconds only: an older tick's wall time counts standby (one read 41,288 s), so it is left out
    tick_w = [e["awake_s"] for e in ticks if e.get("awake_s") is not None]
    slow = [w for w in tick_w if w > TICK_SLOW_S]
    lines.append(f"- Trace: {n_ev} events" + (f" (from {time.strftime('%H:%M', time.localtime(first_t))})" if first_t else "")
                 + "; requests held by: " +
                 (", ".join(f"{k} x{len(v)}" for k, v in sorted(held.items(), key=lambda kv: -len(kv[1]))[:4]) or "none") +
                 f"; wait calls {n_wait}; scheduled tick CPU p50 {pct(tick_cpu, .5)} s, max "
                 f"{round(max(tick_cpu), 1) if tick_cpu else None} s")
    lines.append(f"- Scheduled tick time (awake, {len(tick_w)} ticks): p50 {pct(tick_w, .5)} s, max {round(max(tick_w), 1) if tick_w else None} s; "
                 f"over {TICK_SLOW_S} s: {len(slow)}" + (" - ALERT: a tick near 15 min makes the scheduler skip runs "
                                                       "(d-4350f4)" if slow else ""))
    lines.append(f"- Self-checks: {len(health)}; issues: " + (", ".join(f"{shown[k]} x{v}" for k, v in kinds.items()) or "none"))
    busy = None
    if with_canary:
        machine_busy()
        time.sleep(2)
        busy = machine_busy()
    if with_canary and busy is not None and busy >= SATURATED:
        # the canary reads every session log (a few CPU minutes): never on a saturated machine (d-6c9a2c)
        lines.append(f"- Transcript canary: skipped, the CPU was {busy:.0%} busy; the next report runs it")
        with_canary = False
        trace("canary_skip", busy=busy)
    if with_canary:
        hist = os.path.join(repo_dir(), "measure", "history.py")
        if not os.path.isfile(hist):  # a source checkout's research script; not part of a release
            with_canary = False
            lines.append("- Transcript canary: not available in this install")
    if with_canary:
        try:
            r = subprocess.run([sys.executable, hist, "1"], capture_output=True, text=True, timeout=1200,
                               stdin=subprocess.DEVNULL, creationflags=0x08000000 | 0x00004000)  # NO_WINDOW|BELOW_NORMAL
            day_rows = [l for l in r.stdout.splitlines() if re.match(r"\d{4}-\d\d-\d\d ", l)]
            if r.returncode != 0 or not day_rows:  # a failed canary is said, never an empty table (d-79ab9a)
                raise RuntimeError(f"exit {r.returncode}, {len(day_rows)} day rows: {(r.stderr or '').strip()[-160:]}")
            lines.append("- Transcript canary (day, max sessions, max subagents, calls, timeouts, canary n, "
                         "median s, p90 s; target p90 < 5 s, timeouts -90% from ~92/day):")
            lines += [f"  - {l}" for l in day_rows]
        except Exception as e:
            lines.append(f"- Transcript canary: not measured ({e})")
    # Self-improvement: an issue seen in 3+ self-checks a day becomes a tracked debt item (deduplicated).
    # Only sightings after the latest install count (d-22bd81): a finding fixed by that install re-opened as debt
    # from the morning's sightings three times (d-a31359, d-0ec56d, d-a54bde).
    # `issue_logger` (a command, as a list) receives `add --title ... --source ...` for each; unset: not logged
    dbt = config().get("issue_logger")
    for k, v in recurring_kinds(health, installed_at()).items():
        if v >= 3 and isinstance(dbt, list) and dbt:
            lines.append("  - " + log_debt(dbt, k))
    txt = "\n".join(lines) + "\n"
    d = os.path.join(home(), "reports")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, time.strftime("%Y-%m-%d", time.localtime(now)) + ".md"), "w", encoding="utf-8") as fh:
        fh.write(txt)
    return txt


def installed_at() -> float:
    """When the installed copy was installed (its source.json), 0 when unknown."""
    try:
        with open(os.path.join(os.path.dirname(app_path()), "source.json"), encoding="utf-8") as fh:
            return float(json.load(fh).get("installed_at") or 0)
    except (OSError, ValueError, TypeError):
        return 0.0


def recurring_kinds(health: list[dict], since_t: float) -> dict[str, int]:
    """Self-check issue kinds counted over the checks made at or after since_t."""
    out: dict[str, int] = {}
    for x in health:
        if x.get("t", 0) >= since_t:
            for i in x.get("issues", []):
                k = reason_kind(i.split(":")[0], 80)
                out[k] = out.get(k, 0) + 1
    return out


def log_debt(dbt: str, k: str, run=None) -> str:
    """Log a recurring self-check issue as debt; the report line says whether it was logged. A timeout or a
    refusal of debt.py broke the whole report, and the line said "logged" either way (consult round 9)."""
    run = run or subprocess.run
    try:
        pre = list(dbt) if isinstance(dbt, list) else [sys.executable, dbt]
        r = run(pre + ["add", "--root", repo_dir(),
                 "--title", f"Self-check recurring: {k}", "--sev", "HIGH", "--urg", "soon", "--val", "high",
                 "--cost", "S", "--model", "opus-medium", "--area", "Operations", "--source", "loadq daily report"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
                stdin=subprocess.DEVNULL, creationflags=0x08000000 if IS_WIN else 0)  # CREATE_NO_WINDOW
    except (OSError, subprocess.SubprocessError) as e:
        return f"NOT logged as debt ({type(e).__name__}): {k}"
    if r.returncode != 0:
        return f"NOT logged as debt (debt.py exit {r.returncode}: {(r.stderr or r.stdout or '').strip()[-120:]}): {k}"
    return f"logged as debt: {k}"


def cmd_report(a) -> int:
    print(daily_report(time.time(), with_canary=not a.no_canary))
    return 0


def own_io_mem_priority(io: int | None = None, mem: int | None = None) -> dict:
    """This process's I/O priority (0 very low, 1 low, 2 normal) and memory priority (1-5, 5 normal), after
    setting either when given. d-eb817f: Task Scheduler starts the tick at task priority 7, which also gives it
    memory priority 2 and I/O priority 1 (read from a live tick, 2026-12-03). Under heavy paging (~10,000 pages
    in per second) its pages are trimmed first and its reads served last: 7-10 s of CPU took 4-25 min."""
    out: dict = {}
    if not IS_WIN:
        return out

    class MPI(ctypes.Structure):
        _fields_ = [("MemoryPriority", wintypes.ULONG)]
    me = wintypes.HANDLE(-1)  # this process (pseudo handle)
    try:
        nt = ctypes.WinDLL("ntdll")
        if io is not None:
            v = wintypes.ULONG(io)
            st = nt.NtSetInformationProcess(me, 33, ctypes.byref(v), ctypes.sizeof(v))  # 33 = ProcessIoPriority
            if st != 0:
                out["io_err"] = f"{st & 0xffffffff:#x}"
        if mem is not None:
            m = MPI(mem)
            if not k32.SetProcessInformation(me, 0, ctypes.byref(m), ctypes.sizeof(m)):  # 0 = ProcessMemoryPriority
                out["mem_err"] = ctypes.get_last_error()
        v = wintypes.ULONG()
        out["io"] = v.value if nt.NtQueryInformationProcess(me, 33, ctypes.byref(v), ctypes.sizeof(v), None) == 0 else None
        m = MPI()
        out["mem"] = m.MemoryPriority if k32.GetProcessInformation(me, 0, ctypes.byref(m), ctypes.sizeof(m)) else None
    except Exception as e:  # never stops the tick; the trace says it could not
        out["err"] = f"{type(e).__name__}: {e}"[:160]
    return out


@contextlib.contextmanager
def polite_io():
    """Low I/O (1) and memory (2) priority for bulk work, then back to what it was. The tick raises its own priority
    to normal so its few seconds of checks finish (d-eb817f); compressing up to ARCHIVE_BUDGET of archive must not
    then compete with the foreground work for disk and cache."""
    cur = own_io_mem_priority()
    io0, mem0 = cur.get("io"), cur.get("mem")
    own_io_mem_priority(io=1 if io0 is not None and io0 > 1 else None, mem=2 if mem0 is not None and mem0 > 2 else None)
    try:
        yield
    finally:
        own_io_mem_priority(io=io0 if io0 is not None and io0 > 1 else None,
                            mem=mem0 if mem0 is not None and mem0 > 2 else None)


def cmd_present(a) -> int:
    """`loadq present on|off|status`: the manual switch for presenting mode (the flag file `tick` also reads)."""
    cfg, now = config(), time.time()
    fp = present_flag_path()
    if a.action == "on":
        hours = a.hours if a.hours is not None else cfg.get("present_default_h", 4)
        if not (hours == hours) or hours <= 0 or hours > 24:
            print("loadq: --hours must be between 0 and 24 (a forgotten switch must not hold the queue for good)", file=sys.stderr)
            return 2
        with open(fp + ".tmp", "w", encoding="utf-8") as fh:
            json.dump({"set": now, "until": now + hours * 3600, "by": os.environ.get("CLAUDE_CODE_SESSION_ID") or "user"}, fh)
        replace_retry(fp + ".tmp", fp)
        trace("present", state="on", hours=hours, source="manual")
        print(f"loadq: presenting mode ON until {time.strftime('%H:%M', time.localtime(now + hours * 3600))}. "
              f"Queued requests above {cfg.get('present_mem_mb', 512)} MB or {cfg.get('present_cpu', 1)} CPU wait; "
              f"running jobs continue. `loadq present off` releases them.")
        return 0
    if a.action == "off":
        had = present_flag(now) is not None
        with contextlib.suppress(OSError):
            os.remove(fp)
        _PRESENT_CACHE.update(t=0.0, key=None, val=None)
        trace("present", state="off", had_flag=had, source="manual")
        auto = presenting(cfg, now)
        print("loadq: presenting mode switch OFF" + (" (it was on)" if had else " (it was already off)") + ".")
        if auto:
            print(f"loadq: still presenting by detection ({auto['reason']}); held requests are released when that ends, "
                  f"or set \"present_auto\": false in config.json to use the manual switch only.")
            return 0
        return 0
    p = presenting(cfg, now)
    print(present_note(cfg, p) if p else "presenting mode: off")
    if a.action == "status":
        pr = present_probes()
        print(f"detected: notification state {pr['qun']}, display topology "
              f"{TOPOLOGY_NAMES.get(pr['topology'], pr['topology'])}; flag file: "
              f"{'on' if present_flag(now) else 'off'}; auto-detection {'on' if cfg.get('present_auto', True) else 'off'}")
    return 0


def cmd_tick(a) -> int:
    """The scheduled entry point. Every part runs even if another fails; failures go to health.jsonl."""
    now = time.time()
    # Normal memory and I/O priority for the tick's own few seconds of work (d-eb817f); its CPU priority stays
    # below normal (the task's), so it still never competes with the work it watches. Only ever raised.
    was = own_io_mem_priority()
    prio = own_io_mem_priority(io=2 if (was.get("io") is not None and was["io"] < 2) else None,
                               mem=5 if (was.get("mem") is not None and was["mem"] < 5) else None)
    prio["was"] = {k: was.get(k) for k in ("io", "mem")}
    a0 = awake()  # the tick's own duration in awake seconds: a tick that spans standby is not slow (d-4350f4)
    errs = []
    steps = {}  # wall seconds per step, so a slow tick says which part was slow (18:02 tick, 2026-11-18: 62 s)
    for name, fn in (("watch+orphans", lambda: cmd_orphans(argparse.Namespace(min_age=60, kill=False, log=True, quiet=True))),
                     ("self-check", lambda: doctor(fix=True, now=time.time()))):
        t0 = time.time()
        res = None
        try:
            res = fn()
        except Exception as e:  # keep going; record it where the next self-check and report see it
            errs.append(f"{name} failed: {type(e).__name__}: {e}")
        steps[name] = round(time.time() - t0, 1)
        if isinstance(res, dict) and res.get("secs"):  # the self-check's slowest parts, so a slow tick names them
            slow = sorted(res["secs"].items(), key=lambda kv: -kv[1])[:3]
            steps[name + " parts"] = {k: v for k, v in slow if v >= 1}
    rp = os.path.join(home(), "reports", time.strftime("%Y-%m-%d", time.localtime(now)) + ".md")
    mark = rp + ".attempts"
    tries = 0
    try:
        with open(mark, encoding="utf-8") as fh:
            tries = int(fh.read().strip() or 0)
    except (OSError, ValueError):
        pass
    if not os.path.exists(rp) and time.localtime(now).tm_hour >= 6 and tries < 2:
        try:
            os.makedirs(os.path.dirname(rp), exist_ok=True)
            with open(mark, "w", encoding="utf-8") as fh:
                fh.write(str(tries + 1))
            t0 = time.time()
            daily_report(now)
            steps["report"] = round(time.time() - t0, 1)
        except Exception as e:
            errs.append(f"daily report failed (attempt {tries + 1} of 2 today): {type(e).__name__}: {e}")
    # Presenting mode: the tick reads the manual flag file, removes an expired one, and records what it saw
    # (the answer for every waiter is also read live each second; this is the record and the clean-up).
    pstate = None
    try:
        fp = present_flag_path()
        if os.path.exists(fp) and present_flag(now) is None:
            with contextlib.suppress(OSError):
                os.remove(fp)
            trace("present", state="off", source="tick: flag expired or unreadable")
        pm = presenting(config(), now, probes=present_probes(), flag=present_flag(now))
        pstate = pm["reason"] if pm else None
    except Exception as e:
        errs.append(f"presenting check failed: {type(e).__name__}: {e}")
    if pstate:
        trace("presenting", reason=pstate)
    # Memory and CPU gauges beside measured paging, one sample a tick (~1 s wall, no program started)
    gauges = {}
    t0 = time.time()
    try:
        machine_busy()
        pg = pages_in_per_s(1.0)
        pr = pressure()
        gauges = dict(pages_in_s=pg, busy=machine_busy(), commit=pr["commit_ratio"], headroom_mb=pr.get("headroom_mb"),
                      avail_mb=pr["avail_mb"])
    except Exception as e:
        errs.append(f"gauge sample failed: {type(e).__name__}: {e}")
    # paging averaged over the whole interval since the previous tick (d-c7ef0d), from cumulative counters
    try:
        sp = os.path.join(home(), "paging_state.json")
        prev = _read_json(sp, tries=3) if os.path.exists(sp) else None
        cur = paging_counts()
        gauges.update(paging_avg(prev, cur))
        if cur:
            with open(sp + ".tmp", "w", encoding="utf-8") as fh:
                json.dump(cur, fh)
            replace_retry(sp + ".tmp", sp)
    except Exception as e:
        errs.append(f"paging average failed: {type(e).__name__}: {e}")
    steps["gauges"] = round(time.time() - t0, 1)
    # what the scheduled task itself costs, every time (owner 2026-11-18: no check may weigh on the machine)
    trace("tick", **gauges, steps=steps, prio=prio, wall_s=round(time.time() - now, 1), awake_s=round(awake() - a0, 1),
          self_cpu_s=round(time.process_time(), 2),
          scan=SCAN_COST.get("how", "powershell"), scan_wall_s=SCAN_COST.get("wall_s"),
          scan_ps_cpu_s=SCAN_COST.get("ps_cpu_s"), scan_self_cpu_s=SCAN_COST.get("self_cpu_s"), errors=errs or None)
    if errs:
        with open(os.path.join(home(), "health.jsonl"), "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"t": now, "issues": errs, "fixed": []}) + "\n")
        for e in errs:
            print(e, file=sys.stderr)
    return 1 if errs else 0


# ---------------------------------------------------------------- Claude Code hook
# A heavy program may follow a path (`.venv/Scripts/pytest.exe`) or an opening quote (`powershell
# -Command "pytest"`). Misses and false flags from consult r2 (debt d-461cfe): measure/hook_cases.py.
HEAVY = re.compile(
    r"(^|[\s;&|(\"'/\\{])((pytest|py\.test|Rscript|tox|nox|vitest|jest|make)(\.(exe|cmd|bat|ps1))?(?![\w.-])|"
    r"R\s+CMD|cargo\s+(build|test)|go\s+(test|build)\b|"
    r"(npm|pnpm|yarn)\s+(ci\b|(run\s+)?(test|build|e2e))|npx\s+(vitest|jest|playwright|next\s+build|tsc)|"
    r"playwright\s+test|docker\s+(build|compose\s+up)|-m\s+unittest\b|"
    r"python[\d.]*(\.exe)?\s+\S*(bench|harness|batch|run_all|release_value_diff|endtoend)\S*)"
    r"|\s--(workers|jobs|numprocesses)[=\s]+\d", re.I)
# a word tool must END there: `vim pytest.ini`, `code vitest.config.ts` and `cat noxfile.py` are files, not runs
# (consult round 7); a program file (`pytest.exe`) still is one.
# Asking a test tool for its version or help, installing it, or asking where it is, is not running it (consult
# round 7: `npm install -D vitest`, `uv add --dev pytest`, `which pytest` were flagged).
NOT_A_RUN = re.compile(r"\s(--version|--help|-h)(?:\s*(?:\d?>>?|&>)\s*(?:&\d|[^\s;&|]+))*\s*$|^\s*(pip\d*|uv\s+(pip|add|remove|tool\s+install)|pipx|"
                       r"python[\d.]*(\.exe)?\s+-m\s+pip|(npm|pnpm|yarn)\s+(install|i|add|remove|uninstall)|"
                       r"conda\s+install|choco|winget|scoop|brew|which|where(\.exe)?|type|command\s+-v|"
                       r"Get-Command|gcm)\s", re.I)


# Each chained step is judged on its own; a step that goes through `loadq run|submit` is already
# queued (no whole-command exemption: `loadq status && pytest` is still heavy, consult r2). Light first words never need the queue even if they mention a test tool.
# Leading `cd DIR &&` / `cd DIR;` steps and VAR=value prefixes do not change what the command is
# (measured 2026-11-17: 24 of 468 advice messages went to commands already queued after a `cd`).
LEAD = re.compile(r"^\s*(?:(?:cd|pushd|Set-Location)\s+(?:\"[^\"]*\"|'[^']*'|(?:\\.|[^\s\\])+)\s*(?:&&|;)\s*"
                  r"|[A-Za-z_]\w*=(?:\"[^\"]*\"|'[^']*'|\$\((?:[^()]|\([^()]*\))*\)|`[^`]*`|\\.|[^\s\"'`$\\]|\$(?!\())*\s+)*")
# a value is quoted pieces, $( ) / backtick substitutions (one nested level: `X=$(echo $(date))`, consult round 7),
# backslash-escaped characters and plain text, each taken whole: `X=$(mktemp -d)` was cut at its inner space
# (d-6d21b1), and so was `X=a\ b` (release QA 2026-11-27); a quoted value is taken whole or not at all
# (2026-11-18). The pieces never overlap, so no nested repeat backtracks.
# A heredoc: its opener line's rest (`<<'EOF' && pytest -q`) is still commands; its body is data, except for a
# shell (`bash <<EOF`), and an unquoted delimiter still runs the body's $( ) and backticks (consult round 7).
# [ \t]* never crosses a line, so a long run of blank lines is read once, not once per line (consult round 7).
HEREDOC = re.compile(r"(?<!<)<<-?[ \t]*(['\"]?)(\w+)\1([^\n]*)\n.*?\n[ \t]*\2[ \t\r]*(?=\n|$)", re.S)
FEEDS_SHELL = re.compile(r"(?:^|[\s/\\\"'])(?:(?:ba|z|da)?sh|powershell|pwsh)(?:\.exe)?[\"']?(?:\s+-[\w-]+)*\s*$", re.I)
# bash quoting: $'...' (backslash escapes), "..." (backslash escapes), '...' (none); a quote right after a
# backslash outside quotes is a plain character, and not a quote start (so 5,000 `\"` cost one pass, not 5,000)
QUOTED = re.compile(r"\$'(?:[^'\\]|\\.)*'|(?<!\\)\"(?:[^\"\\]|\\.)*\"|(?<!\\)'[^']*'")
# PowerShell quoting: here-strings @'...'@ / @"..."@, "..." with backtick escapes and "" for a quote, '...' with ''
# for a quote; a backslash is an ordinary character (consult round 7: `Remove-Item "C:\tmp\" ; pytest -q`)
PS_QUOTED = re.compile(r"@'\r?\n.*?\r?\n'@|@\"\r?\n.*?\r?\n\"@|\"(?:[^\"`]|`.|\"\")*\"|'(?:[^']|'')*'", re.S)
# a quoted loadq PATH (a folder path ending in loadq, loadq.py or loadq.exe), never prose that merely ends with the word
LOADQ_PATH = re.compile(r"(?:[^\\/\s\"']*(?:[\\/][^\\/\"\n]*)*[\\/])?loadq(?:\.py|\.exe)?", re.I)  # a folder may hold ' (it''s)
# PowerShell accepts any prefix of -EncodedCommand down to -e / -ec
ENCODED = re.compile(r"(?:^|[\s/\\\"'])(?:powershell|pwsh)(?:\.exe)?[\"']?[^;&|\n]*?\s-(e|ec|en\w*)\s+([A-Za-z0-9+/=]{4,})",
                     re.I)


def _heredocs(s: str, keep_subst: bool) -> str:
    """Heredoc bodies blanked (same length, so positions hold); with keep_subst, an unquoted delimiter's body is
    kept with its quotes blanked: bash still runs its $( ) and backticks, and its quotes are plain text."""
    def f(m):
        lo = max(0, m.start() - 200)  # a bounded look-back: many heredocs cost one pass each, never the whole text
        if FEEDS_SHELL.search(s[(max(s.rfind(ch, lo, m.start()) for ch in ";&|\n(") + 1) or lo:m.start()]):
            return m.group(0)  # a script for a shell: its body is commands
        head, rest = " " * (m.start(3) - m.start()), m.group(3)
        if keep_subst and not m.group(1):
            return head + rest + re.sub(r"['\"]", " ", s[m.end(3):m.end()])
        return head + rest + " " * (m.end() - m.end(3))
    return HEREDOC.sub(f, s)


def _encoded(cmd: str) -> list[str]:
    """The scripts handed to powershell -EncodedCommand (base64 of UTF-16LE), decoded."""
    import base64
    out = []
    for m in ENCODED.finditer(cmd):
        # -ec is PowerShell's own alias, not a prefix (review 2026-12-14: it was skipped, so its script went unread)
        if not ("encodedcommand".startswith(m.group(1).lower()) or m.group(1).lower() == "ec"):
            continue
        try:
            out.append(base64.b64decode(m.group(2), validate=True).decode("utf-16-le"))
        except (ValueError, UnicodeDecodeError):
            pass
    return out


def substitutions(masked: str, cmd: str, ps: bool = False, spans: list | None = None) -> list[str]:
    """The bodies of every $( ), <( ) and >( ) at any depth (consult round 7: `echo $(pytest -q $(date))` and
    `cat <(pytest -q)` were missed), and of every backtick pair (bash only; in PowerShell a backtick escapes).
    Found in `masked` (single-quoted text and data blanked, same length), read from `cmd`. An escaped `\\$(`
    (`` `$( `` in PowerShell) is text. Each body comes with its own nested substitutions cut out (each of those is
    returned on its own), so every character is judged once: 10,000 nested `$(` cost one pass, not 10,000."""
    out, stack, i, n = [], [], 0, len(masked)  # a frame: [body start, open plain "(" count, nested spans]
    esc = "`" if ps else "\\"
    while i < n:
        ch = masked[i]
        if ch == esc:
            i += 2
            continue
        if ch in "$<>" and masked.startswith("(", i + 1):
            stack.append([i + 2, 0, []])
            i += 2
            continue
        if ch == "(" and stack:
            stack[-1][1] += 1
        elif ch == ")" and stack:
            if stack[-1][1]:
                stack[-1][1] -= 1
            else:
                st, _, kids = stack.pop()
                pieces, pos = [], st
                for ks, ke in kids:
                    pieces += [cmd[pos:ks], " "]
                    pos = ke
                out.append("".join(pieces) + cmd[pos:i])
                if stack:
                    stack[-1][2].append((st - 2, i + 1))
                elif spans is not None:
                    spans.append((st - 2, i + 1))  # an outermost one: (start of `$(`, end after `)`)
        i += 1
    if not ps:
        for m in BACKTICK.finditer(masked):
            out.append(cmd[m.start(1):m.end(1)])
            if spans is not None:
                spans.append((m.start(0), m.end(0)))
    return out


def _mask(cmd: str, ps: bool) -> str:
    """cmd with heredoc bodies and single-quoted text blanked, same length: where substitutions can run."""
    blank = lambda m: " " * len(m.group(0))
    s = cmd if ps else _heredocs(cmd, keep_subst=True)
    return (PS_QUOTED if ps else QUOTED).sub(lambda m: m.group(0) if m.group(0)[:2] in ('@"',) or m.group(0)[0] == '"'
                                             else blank(m), s)


_LQ_SET_SH = re.compile(r"(?:^|[\s;&|(])([A-Za-z_]\w*)=(\"[^\"\n]*\"|'[^'\n]*'|[^\s;&|]+)")
_LQ_SET_PS = re.compile(r"\$([A-Za-z_]\w*)\s*=\s*(\"[^\"\n]*\"|'[^'\n]*'|[^\s;&|]+)")


def loadq_names(cmd: str, ps: bool = False) -> list[str]:
    """Variables the command sets to loadq's path (`L=".../loadq.py"`, `L="python .../loadq.py"`, PowerShell
    `$L = "...\\loadq.py"`)."""
    return list(dict.fromkeys(m.group(1) for m in (_LQ_SET_PS if ps else _LQ_SET_SH).finditer(cmd)
                              if re.search(r"loadq(\.py|\.exe)?$", m.group(2).strip("\"'").rstrip("/\\"), re.I)))


def loadq_call(cmd: str, ps: bool = False, names: list[str] | None = None) -> re.Pattern:
    """`loadq run|submit` as written, also through a variable the same command sets to loadq's path
    (`L=".../loadq.py"; python "$L" submit ...`, `L="python .../loadq.py"; $L submit ...`): read as not queued,
    it was all 12 wrong hook flags in 5,000 real commands (d-fb7fce, 2026-11-30)."""
    names = loadq_names(cmd, ps) if names is None else names
    alt = r"(?<![\w.-])loadq(\.py|\.exe)?" + "".join(r"|\$\{?" + re.escape(n) + r"\}?(?!\w)" for n in names)
    return re.compile(r"(?:" + alt + r")[\"']?\s+(run|submit)\b", re.I)


def command_core(cmd: str, ps: bool = False, queued_re: re.Pattern | None = None,
                 lq_names: list[str] | None = None) -> str:
    """The text that is actually executed as commands: heredoc bodies (files being written, scripts fed
    to an interpreter) and quoted arguments (commit messages, search patterns) removed, except a quoted
    script handed to `bash -c` / `powershell -Command` / `eval`, which IS a command. 61 of 468 advice messages
    on 2026-11-17 matched only such text."""
    out = cmd[LEAD.match(cmd).end():]
    if not ps:
        out = _heredocs(out, keep_subst=False)
    # Found once, then looked up per quoted piece: re-searching the whole text before every quote made a
    # quote-dense command cost length x quotes (20,000 chars took over 10 s, 2026-11-27).
    import bisect
    seps = [i for i, ch in enumerate(out) if ch in ";&|\n"]
    # queued_re: the whole command's, when cmd is a $( ) body inside it (a substitution sees the variables set
    # before it); built once per command, never per body (per body made 10,000 nested ( ) take 47 s)
    names = loadq_names(cmd, ps) if lq_names is None else lq_names
    queued_at = [(x.start(), x.end()) for x in (queued_re or loadq_call(cmd, ps, names)).finditer(out)]
    # a quoted variable holding loadq's path stays, like a quoted loadq path (`python "$LQ" submit -- npm ci`)
    lq_var = re.compile(r"\$\{?(?:" + "|".join(map(re.escape, names)) + r")\}?") if names else None
    queued_starts = [s for s, _ in queued_at]

    def after_queued_call(p):  # a `loadq run|submit` call stands between the last separator and p
        k = bisect.bisect_left(seps, p) - 1
        last = seps[k] if k >= 0 else -1
        j = bisect.bisect_right(queued_starts, last)
        return j < len(queued_at) and queued_at[j][1] <= p

    def q(m):
        g = m.group(0)
        if g.startswith("$'") or g.startswith("@'"):
            return " '' "  # ANSI-C or literal here-string text: never runs
        dq = g[0] == '"' or g.startswith('@"')
        body = g[2:-2] if g[0] == "@" else g[1:-1]
        if "\n" not in g and (LOADQ_PATH.fullmatch(body) or (lq_var and lq_var.fullmatch(body))):
            return g  # a quoted loadq PATH stays; other quoted text naming loadq is text (d-6d21b1, consult round 7)
        # a script handed to a queued run is already under the queue, whatever it chains (2026-11-18 replay)
        if after_queued_call(m.start()):
            return " '' "
        # a script for a SHELL (`bash -c`, `bash -lc`, `cmd /c`, `powershell -Command`, `eval`, `iex`) is a command
        # and stays; a `python -c` / `node -e` script is code in another language and is blanked like any quoted text
        before = out[max(0, m.start() - 80):m.start()]
        # options may take a value (`-ExecutionPolicy Bypass`, `-o pipefail`): d-4bb580
        keep = re.search(r"(?:^|[\s/\\\"'])((ba|z|da)?sh|cmd|powershell|pwsh)(\.exe)?[\"']?"
                         r"(\s+(?:[-/+][\w-]+(?:\s+(?![-/])[A-Za-z][\w.]*)?|pipefail|errexit|nounset))*?"
                         r"\s+(-[a-z]*c|/c|-Command)\s*$|(?:^|[\s;&|(])(eval|watch|Invoke-Expression|iex|"
                         r"git\s+(?:rebase\b.*?\s(?:-x|--exec)|bisect\s+run|submodule\s+foreach))\s+$",
                         before, re.I)
        if keep:
            # the script is judged as commands of its own, in its own shell's quoting (consult round 7:
            # `eval "echo pytest"` and `bash -c "git log --grep pytest"` were judged as one step starting with the
            # shell's name, so a light first word inside never counted)
            inner_ps = bool(re.match(r"powershell|pwsh|Invoke-Expression|iex", keep.group(1) or keep.group(6) or "",
                                     re.I))
            return " '' ; " + command_core(body, inner_ps) + " ; "
        # a quoted word in the program's place (`'pytest' -q`) is the program itself (d-4bb580), and so is a quoted
        # program PATH with spaces (`"/c/Program Files/R/bin/Rscript.exe" x.R`, found by the round-7 replay); its
        # spaces become _ so the path stays one word
        if body and (not re.search(r"\s", body) or re.search(r"[\\/]", body)):
            j = m.start() - 1
            while j >= 0 and out[j].isspace() and out[j] != "\n":  # a line break ends a step (held-out corpus)
                j -= 1
            # the start, right after ; & | && || ( { or a line break, or after a keyword (`then`, `do`, `!`)
            if j < 0 or out[j] in ";&|({\n" or re.search(r"(?:^|[\s;&|(])(?:then|do|else|elif|if|while|until|time|!)$",
                                                          out[max(0, j - 8):j + 1]):
                return re.sub(r"\s", "_", body)
        # inside double quotes a command substitution still runs: keep its body as a step of its own
        if dq:
            subs = substitutions(body, body, ps)  # an apostrophe inside double quotes is a plain character
            if subs:
                return " '' ; " + " ; ".join(subs) + " ; "
        return " '' "
    return (PS_QUOTED if ps else QUOTED).sub(q, out)


BACKTICK = re.compile(r"(?<!\\)`((?:[^`\\]|\\.)*)`")
# a light program may be named by its path (`/usr/bin/git`, `"C:/Program Files/Git/bin/git.exe"`)
LIGHT_FIRST = re.compile(r"^\s*(?:[^\s;&|]*[\\/])?(git(?:\.exe)?\b(?!\s+bisect\s+run\b)(?!\s+rebase\b.*?\s(?:-x|--exec)\b)"
                         r"(?!\s+submodule\s+foreach\b)"
                         r"|(echo|printf|cat|grep|rg|sed|head|tail|ls|less|wc|Get-Content|Select-String|Write-Output|"
                         r"Write-Host)(?:\.exe)?\b"
                         # tools that find or stop a program by name never run it: `pkill -f pytest`, `taskkill /im
                         # pytest.exe` were read as a pytest run, so under --enforce a session was denied stopping a
                         # stray run (consult round 9, 2026-12-01)
                         r"|(pkill|pgrep|kill|killall|taskkill|tasklist|ps|which|whereis|where|type|man|"
                         r"Get-Process|Stop-Process|Get-Command|gcm)(?:\.exe)?(?![\w-]))", re.I)
# keywords that come before a step's program: `if grep -q pytest x; then` starts with grep (consult round 7)
KEYWORDS = re.compile(r"^\s*(?:(?:if|then|do|else|elif|while|until|time)\s+|[!{(]\s*)+", re.I)
# `for b in vitest eslint tsc` / `select` / `case x in`: the words are a list of data, not a program run (a
# substitution in it is judged on its own)
WORD_LIST = re.compile(r"^\s*(?:for|select|case)\s+[\w${}\"']+\s+in\b", re.I)
# a step ends at && || ; | newline, and at a single & (background, or PowerShell's call operator); not at 2>&1 / &>
STEP_SPLIT = re.compile(r"&&|\|\||[;|\n]|(?<![>&])&(?![>&])")


# Dev servers (d-19794a; owner 2026-11-30: "Hook advises --service"). A server started outside the queue holds
# memory the queue cannot see, and nothing stops it (ten forgotten `python -m http.server` on 2026-11-15).
# `loadq run --service` books its memory (no CPU tokens) and stops it at the time limit. --enforce never blocks a
# server start; --enforce-servers does (owner 2026-12-10). Read per step like HEAVY, with the same exclusions.
DEV_SERVER = re.compile(
    r"(^|[\s;&|(\"'{])("
    # a script suffix naming a task is not a server: `npm run dev:build`, `dev:test` (consult round 9)
    r"(npm|pnpm|yarn|bun)\s+(run\s+)?(dev|start|serve|preview)"
    r"(?!:[\w:.-]*(build|test|lint|check|clean|format|fmt|e2e|deploy|release|migrate|seed|install|setup|gen))"
    r"(:[\w:.-]+)?(?![\w-])|"
    r"(next|nuxt|astro|remix|vite)\s+(dev|start|preview|serve)(?![\w-])|"
    r"(npx|bunx)\s+(serve|http-server|live-server)(?![\w-])|"
    # also last on the line, and through `python -m` (consult round 13); never `--help` / `--version`
    r"(uvicorn|gunicorn|hypercorn)(\.exe)?(?!\s+(--help|--version|-h|-V)(\s|$))(\s|$)|"
    r"-m\s+(uvicorn|gunicorn|hypercorn)(?!\s+(--help|--version|-h|-V)(\s|$))(\s|$)|"
    r"(-m\s+)?(flask|streamlit)\s+run\b|fastapi\s+(dev|run)\b|manage\.py\s+runserver\b|-m\s+http\.server\b|"
    r"(wrangler|vercel|netlify)\s+dev\b|hugo\s+server?\b|jekyll\s+serve\b)"
    # bare `vite` (with flags only) is its dev server; `vite build` is not. At the step start only, so a path
    # ending in vite (`rm -rf node_modules/vite`, `cd vite`) is never read as one; by its file too
    # (`node .../vite/bin/vite.js --host ...`, held-out corpus 2026-11-19).
    r"|^\s*(node(\.exe)?\s+(-\S+\s+)*)?((npx|bunx|pnpm(\s+exec)?|yarn)\s+)?(\S*[\\/])?vite(\.cmd|\.m?js)?(?=\s*$|\s+-)", re.I)


def _steps(cmd: str, ps: bool):
    """The command's executed text, its steps, and the pattern of steps already under loadq."""
    # a line continued with a backslash (a backtick in PowerShell) is one line (consult round 7)
    cmd = re.sub(r"`\r?\n" if ps else r"\\\r?\n", " ", cmd)
    names = loadq_names(cmd, ps)
    queued = loadq_call(cmd, ps, names)  # this step already goes through the queue (directly or through a variable)
    # Judge each chained step on its own: `git log; pytest` is heavy, `git commit -m "...pytest..."` is not.
    # A command substitution runs whatever the step around it is (`echo $(pytest -q)`): judged as a step.
    # Substitutions anywhere outside single quotes and heredoc bodies run, `out=$(pytest -q)` included.
    # Found in a copy with heredoc bodies and single-quoted text masked (same length, so positions hold), then
    # each body is read from the real text and judged like a command: `$(bash -c 'pytest')` keeps its script.
    spans: list = []
    subs = substitutions(_mask(cmd, ps), cmd, ps, spans)
    # The outer command is judged with each body cut out (each is judged on its own): split inside a body at its
    # | or ;, `X=$(grep k f | sed s) npx playwright test` read as a step starting with sed, so the run was missed,
    # and `R=$(ls x | tail -1)` as a step starting with `R=$(ls` (d-fb7fce held-out corpus, 2026-11-30)
    pieces, pos = [], 0
    for s, e in sorted(spans):
        if s >= pos:
            pieces += [cmd[pos:s], "$( )"]
            pos = e
    core = command_core("".join(pieces) + cmd[pos:], ps, queued, names)
    core = core + "".join(f" ; {command_core(b, ps, queued, names)}" for b in subs)
    steps = [s[KEYWORDS.match(s).end():] if KEYWORDS.match(s) else s for s in STEP_SPLIT.split(core)]
    steps = [s[LEAD.match(s).end():] for s in steps]
    return cmd, core, steps, queued


def _flagged(cmd: str, ps: bool, pat, also=None) -> str | None:
    """The core of a command with a step that matches pat (and `also`, when given: one step matching both)."""
    cmd, core, steps, queued = _steps(cmd, ps)
    if any(pat.search(s) and (also is None or also.search(s)) and not LIGHT_FIRST.match(s)
           and not NOT_A_RUN.search(s) and not queued.search(s) and not WORD_LIST.match(s) for s in steps):
        return core
    # a script handed over as -EncodedCommand is judged like any PowerShell command (consult round 7)
    return next((h for h in (_flagged(b, True, pat, also) for b in _encoded(cmd)) if h), None)


def is_heavy(cmd: str, ps: bool = False) -> str | None:
    """The executed text of a heavy command not already under loadq, else None. ps: the PowerShell tool's
    command (PowerShell quoting, no heredocs, backtick escapes)."""
    return _flagged(cmd, ps, HEAVY)


def is_server(cmd: str, ps: bool = False) -> str | None:
    """The executed text of a dev-server start not already under loadq, else None (d-19794a)."""
    return _flagged(cmd, ps, DEV_SERVER)


def is_heavy_server(cmd: str, ps: bool = False) -> bool:
    """One step that is both heavy and a server (`uvicorn app:app --workers 4`); a heavy step BESIDE a server
    (`npm run build && npm run dev`) is not one (consult round 9)."""
    return _flagged(cmd, ps, HEAVY, DEV_SERVER) is not None


def cmd_hook(a) -> int:
    """PreToolUse: a heavy shell command that is not already under loadq is denied with the exact
    wrapped command to run instead (deny-with-reason works on every Claude Code version; rewriting
    the command via updatedInput has open bugs). --enforce off = advice only, never blocks."""
    try:
        ev = read_stdin_json()
    except Exception:
        return 0  # fail open
    notes = notices_text(take_notices(ev.get("session_id") or ""))

    def say_notes() -> int:
        if notes:
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": notes}}))
        return 0
    cmd = str((ev.get("tool_input") or {}).get("command", ""))
    if not cmd:
        return say_notes()
    ps = ev.get("tool_name") == "PowerShell"
    try:
        core = is_heavy(cmd, ps)
        # a heavy step wins: it is queued first, and the server alone then gets its own advice. Under
        # --enforce-servers the server is looked for anyway: `npm run build && npm run dev` must not start its
        # server outside the queue because a heavy step stands beside it (consult round 13)
        enf_srv = getattr(a, "enforce_servers", False)
        server = is_server(cmd, ps) if (enf_srv or not core) else None
        # a heavy step that is itself a server (`uvicorn app:app --workers 4`) keeps the heavy block under
        # --enforce, but submit + wait would wait for a server that never ends: it gets the service form
        # (consult round 9)
        heavy_server = bool(core) and is_heavy_server(cmd, ps)
    except Exception as e:  # fail open, and say so: a parser error never blocks a command (consult round 7)
        trace("hook_error", why=repr(e)[:200])
        return say_notes()
    if core is None and server is None:
        return say_notes()
    grp = ev.get("session_id") or ""
    gflag = f" --group {grp}" if re.fullmatch(r"[\w-]{1,80}", grp) else ""
    # The advice is a template, never the command echoed back: the echo made every flag ~430 tokens and a long
    # command several thousand (2,396 flags in 14 days, measured 2026-11-27). The model already has the command.
    # Each template says how to quote the command inside it (consult round 7): bash needs every ' as '\'', and
    # Windows PowerShell 5.1 drops a bare " handed to a program (measured 2026-11-27: 'Write-Output "a and b"'
    # arrived as three words), so there every " is written \".
    lq = advice_cmd(ps)
    if ps:
        inner = "powershell -NoProfile -Command '<your same command, each ' doubled, each \" as \\\">'"
    else:
        inner = "bash -c '<your same command, each ' as '\\''>'"
    cf = config()
    ttl = cf.get("max_ttl_min", DEFAULTS["max_ttl_min"])
    if server or heavy_server:
        svc = min(cf.get("service_ttl_min", DEFAULTS["service_ttl_min"]), ttl)
        reason = (f"loadq: dev server - start it in the background as: {lq} run --service --label NAME{gflag} -- "
                  f"{inner} (books its memory, no CPU tokens; stopped after {svc:g} min). Stop it when done."
                  + (" Advice only, not blocked." if server and not getattr(a, "enforce_servers", False) else ""))
        core = core or server
    else:
        reason = (f"loadq: heavy command - rerun as: {lq} submit --prio batch{gflag} -- {inner}; then "
                  f"{lq} wait TICKET --timeout 540 (shell timeout 600000 ms; 110 if 2 min), again only on exit 3 (other codes are the result); "
                  f"{ttl:g} min limit. Small, under a minute: add --quick.")  # under REASON_CAP 480 (hook_cases)
    try:  # one line per flagged command, so the daily report can measure false hits and follow-through
        with open(os.path.join(home(), "hook.jsonl"), "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"t": time.time(), "session": grp, "enforce": a.enforce, "cwd": ev.get("cwd"),
                                 "core": core[:300], **({"kind": "server"} if server else {}),
                                 **({"enforce_servers": True} if getattr(a, "enforce_servers", False) else {})}) + "\n")
    except OSError:
        pass
    trace("advise", hook_session=grp, enforce=a.enforce or None, core=core[:200], server=bool(server) or None,
          enforce_servers=getattr(a, "enforce_servers", False) or None)
    # --enforce blocks heavy commands; --enforce-servers blocks server starts (owner 2026-12-10, "build A + C"):
    # a server outside the queue has no time limit, and nothing stops it when its session ends.
    if (a.enforce and not server) or (getattr(a, "enforce_servers", False) and (server or heavy_server)):
        out = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                      "permissionDecisionReason": reason + ("\n" + notes if notes else "")}}
    else:
        out = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": reason + ("\n" + notes if notes else "")}}
    print(json.dumps(out))
    return 0


# ---------------------------------------------------------------- self-test
def self_test() -> int:
    import tempfile
    fails = []
    os.environ["LOADQ_PRESENT_SIM"] = "off"  # the live sample runs below must not be held by a real presentation

    def check(name, cond, detail=""):
        print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail else ""))
        if not cond:
            fails.append(name)

    cfg = dict(DEFAULTS, cpu_tokens=4)
    roomy = {"avail_mb": 20000, "commit_ratio": 0.8}
    W = lambda i, cpu=1, prio=1, grp="a", t=0.0, mem=100: {"id": i, "cpu": cpu, "prio": prio, "grp": grp, "t_enq": t, "mem": mem}
    R = lambda cpu, grp="a", ts=0.0, mem=100: {"cpu": cpu, "grp": grp, "t_start": ts, "mem": mem}
    now = 1000.0
    check("decide: fills budget, no more", decide([W(str(i), t=i) for i in range(6)], [], cfg, roomy, now) == ["0", "1", "2", "3"])
    check("decide: control - bigger budget admits more", len(decide([W(str(i), t=i) for i in range(6)], [], dict(cfg, cpu_tokens=6), roomy, now)) == 6)
    check("decide: interactive jumps the queue", decide([W("b", prio=2, t=1), W("i", prio=0, t=5)], [R(3)], cfg, roomy, now) == ["i"])
    check("decide: aging lifts a long wait", decide([W("old", prio=2, t=now - 1300), W("new", prio=1, t=now - 1)], [R(3)], cfg, roomy, now) == ["old"])
    check("decide: control - no aging when fresh", decide([W("old", prio=2, t=now - 5), W("new", prio=1, t=now - 1)], [R(3)], cfg, roomy, now) == ["new"])
    check("decide: fair share prefers the idle session", decide([W("x", grp="busy", t=1), W("y", grp="idle", t=2)], [R(3, grp="busy")], cfg, roomy, now) == ["y"])
    # Reservation (consult round 16): the big job that cannot start gets a start time; a small one starts only if
    # it fits beside it (here: 2 used now, 3 reserved when the running one ends, 1 left over), never in its way.
    check("decide: big job not starved - a small one starts only beside its reservation",
          decide([W("big", cpu=3, t=1), W("small", t=2)], [R(2)], cfg, roomy, now) == ["small"])
    check("decide: control - a small one that would take the big job's tokens waits",
          decide([W("big", cpu=3, t=1), W("small", cpu=2, t=2)], [R(2)], cfg, roomy, now) == [])
    check("decide: progress guarantee when idle even under pressure", decide([W("a")], [], cfg, {"avail_mb": 10, "commit_ratio": 3.0}, now) == ["a"])
    two = [R(1, ts=now - 10), R(1, ts=now - 10)]  # the 2-place lane is full, so the memory gauges apply
    check("decide: memory floor blocks when RAM is short", decide([W("a", mem=2000)], two, cfg, {"avail_mb": 4000, "commit_ratio": 0.8}, now) == [])
    check("decide: control - same request admitted with RAM", decide([W("a", mem=2000)], two, cfg, {"avail_mb": 9000, "commit_ratio": 0.8}, now) == ["a"])
    check("decide: commit headroom guard blocks", decide([W("a")], two, cfg, {"avail_mb": 20000, "commit_ratio": 2.0, "headroom_mb": 4000}, now) == [])
    check("decide: control - the 1.5x ratio alone no longer blocks", decide([W("a")], two, cfg, {"avail_mb": 20000, "commit_ratio": 2.0, "headroom_mb": 18000}, now) == ["a"])
    check("decide: just-started memory counted as promised", decide([W("a", mem=1000)], [R(1, ts=now - 5, mem=6000), R(1, ts=now - 5)], cfg, {"avail_mb": 9000, "commit_ratio": 0.8}, now) == [])
    # 2026-11-17 stall: one-at-a-time under outside memory pressure froze 6 jobs for 75 min.
    hot = {"avail_mb": 500, "commit_ratio": 2.3}
    check("lane: a 2nd task starts under memory pressure", decide([W("a")], [R(1, ts=now - 10)], cfg, hot, now) == ["a"])
    check("lane: control - a 3rd task does not", decide([W("a")], two, cfg, hot, now) == [])
    check("lane: CPU tokens still count inside the lane", decide([W("a", cpu=3)], [R(3, ts=now - 10)], cfg, hot, now) == [])
    check("lane: a task past long_run_s frees its place", decide([W("a")], [R(1, ts=now - 2000), R(1, ts=now - 10)], cfg, hot, now) == ["a"])
    check("lane: control - two young tasks keep both places", decide([W("a")], [R(1, ts=now - 1000), R(1, ts=now - 10)], cfg, hot, now) == [])
    # Width: the command's own worker flag is what it will really use.
    for cmdl, want in ((["python", "-m", "pytest", "-n", "6"], 6), (["python", "x.py", "--workers", "10"], 10),
                       (["make", "-j8"], 8), (["python", "-m", "pytest", "-n", "auto"], 4), (["head", "-n", "5", "f"], None),
                       (["python", "-m", "pytest", "-q"], None)):
        check(f"width: {' '.join(cmdl)} -> {want}", infer_width(cmdl, 4) == want, str(infer_width(cmdl, 4)))
    # Hog watch (pure): a tree hot in every 15-min sample for 75 min is a hog; gaps and cool trees are not.
    def S(t, units):
        return {"t": t, "units": units}
    U = lambda key, cores=1.0, mem=100: {"key": key, "name": "python.exe", "kind": "tool", "cores": cores, "mem_mb": mem, "cmd": "x"}
    hcfg = dict(DEFAULTS)
    ss = [S(i * 900, [U("a"), U("b", cores=0.1, mem=2000), U("c", cores=0.1)] + ([U("d")] if i != 3 else [])) for i in range(6)]
    hk = {h["key"] for h in find_hogs(ss, hcfg)}
    check("hogs: 1 core for 75 min is a hog", "a" in hk, str(hk))
    check("hogs: 2 GB held for 75 min is a hog", "b" in hk, str(hk))
    check("hogs: control - a cool tree is not", "c" not in hk, str(hk))
    check("hogs: control - a stretch broken by a missing sample is not", "d" not in hk, str(hk))
    P = lambda pid, ppid, name, ct, cpu=0.0, cmd="": {"pid": pid, "ppid": ppid, "name": name, "ctime": ct, "priv": 400 << 20, "cpu": cpu, "cmd": cmd}
    # Safe stop (2026-11-17): pid 50 is reused; the desktop app (60) recorded 50 as its parent long before.
    tt = [P(50, 1, "python.exe", 1000), P(51, 50, "python.exe", 1001), P(52, 51, "cmd.exe", 1002),
          P(60, 50, "claude.exe", 10), P(61, 60, "claude.exe", 11)]
    got = sorted(m["pid"] for m in safe_tree(tt, 50))
    check("stop: a tree stop never reaches a program whose stale parent number was reused", 60 not in got and 61 not in got, str(got))
    check("stop: control - real children and grandchildren are included", got == [50, 51, 52], str(got))
    procs = [P(11, 0, "claude.exe", 10, cmd="C:/x/claude.exe"), P(12, 11, "claude.exe", 20, cmd="claude --resume"),
             P(13, 12, "bash.exe", 30), P(14, 13, "python.exe", 40, cpu=100.0), P(15, 14, "python.exe", 50, cpu=50.0)]
    units = tree_units(procs)
    check("hogs: a tool tree is cut at its session (bash+2 python = one tree)", len(units.get("13:30", {}).get("members", [])) == 3,
          str({k: len(v["members"]) for k, v in units.items()}))
    rows, st = watch_sample(procs, 1000.0, {"t": 100.0, "cpu": {"14:40": 10.0, "15:50": 5.0, "13:30": 0.0}})
    cores = {r["key"]: r["cores"] for r in rows}
    check("hogs: cores = CPU seconds used since the last sample / interval", cores.get("13:30") == round(135 / 900, 2), str(cores))

    # Live tests in an isolated state dir.
    tmp = tempfile.mkdtemp(prefix="loadq-test-")
    # Never the Claude Code settings of whoever runs this: `doctor --fix` below rewrites an out-of-date loadq hook,
    # and loadq finds settings through CLAUDE_CONFIG_DIR first (2026-12-17). The suites get the same folder.
    os.environ["CLAUDE_CONFIG_DIR"] = os.path.join(tmp, "claude-config")
    os.makedirs(os.environ["CLAUDE_CONFIG_DIR"], exist_ok=True)
    env = dict(os.environ, LOADQ_HOME=tmp)
    env.pop("LOADQ_LEASE", None)
    me = self_cmd()

    def concurrency(tokens: int, n: int = 5) -> int:
        with open(os.path.join(tmp, "config.json"), "w") as fh:
            json.dump({"cpu_tokens": tokens, "mem_floor_mb": 0, "default_mem_mb": 1, "commit_ratio_ceiling": 99, "poll_s": 0.2}, fh)
        log = os.path.join(tmp, f"log{tokens}.txt")
        open(log, "w").close()
        body = (f"import time;f=open(r'{log}','a');f.write('s %f\\n'%time.time());f.flush();"
                f"time.sleep(12);f.write('e %f\\n'%time.time())")
        ps = [subprocess.Popen(me + ["run", "--cpu", "1", "--group", f"g{i}", "--", sys.executable, "-c", body], env=env)
              for i in range(n)]
        [p.wait(timeout=120) for p in ps]
        with open(log, encoding="utf-8") as fh:
            ev = sorted((float(t), k) for k, t in (l.split() for l in fh))
        if sum(1 for _, k in ev if k == "e") != n:
            return -1  # not every task ran to the end: no verdict (consult r2: zero starts is not a pass)
        cur = peak = 0
        for _, k in ev:
            cur += 1 if k == "s" else -1
            peak = max(peak, cur)
        return peak

    p2 = concurrency(2)
    check("live: 5 tasks on a 2-token budget never run more than 2 at once", 0 < p2 <= 2, f"peak {p2}")
    p5 = concurrency(5)
    check("live: control - on a 5-token budget they do overlap", p5 >= 3, f"peak {p5}")

    # Connected tasks: a parent holding the only token starts a nested loadq run -> must not deadlock.
    with open(os.path.join(tmp, "config.json"), "w") as fh:
        json.dump({"cpu_tokens": 1, "mem_floor_mb": 0, "commit_ratio_ceiling": 99, "poll_s": 0.2}, fh)
    inner = f"import subprocess,sys,os;sys.exit(subprocess.call([sys.executable, r'{me[1]}', 'run', '--', sys.executable, '-c', 'import os;print(\"w=\"+os.environ[\"LOADQ_WIDTH\"])']))"
    t0 = time.time()
    try:
        r = subprocess.run(me + ["run", "--cpu", "1", "--", sys.executable, "-c", inner], env=env, timeout=150, capture_output=True, text=True)
        check("live: nested task runs on parent's lease (no deadlock)", r.returncode == 0 and "w=1" in r.stdout, f"{time.time() - t0:.1f}s rc {r.returncode}")
    except subprocess.TimeoutExpired:
        check("live: nested task runs on parent's lease (no deadlock)", False, "deadlocked 150s (each process start took seconds on a loaded machine; 4 starts needed)")
    # Control: same nested call WITHOUT the inherited lease would wait for the token held by the parent.
    inner_ctl = inner.replace("sys.exit(subprocess.call(", "e=dict(os.environ);e.pop('LOADQ_LEASE');sys.exit(subprocess.call(").replace("]))", "], env=e))") \
        .replace("'run', '--'", "'run', '--max-wait', '3', '--'")
    r = subprocess.run(me + ["run", "--cpu", "1", "--", sys.executable, "-c", inner_ctl], env=env, timeout=60, capture_output=True, text=True)
    check("live: control - without the lease the child queues behind its own parent", r.returncode == 75, f"rc {r.returncode}")

    # max-wait gives up cleanly and leaves no lease behind.
    # the hold runs until released (a file), never a fixed 6 s: a probe that took over 4 s to start on a loaded
    # machine arrived after the hold had ended (the same flaw r6 had, 2026-11-30)
    release = os.path.join(tmp, "st-hold.release")
    hold = subprocess.Popen(me + ["run", "--label", "st-hold", "--", sys.executable, "-c",
                                  "import os, time; next((1 for _ in range(1200) if os.path.exists(%r) "
                                  "or time.sleep(0.1)), 0)" % release], env=env)
    # the probe must arrive while the hold RUNS: wait for its entry, not a fixed 1.5 s (a busy machine after a
    # restart had not queued the first run by then, 2026-11-30)
    for _ in range(150):
        try:
            hc = sqlite3.connect(os.path.join(tmp, "state.db"), timeout=5)
            seen = hc.execute("SELECT 1 FROM lease WHERE label='st-hold' AND state='run'").fetchone()
            hc.close()
        except sqlite3.Error:
            seen = None
        if seen or hold.poll() is not None:
            break
        time.sleep(0.2)
    r = subprocess.run(me + ["run", "--max-wait", "2", "--", sys.executable, "-c", "pass"], env=env, capture_output=True, text=True, timeout=30)
    check("live: --max-wait exits 75 when the budget stays full", r.returncode == 75, r.stderr.strip()[:90])
    open(release, "w").close()
    hold.wait(timeout=60)

    # Kill-on-close: kill the runner hard; its grandchild must die too, and the lease must be reaped.
    if IS_WIN:
        pidf = os.path.join(tmp, "gc.pid")
        gc = f"import subprocess,sys,time;p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(120)']);open(r'{pidf}','w').write(str(p.pid));time.sleep(120)"
        runner = subprocess.Popen(me + ["run", "--", sys.executable, "-c", gc], env=env)
        for _ in range(100):
            if os.path.exists(pidf) and read_small(pidf):
                break
            time.sleep(0.2)
        gpid = int(read_small(pidf))
        gct = proc_ctime(gpid)  # its identity now, so the after-look cannot be fooled by a reused number
        alive_before = gct is not None
        runner.kill()  # through the handle Popen holds: never a stop by process number alone (consult round 7)
        for _ in range(100):  # until the grandchild is gone, at most 10 s; never a fixed 2 s (consult round 9)
            if proc_alive(gpid, gct) is False:
                break
            time.sleep(0.1)
        gone = alive_before and proc_alive(gpid, gct) is False  # False is proof; None (unreadable) is not
        check("live: killing the runner kills its whole tree (no orphans)", gone,
              f"grandchild alive before={alive_before} after={proc_alive(gpid, gct)}")
        # Control: the same tree started WITHOUT loadq leaves its grandchild running (today's orphans).
        os.remove(pidf)
        bare = subprocess.Popen([sys.executable, "-c", gc])
        for _ in range(100):
            if os.path.exists(pidf) and read_small(pidf):
                break
            time.sleep(0.2)
        gpid2 = int(read_small(pidf))
        gct2 = proc_ctime(gpid2)
        bare.kill()
        time.sleep(2)
        orphan = gct2 is not None and proc_alive(gpid2, gct2) is True
        check("live: control - without loadq the grandchild survives as an orphan", orphan)
        terminate_if(gpid2, gct2)  # the same process, proven by its creation time, or nothing
        r = subprocess.run(me + ["status", "--json"], env=env, capture_output=True, text=True, timeout=120)
        check("live: the dead runner's lease is reaped", json.loads(r.stdout)["leases"] == [], r.stdout[-120:])

    # Hook: heavy -> advice/deny; light or already wrapped -> silent.
    def hook(cmd, enforce):
        r = subprocess.run(me + ["hook", "pre-tool"] + (["--enforce"] if enforce else []), input=json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd}}),
                           capture_output=True, text=True, env=env, timeout=120)
        return r.stdout.strip()
    check("hook: pytest is flagged", "additionalContext" in hook("cd x && python -m pytest -q", False))
    check("hook: --enforce denies", '"deny"' in hook("Rscript tests/run.R", True))
    check("hook: git status passes silently", hook("git status", True) == "")
    check("hook: already-wrapped passes silently", hook("python loadq.py run -- pytest", True) == "")
    # 2026-11-17 replay: 24 of 468 flags were already queued after a `cd`, 61 matched only written/quoted text.
    check("hook: cd + already-queued passes silently",
          hook('cd C:/x/proj-a && python "$HOME/tools/loadq/loadq.py" run --prio batch -- python -m pytest -n 6', True) == "")
    check("hook: a heredoc that writes a test file is not flagged",
          hook("cd /c/x && cat >> tests/test_a.py <<'EOF'\nimport pytest\ndef test_x(): pytest.skip()\nEOF", True) == "")
    check("hook: quoted text naming tests is not flagged",
          hook('python ~/tools/notes.py checkpoint --done "ran make test and pytest"', True) == "")
    check("hook: control - a real pytest after git log is flagged",
          '"deny"' in hook("cd /c/x && git log --oneline -2; timeout 900 python -m pytest -q tests", True))
    check("hook: control - a script handed to bash -c is flagged", '"deny"' in hook("bash -c 'python -m pytest -q'", True))
    check("hook: advice names submit/wait and the 60-minute limit",
          all(s in hook("python -m pytest -q", True) for s in (" submit ", " wait ", "60")))

    # Round-1 consult findings (Fable 5.2 + Sol 6.1, 2026-11-16), each a regression test.
    with open(os.path.join(tmp, "config.json"), "w") as fh:
        json.dump({"cpu_tokens": 3, "mem_floor_mb": 0, "commit_ratio_ceiling": 99, "poll_s": 0.2}, fh)
    lvl3 = "import os;print('w='+os.environ['LOADQ_WIDTH'])"
    lvl2 = f"import subprocess,sys;sys.exit(subprocess.call([sys.executable, r'{me[1]}', 'run', '--', sys.executable, '-c', {lvl3!r}]))"
    lvl1 = f"import subprocess,sys;sys.exit(subprocess.call([sys.executable, r'{me[1]}', 'run', '--', sys.executable, '-c', {lvl2!r}]))"
    r = subprocess.run(me + ["run", "--cpu", "3", "--", sys.executable, "-c", lvl1], env=env, timeout=60, capture_output=True, text=True)
    check("fable/sol: a grandchild inherits the lease width, not 0", "w=3" in r.stdout, r.stdout.strip() + r.stderr.strip()[-80:])
    check("fable/sol: a path containing 'loadq' does not bypass the hook", "additionalContext" in hook("cd /c/x/loadq && python -m pytest -q", False))
    check("fable/sol: a commit message mentioning pytest is not flagged", hook('git commit -m "fix pytest flake"', True) == "")
    danger = "pytest -k 'a and b' $(touch PWNED)"
    out = hook(danger, True)
    reason = json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"] if out else ""
    # 2026-11-27: the advice no longer echoes the command (cost), so it cannot carry an unquoted copy of it either
    # consult round 7: the template says how to quote inside it (each ' as '\'' for bash)
    check("hook: the advice asks for single quotes and never repeats the command",
          "bash -c '<your same command, each ' as '\\''>'" in reason and "PWNED" not in reason and len(reason) < 480, reason[-120:])
    pr = pressure()
    check("fable/sol: commit is measured against physical RAM (not the growing pagefile)",
          IS_WIN and 0.2 < pr.get("commit_ratio", -1) < 10 and "commit_pct" not in pr, str(pr))

    r = subprocess.run(me + ["run", "--", "no-such-program-xyz", "a"], env=env, capture_output=True, text=True, timeout=60)
    check("dogfood: a missing program exits 127 with a clear message, no traceback",
          r.returncode == 127 and "command not found" in r.stderr and "Traceback" not in r.stderr, r.stderr.strip()[-100:])

    # Orphan classification (Phase 1), synthetic process table.
    U = "0123abcd-0000-4000-8000-00000000abcd"
    T = f"tail -f C:/Users/x/AppData/Local/Temp/claude/1a4ad3/{U}/tasks/b1.output"
    P = lambda pid, ppid, name, ct, cmd="": {"pid": pid, "ppid": ppid, "name": name, "ctime": ct, "cmd": cmd, "priv": 2**20}
    tbl = [P(10, 1, "explorer.exe", 0), P(11, 10, "python.exe", 100, "python -m http.server"),  # parent alive
           P(20, 999, "tail.exe", 100, T), P(30, 998, "python.exe", 100, "python -m http.server 8792"),
           P(40, 997, "python.exe", 9000, T), P(50, 996, "notepad.exe", 100)]
    rows = {r["pid"]: r["owner"] for r in classify(tbl, 10000, 3600, {U: 10000 - 3 * 3600})}
    check("orphans: dead parent + session idle 3h -> 'session gone'", rows.get(20) == "session gone", str(rows))
    rows2 = {r["pid"]: r["owner"] for r in classify(tbl, 10000, 3600, {U: 10000 - 600})}
    check("orphans: control - same tree, session wrote 10 min ago -> alive", rows2.get(20) == "session alive", str(rows2))
    check("orphans: live parent, too young, or non-worker programs are never listed", not ({11, 40, 50} & set(rows)), str(rows))
    check("orphans: no session marker -> 'unknown' (never auto-killed)", rows.get(30) == "unknown", str(rows))

    # --service class (Phase 1): a long-lived server must not freeze the queue.
    svc = {"cpu": 0, "grp": "a", "t_start": 0.0, "mem": 100, "kind": "service"}
    tight = {"avail_mb": 500, "commit_ratio": 2.3}
    check("service: a running server does not block the progress guarantee", decide([W("t")], [svc], cfg, tight, now) == ["t"])
    check("service: control - running tasks under the same pressure do block",
          decide([W("t")], [dict(svc, kind="task", cpu=1, t_start=now - 10)] * 2, cfg, tight, now) == [])
    t0 = time.time()
    r = subprocess.run(me + ["run", "--service", "--ttl-min", "0.05", "--", sys.executable, "-c", "import time;time.sleep(60)"],
                       env=env, capture_output=True, text=True, timeout=90)
    check("service: --ttl-min stops it (exit 124) instead of running forever", r.returncode == 124 and time.time() - t0 < 45,
          f"rc {r.returncode} after {time.time() - t0:.0f}s")

    # Tickets (Phase 1): submit returns at once, wait reports the result, a retry re-attaches,
    # the work survives the caller being killed, a dead runner is reported instead of waited on forever.
    def sub(*cmd, extra=()):
        r = subprocess.run(me + ["submit", "--group", "tk", *extra, "--", *cmd], env=env, capture_output=True, text=True, timeout=60)
        return r.stdout.split()[0] if r.stdout.strip() else "", r.stdout
    def wt(tid, timeout=60):
        return subprocess.run(me + ["wait", "--timeout", str(timeout), tid], env=env, capture_output=True, text=True, timeout=timeout + 30)
    tid, _ = sub(sys.executable, "-c", "import sys;print('ticket-out');sys.exit(5)")
    r = wt(tid)
    check("ticket: wait returns the command's output and exit code", r.returncode == 5 and "ticket-out" in r.stdout, f"rc {r.returncode}: {r.stdout[-200:]!r}")
    slow = (sys.executable, "-c", "import time;time.sleep(6);print('slow-done')")
    t1, _ = sub(*slow)
    t2, out2 = sub(*slow)
    t3, out3 = sub(*slow, extra=("--new",))
    check("ticket: identical resubmission re-attaches (no second copy)", t1 == t2 and "attached" in out2, out2.strip())
    check("ticket: control - --new starts a separate copy", t3 != t1 and "submitted" in out3, out3.strip())
    r = wt(t1, timeout=1)
    check("ticket: wait before the end says 'still running' (exit 3)", r.returncode == 3 and "still" in r.stdout, f"rc {r.returncode}")
    for t in (t1, t3):
        wt(t)
    # The caller (a shell the tool timeout kills) dies with its whole process tree right after submitting.
    marker = os.path.join(tmp, "survived.txt")
    body = f"import time;time.sleep(4);open(r'{marker}','w').write('ok')"
    submitted = os.path.join(tmp, "submitted.flag")
    caller = subprocess.Popen([sys.executable, "-c",
                               "import subprocess,sys,time;subprocess.run(sys.argv[2:]);open(sys.argv[1],'w').close();"
                               "time.sleep(60)", submitted,
                               *me, "submit", "--group", "tk", "--", sys.executable, "-c", body], env=env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    # kill it once its submit has RETURNED, never after a fixed 3 s (a loaded machine is slower). Not when the
    # ticket file appears: submit writes it before it starts the runner, and a tree kill while submit still runs
    # follows its parent link to the runner (live self-test 2026-12-01, rc 4)
    for _ in range(600):
        if os.path.exists(submitted):
            break
        time.sleep(0.1)
    stop_tree(caller.pid)
    caller.wait(timeout=30)
    tids = [f[:-5] for f in os.listdir(os.path.join(tmp, "tickets")) if f.endswith(".json")]
    tsv = next((t for t in tids if ((ticket_read_at(tmp, t) or {}).get("cmd") or [""])[-1] == body), "")
    r = wt(tsv) if tsv else None
    check("ticket: work survives the submitting shell's tree being killed", bool(r) and r.returncode == 0 and os.path.exists(marker),
          f"ticket {tsv!r} rc {r.returncode if r else None}")
    # Control: kill the runner itself -> wait must report the ticket lost (exit 4), not hang.
    tl, _ = sub(sys.executable, "-c", "import time;time.sleep(60)", extra=("--new",))
    st = ticket_read_at(tmp, tl) or {}
    if st.get("runner_pid"):
        # stop the runner alone (its job then stops the command), as a crash or tool timeout would
        terminate_if(st["runner_pid"], st.get("runner_ctime"))
    r = wt(tl, timeout=20)
    check("ticket: control - a killed runner is reported lost (exit 4)", r.returncode == 4, f"rc {r.returncode}")

    # Short runs (owner directive 2026-11-17): every task has a time limit and a memory cap.
    def cfgw(**kv):
        base = {"cpu_tokens": 4, "mem_floor_mb": 0, "commit_ratio_ceiling": 99, "poll_s": 0.2, "default_mem_mb": 1}
        with open(os.path.join(tmp, "config.json"), "w") as fh:
            json.dump(dict(base, **kv), fh)
    cfgw(task_ttl_min=0.05)
    t0 = time.time()
    r = subprocess.run(me + ["run", "--", sys.executable, "-c", "import time;time.sleep(60)"], env=env, capture_output=True, text=True, timeout=90)
    check("limit: a task with no --ttl-min stops at task_ttl_min (exit 124)", r.returncode == 124 and time.time() - t0 < 45, f"rc {r.returncode}")
    r = subprocess.run(me + ["run", "--", sys.executable, "-c", "print('quick')"], env=env, capture_output=True, text=True, timeout=60)
    check("limit: control - a quick task under the same limit finishes (exit 0)", r.returncode == 0 and "quick" in r.stdout, f"rc {r.returncode}")
    cfgw(max_ttl_min=0.05)
    t0 = time.time()
    r = subprocess.run(me + ["run", "--ttl-min", "999", "--", sys.executable, "-c", "import time;time.sleep(60)"], env=env, capture_output=True, text=True, timeout=90)
    check("limit: --ttl-min above max_ttl_min is lowered to it", r.returncode == 124 and "lowered" in r.stderr and time.time() - t0 < 45, f"rc {r.returncode}")
    cfgw()
    big = "b=bytearray(400*1024*1024);print('allocated')"
    r = subprocess.run(me + ["run", "--mem-cap-mb", "200", "--label", "memcap-test", "--", sys.executable, "-c", big], env=env, capture_output=True, text=True, timeout=60)
    check("limit: an allocation past --mem-cap-mb fails", r.returncode != 0 and "allocated" not in r.stdout, f"rc {r.returncode}")
    r = subprocess.run(me + ["run", "--mem-cap-mb", "4096", "--label", "memcap-ctl", "--", sys.executable, "-c", big], env=env, capture_output=True, text=True, timeout=60)
    check("limit: control - the same allocation with no cap succeeds", r.returncode == 0 and "allocated" in r.stdout, f"rc {r.returncode}")
    r = subprocess.run(me + ["run", "--label", "small-ctl", "--", sys.executable, "-c", "print(1)"], env=env, capture_output=True, text=True, timeout=60)
    cdb = sqlite3.connect(os.path.join(tmp, "state.db"))
    pk = dict(cdb.execute("SELECT label, peak_mb FROM history WHERE label IN ('memcap-ctl','small-ctl')").fetchall())
    check("sizes: real peak memory is recorded (400 MB run >= 400, tiny run < 100)",
          (pk.get("memcap-ctl") or 0) >= 400 and 0 < (pk.get("small-ctl") or 0) < 100, str(pk))
    cdb.row_factory = sqlite3.Row
    check("sizes: the next run of a command is sized from its recorded peak", (mem_estimate(cdb, "memcap-ctl") or 0) >= 400,
          str(mem_estimate(cdb, "memcap-ctl")))
    # No blocking: a waiting client starts every admitted request, not only its own.
    sl = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(60)"])
    time.sleep(0.5)
    cdb.execute("INSERT INTO lease(id,pid,ctime,grp,parent,cpu,mem,prio,label,state,t_enq,t_start,kind,ver) VALUES"
                "('frozen',?,?,'z',NULL,1,1,1,'frozen waiter','wait',?,NULL,'task',?)", (sl.pid, proc_ctime(sl.pid), time.time() - 5, PROTO))
    cdb.execute("INSERT INTO lease(id,pid,ctime,grp,parent,cpu,mem,prio,label,state,t_enq,t_start,kind,ver) VALUES"
                "('oldver',?,?,'z',NULL,1,1,1,'old-version waiter','wait',?,NULL,'task',NULL)", (sl.pid, proc_ctime(sl.pid), time.time() - 9))
    cdb.commit()
    r = subprocess.run(me + ["run", "--", sys.executable, "-c", "print('ran')"], env=env, capture_output=True, text=True, timeout=60)
    stt = dict(cdb.execute("SELECT id, state FROM lease WHERE id IN ('frozen','oldver')").fetchall())
    check("no-block: a frozen waiter ahead does not block; it is started by the next client",
          r.returncode == 0 and stt.get("frozen") == "run", f"rc {r.returncode} {stt}")
    check("no-block: an older-version waiter is neither started nor blocking", stt.get("oldver") == "wait", str(stt))
    # Self-check: a run far past its limit is stopped; a young one is left alone; a stall is reported.
    cdb.execute("DELETE FROM lease")
    old = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(120)"])
    young = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(120)"])
    time.sleep(0.5)
    for lid_, p_, ts in (("overdue", old, time.time() - 3 * 3600), ("young", young, time.time() - 60)):
        cdb.execute("INSERT INTO lease(id,pid,ctime,grp,parent,cpu,mem,prio,label,state,t_enq,t_start,kind,ver) VALUES"
                    "(?,?,?,'z',NULL,1,1,1,?,'run',?,?,'task',?)", (lid_, p_.pid, proc_ctime(p_.pid), lid_, ts, ts, PROTO))
    cdb.execute("INSERT INTO lease(id,pid,ctime,grp,parent,cpu,mem,prio,label,state,t_enq,t_start,kind,ver) VALUES"
                "('stuck',?,?,'z',NULL,1,1,1,'stuck','wait',?,NULL,'task',?)", (sl.pid, proc_ctime(sl.pid), time.time() - 2000, PROTO))
    cdb.commit()
    r = subprocess.run(me + ["doctor", "--fix"], env=env, capture_output=True, text=True, timeout=120)
    # wait for the stop, never a fixed sleep: on a loaded machine a stopped process took longer than 1 s to be
    # reaped (2026-11-30, second final pass); a control that must stay running is checked after this wait
    for _ in range(100):
        if old.poll() is not None:
            break
        time.sleep(0.1)
    check("doctor: a run 3 h past its start (limit 60 min) is stopped", old.poll() is not None, r.stdout[-300:])
    # the control: a wrong stop lands within about this long; give it 1 s to show (consult round 9)
    for _ in range(10):
        if young.poll() is not None:
            break
        time.sleep(0.1)
    check("doctor: control - a 1-minute-old run is left alone", young.poll() is None, r.stdout[-300:])
    check("doctor: a waiter stuck 33 min with a free lane place is reported as STALL", "STALL" in r.stdout, r.stdout[-300:])
    hj = json.loads(read_small(os.path.join(tmp, "health.json")) or "{}")
    check("doctor: result saved for `status` and the daily report", "issues" in hj and os.path.exists(os.path.join(tmp, "health.jsonl")))
    for p_ in (sl, young):
        p_.kill()
    cdb.close()
    # The scheduled entry point keeps going when a part fails, and records the failure.
    os.makedirs(os.path.join(tmp, "reports"), exist_ok=True)
    open(os.path.join(tmp, "reports", time.strftime("%Y-%m-%d") + ".md"), "w").close()  # no canary scan here
    r = subprocess.run(me + ["tick"], env=env, capture_output=True, text=True, timeout=400)
    check("tick: runs the watch + self-check and writes a hog-watch sample",
          os.path.exists(os.path.join(tmp, "watch_state.json")) and any(os.scandir(os.path.join(tmp, "watch"))),
          f"rc {r.returncode} {r.stderr[-200:]}")

    # Consult round 2 regression checks (Fable 5.2 + Sol 6.1, 2026-11-17), kept in their own file.
    r2 = os.path.join(repo_dir(), "measure", "r2_checks.py")
    r = subprocess.run([sys.executable, r2, os.path.abspath(__file__)], capture_output=True, text=True, timeout=600,
                       env=suite_env())
    last = (r.stdout.strip().splitlines() or [""])[-1]
    got, _, of = last.partition(" ")[0].partition("/")
    check("consult r2: every regression check passes (measure/r2_checks.py)",
          got.isdigit() and got == of and int(got) >= 30,
          last + " " + " | ".join(suite_misses(r.stdout))[:300])
    # Bugs other sessions hit on 2026-11-17 plus the backlog fixes after round 2; hook detection cases.
    # Every suite, each with a floor at its count when this was last raised (consult round 7: floors of 12-20 let
    # 140 hook cases vanish unseen, and r4-r8 were not run at all). A suite that shrinks below its floor fails.
    for name, floor in (("r3_checks.py", 30), ("hook_cases.py", 393), ("checks_pure.py", 35), ("install_checks.py", 15),
                        ("r4_checks.py", 62), ("r5_checks.py", 19), ("r6_checks.py", 54), ("r7_checks.py", 63),
                        # r9: 107 against src/; the self-test runs the installed copy, where its 4 repo-only checks
                        # (the docs, the accuracy harness) do not run - a floor of 80 failed every live self-test
                        ("r8_checks.py", 26), ("r9_checks.py", 103),
                        ("r11_checks.py", 39),  # r11: the quick lane (d-8e9bcc)
                        ("r12_checks.py", 63),  # r12: presenting mode
                        ("r13_checks.py", 49),  # r13: work that outlives its session; servers; live status
                        ("r14_checks.py", 17),  # r14: idle runs give their CPU tokens back (d-47aa6c)
                        ("r15_checks.py", 25),  # r15: public-release debt sweep (2026-12-13)
                        ("r16_checks.py", 21),  # r16: debt sweep part 2 (2026-12-13)
                        ("r17_checks.py", 23),  # r17: queue controls, estimates, samples
                        ("r18_checks.py", 30),  # r18: queue window (analyze, detail, set-floor, expect-min)
                        ("r19_checks.py", 47),  # r19: setup hooks|tick, self_cmd (installer wiring)
                        ("r20_checks.py", 41),  # r20: doctor --bundle (bug report, nothing personal)
                        ("r21_checks.py", 19), ("r22_checks.py", 15), ("r23_checks.py", 29), ("r24_checks.py", 24),  # r21: settings that replaced one machine's folder layout
                        ("r25_checks.py", 49),  # r25: project and session priority (owner, 2026-12-14)
                        ("r26_checks.py", 50), ("r27_checks.py", 37), ("r28_features.py", 50),
                        ("r29_checks.py", 34)):  # r29: reservation + real-CPU counting (consult round 16)  # r26: code review 2026-12-14 (notes, hooks, --hours, filter, order)
        f = os.path.join(repo_dir(), "measure", name)
        r = subprocess.run([sys.executable, f, os.path.abspath(__file__)], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=900, env=suite_env())
        last = (r.stdout.strip().splitlines() or [""])[-1]
        got, _, of = last.partition(" ")[0].partition("/")
        check(f"every check in measure/{name} passes", r.returncode == 0 and got.isdigit() and got == of and int(got) >= floor,
              last + " " + " | ".join(suite_misses(r.stdout))[:300])

    print("(not run here: measure/nowindow_check.py, which opens a console window on purpose for its control)")
    return selftest_end(tmp, fails)


def suite_misses(out: str) -> list[str]:
    """The lines of a measure/ suite's output that are not passes, whatever mark the suite uses (FAIL, MISS,
    FLAG, SLOW, LONG, ...): an upper-case first word other than PASS. A filter that knew only FAIL / MISS / FLAG
    showed nothing when hook_cases failed 2 of its 266 cases in the live self-test (2026-11-27)."""
    return [ln for ln in out.splitlines()
            if ln[:1].isupper() and ln.split(" ", 1)[0].isupper() and not ln.startswith("PASS")]


def suite_env() -> dict:
    """The environment for a measure/ suite the self-test runs: this one without LOADQ_SCRATCH_DISCARD, so a
    setting exported in the shell (or left by a parent) cannot remove a failing suite's scratch folders unseen.
    Only the install gate asks for discard, and only for its own checks_pure run (consult round 8, 2026-11-28)."""
    env = {k: v for k, v in os.environ.items() if k.upper() != "LOADQ_SCRATCH_DISCARD"}
    env["LOADQ_PRESENT_SIM"] = "off"  # a check never depends on the owner really presenting (r12 sets its own)
    return env


def selftest_end(tmp: str, fails: list) -> int:
    """The self-test's state folder: kept for inspection on a failure, removed on a pass (d-3914e5: five 151 KB
    folders were left in %TEMP% by 26-27 Nov). A function of its own so a check can run it (consult round 7: the
    check had only read the source text)."""
    if fails:
        print(f"\n{len(fails)} FAILED (state dir kept: {tmp})")
        return 1
    import shutil
    for _ in range(5):
        shutil.rmtree(tmp, ignore_errors=True)
        if not os.path.exists(tmp):
            break
        time.sleep(1)  # a child it started may still be closing a file
    print(f"\nALL PASS (state dir {'removed' if not os.path.exists(tmp) else 'NOT fully removed: ' + tmp})")
    return 0


def _sha256(path: str) -> str:
    import hashlib
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def _git_head(repo: str) -> str | None:
    """The source folder's commit, read from .git without starting git (a worktree's .git is a file)."""
    try:
        g = os.path.join(repo, ".git")
        if os.path.isfile(g):
            with open(g, encoding="utf-8") as fh:
                g = fh.read().split("gitdir:", 1)[1].strip()
        with open(os.path.join(g, "HEAD"), encoding="utf-8") as fh:
            head = fh.read().strip()
        if not head.startswith("ref:"):
            return head[:12]
        ref = head[4:].strip()
        common = g
        if os.path.exists(os.path.join(g, "commondir")):
            with open(os.path.join(g, "commondir"), encoding="utf-8") as fh:
                common = os.path.normpath(os.path.join(g, fh.read().strip()))
        for base in (g, common):
            if os.path.exists(os.path.join(base, ref)):
                with open(os.path.join(base, ref), encoding="utf-8") as fh:
                    return fh.read().strip()[:12]
        with open(os.path.join(common, "packed-refs"), encoding="utf-8") as fh:
            for line in fh:
                if line.rstrip().endswith(" " + ref):
                    return line[:12]
    except (OSError, IndexError):
        pass
    return None


def install_issues(now: float) -> list[str]:
    """What the self-check reports about the installed copy: missing, or older than a source change made
    over 2 hours ago (an edit still in progress is not an issue). A released loadq.exe is its own installed copy:
    nothing to report (consult round 14: it told every user of the release to run a source command they lack)."""
    if getattr(sys, "frozen", False):
        return []
    app = app_path()
    if not os.path.exists(app):
        return ["no installed copy: callers run the source folder directly (run `python src/loadq.py install`)"]
    try:
        with open(os.path.join(os.path.dirname(app), "source.json"), encoding="utf-8") as fh:
            meta = json.load(fh)
        src = os.path.join(meta["repo"], "src", "loadq.py")
        age = now - os.path.getmtime(src)
        if age > 2 * 3600 and _sha256(src) != meta["sha256"]:
            return [f"the source changed {age / 3600:.0f} h ago and is not installed "
                    f"(installed {meta.get('git_head')}; run `python src/loadq.py install`)"]
    except (OSError, ValueError, KeyError) as e:
        return [f"installed copy has no readable source.json ({e})"]
    return []


def cmd_install(a) -> int:
    """Make this source the copy every caller runs (d-046f87). The copy is replaced only after the
    candidate holds no NUL byte, compiles, passes measure/checks_pure.py and answers `status` in a scratch
    folder; the previous copy stays as app/loadq.prev.py and `install --rollback` puts it back."""
    import shutil
    import tempfile
    app = app_path()
    d = os.path.dirname(app)
    os.makedirs(d, exist_ok=True)
    prev, meta_p = os.path.join(d, "loadq.prev.py"), os.path.join(d, "source.json")
    src = os.path.abspath(__file__)
    if a.rollback:
        if not os.path.exists(prev):
            print("loadq install --rollback: there is no previous copy")
            return 1
        tmp = app + ".tmp"
        shutil.copy2(prev, tmp)
        replace_retry(tmp, app)
        trace("install", rollback=True, sha=_sha256(app)[:12])
        print(f"loadq: put the previous copy back ({app})")
        return 0
    if os.path.normcase(src) == os.path.normcase(app):
        print("loadq install: run it from the source folder (python src/loadq.py install), not the installed copy")
        return 2
    with open(src, "rb") as fh:
        data = fh.read()
    problems: list[str] = []
    if b"\x00" in data:
        problems.append("the source holds a NUL byte at offset " + str(data.index(b"\x00")))
    try:
        compile(data, src, "exec")
    except (SyntaxError, ValueError) as e:
        problems.append(f"the source does not compile: {e}")
    cand = os.path.join(d, "loadq.new.py")
    quiet = {"capture_output": True, "text": True, "encoding": "utf-8", "errors": "replace",
             "stdin": subprocess.DEVNULL, "creationflags": 0x08000000 if IS_WIN else 0}
    if not problems:
        with open(cand, "wb") as fh:
            fh.write(data)
        pure = os.path.join(repo_dir(), "measure", "checks_pure.py")
        # LOADQ_SCRATCH_DISCARD: a refused candidate's scratch folders are removed too; the refusal below names the
        # failing checks. Kept "for inspection", each refusal left 8 folders (install_checks makes one per run).
        # LOADQ_SCRATCH_DISCARD=0 in the shell keeps them, to inspect a real refusal.
        keep = os.environ.get("LOADQ_SCRATCH_DISCARD") == "0"
        # a check that times out or cannot start is a named refusal, never a traceback with nothing traced: on a
        # memory-saturated machine (2026-11-30) an install exited 1 having printed and traced nothing
        try:
            r = subprocess.run([sys.executable, pure, cand], timeout=600,
                               env=dict(os.environ, LOADQ_SCRATCH_DISCARD="0" if keep else "1"), **quiet)
            last = (r.stdout.strip().splitlines() or [""])[-1]
            got, _, of = last.partition(" ")[0].partition("/")
            # floor at the suite's count (consult round 7: a floor far below the count is a partial gate)
            if not (r.returncode == 0 and got.isdigit() and got == of and int(got) >= 32):
                fl = suite_misses(r.stdout)[:5]
                problems.append(f"measure/checks_pure.py: {last or r.stderr[-200:]} " + " | ".join(fl))
        except (subprocess.TimeoutExpired, OSError) as e:
            problems.append(f"measure/checks_pure.py did not finish: {type(e).__name__}: {str(e)[:160]}")
        with tempfile.TemporaryDirectory() as tmp:
            try:
                r = subprocess.run([sys.executable, cand, "status", "--json"], timeout=120,
                                   env=dict(os.environ, LOADQ_HOME=tmp), **quiet)
                if r.returncode != 0:
                    problems.append(f"`status` in a scratch folder failed: rc {r.returncode} {r.stderr[-200:]}")
            except (subprocess.TimeoutExpired, OSError) as e:
                problems.append(f"`status` in a scratch folder did not finish: {type(e).__name__}: {str(e)[:160]}")
    if problems:
        if os.path.exists(cand):
            os.remove(cand)  # our own scratch copy, never the installed one
        trace("install", ok=False, problems=problems)
        print("loadq install refused; the installed copy is unchanged:\n  " + "\n  ".join(problems))
        return 1
    had = os.path.exists(app)
    if had:
        shutil.copy2(app, prev)
    replace_retry(cand, app)
    repo = repo_dir()
    meta = {"repo": repo, "sha256": _sha256(app), "git_head": _git_head(repo), "installed_at": time.time(),
            "installed": time.strftime("%Y-%m-%d %H:%M:%S"), "source_dirty": None}
    with open(meta_p + ".tmp", "w", encoding="utf-8") as fh:
        json.dump(meta, fh, indent=1)
    replace_retry(meta_p + ".tmp", meta_p)
    trace("install", ok=True, sha=meta["sha256"][:12], head=meta["git_head"])
    print(f"loadq: installed {meta['git_head'] or '?'} ({meta['sha256'][:12]}) to {app}"
          + (f"; previous copy kept as {prev} (`install --rollback` puts it back)" if had else ""))
    return 0


def main(argv=None) -> int:
    if sys.executable.lower().endswith("pythonw.exe"):  # scheduled runs have no console: keep errors
        sys.stderr = open(os.path.join(home(), "pythonw.err"), "a", encoding="utf-8")
        sys.stderr.write(f"--- {time.ctime()} {sys.argv}\n")
    for stream in (sys.stdout, sys.stderr):  # a cp1252 console must not crash `wait` on a log's UTF-8 (d-d65a06)
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    argv = sys.argv[1:] if argv is None else argv
    if getattr(sys, "frozen", False) and argv[:1] in (["--self-test"], ["install"]):
        # both run measure/*.py with a Python interpreter; a frozen loadq.exe has neither the scripts nor Python
        print(f"loadq {argv[0]}: runs from a source checkout (python src/loadq.py {argv[0]}), not from loadq.exe",
              file=sys.stderr)
        return 2
    if argv[:1] == ["--self-test"]:
        # The self-test starts ~100 short processes. It was running during the 2026-11-17 02:49 app
        # restart (not shown as the cause); on a machine already short of memory it waits (debt d-127696).
        # The gate is the queue's own admission rule: above its commit ceiling the test's sample runs cannot
        # start, and the live checks fail for the machine, not the code (2026-11-18, commit 1.53x).
        pr, cf = pressure(), config()
        # Since 2026-11-19 the ratio is retired (default 99) and the queue guards commit headroom instead.
        need_mb, ceil = max(SELFTEST_MIN_FREE_MB, cf["mem_floor_mb"] + 1024), cf["commit_ratio_ceiling"]
        need_hr = cf.get("commit_reserve_mb", 4096) + 1024
        hr = pr.get("headroom_mb")
        if "--force" not in argv and (pr["avail_mb"] < need_mb or pr["commit_ratio"] >= ceil
                                      or (hr is not None and hr < need_hr)):
            print(f"loadq self-test: live part not started, the machine is loaded ({pr['avail_mb']} MB free, "
                  f"commit headroom {hr} MB; needs {need_mb} MB free and {need_hr} MB headroom). Run it later, "
                  f"or add --force. Running the part that starts no programs (measure/checks_pure.py):")
            try:
                r = subprocess.run([sys.executable, os.path.join(repo_dir(), "measure", "checks_pure.py"),
                                    os.path.abspath(__file__)], capture_output=True, text=True, encoding="utf-8",
                                   errors="replace", timeout=600, stdin=subprocess.DEVNULL, env=suite_env())
            except (subprocess.TimeoutExpired, OSError) as e:
                print(f"loadq self-test: FAILED - measure/checks_pure.py did not finish: {type(e).__name__}")
                return 1
            out = r.stdout.strip().splitlines()
            print("\n".join(suite_misses(r.stdout) + out[-1:]))
            return 3 if r.returncode == 0 else 1
        try:
            return self_test()
        except (subprocess.TimeoutExpired, OSError) as e:  # a step that hangs or cannot start (consult round 9)
            print(f"loadq self-test: FAILED - a step did not finish: {type(e).__name__}: {str(e)[:200]}")
            return 1
    ap = argparse.ArgumentParser(prog="loadq", description=__doc__.split("\n")[0])
    # handled above, before parsing; listed here so --help shows it
    ap.add_argument("--self-test", action="store_true", help="for a source checkout: run every check suite")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--cpu", type=int, help="CPU tokens (default: the command's own -n/--workers/-j, else 1)")
    r.add_argument("--mem-cap-mb", type=int, help="memory cap for the whole tree (default task_mem_cap_mb; 0 cannot remove the cap)")
    r.add_argument("--mem", type=int, default=0, help="MB this task expects to use")
    r.add_argument("--prio", choices=list(PRIO), default="normal")
    r.add_argument("--group")
    r.add_argument("--label")
    r.add_argument("--max-wait", type=float)
    r.add_argument("--hard-cap", action="store_true", help="enforce the CPU width with a Job Object cap")
    r.add_argument("--service", action="store_true", help="long-lived server: memory only, no CPU tokens, expires")
    r.add_argument("--quick", action="store_true", help="a small run known to take under a minute: may start while "
                   "memory holds the line (one at a time, at most quick_mem_mb), stopped at quick_ttl_min (5)")
    r.add_argument("--ttl-min", type=float, help="stop the whole tree after this many minutes (default and most: the config's "
                        "task_ttl_min / service_ttl_min and max_ttl_min, 60)")
    r.add_argument("--expect-min", type=float, help="your own estimate of the run time in minutes: shown in "
                   "`status` and the window until this command has a run history of its own")
    r.add_argument("--keep-after-session", action="store_true",
                   help="keep running when the session that started it ends (default: stopped at session end)")
    r.add_argument("--after-cancel", action="store_true",
                   help="run it although the user cancelled this command here within the last 24 h (only once the "
                        "user has agreed)")
    r.add_argument("--ticket", help=argparse.SUPPRESS)
    r.add_argument("command", nargs=argparse.REMAINDER)
    sb = sub.add_parser("submit")
    for act in r._actions[1:]:
        if act.dest not in ("command", "ticket"):
            sb._add_action(act)
    sb.add_argument("--new", action="store_true", help="run again even if the same work has a ticket")
    sb.add_argument("command", nargs=argparse.REMAINDER)
    cn = sub.add_parser("cancel", help="stop a submitted ticket, queued or running")
    cn.add_argument("ticket")
    cn.set_defaults(from_cli=True)  # typed or clicked; session-end clean-up calls cmd_cancel without it
    wt = sub.add_parser("wait")
    wt.add_argument("ticket")
    wt.add_argument("--timeout", type=float, default=100)
    s = sub.add_parser("status"); s.add_argument("--json", action="store_true")
    bp = sub.add_parser("bump", help="raise a waiting entry's priority one level (or --prio LEVEL)")
    bp.add_argument("id", nargs="?", help="ticket, entry id or #label hash, as `status` shows")
    bp.add_argument("--prio", choices=list(PRIO))
    bp.add_argument("--project", nargs="?", const=".", metavar="FOLDER",
                    help="the whole project: every run queued in it now or later (FOLDER, a name under projects_root, "
                         "or with an entry id that entry's project; default the project of this folder)")
    bp.add_argument("--session", nargs="?", const="this", metavar="SESSION_ID",
                    help="the whole session (default this one; with an entry id, that entry's session)")
    bp.add_argument("--clear", action="store_true", help="remove the project or session priority")
    bp.add_argument("--hours", type=float, help="the project or session priority ends by itself after this many hours")
    bp.add_argument("--list", action="store_true", help="list the project and session priorities in force")
    sn = sub.add_parser("start-now", help="start a waiting entry at once, past the queue's rules")
    sn.add_argument("id", help="ticket, entry id or #label hash, as `status` shows")
    pz = sub.add_parser("pause", help="hold every new start (running jobs go on) until `resume`")
    pz.add_argument("--hours", type=float, help="resume by itself after this many hours")
    sub.add_parser("resume", help="end a pause")
    dt = sub.add_parser("detail", help="one entry: why it waits, command, folder, output end, process tree")
    dt.add_argument("id")
    dt.add_argument("--json", action="store_true")
    an = sub.add_parser("analyze", help="what slows the queue down now, and what would help")
    an.add_argument("--json", action="store_true")
    su = sub.add_parser("setup", help="wire loadq in: `hooks` (Claude Code) or `tick` (15-min task); --remove undoes")
    su.add_argument("what", choices=["hooks", "tick"])
    su.add_argument("--remove", action="store_true")
    su.add_argument("--show", action="store_true", help="print what would be written; write nothing")
    su.add_argument("--settings", help=argparse.SUPPRESS)  # another settings.json (tests)
    sf = sub.add_parser("set-floor", help="how many GB of memory the queue keeps free")
    sf.add_argument("gb", type=float)
    stk = sub.add_parser("set-tokens", help="how many CPU tokens queued runs may use (1 .. logical processors)")
    stk.add_argument("n", type=int)
    sub.add_parser("version", help="print the version")
    s.add_argument("--fast", action="store_true", help="skip the 1-second CPU measurement and the session names")
    h = sub.add_parser("history"); h.add_argument("--n", type=int, default=20)
    h.add_argument("--json", action="store_true")
    sub.add_parser("width"); sub.add_parser("reap")
    o = sub.add_parser("orphans"); o.add_argument("--min-age", type=float, default=60, help="minutes")
    o.add_argument("--kill", action="store_true", help="kill trees whose session has ended")
    o.add_argument("--log", action="store_true"); o.add_argument("--quiet", action="store_true")
    k = sub.add_parser("hook"); k.add_argument("event", choices=["pre-tool"]); k.add_argument("--enforce", action="store_true")
    k.add_argument("--enforce-servers", action="store_true", help="block a dev server started outside `run --service`")
    se = sub.add_parser("session-end", help="SessionEnd hook: clear the ended session's queued runs and leftover programs")
    se.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    se.add_argument("--sid", help=argparse.SUPPRESS)
    se.add_argument("--cpid", type=int, help=argparse.SUPPRESS)
    se.add_argument("--cpid-ctime", type=int, help=argparse.SUPPRESS)
    se.add_argument("--wait-s", type=float, default=SESSION_END_WAIT_S, help=argparse.SUPPRESS)
    se.add_argument("--cwd", help=argparse.SUPPRESS)
    hg = sub.add_parser("hogs", help="process trees using CPU or memory for over an hour")
    hg.add_argument("--hours", type=float, default=24); hg.add_argument("--all", action="store_true")
    dr = sub.add_parser("doctor", help="self-check; --fix applies the safe fixes")
    dr.add_argument("--fix", action="store_true")
    dr.add_argument("--bundle", nargs="?", const="", default=None, metavar="ZIP",
                    help="write a bug-report zip (personal details removed; nothing is sent)")
    rp = sub.add_parser("report", help="daily measured report"); rp.add_argument("--no-canary", action="store_true")
    sub.add_parser("tick", help="what the scheduled task runs every 15 min")
    pr_ = sub.add_parser("present", help="presenting mode: hold heavy queued runs while the laptop projects (on|off|status)")
    pr_.add_argument("action", choices=["on", "off", "status"])
    pr_.add_argument("--hours", type=float, help="how long `on` lasts (default present_default_h, 4; at most 24)")
    tr = sub.add_parser("trace", help="what loadq did and why: every queue decision, wait call and stop")
    tr.add_argument("--ticket"); tr.add_argument("--session", help="Claude Code session id or its first characters")
    tr.add_argument("--lease"); tr.add_argument("--ev", help="event names, comma-separated (enq,waiting,admit,...)")
    tr.add_argument("--since", type=float, default=240, help="minutes back (default 240)")
    tr.add_argument("--last", type=int, default=60); tr.add_argument("--json", action="store_true")
    tr.add_argument("--spin", action="store_true", help="find polling loops around `wait` (last 10 min)")
    ins = sub.add_parser("install", help="make this source the copy every caller runs (after its checks pass)")
    ins.add_argument("--rollback", action="store_true", help="put the previous installed copy back")
    wh = sub.add_parser("who", help="which session or app starts the machine's short-lived programs")
    wh.add_argument("--seconds", type=float, default=30); wh.add_argument("--top", type=int, default=15)
    a = ap.parse_args(argv)
    if a.cmd in ("run", "submit") and a.command[:1] == ["--"]:
        a.command = a.command[1:]
    # Who is asking: the Claude Code session (its id is in every Bash/PowerShell tool call's environment),
    # the calling process, and the folder. The hook is traced only when it gives advice (it runs on every call).
    trace_context(ses=os.environ.get("CLAUDE_CODE_SESSION_ID"), ppid=os.getppid(), sub=a.cmd,
                  in_lease=os.environ.get("LOADQ_LEASE"))
    if a.cmd != "hook":
        trace("call", cwd=os.getcwd(), argv=[x[:120] for x in argv[:16]])
    return {"run": cmd_run, "status": cmd_status, "history": cmd_history, "width": cmd_width,
            "reap": cmd_reap, "hook": cmd_hook, "orphans": cmd_orphans,
            "submit": cmd_submit, "wait": cmd_wait, "hogs": cmd_hogs, "doctor": cmd_doctor,
            "report": cmd_report, "tick": cmd_tick, "trace": cmd_trace, "who": cmd_who,
            "install": cmd_install, "cancel": cmd_cancel, "present": cmd_present,
            "session-end": cmd_session_end, "bump": cmd_bump, "start-now": cmd_start_now,
            "pause": cmd_pause, "resume": cmd_pause, "version": cmd_version, "detail": cmd_detail,
            "analyze": cmd_analyze, "set-floor": cmd_set_floor, "set-tokens": cmd_set_tokens,
            "setup": cmd_setup}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
