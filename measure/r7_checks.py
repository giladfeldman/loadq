"""Regression checks for the 2026-11-27 fix-all pass over loadq's TODO (one block per debt item). Each check was
watched FAILING on the code before the pass (647e8ac) and passing after it.

Usage: python measure/r7_checks.py [path to loadq.py]   (default: src/loadq.py)
Everything runs in a temporary LOADQ_HOME. Starts a few short Python processes (two in-process queued runs of
`python -c pass`, one dead child for the liveness control, two module loads for the reload check), ~15 s.
"""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__))); import scratch  # d-3914e5
import contextlib
import ctypes
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import time

here = os.path.dirname(os.path.abspath(__file__))
path = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else os.path.join(here, "..", "src", "loadq.py"))
os.environ.pop("LOADQ_LEASE", None)  # a nested run takes another path; these checks need the top-level one
os.environ.pop("LOADQ_GROUP", None)
tmp = scratch.mkdtemp("loadq-r7-")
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


def guard(name, fn):
    """A check whose code raises (a function the old code lacks) is a FAIL, never a crash of the suite."""
    try:
        fn()
    except Exception as e:
        check(name, False, f"raised {type(e).__name__}: {str(e)[:160]}")


def fresh_home(tag):
    d = scratch.mkdtemp(f"loadq-r7{tag}-")
    os.environ["LOADQ_HOME"] = d
    return d


def trace_lines(d=None):
    p = os.path.join(d or lq.home(), "trace.jsonl")
    if not os.path.exists(p):
        return []
    with open(p, encoding="utf-8") as fh:
        return [json.loads(l) for l in fh if l.strip()]


def add_lease(c, lid, pid, ctime, state="wait", ticket=None, t_start=None, ack=None, label="probe"):
    cols = {r[1] for r in c.execute("PRAGMA table_info(lease)")}
    row = {"id": lid, "pid": pid, "ctime": ctime, "grp": "g", "parent": None, "cpu": 1, "mem": 1, "prio": 1,
           "label": label, "state": state, "t_enq": time.time() - 50, "t_start": t_start, "ticket": ticket, "ack": ack}
    row = {k: v for k, v in row.items() if k in cols}
    c.execute(f"INSERT INTO lease({','.join(row)}) VALUES({','.join('?' * len(row))})", tuple(row.values()))


class FailingK32:
    """kernel32 with OpenProcess failing for one pid: `left` times, with Windows error `err`."""

    def __init__(self, real, pid, left, err):
        self.real, self.pid, self.left, self.err = real, pid, left, err

    def __getattr__(self, name):
        return getattr(self.real, name)

    def OpenProcess(self, acc, inh, pid):
        if pid == self.pid and self.left > 0:
            self.left -= 1
            ctypes.set_last_error(self.err)
            return 0
        return self.real.OpenProcess(acc, inh, pid)


def dead_pid():
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    ct = lq.proc_ctime(p.pid)
    p.wait()
    time.sleep(0.2)
    return p.pid, ct


# ---------------------------------------------------------------- d-04f4f6: a failed lookup is not "gone"
def t_liveness():
    fresh_home("a")
    me, my_ct = os.getpid(), lq.proc_ctime(os.getpid())
    real = lq.k32
    try:
        c = lq.db()
        add_lease(c, "live1", me, my_ct)
        lq.k32 = FailingK32(real, me, 1, 8)  # one failure, ERROR_NOT_ENOUGH_MEMORY: says nothing about the process
        lq.reap(c)
        kept1 = c.execute("SELECT COUNT(*) FROM lease WHERE id='live1'").fetchone()[0]
        check("d-04f4f6 reap: one failed OpenProcess on a live runner keeps its entry (looked again)", kept1 == 1,
              f"rows {kept1}")
        lq.k32 = FailingK32(real, me, 99, 8)  # every look fails: unknown, still kept, and traced
        lq.reap(c)
        kept2 = c.execute("SELECT COUNT(*) FROM lease WHERE id='live1'").fetchone()[0]
        unk = [e for e in trace_lines() if e["ev"] == "reap_unknown"]
        check("d-04f4f6 reap: a runner that cannot be read at all keeps its entry and is traced reap_unknown",
              kept2 == 1 and len(unk) >= 1, f"rows {kept2}, reap_unknown {len(unk)}")
        st = {"runner_pid": me, "runner_ctime": my_ct}
        lq.k32 = FailingK32(real, me, 99, 8)
        check("d-04f4f6 ticket_alive: an unreadable runner counts as alive (wait keeps waiting)", lq.ticket_alive(st) is True)
        lq.k32 = FailingK32(real, me, 99, 87)  # ERROR_INVALID_PARAMETER: no such process
        lq.reap(c)
        gone87 = c.execute("SELECT COUNT(*) FROM lease WHERE id='live1'").fetchone()[0]
        check("d-04f4f6 control: 'no such process' (error 87) is gone, and its entry is reaped", gone87 == 0, f"rows {gone87}")
        lq.k32 = real
        dp, dct = dead_pid()
        add_lease(c, "dead1", dp, dct)
        lq.reap(c)
        check("d-04f4f6 control: an exited runner is reaped", c.execute("SELECT COUNT(*) FROM lease WHERE id='dead1'").fetchone()[0] == 0)
        c.close()
    finally:
        lq.k32 = real


