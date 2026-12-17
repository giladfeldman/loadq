"""Waiting notice at 60 and 120 awake minutes (owner approved with the big slot 2026-11-19; consult round 4:
"At 60 and 120 awake minutes, report the current blocker and oldest age ... harm test: alerts repeat every
poll"; debt d-3534a5). Built 2026-11-26 after the recheck found it missing.

Usage: python measure/r6_checks.py [path to loadq.py]   (default: src/loadq.py)
Pure checks first; then one small live check in a temporary home (two short Python processes, about 10 s).
"""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__))); import scratch  # d-3914e5
import argparse
import contextlib
import importlib.util
import io
import json
import os
import sqlite3
import subprocess
import sys
import time

here = os.path.dirname(os.path.abspath(__file__))
path = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else os.path.join(here, "..", "src", "loadq.py"))
tmp = scratch.mkdtemp("loadq-r6-")
os.environ["LOADQ_HOME"] = tmp
spec = importlib.util.spec_from_file_location("lq", path)
lq = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lq)

fails, n = [], 0


def check(name, cond, detail=""):
    global n
    n += 1
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail else ""))
    if not cond:
        fails.append(name)


def safe(f, *a, **k):
    try:
        return f(*a, **k)
    except Exception as e:  # the code before the notice has no such function
        return "error " + repr(e)


cfg = dict(lq.DEFAULTS)
M = 60
due = getattr(lq, "wait_notice_due", None)
check("config: notice thresholds default to 60 and 120 min",
      cfg.get("notice_wait_min") == 60 and cfg.get("notice_long_wait_min") == 120, str({k: v for k, v in cfg.items() if "notice" in k}))
check("notice: none before 60 min", due is not None and safe(due, 59 * M, set(), cfg) is None)
check("notice: the first at 60 min", due is not None and safe(due, 60 * M, set(), cfg) == 60)
check("notice: not repeated on the next poll (harm test)", due is not None and safe(due, 61 * M, {60}, cfg) is None)
check("notice: the second at 120 min", due is not None and safe(due, 120 * M, {60}, cfg) == 120)
check("notice: nothing more after both", due is not None and safe(due, 600 * M, {60, 120}, cfg) is None)
check("notice: a jump past both (after standby) gives only the later one", due is not None and safe(due, 130 * M, set(), cfg) == 120)
check("notice: ...and then not the earlier one", due is not None and safe(due, 131 * M, {120}, cfg) is None)

txt = getattr(lq, "wait_notice_text", None)
t1 = safe(txt, 120, "RAM free 900 - 0 promised - 2865 asked < floor 3072 MB", 4, "T1") if txt else ""
check("notice text: minutes, the blocker, how many ahead, and how to give up",
      all(s in str(t1) for s in ("120 min", "floor 3072", "4 ahead", "loadq cancel T1")), str(t1)[:200])
t2 = safe(txt, 60, "CPU tokens 10+1 > 10", 0, None) if txt else ""
check("notice text: control - no cancel command without a ticket", "cancel" not in str(t2) and "60 min" in str(t2), str(t2)[:200])

lw = getattr(lq, "long_waiters", None)
now = time.time()
rows = [{"id": "a", "state": "wait", "t_enq": now - 130 * M, "a_enq": None, "label": "big build", "mem": 3000},
        {"id": "b", "state": "wait", "t_enq": now - 100 * M, "a_enq": None, "label": "short", "mem": 1000},
        {"id": "c", "state": "run", "t_enq": now - 300 * M, "t_start": now - 10, "a_enq": None, "label": "running", "mem": 1000}]
got = safe(lw, rows, cfg, now, None) if lw else []
check("status: lists a request queued 130 min, not one at 100 min, not a running one",
      isinstance(got, list) and [r["id"] for r in got] == ["a"], str(got)[:200])

rep = getattr(lq, "long_wait_lines", None)
ev = [{"ev": "long_wait", "lease": "x", "mins": 60, "why": "RAM free 1 < floor 3072 MB", "label": "x"},
      {"ev": "long_wait", "lease": "x", "mins": 120, "why": "RAM free 1 < floor 3072 MB", "label": "x"},
      {"ev": "long_wait", "lease": "y", "mins": 120, "why": "CPU tokens 10+1 > 10", "label": "y"},
      {"ev": "long_wait", "lease": "z", "mins": 60, "why": "CPU tokens 10+1 > 10", "label": "z"}]