guard("d-04f4f6 liveness block", t_liveness)


# ---------------------------------------------------------------- d-b68e7c: reaping a ticketed entry marks it lost
def t_lost():
    fresh_home("b")
    c = lq.db()
    dp, dct = dead_pid()
    lq.ticket_write("tkq", state="queued", runner_pid=dp, runner_ctime=dct)
    add_lease(c, "deadq", dp, dct, ticket="tkq")
    lq.reap(c)
    st = lq.ticket_read("tkq") or {}
    check("d-b68e7c reap: the ticket of a reaped entry is marked lost at once (wait answers 4 now)",
          st.get("state") == "lost", str(st.get("state")))
    lq.ticket_write("tkd", state="done", rc=0)
    lq.ticket_write("tkd", only_if=("queued", "running"), state="lost")
    st2 = lq.ticket_read("tkd") or {}
    check("d-b68e7c ticket_write only_if: a finished ticket is never overwritten with lost",
          st2.get("state") == "done" and "only_if" not in st2, json.dumps(st2)[:120])
    c.close()


guard("d-b68e7c lost block", t_lost)


# ---------------------------------------------------------------- d-089c57: traces roll back with the rows
def t_txn():
    fresh_home("c")
    c = lq.db()
    dp, dct = dead_pid()
    add_lease(c, "deadt", dp, dct)
    begin = getattr(lq, "txn_begin", lambda c_: c_.execute("BEGIN IMMEDIATE"))
    rollback = getattr(lq, "txn_rollback", lambda c_: c_.execute("ROLLBACK"))
    commit = getattr(lq, "txn_commit", lambda c_: c_.execute("COMMIT"))
    begin(c)
    lq.reap(c)
    rollback(c)  # the round raised before COMMIT: the row is back, and so must the trace be unwritten
    begin(c)
    lq.reap(c)
    commit(c)
    gone = [e for e in trace_lines() if e["ev"] == "gone" and e.get("lease") == "deadt"]
    check("d-089c57 a round that rolls back writes no trace: one raise plus a dead row gives ONE gone line",
          len(gone) == 1, f"{len(gone)} gone lines")
    c.close()


guard("d-089c57 transaction block", t_txn)


# ---------------------------------------------------------------- d-a50c82: db() raises a real ALTER error
def t_alter():
    d = fresh_home("d")
    import sqlite3
    raw = sqlite3.connect(os.path.join(d, "state.db"))
    raw.executescript("CREATE TABLE base_l(id TEXT PRIMARY KEY, pid INT, ctime INT, grp TEXT, parent TEXT, cpu INT, "
                      "mem INT, prio INT, label TEXT, state TEXT, t_enq REAL, t_start REAL);"
                      "CREATE VIEW lease AS SELECT * FROM base_l;")
    raw.commit()
    raw.close()
    try:
        cc = lq.db()
        cols = {r[1] for r in cc.execute("PRAGMA table_info(lease)")}
        cc.close()
        check("d-a50c82 db(): an ALTER that fails for a reason other than 'duplicate column' is raised, not swallowed",
              False, f"returned a connection; lease columns now {sorted(cols)[:4]}..., 'ticket' {'ticket' in cols}")
    except Exception as e:
        check("d-a50c82 db(): an ALTER that fails for a reason other than 'duplicate column' is raised, not swallowed",
              "view" in str(e).lower(), str(e)[:100])
    fresh_home("d2")
    c1 = lq.db(); c1.close()
    c2 = lq.db()
    cols = {r[1] for r in c2.execute("PRAGMA table_info(lease)")}
    c2.close()
    check("d-a50c82 control: opening the state file twice raises nothing and every column is there",
          {"ack", "a_start", "a_enq", "ticket", "kind", "ver"} <= cols, str(sorted(cols)))


guard("d-a50c82 ALTER block", t_alter)


# ---------------------------------------------------------------- d-4b0b94: a waiter picks up a newly installed rule
def t_reload():
    d = fresh_home("e")
    app = lq.app_path()
    os.makedirs(os.path.dirname(app), exist_ok=True)
    with open(path, encoding="utf-8") as fh:
        src = fh.read()
    with open(app, "w", encoding="utf-8", newline="") as fh:
        fh.write(src)
    sp = importlib.util.spec_from_file_location("lq_app_probe", app)
    m = importlib.util.module_from_spec(sp)
    sp.loader.exec_module(m)  # this module now runs "the installed copy", as every waiter does
    cfg = m.config()
    rule0, _ = m.current_rules(cfg)
    check("d-4b0b94 control: before an install the waiter keeps its own rule", rule0 is m.decide)
    time.sleep(0.05)
    with open(app, "w", encoding="utf-8", newline="") as fh:
        fh.write(src + "\n\ndef decide(*a, **k):\n    return ['RELOADED']\n")
    os.utime(app, None)
    rule1, cfg1 = m.current_rules(cfg)
    check("d-4b0b94 after an install the running waiter admits with the new copy's rule",
          rule1 is not m.decide and rule1([], [], cfg1, {}, time.time()) == ["RELOADED"])
    rel = [e for e in trace_lines(d) if e["ev"] == "rules_reload"]
    check("d-4b0b94 the reload is traced once", len(rel) == 1, f"{len(rel)} rules_reload")
    time.sleep(0.05)
    with open(app, "w", encoding="utf-8", newline="") as fh:
        fh.write("this is not python (\n")
    os.utime(app, None)
    rule2, _ = m.current_rules(cfg)
    bad = [e for e in trace_lines(d) if e["ev"] == "rules_reload_failed"]
    check("d-4b0b94 a broken new copy is traced and the waiter keeps its own rule",
          rule2 is m.decide and len(bad) >= 1, f"{len(bad)} failures traced")


guard("d-4b0b94 reload block", t_reload)


# ---------------------------------------------------------------- d-753df1: parallel waits are not a polling loop
def t_spins():
    T = "tk-spin"
    par = [{"ev": "wait", "ticket": T, "t": 1000 + i, "pid": 10 + i} for i in range(3)] + \
          [{"ev": "waited", "ticket": T, "t": 1100, "rc": 0, "pid": 10 + i} for i in range(3)]
    sp1 = lq.find_spins(par, 1110)
    check("d-753df1 three waits begun before the command finished, all answered at once, are not a loop",
          sp1 == [], str(sp1)[:160])
    seq = [{"ev": "wait", "ticket": T, "t": 1000, "pid": 1}, {"ev": "waited", "ticket": T, "t": 1100, "rc": 0, "pid": 1}]
    for i in range(4):
        seq += [{"ev": "wait", "ticket": T, "t": 1110 + 10 * i, "pid": 2 + i},
                {"ev": "waited", "ticket": T, "t": 1111 + 10 * i, "rc": 0, "pid": 2 + i}]
    sp2 = lq.find_spins(seq, 1160)
    check("d-753df1 control: asking again 4 times after the result IS a loop", len(sp2) == 1, str(sp2)[:160])


guard("d-753df1 spin block", t_spins)