lines = safe(rep, ev, cfg) if rep else []
joined = " ".join(lines) if isinstance(lines, list) else str(lines)
check("report: counts requests per notice (3 at 60 min, 2 at 120 min)",
      "3 waited 60+ min" in joined and "2 waited 120+ min" in joined, joined[:240])
lines0 = safe(rep, [], cfg) if rep else ["x"]
check("report: control - no notices, the line says 0 (a real zero)", isinstance(lines0, list) and "0 waited 60+ min" in " ".join(lines0),
      str(lines0)[:200])

# Report grouping (2026-11-27, first live report): a reason was grouped by turning every digit into N, which also
# mangled lease ids and labels ("behind NfNf (vl-tsc-tests)", "rN-workers-b") and cut words mid-way. Class: every
# place that groups reasons or issues by number - the notice line, the trace "held by" line, the self-check line.
rk = getattr(lq, "reason_kind", None)
k1 = safe(rk, "behind 9f536499688f (vl-tsc-tests), held by memory; only small tasks pass") if rk else ""
k2 = safe(rk, "behind 8b65ba249468 (r2-workers-b), held by memory") if rk else ""
check("grouping: a lease id is dropped and the label kept whole", "vl-tsc-tests" in str(k1) and "NfNf" not in str(k1)
      and "9f53" not in str(k1), str(k1))
check("grouping: digits inside a label stay (r2-workers-b)", "r2-workers-b" in str(k2), str(k2))
ka = safe(rk, "RAM free 2945 - 1500 promised - 8654 asked < floor 3072 MB") if rk else "a"
kb = safe(rk, "RAM free 900 - 0 promised - 1024 asked < floor 3072 MB") if rk else "b"
check("grouping: control - reasons that differ only in numbers share one key", ka == kb and "N promised" in str(ka), f"{ka} | {kb}")
kl = safe(rk, "x " * 80) if rk else ""
check("grouping: a long reason is cut at a word boundary, marked with ...", str(kl).endswith("...") and "x x..." in str(kl), str(kl)[-20:])
lines2 = safe(rep, [{"ev": "long_wait", "lease": "q", "mins": 60, "label": "q",
                     "why": "behind 9f536499688f (vl-tsc-tests), held by memory; only small tasks with a free lane place pass it"}],
              cfg) if rep else []
check("report: the notice line names the holder by its label, not a mangled id", "vl-tsc-tests" in " ".join(lines2)
      and "NfNf" not in " ".join(lines2), " ".join(lines2)[:200])
with open(os.path.join(tmp, "health.jsonl"), "w", encoding="utf-8") as fh:
    fh.write(json.dumps({"t": time.time() - 60, "issues": ["3 ticket(s) whose runner stopped without finishing: T1 T2 T3"]}) + "\n")
with open(os.path.join(tmp, "trace.jsonl"), "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"t": time.time() - 30, "ev": "waiting", "lease": "w1",
                         "why": "behind 8b65ba249468 (qa-npm), held by memory; only small tasks"}) + "\n")
# A waiting runner that is killed (its session's shell stopped) leaves no event of its own; its entry is removed
# later by whoever reaps it. Debt d-5bbc90: 10 of 15 big requests in 48 h left that way, so their waits were unknown.
dead = subprocess.Popen([sys.executable, "-c", "pass"])
dead_ct = lq.proc_ctime(dead.pid)
dead.wait()
cdb = lq.db()
cdb.execute("INSERT INTO lease(id,pid,ctime,grp,parent,cpu,mem,prio,label,state,t_enq,t_start,kind,ver) VALUES"
            "(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", ("deadwait0001", dead.pid, dead_ct or 1.0, "g", None, 1, 3000, 1,
                                               "r6-killed", "wait", time.time() - 900, None, "task", lq.PROTO))
cdb.execute("INSERT INTO lease(id,pid,ctime,grp,parent,cpu,mem,prio,label,state,t_enq,t_start,kind,ver) VALUES"
            "(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", ("livewait0001", os.getpid(), lq.proc_ctime(os.getpid()), "g", None, 1,
                                               500, 1, "r6-alive", "wait", time.time() - 60, None, "task", lq.PROTO))