# ---------------------------------------------------------------- d-cfb817: readers see the rotated archive
def t_archive():
    d = fresh_home("f")
    now = time.time()
    arch = os.path.join(d, "trace-archive")
    os.makedirs(arch)
    ap = os.path.join(arch, "trace-20261127-120000-abcdef.jsonl")
    with open(ap, "w", encoding="utf-8") as fh:
        for i in range(5):
            fh.write(json.dumps({"t": now - 3600 + i, "ev": "gone", "lease": f"old{i}", "state": "wait"}) + "\n")
    os.utime(ap, (now - 1800, now - 1800))
    with open(os.path.join(d, "trace.jsonl"), "w", encoding="utf-8") as fh:
        for i in range(3):
            fh.write(json.dumps({"t": now - 60 + i, "ev": "gone", "lease": f"new{i}", "state": "wait"}) + "\n")
    got = lq.read_trace(now - 7200)
    check("d-cfb817 read_trace returns events from the archive too (5 archived + 3 current)",
          len([e for e in got if e["ev"] == "gone"]) == 8, f"{len(got)} events")
    rep = lq.daily_report(now, with_canary=False)
    m = re.search(r"Left the queue when its runner ended[^:]*: (\d+) while queued", rep)
    check("d-cfb817 the daily report counts across a rotation (8 queued removals)", bool(m) and m.group(1) == "8",
          m.group(0) if m else "line missing")


guard("d-cfb817 archive block", t_archive)


# ---------------------------------------------------------------- d-2103c3: report accounting
def t_report():
    d = fresh_home("g")
    now = time.time()
    evs = [{"t": now - 100, "ev": "gone", "state": "wait"}, {"t": now - 90, "ev": "gone", "state": "wait"},
           {"t": now - 80, "ev": "cancel", "ticket": "tc", "was": "queued"},
           {"t": now - 79, "ev": "giveup", "ticket": "tc", "waited": 50},
           {"t": now - 70, "ev": "runner_error", "why": "probe error"},
           {"t": now - 60, "ev": "tick", "awake_s": 700.0, "self_cpu_s": 3.0},
           {"t": now - 50, "ev": "tick", "awake_s": 12.0, "self_cpu_s": 2.0}]
    with open(os.path.join(d, "trace.jsonl"), "w", encoding="utf-8") as fh:
        for e in evs:
            fh.write(json.dumps(e) + "\n")
    rep = lq.daily_report(now, with_canary=False)
    m = re.search(r"Left the queue when its runner ended[^:]*: (\d+) while queued", rep)
    check("d-2103c3 two removals with no lease are two, not one", bool(m) and m.group(1) == "2", m.group(0) if m else "missing")
    m2 = re.search(r"Gave up waiting \(--max-wait, exit 75\): (\d+)", rep)
    check("d-2103c3 a cancelled ticket's give-up is not counted again", bool(m2) and m2.group(1) == "0", m2.group(0) if m2 else "missing")
    m3 = re.search(r"Runner errors[^:]*: (\d+)", rep)
    check("d-2103c3 runner errors are on a line", bool(m3) and m3.group(1) == "1", m3.group(0) if m3 else "missing")
    m4 = re.search(r"Scheduled tick time \(awake, (\d+) ticks\).*over 600 s: (\d+) - ALERT", rep)
    check("d-4350f4 the daily report alerts on a scheduled tick over 600 s awake", bool(m4) and m4.groups() == ("2", "1"),
          m4.group(0)[:120] if m4 else "missing")


guard("d-2103c3 report block", t_report)


# ---------------------------------------------------------------- d-4350f4: doctor names a slow tick
def t_slow_tick():
    for awake_s, want in ((700.0, True), (30.0, False)):
        d = fresh_home("h")
        with open(os.path.join(d, "trace.jsonl"), "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"t": time.time() - 300, "ev": "tick", "awake_s": awake_s, "steps": {}},
                                separators=(",", ":")) + "\n")  # the real trace's own format
        res = lq.doctor(False)
        hit = any("slow scheduled tick" in i for i in res.get("issues", []))
        check(f"d-4350f4 doctor: a previous tick of {awake_s:.0f} s awake is {'an issue' if want else 'not an issue (control)'}",
              hit == want, "; ".join(res.get("issues", []))[:160])


guard("d-4350f4 doctor block", t_slow_tick)


# ---------------------------------------------------------------- d-c7ef0d: paging averaged over the interval
def t_paging():
    avg = lq.paging_avg({"pin": 0, "pout": 0, "ts": 1000.0}, {"pin": 6000, "pout": 600, "ts": 1600.0})
    check("d-c7ef0d paging_avg: pages per second over the whole interval (6000 in, 600 out in 600 s)",
          avg.get("pages_in_avg_s") == 10.0 and avg.get("pages_out_avg_s") == 1.0, str(avg))
    check("d-c7ef0d paging_avg: too short an interval gives nothing",
          lq.paging_avg({"pin": 0, "pout": 0, "ts": 1000.0}, {"pin": 60, "pout": 6, "ts": 1030.0}) == {})
    check("d-c7ef0d paging_avg: counters that went back (a reboot) give nothing",
          lq.paging_avg({"pin": 900, "pout": 9, "ts": 1000.0}, {"pin": 10, "pout": 1, "ts": 1600.0}) == {})
    pc = lq.paging_counts()
    check("d-c7ef0d paging_counts reads the cumulative counters live", isinstance(pc, dict) and pc.get("pin", -1) >= 0
          and pc.get("pout", -1) >= 0 and pc.get("ts", 0) > 0, str(pc))