cdb.commit()
cdb.execute("BEGIN IMMEDIATE"); nreap = lq.reap(cdb); cdb.execute("COMMIT")
with open(os.path.join(tmp, "trace.jsonl"), encoding="utf-8") as fh:
    gone = [json.loads(ln) for ln in fh if '"gone"' in ln]
check("reap: a killed waiter's removal is traced (lease, label, state wait, asked MB, how long it waited)",
      nreap == 1 and len(gone) == 1 and gone[0].get("lease") == "deadwait0001" and gone[0].get("label") == "r6-killed"
      and gone[0].get("state") == "wait" and gone[0].get("mem") == 3000 and 800 < (gone[0].get("age_s") or 0) < 1000,
      f"reaped {nreap}; {gone}"[:300])
left = [r[0] for r in cdb.execute("SELECT id FROM lease")]
check("reap: control - a live waiter stays and gets no event", left == ["livewait0001"] and
      not any(e.get("lease") == "livewait0001" for e in gone), str(left))
cdb.execute("DELETE FROM lease"); cdb.commit()
with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
    drep = safe(lq.daily_report, time.time(), with_canary=False)
gl = [ln for ln in str(drep).splitlines() if "runner ended" in ln]
check("report: counts requests whose runner ended while queued (1, waited 15 min)", bool(gl) and "1 " in gl[0], str(gl)[:200])
sc = [ln for ln in str(drep).splitlines() if ln.startswith("- Self-checks")]
check("report: the self-check line keeps the real count (3 tickets), not a literal N", bool(sc) and "3 ticket(s)" in sc[0], str(sc)[:200])
tl = [ln for ln in str(drep).splitlines() if ln.startswith("- Trace")]
check("report: the trace 'held by' line keeps the holder's label", bool(tl) and "(qa-npm)" in tl[0] and "NbNb" not in tl[0], str(tl)[:240])
os.remove(os.path.join(tmp, "trace.jsonl"))  # the live part below counts its own trace events

# `wait` on a queued ticket that has had its notice
tid = "T" + os.urandom(3).hex()
lq.ticket_write(tid, state="queued", why="RAM free 900 < floor 3072 MB", notice_min=120, t_submit=now - 8000,
                runner_pid=os.getpid(), runner_ctime=lq.proc_ctime(os.getpid()))
out = io.StringIO()
with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
    rc = safe(lq.cmd_wait, argparse.Namespace(ticket=tid, timeout=0.0))
check("wait: a queued ticket past its notice says so, with how to give up",
      rc == 3 and "NOTICE" in out.getvalue() and f"loadq cancel {tid}" in out.getvalue(), out.getvalue()[:240])
tid2 = "T" + os.urandom(3).hex()
lq.ticket_write(tid2, state="queued", why="RAM free 900 < floor 3072 MB", t_submit=now - 100,
                runner_pid=os.getpid(), runner_ctime=lq.proc_ctime(os.getpid()))
out = io.StringIO()
with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
    rc = safe(lq.cmd_wait, argparse.Namespace(ticket=tid2, timeout=0.0))
check("wait: control - a fresh queued ticket has no notice", rc == 3 and "NOTICE" not in out.getvalue(), out.getvalue()[:240])

# live: one CPU token, A runs 6 s, B waits behind it; thresholds 0.02 / 0.04 min (1.2 s / 2.4 s)
with open(os.path.join(tmp, "config.json"), "w", encoding="utf-8") as fh:
    json.dump({"cpu_tokens": 1, "poll_s": 0.2, "notice_wait_min": 0.02, "notice_long_wait_min": 0.04}, fh)
env = dict(os.environ, LOADQ_HOME=tmp)
env.pop("CLAUDE_CODE_SESSION_ID", None)
flags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
# A runs until the test releases it (a file), never for a fixed time: on a loaded machine a program start took
# 4 s, so B arrived after a 6 s A had ended and never waited (2026-11-30, twice under the queue)
release = os.path.join(tmp, "r6-A.release")
hold_code = ("import os, time; next((1 for _ in range(1200) if os.path.exists(%r) or time.sleep(0.1)), 0)" % release)
a = subprocess.Popen([sys.executable, path, "run", "--cpu", "1", "--label", "r6-A", "--", sys.executable, "-c",
                      hold_code], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                     creationflags=flags, text=True)
# B must arrive while A RUNS: wait for A's entry, not a fixed time (2026-11-30, after a restart: A had not
# reached the queue 1.5 s after it started, B went first and neither waited)
for _ in range(150):
    try:
        _c = sqlite3.connect(os.path.join(tmp, "state.db"), timeout=5)
        _r = _c.execute("SELECT 1 FROM lease WHERE label='r6-A' AND state='run'").fetchone()
        _c.close()
    except sqlite3.Error:
        _r = None
    if _r or a.poll() is not None:
        break
    time.sleep(0.2)
bp = subprocess.Popen([sys.executable, path, "run", "--cpu", "1", "--label", "r6-B", "--", sys.executable, "-c", "pass"],
                      env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, creationflags=flags)


def _b_long_waits() -> int:
    try:
        with open(os.path.join(tmp, "trace.jsonl"), encoding="utf-8") as fh:
            return sum(1 for ln in fh if '"long_wait"' in ln and '"r6-B"' in ln)
    except OSError:
        return 0


# release A once B has traced both notices (each is printed in the same step it is traced; B is admitted only on a
# later step), or after 90 s, when the checks below report what B did
for _ in range(450):
    if _b_long_waits() >= 2 or bp.poll() is not None:
        break
    time.sleep(0.2)
open(release, "w").close()
b_out, b_err = bp.communicate(timeout=90)
b = subprocess.CompletedProcess(bp.args, bp.returncode, b_out, b_err)
a_err = a.communicate(timeout=60)[1]
notes = [ln for ln in b.stderr.splitlines() if "NOTICE" in ln]
check("live: the waiting request printed exactly 2 notices (60- and 120-min stand-ins), then ran",
      len(notes) == 2 and b.returncode == 0, f"rc {b.returncode}; " + (" | ".join(notes) or b.stderr[-300:])[:300])
check("live: control - the request that never waited ran (rc 0) and printed none", a.returncode == 0 and "NOTICE" not in a_err,
      f"rc {a.returncode}; " + a_err[-300:])
tr = []
with open(os.path.join(tmp, "trace.jsonl"), encoding="utf-8") as fh:
    for ln in fh:
        e = json.loads(ln)
        if e.get("ev") == "long_wait":
            tr.append(e)
check("live: 2 long_wait trace events, both for B, with its blocker", len(tr) == 2 and all(e.get("label") == "r6-B" and e.get("why") for e in tr),
      json.dumps(tr)[:300])

# Atomic expiry (d-3534a5 part 2): a request past --max-wait gave up by deleting its entry after the round's
# commit, without checking that another runner had not admitted it in between. Simulated here: the token is held,
# and between the commit and the give-up check "another runner" admits this request.
hold = lq.db()
hold.execute("INSERT INTO lease(id,pid,ctime,grp,parent,cpu,mem,prio,label,state,t_enq,t_start,kind,ver) VALUES"
             "(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", ("holdtoken001", os.getpid(), lq.proc_ctime(os.getpid()), "g", None, 1, 100,
                                                1, "r6-hold", "run", time.time(), time.time(), "task", lq.PROTO))
hold.commit()
real_due = lq.wait_notice_due


def admitted_meanwhile(*a, **k):
    hold.execute("UPDATE lease SET state='run', t_start=? WHERE state='wait'", (time.time(),))
    hold.commit()
    return None


lq.wait_notice_due = admitted_meanwhile
with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as er:
    rc_race = safe(lq.main, ["run", "--max-wait", "0", "--cpu", "1", "--label", "r6-race", "--", sys.executable, "-c", "pass"])
lq.wait_notice_due = real_due
check("max-wait: a request admitted just before it would give up runs (rc 0), it does not exit 75",
      rc_race == 0, f"rc {rc_race}; {er.getvalue()[-200:]}")
with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as er:
    rc_q = safe(lq.main, ["run", "--max-wait", "0.5", "--cpu", "1", "--label", "r6-giveup", "--", sys.executable, "-c", "pass"])
check("max-wait: control - a request still queued past its wait gives up (exit 75) and leaves no entry",
      rc_q == 75 and not hold.execute("SELECT 1 FROM lease WHERE label='r6-giveup'").fetchall(), f"rc {rc_q}; {er.getvalue()[-200:]}")
hold.execute("DELETE FROM lease"); hold.commit()

# The other way a waiter leaves without an event: an error inside its own round (the entry is removed, then it raises).
real_p = lq.pressure