guard("d-c7ef0d paging block", t_paging)


# ---------------------------------------------------------------- d-5387f6: every config key the code reads has a default
def t_config():
    fresh_home("i")
    cfg = lq.config()
    for k in ("lane_mem_mb", "ack_s", "mem_cap_floor_mb", "hog_gap_min"):
        check(f"d-5387f6 config() has a validated default for {k}", k in cfg and k in lq.POSITIVE_KEYS, str(cfg.get(k)))
    with open(path, encoding="utf-8") as fh:
        src = fh.read()
    # every name the settings are read under: cfg, cf, rcfg and config() itself (consult round 7: only `cfg` was read)
    pat = r"""\b(?:cfg|cf|rcfg|config\(\))(?:\[["'](\w+)["']\]|\.get\(["'](\w+)["'])"""
    read = {a or b for a, b in re.findall(pat, src)}
    missing = sorted(k for k in read if k not in lq.DEFAULTS)
    check("d-5387f6 class: every key the code reads from its settings is in DEFAULTS", not missing, str(missing))
    check("d-5387f6 control: the scan finds the keys (20+), including one read only as config()[...]",
          len(read) >= 20 and "max_ttl_min" in read, f"{len(read)} keys")
    with open(os.path.join(lq.home(), "config.json"), "w") as fh:
        json.dump({"lane_mem_mb": -5}, fh)
    check("d-5387f6 a bad lane_mem_mb in config.json is refused, not used", lq.config().get("lane_mem_mb") == 2048,
          str(lq.config().get("lane_mem_mb")))


guard("d-5387f6 config block", t_config)


# ---------------------------------------------------------------- d-2f7f0e: awake time for hogs and orphan ages
def t_awake():
    cfg = dict(lq.config(), hog_cores=1, hog_mb=99999, hog_min=60, hog_gap_min=35)
    u = lambda: [{"key": "1:1", "name": "x.exe", "kind": "tool", "mem_mb": 10, "cores": 2.0, "cmd": "x"}]
    # samples every 15 awake minutes; between the 3rd and 4th the machine slept 5 h (wall)
    samples, t, a = [], 100000.0, 5000.0
    for i in range(8):
        samples.append({"t": t, "a": a, "units": u()})
        t += 900 + (5 * 3600 if i == 2 else 0)
        a += 900
    hogs = lq.find_hogs(samples, cfg)
    check("d-2f7f0e hogs: standby neither breaks a stretch nor adds hours to it (7 x 15 awake min = 1.75 h)",
          len(hogs) == 1 and hogs[0]["hours"] == 1.8, str([(h["hours"], h["now"]) for h in hogs]))
    aa = lq.awake_age
    check("d-2f7f0e awake_age: exact between clean ticks", aa(950, 1000, 500, [(0, 0), (900, 400), (960, 460)]) == 50)
    check("d-2f7f0e awake_age: standby after a tick is left out (2 h wall, 1 h of it asleep)",
          aa(1000, 8200, 4600, [(0, 0), (1000, 1000), (4600, 1000)]) == 3600)
    check("d-2f7f0e awake_age: with no clock history it is the wall age, capped by awake time since boot",
          aa(100, 1000, 500, [(0, 0)]) == 500 and aa(600, 1000, 900, [(0, 0)]) == 400)
    # a worker tree 5 h old in wall time, 30 min awake: not an orphan candidate at a 60 min minimum age
    now, aw = time.time(), lq.awake()  # classify reads the real awake clock: the pairs are built around it
    procs = [{"pid": 3999999, "ppid": 3999997, "name": "python.exe", "ctime": now - 5 * 3600, "cmd": "python x.py", "priv": 0}]
    clock = [(0.0, 0.0), (now - 5 * 3600 - 60, aw - 1860), (now - 600, aw - 600)]  # awake 31 min since it started
    rows = lq.classify(procs, now, 3600, {}, None, clock)
    check("d-2f7f0e orphans: a tree 5 h old with 30 min awake is not yet a candidate (awake age)", rows == [],
          str([(r["pid"], r["age_h"]) for r in rows]))
    rows2 = lq.classify(procs, now, 3600, {}, None, None)
    check("d-2f7f0e control: without a clock the same tree is a candidate (wall age)", len(rows2) == 1)