def broken_gauge():
    raise RuntimeError("r6 broken gauge")


lq.pressure = broken_gauge
with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
    safe(lq.main, ["run", "--cpu", "1", "--label", "r6-crash", "--", sys.executable, "-c", "pass"])
lq.pressure = real_p
with open(os.path.join(tmp, "trace.jsonl"), encoding="utf-8") as fh:
    gc = [json.loads(ln) for ln in fh if '"gone"' in ln and "r6-crash" in ln]
check("gone: a waiter that fails inside its round is traced with the error, and leaves no entry",
      len(gc) == 1 and "broken gauge" in str(gc[0].get("why")) and not hold.execute("SELECT 1 FROM lease").fetchall(), str(gc)[:240])
# report: a cancelled ticket's reap is a cancel, not a runner that ended; a ticketless gone still counts
ev_c = [{"t": time.time(), "ev": "enq", "lease": "c1", "ticket": "TC"}, {"t": time.time(), "ev": "cancel", "ticket": "TC"},
        {"t": time.time(), "ev": "gone", "lease": "c1", "state": "wait", "age_s": 60},
        {"t": time.time(), "ev": "gone", "lease": "c2", "state": "wait", "age_s": 120}]
with open(os.path.join(tmp, "trace.jsonl"), "w", encoding="utf-8") as fh:
    fh.writelines(json.dumps(e) + "\n" for e in ev_c)
with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
    drep = safe(lq.daily_report, time.time(), with_canary=False)
gl = [ln for ln in str(drep).splitlines() if "runner ended" in ln]
check("report: a cancelled ticket is not counted as a runner that ended (1 of 2 counted)", bool(gl) and ": 1 while queued" in gl[0],
      str(gl)[:200])

# ---- 2026-11-27, consult round 5 (consult/round5/out/01-sonnet.md): how a request leaves the queue is recorded
# exactly once and in the right column. Class: every exit of a queued request (killed, cancelled, gave up, entry
# vanished, error in its round) must carry its ticket, its real state, and reach `wait` with its own exit code.
def report_lines(events, needle):
    with open(os.path.join(tmp, "trace.jsonl"), "w", encoding="utf-8") as fh:
        fh.writelines(json.dumps(e) + "\n" for e in events)
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        d = safe(lq.daily_report, time.time(), with_canary=False)
    return [ln for ln in str(d).splitlines() if needle in ln]


def trace_events(**match):
    p = os.path.join(tmp, "trace.jsonl")
    if not os.path.exists(p):
        return []
    with open(p, encoding="utf-8") as fh:
        ev = [json.loads(ln) for ln in fh if ln.strip()]
    return [e for e in ev if all(e.get(k) == v for k, v in match.items())]


def hold_token():
    hold.execute("INSERT INTO lease(id,pid,ctime,grp,parent,cpu,mem,prio,label,state,t_enq,t_start,kind,ver) VALUES"
                 "(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", ("holdtoken" + os.urandom(2).hex()[:3], os.getpid(),
                                                    lq.proc_ctime(os.getpid()), "g", None, 1, 100, 1, "r6-hold", "run",
                                                    time.time(), time.time(), "task", lq.PROTO))
    hold.commit()


tn = time.time()
# (1) cancel accounting: a cancel whose `enq` is older than the window is still a cancel
ev_o = [{"t": tn, "ev": "cancel", "ticket": "TO", "was": "queued"},
        {"t": tn, "ev": "gone", "lease": "o1", "state": "wait", "age_s": 60, "ticket": "TO"},
        {"t": tn, "ev": "gone", "lease": "o2", "state": "wait", "age_s": 120}]
gl = report_lines(ev_o, "runner ended")
check("report: a cancel whose enq is outside the window is not a runner that ended (ticket on gone; 1 of 2)",
      bool(gl) and ": 1 while queued" in gl[0], str(gl)[:200])
cl = report_lines(ev_o + [{"t": tn, "ev": "cancel", "ticket": "TR", "was": "running"}], "ancelled")
check("report: cancels in the window have their own line (2: 1 while queued, 1 while running)",
      bool(cl) and "2 " in cl[0] and "1 while queued" in cl[0] and "1 while running" in cl[0], str(cl)[:200])
cl0 = report_lines([{"t": tn, "ev": "gone", "lease": "o2", "state": "wait", "age_s": 120}], "ancelled")
check("report: control - no cancel events, the cancel line says 0 (a real zero)", bool(cl0) and ": 0" in cl0[0], str(cl0)[:200])
# (1) end to end: a real submitted, queued ticket cancelled; then its `enq` is dropped from the trace (as when it
# was queued more than 24 h ago) and the report must still not call it a runner that ended
os.remove(os.path.join(tmp, "trace.jsonl"))
hold_token()
with contextlib.redirect_stdout(io.StringIO()) as so, contextlib.redirect_stderr(io.StringIO()):
    safe(lq.main, ["submit", "--cpu", "1", "--label", "r6-cancel", "--", sys.executable, "-c", "pass"])
tk = (so.getvalue().split() or [""])[0]
for _ in range(150):
    if hold.execute("SELECT 1 FROM lease WHERE label='r6-cancel' AND state='wait'").fetchall():
        break
    time.sleep(0.1)
queued_ok = bool(hold.execute("SELECT 1 FROM lease WHERE label='r6-cancel' AND state='wait'").fetchall())
with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
    rc_c = safe(lq.cmd_cancel, argparse.Namespace(ticket=tk))
gc_c = trace_events(ev="gone", label="r6-cancel")
check("cancel: the reaped entry of a cancelled ticket is traced with its ticket",
      queued_ok and rc_c == 0 and len(gc_c) == 1 and gc_c[0].get("ticket") == tk, f"queued {queued_ok} rc {rc_c} {gc_c}"[:240])
with open(os.path.join(tmp, "trace.jsonl"), encoding="utf-8") as fh:
    kept = [json.loads(ln) for ln in fh if ln.strip() and '"enq"' not in ln]
gl = report_lines(kept, "runner ended")
cl = report_lines(kept, "ancelled")
check("report: that cancel, with its enq outside the window, is a cancel (0 runner ended, 1 cancelled)",
      bool(gl) and ": 0 while queued" in gl[0] and bool(cl) and "1 while queued" in cl[0], (str(gl) + str(cl))[:240])
hold.execute("DELETE FROM lease"); hold.commit()

# (2) --max-wait with a ticket: the ticket is written done with 75, and `wait` answers 75, not "lost" (4)
os.remove(os.path.join(tmp, "trace.jsonl"))
hold_token()
tg = "T" + os.urandom(3).hex()
with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
    rc_g = safe(lq.main, ["run", "--ticket", tg, "--max-wait", "0.5", "--cpu", "1", "--label", "r6-giveup-t", "--",
                          sys.executable, "-c", "pass"])
st_g = lq.ticket_read(tg) or {}
check("max-wait: a ticketed give-up writes the ticket done with exit 75", rc_g == 75 and st_g.get("state") == "done"
      and st_g.get("rc") == 75, f"rc {rc_g}; {st_g}"[:240])
with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
    rc_gw = safe(lq.cmd_wait, argparse.Namespace(ticket=tg, timeout=0.0))
check("wait: a ticket that gave up answers 75, not lost (4)", rc_gw == 75, f"rc {rc_gw}")
gu_t = trace_events(ev="giveup")
check("trace: the giveup event names its ticket", len(gu_t) == 1 and gu_t[0].get("ticket") == tg, str(gu_t)[:200])
ntk = len(os.listdir(lq.tickets_dir()))
with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
    rc_u = safe(lq.main, ["run", "--max-wait", "0.3", "--cpu", "1", "--label", "r6-giveup-u", "--", sys.executable, "-c", "pass"])
check("max-wait: control - an un-ticketed give-up still exits 75 and writes no ticket",
      rc_u == 75 and len(os.listdir(lq.tickets_dir())) == ntk, f"rc {rc_u}")

# (2) the entry vanishing under a waiting runner: traced as gone (wait, ticket), ticket done with 1
tv = "T" + os.urandom(3).hex()
real_sleep = lq.time.sleep


def vanish(s):
    hold.execute("DELETE FROM lease WHERE label='r6-vanish'"); hold.commit()
    real_sleep(0.01)


lq.time.sleep = vanish
try:
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        rc_v = safe(lq.main, ["run", "--ticket", tv, "--cpu", "1", "--label", "r6-vanish", "--", sys.executable, "-c", "pass"])
finally:
    lq.time.sleep = real_sleep