guard("d-2f7f0e awake block", t_awake)


# ---------------------------------------------------------------- d-997357: ownership tagged at birth
def t_tags():
    now = 50000.0
    # odd process numbers: Windows numbers processes in steps of 4, so none of these can be a real process
    ses = {"pid": 3000001, "ppid": 1, "name": "claude.exe", "ctime": now - 9000, "cmd": "claude", "priv": 0}
    late = {"pid": 3000003, "ppid": 1, "name": "claude.exe", "ctime": now - 100, "cmd": "claude", "priv": 0}
    w = {"pid": 3000005, "ppid": 2999999, "name": "python.exe", "ctime": now - 7200, "cmd": "python job.py", "priv": 0}
    env_of = lambda tag: (lambda pid: tag if pid == w["pid"] else {})
    own = lambda procs, env: {r["pid"]: (r["owner"], r.get("how")) for r in lq.classify(procs, now, 3600, {}, None, None, env)}
    check("d-997357 control: untagged, no marker, no folder -> unknown",
          own([ses, w], env_of({})).get(w["pid"], ("?",))[0] == "unknown")
    o1 = own([ses, w], env_of({"CLAUDE_PID": str(ses["pid"])}))
    check("d-997357 a tree tagged with a running session (started before it) is that session's", o1.get(w["pid"]) == ("session alive", "tag"), str(o1))
    o2 = own([ses, w], env_of({"CLAUDE_PID": "3000007"}))
    check("d-997357 a tree tagged with a session process that ended was left behind", o2.get(w["pid"]) == ("session gone", "tag"), str(o2))
    o3 = own([late, w], env_of({"CLAUDE_PID": str(late["pid"])}))
    check("d-997357 a reused process number (session started after the tree) is not the owner",
          o3.get(w["pid"]) == ("session gone", "tag"), str(o3))
    kid = {"pid": 3000009, "ppid": w["pid"], "name": "claude.exe", "ctime": now - 7000, "cmd": "claude -p x", "priv": 0}
    o4 = own([w, kid], env_of({"CLAUDE_PID": "3000007"}))
    check("d-997357 a tree holding claude.exe is never a stop candidate", o4.get(w["pid"], ("?",))[0] == "holds a session", str(o4))
    env = lq.proc_env(os.getpid())
    want = os.environ.get("CLAUDE_PID")
    check("d-997357 proc_env reads this process's own environment block" + ("" if want else " (no CLAUDE_PID here: LOADQ_HOME used)"),
          env.get("CLAUDE_PID") == want if want else lq.proc_env(os.getpid(), ("LOADQ_HOME",)).get("LOADQ_HOME") == lq.home(),
          str({k: v[:8] for k, v in env.items()}))


guard("d-997357 tag block", t_tags)


# ---------------------------------------------------------------- d-11a1f2: `who` keeps its own cost under budget
def t_who():
    fresh_home("j")
    real = lq.proc_ids

    extra = [0.03]

    def slow_ids():  # a busier machine: each look costs `extra` s CPU on top of the real one
        t0 = time.process_time()
        while time.process_time() - t0 < extra[0]:
            pass
        return real()
    lq.proc_ids = slow_ids
    try:
        # 60 ms: a heavily loaded machine (the real look alone measured 12-20 ms; QA under load hit 10.0% at 30 ms)
        for ms in (30, 60):
            extra[0] = ms / 1000
            so, sys.stdout = sys.stdout, io.StringIO()
            c0 = time.process_time()
            try:
                lq.main(["who", "--seconds", "5"])
            finally:
                cost = time.process_time() - c0
                sys.stdout = so
            check(f"d-11a1f2 who: with {ms} ms looks it still uses under 10% of one core (it slows its looks)",
                  cost / 5 < 0.10, f"{cost / 5 * 100:.1f}% of a core")
    finally:
        lq.proc_ids = real


guard("d-11a1f2 who block", t_who)