gv = trace_events(ev="gone", label="r6-vanish")
check("vanished entry: traced once as gone (state wait, why, ticket)", rc_v == 1 and len(gv) == 1
      and gv[0].get("state") == "wait" and "disappeared" in str(gv[0].get("why")) and gv[0].get("ticket") == tv,
      f"rc {rc_v}; {gv}"[:240])
st_v = lq.ticket_read(tv) or {}
with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
    rc_vw = safe(lq.cmd_wait, argparse.Namespace(ticket=tv, timeout=0.0))
check("vanished entry: the ticket is done with exit 1 and `wait` answers 1", st_v.get("state") == "done"
      and st_v.get("rc") == 1 and rc_vw == 1, f"{st_v}; wait rc {rc_vw}"[:240])

# (3) an error in a runner's round after another runner admitted it: traced with its real state (run), not wait
ta = "T" + os.urandom(3).hex()
real_p = lq.pressure


def bad_gauge():
    raise RuntimeError("r6 gauge after admit")


def admit_then_break(s):
    hold.execute("UPDATE lease SET state='run', t_start=?, ack=0 WHERE label='r6-admitted'", (time.time(),)); hold.commit()
    lq.pressure = bad_gauge
    real_sleep(0.01)


lq.time.sleep = admit_then_break
try:
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        r_a = safe(lq.main, ["run", "--ticket", ta, "--cpu", "1", "--label", "r6-admitted", "--", sys.executable, "-c", "pass"])
finally:
    lq.time.sleep, lq.pressure = real_sleep, real_p
ga = trace_events(ev="gone", label="r6-admitted")
check("round error: an entry another runner had admitted is traced as run (with its ticket), and removed",
      "gauge after admit" in str(r_a) and len(ga) == 1 and ga[0].get("state") == "run" and ga[0].get("ticket") == ta
      and not hold.execute("SELECT 1 FROM lease WHERE label='r6-admitted'").fetchall(), f"{r_a}; {ga}"[:240])
check("round error: control - a waiter still queued when its round fails is traced as wait",
      len(gc) == 1 and gc[0].get("state") == "wait", str(gc)[:200])


# (3) the entry already gone when the round fails: no removal is claimed (no gone), the error is still traced
def vanish_then_break(s):
    hold.execute("DELETE FROM lease WHERE label='r6-missing'"); hold.commit()
    lq.pressure = bad_gauge
    real_sleep(0.01)


lq.time.sleep = vanish_then_break
try:
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        r_m = safe(lq.main, ["run", "--cpu", "1", "--label", "r6-missing", "--", sys.executable, "-c", "pass"])
finally:
    lq.time.sleep, lq.pressure = real_sleep, real_p
gm = trace_events(ev="gone", label="r6-missing")
em = trace_events(ev="runner_error", label="r6-missing")
check("round error: an entry already removed is not traced as a removal; the error is (runner_error, missing)",
      "gauge after admit" in str(r_m) and not gm and len(em) == 1 and em[0].get("state") == "missing", f"{r_m}; {gm}; {em}"[:240])

# (3) BEGIN IMMEDIATE itself fails (state file locked past the timeout): the handler's ROLLBACK has no
# transaction to roll back; the entry must still be removed and traced
real_db = lq.db


class LockedOnce:
    def __init__(self, conn):
        self._c, self._n = conn, 0

    def execute(self, sql, *p):
        if sql.strip() == "BEGIN IMMEDIATE" and self._n == 0:
            self._n += 1
            raise lq.sqlite3.OperationalError("database is locked (r6)")
        return self._c.execute(sql, *p)

    def __getattr__(self, k):
        return getattr(self._c, k)


lq.db = lambda: LockedOnce(real_db())
real_retry, lq.TXN_RETRY_S = lq.TXN_RETRY_S, -1  # locked past txn_begin's retry window (since 2026-12-07 it retries)
try:
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        r_l = safe(lq.main, ["run", "--cpu", "1", "--label", "r6-locked", "--", sys.executable, "-c", "pass"])
finally:
    lq.db, lq.TXN_RETRY_S = real_db, real_retry
gk = trace_events(ev="gone", label="r6-locked")
left_l = hold.execute("SELECT state FROM lease WHERE label='r6-locked'").fetchall()
check("round error: a failed BEGIN (no transaction to roll back) still removes and traces the entry",
      "locked" in str(r_l) and len(gk) == 1 and "locked" in str(gk[0].get("why")) and not left_l, f"{r_l}; {gk}; left {len(left_l)}"[:240])
hold.execute("DELETE FROM lease"); hold.commit()

# (4) the report's "longest" reads awake_s 0.0 as a time (0 min), not as missing
gl = report_lines([{"t": tn, "ev": "gone", "lease": "z0", "state": "wait", "age_s": 600, "awake_s": 0.0}], "runner ended")
check("report: awake_s 0.0 is a time - longest 0 min, not the wall age (10 min)", bool(gl) and "longest 0 min" in gl[0], str(gl)[:200])
gl = report_lines([{"t": tn, "ev": "gone", "lease": "z1", "state": "wait", "age_s": 600}], "runner ended")
check("report: control - no awake_s (older runner), the wall age is used (10 min)", bool(gl) and "longest 10 min" in gl[0], str(gl)[:200])

# (11) a start time of 0.0 is a time, not "not started" (the class: every read of t_start / t_enq by truthiness)
an = lq.awake() or 0.0
w_big = {"id": "wbig", "cpu": 1, "mem": 4000, "prio": 1, "grp": "g", "t_enq": tn, "a_enq": an, "label": "w", "kind": "task"}
r_new = {"id": "rnew", "cpu": 1, "mem": 3000, "prio": 1, "grp": "g2", "t_start": 0.0, "a_start": an - 5, "t_enq": 0.0,
         "label": "r", "kind": "task"}
pres_t = {"avail_mb": cfg["mem_floor_mb"] + 4000 + 1000, "commit_ratio": 1.0, "headroom_mb": None}
why_t: dict = {}
go_t = safe(lq.decide, [w_big], [r_new], cfg, pres_t, tn, why_t, anow=an)
check("decide: a run started 5 s ago (awake) with t_start 0.0 still counts as promised memory",
      go_t == [] and "3000 promised" in str(why_t.get("wbig")), f"{go_t}; {why_t}"[:240])
r_old = dict(r_new, a_start=an - 10 * cfg["recent_start_s"])
go_t2 = safe(lq.decide, [w_big], [r_old], cfg, pres_t, tn, {}, anow=an)
check("decide: control - a run started long ago is not promised, so the request starts", go_t2 == ["wbig"], str(go_t2))
an = lq.awake() or 0.0
cdb.execute("INSERT INTO lease(id,pid,ctime,grp,parent,cpu,mem,prio,label,state,t_enq,t_start,kind,ver,a_start,a_enq) VALUES"
            "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", ("tstartzero01", os.getpid(), lq.proc_ctime(os.getpid()), "g", None, 1, 100,
                                                  1, "r6-tszero", "run", 0.0, 0.0, "task", lq.PROTO, an - 42, an - 999))
cdb.commit()
with contextlib.redirect_stdout(io.StringIO()) as so, contextlib.redirect_stderr(io.StringIO()):
    safe(lq.cmd_status, argparse.Namespace(json=False))
sl = [ln for ln in so.getvalue().splitlines() if "r6-tszero" in ln]
check("status: a run with t_start 0.0 shows its awake run time (42 s), not its queue age (999 s)",
      bool(sl) and (" 42s" in sl[0] or " 43s" in sl[0]), str(sl)[:200])
lim_s = (cfg["max_ttl_min"] + 10) * 60
cdb.execute("UPDATE lease SET a_start=? WHERE id='tstartzero01'", (an - lim_s - 120,)); cdb.commit()
with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
    dres = safe(lq.doctor, False)
iss = [i for i in (dres.get("issues", []) if isinstance(dres, dict) else []) if "tstartzero01" in i]
check("doctor: a run with t_start 0.0 past the limit is reported overdue", bool(iss), str(dres)[:240])
cdb.execute("UPDATE lease SET a_start=? WHERE id='tstartzero01'", (an - 60,)); cdb.commit()
with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
    dres = safe(lq.doctor, False)
iss = [i for i in (dres.get("issues", []) if isinstance(dres, dict) else []) if "tstartzero01" in i]
check("doctor: control - the same run 1 min in is not overdue", isinstance(dres, dict) and not iss, str(dres)[:240])
cdb.execute("DELETE FROM lease"); cdb.commit()

print(f"\n{n - len(fails)}/{n} pass")
sys.exit(1 if fails else 0)