# ---------------------------------------------------------------- d-2fb4a6 + d-089c57 (unacked): two real queued runs
def t_runs():
    d = fresh_home("k")
    with open(os.path.join(d, "config.json"), "w") as fh:
        json.dump({"mem_floor_mb": 0, "commit_reserve_mb": 0, "poll_s": 0.2}, fh)
    c = lq.db()
    me, my_ct = os.getpid(), lq.proc_ctime(os.getpid())
    add_lease(c, "stale1", me, my_ct, state="run", t_start=time.time() - 100, ack=0, label="stale-probe")
    c.close()
    calls = []

    def fake_docker():
        calls.append(1)
        return {} if len(calls) == 1 else {"c0ffee000000aaaa": "probe-box"}
    had = hasattr(lq, "docker_running")
    lq.docker_running = fake_docker
    # patched before the FIRST run, so a stop made by a run that ended by itself is seen (consult round 7)
    stops = []
    lq.docker_stop = lambda ids: (stops.append(list(ids)), list(ids))[1]
    label = "docker-probe"
    cmd = [sys.executable, "-c", "pass", "docker run probe"]  # matches the container pattern; runs nothing in Docker
    c = lq.db()
    for i in range(3):  # three earlier runs measured only the docker client: 30 MB, no CPU
        c.execute("INSERT INTO history(id,grp,label,cpu,prio,wait_s,run_s,rc,t_end,peak_mb,cpu_s) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                  (f"h{i}", "g", label, 1, 1, 0, 60, 0, time.time() - 1000 + i, 30, 0.5))
    c.close()
    err = io.StringIO()
    with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
        rc = lq.main(["run", "--cpu", "1", "--label", label, "--"] + cmd)  # no --mem: the measured peak would decide
    tl = trace_lines(d)
    una = [e for e in tl if e["ev"] == "unacked" and e.get("lease") == "stale1"]
    check("d-089c57 an admitted request its client never picked up is traced when sent back (unacked)", len(una) == 1,
          f"{len(una)} unacked")
    enq = [e for e in tl if e["ev"] == "enq" and e.get("label") == label]
    want = lq.config()["default_mem_mb"]
    check("d-2fb4a6 a command that starts containers is charged the default, not its docker client's measured 30 MB",
          bool(enq) and enq[-1].get("mem") == want, f"charged {enq[-1].get('mem') if enq else None}, default {want}")
    left = [e for e in tl if e["ev"] == "docker_left"]
    check("d-2fb4a6 a container the run left running is named on stderr and traced",
          rc == 0 and had and "probe-box" in err.getvalue() and len(left) == 1, f"rc {rc}, docker asked {len(calls)}x, "
          + err.getvalue().strip()[-120:])
    check("d-2fb4a6 control: a run that ended by itself never stops containers (it only names them)",
          stops == [] and len(left) == 1, f"{stops} stop calls")
    # at the limit two containers are new: one Compose started from this run's folder, one from another folder
    # (another session's or the user's own). Only the first is stopped (consult round 7).
    mine_id, other_id = "c0ffee000000aaaa", "beef00000000bbbb"
    calls.clear()

    def fake_docker2():
        calls.append(1)
        return {} if len(calls) == 1 else {mine_id: "probe-box", other_id: "users-own-db"}
    lq.docker_running = fake_docker2
    asked = []
    lq.docker_workdirs = lambda ids: (asked.append(list(ids)),
                                      {mine_id: os.path.join(os.getcwd(), "sub"), other_id: r"D:\elsewherepp"})[1]
    err2 = io.StringIO()
    with contextlib.redirect_stderr(err2), contextlib.redirect_stdout(io.StringIO()):
        rc2 = lq.main(["run", "--cpu", "1", "--ttl-min", "0.05", "--label", "docker-limit-probe", "--",
                       sys.executable, "-c", "import time; time.sleep(30)", "docker run probe"])
    tl2 = trace_lines(d)
    st_ev = [e for e in tl2 if e["ev"] == "docker_stopped"]
    check("d-2fb4a6 at its time limit the run's own containers are stopped too (owner, 2026-11-27)",
          rc2 == 124 and stops == [[mine_id]] and len(st_ev) == 1 and st_ev[0].get("mine") == 1,
          f"rc {rc2}, docker stop {stops}, " + err2.getvalue().strip()[-100:])
    check("d-2fb4a6 control: a new container from another folder is left running and named with its stop command",
          other_id not in sum(stops, []) and "users-own-db" in err2.getvalue()
          and f"docker stop {other_id[:12]}" in err2.getvalue() and st_ev and st_ev[0].get("other") == ["users-own-db"],
          err2.getvalue().strip()[-200:])
    # control: when Docker cannot say which folder a container came from, nothing is stopped
    calls.clear(); stops.clear()
    lq.docker_workdirs = lambda ids: None
    with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
        rc3 = lq.main(["run", "--cpu", "1", "--ttl-min", "0.05", "--label", "docker-limit-probe2", "--",
                       sys.executable, "-c", "import time; time.sleep(30)", "docker run probe"])
    st3 = [e for e in trace_lines(d) if e["ev"] == "docker_stopped"]
    check("d-2fb4a6 control: unreadable container folders stop nothing (absence is not proof)",
          rc3 == 124 and stops == [] and len(st3) == 2 and st3[-1].get("workdirs_read") is False,
          f"rc {rc3}, stops {stops}, {st3[-1:] }")
    cmd2 = [sys.executable, "-c", "pass"]
    calls.clear()
    with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
        lq.main(["run", "--cpu", "1", "--"] + cmd2)
    check("d-2fb4a6 control: a command that starts no containers never asks Docker", calls == [], f"{len(calls)} calls")


guard("d-2fb4a6 run block", t_runs)


# ---------------------------------------------------------------- d-3914e5: scratch folders go on a pass only
def t_scratch():
    out = {}
    for code in (0, 1):
        r = subprocess.run([sys.executable, "-c", f"import sys; sys.path.insert(0, {here!r}); import scratch; "
                            f"d = scratch.mkdtemp('loadq-r7s-'); open(d + '/f', 'w').write('x'); print(d); sys.exit({code})"],
                           capture_output=True, text=True, timeout=60)
        dd = r.stdout.strip()
        out[code] = os.path.isdir(dd)
        if code == 1 and os.path.isdir(dd):
            import shutil
            shutil.rmtree(dd, ignore_errors=True)  # the kept folder of this probe only
    check("d-3914e5 a suite's scratch folder is removed when it passes", out[0] is False)
    check("d-3914e5 control: and kept when it fails", out[1] is True)
    # an exit(0) the suite caught (argparse --help inside it), then a crash: the folder is kept (consult round 7)
    r = subprocess.run([sys.executable, "-c", f"import sys; sys.path.insert(0, {here!r}); import scratch; "
                        f"d = scratch.mkdtemp('loadq-r7s-'); print(d, flush=True)\n"
                        f"try:\n    sys.exit(0)\nexcept SystemExit:\n    pass\nraise RuntimeError('crash')"],
                       capture_output=True, text=True, timeout=60)
    dd = r.stdout.strip()
    kept = bool(dd) and os.path.isdir(dd)
    check("d-3914e5 a crash after a caught exit(0) keeps the folder (not a pass)", kept, r.stderr.strip()[-120:])
    import shutil
    if kept:
        shutil.rmtree(dd, ignore_errors=True)
    # the self-test's own end, run (consult round 7: this was a read of the source text)
    import tempfile
    t1, t2 = tempfile.mkdtemp(prefix="loadq-r7e-"), tempfile.mkdtemp(prefix="loadq-r7e-")
    with contextlib.redirect_stdout(io.StringIO()):
        rc_fail, rc_pass = lq.selftest_end(t1, ["x"]), lq.selftest_end(t2, [])
    check("d-3914e5 the self-test removes its state folder after ALL PASS (run)", rc_pass == 0 and not os.path.exists(t2))
    check("d-3914e5 control: and keeps it after a failure", rc_fail == 1 and os.path.isdir(t1))
    shutil.rmtree(t1, ignore_errors=True)


guard("d-3914e5 scratch block", t_scratch)


# ---------------------------------------------------------------- d-f6f302: premise check (the ceiling is retired)
check("d-f6f302 premise: the 1.5x commit ceiling is retired (default 99, big slot chosen 2026-11-19)",
      lq.DEFAULTS.get("commit_ratio_ceiling") == 99, str(lq.DEFAULTS.get("commit_ratio_ceiling")))

os.environ["LOADQ_HOME"] = tmp
print(f"\n{n - len(fails)}/{n} pass")
sys.exit(1 if fails else 0)
