"""Lean regression checks: everything here runs inside this one Python process, in a throwaway LOADQ_HOME,
and starts NO other program (owner 2026-11-18: "these checks hogging the system is a real issue"). Checks
that must start real commands live in r3_checks.py and the self-test, which wait for a quiet machine.
Each check has a control, and each was watched failing on the previous commit.
Usage: python checks_pure.py PATH_TO_loadq.py      (prints its own CPU cost at the end)"""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__))); import scratch  # d-3914e5
import importlib.util, json, os, sys, threading, time

t_cpu0 = time.process_time()
path = os.path.abspath(sys.argv[1])
res = []


def check(name, ok, detail=""):
    res.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail else ""))


def fresh():
    d = scratch.mkdtemp(prefix="loadq-pure-")
    os.environ["LOADQ_HOME"] = d
    return d


fresh()
spec = importlib.util.spec_from_file_location("lq", path)
lq = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lq)

# --- consult r3 (Fable 5.2, Sol 6.2, 2026-11-18): wait race, NaN timeout, alarm after reboot / late tick
tmp6 = fresh()
seq = [{"state": "running", "runner_pid": 1, "runner_ctime": 1, "t_submit": time.time()},
       {"state": "done", "rc": 0, "run_s": 1, "wait_s": 0}]
real_tr, real_ta = lq.ticket_read, lq.ticket_alive
calls = {"n": 0}


def fake_read(t):
    calls["n"] += 1
    return seq[0] if calls["n"] == 1 else seq[1]


lq.ticket_read, lq.ticket_alive = fake_read, (lambda st: False)
try:
    rc_race = lq.main(["wait", "--timeout", "5", "x"])
finally:
    lq.ticket_read, lq.ticket_alive = real_tr, real_ta
check("wait: a run that finishes between reading its ticket and checking its runner is not 'lost'", rc_race == 0, f"rc {rc_race}")
lq.ticket_read, lq.ticket_alive = (lambda t: seq[0]), (lambda st: False)
try:
    rc_lost = lq.main(["wait", "--timeout", "5", "x"])
finally:
    lq.ticket_read, lq.ticket_alive = real_tr, real_ta
check("wait: control - a runner gone without finishing is still 'lost' (exit 4)", rc_lost == 4, f"rc {rc_lost}")
t0w = time.time()
lq.ticket_read, lq.ticket_alive = (lambda t: seq[0]), (lambda st: True)  # a live, running ticket
try:
    th = threading.Thread(target=lambda: calls.__setitem__("nan", lq.main(["wait", "--timeout", "nan", "x"])), daemon=True)
    th.start(); th.join(5)
finally:
    lq.ticket_read, lq.ticket_alive = real_tr, real_ta
check("wait: --timeout nan is refused, not an endless wait", calls.get("nan") == 2 and time.time() - t0w < 5,
      f"rc {calls.get('nan')} after {time.time() - t0w:.1f}s")
aw = lq.awake()
for name_, ws_, want in (("after a reboot (stored awake counter larger than now), a 3 h gap is still reported",
                          {"t": time.time() - 3 * 3600, "a": aw + 10 * 3600, "cpu": {}}, True),
                         ("a late tick (samples 90 awake min apart) is reported though the newest sample is fresh",
                          {"t": time.time() - 60, "a": aw - 60, "prev_gap": 90 * 60, "cpu": {}}, True),
                         ("control - samples 15 min apart, newest fresh: no alarm",
                          {"t": time.time() - 60, "a": aw - 60, "prev_gap": 15 * 60, "cpu": {}}, False)):
    with open(os.path.join(tmp6, "watch_state.json"), "w", encoding="utf-8") as fh:
        json.dump(ws_, fh)
    iss = " ".join(lq.doctor(fix=False)["issues"])
    check("alarm: " + name_, ("hog-watch" in iss) == want, iss[:150])

# --- trace (owner 2026-11-18: "we should be able to know everything about this queuing system")
import io


def tlines(d):
    try:
        with open(os.path.join(d, "trace.jsonl"), "rb") as fh:
            raw = fh.read().split(b"\n")
    except OSError:
        return [], 0
    good, bad = [], 0
    for ln in raw:
        if ln:
            try:
                good.append(json.loads(ln))
            except ValueError:
                bad += 1
    return good, bad


tt = fresh()
if hasattr(lq, "trace") and hasattr(lq, "read_trace"):
    def burst(i):
        for j in range(200):
            lq.trace("burst", th=i, j=j, pad="x" * 300)
    ths = [threading.Thread(target=burst, args=(i,)) for i in range(8)]
    [t.start() for t in ths]; [t.join() for t in ths]
    good, bad = tlines(tt)
    check("trace: 8 writers x 200 events at once - all 1,600 lines whole, none lost", len(good) == 1600 and bad == 0,
          f"{len(good)} whole, {bad} broken")
    with open(os.path.join(tt, "trace.jsonl"), "ab") as fh:
        fh.write(b'{"t": 1, "ev": "half\n')
    check("trace: control - a broken line IS detected by this check", tlines(tt)[1] == 1)
    real_cf = lq._k32t.CreateFileW

    def boom(*x):
        raise OSError("disk gone")
    lq._k32t.CreateFileW = boom
    try:
        rc_tf = lq.main(["wait", "--timeout", "nan", "x"])
    finally:
        lq._k32t.CreateFileW = real_cf
    check("trace: a trace that cannot be written changes nothing (wait still refuses NaN, exit 2)", rc_tf == 2, f"rc {rc_tf}")
    real_max = lq.TRACE_MAX_BYTES
    tr2 = fresh()
    lq.TRACE_MAX_BYTES = 5000
    try:
        for j in range(100):
            lq.trace("rot", j=j, pad="y" * 100)
    finally:
        lq.TRACE_MAX_BYTES = real_max
    arch = os.path.join(tr2, "trace-archive")
    n_arch = 0
    for f in (os.listdir(arch) if os.path.isdir(arch) else []):
        with open(os.path.join(arch, f), "rb") as fh:
            n_arch += sum(1 for ln in fh if ln.strip())
    check("trace: a full trace file moves to trace-archive/ (never deleted) and nothing is lost",
          os.path.isdir(arch) and n_arch + len(tlines(tr2)[0]) == 100, f"{n_arch} archived + {len(tlines(tr2)[0])} current")
else:
    check("trace: events are written", False, "no trace in this version")

# --- the admission rule says WHY, per request (consult r3: the ticket's reason was a gauge summary, not the decision)
# These checks exercise a configured 1.5x ratio ceiling (retired as the default 2026-11-19; config can restore it)
cfg = dict(lq.DEFAULTS, commit_ratio_ceiling=1.5)
T0 = time.time() - 60  # requests waited about a minute: not yet big-slot candidates


def W(i, mem=1024, cpu=1, t=0):
    return {"id": i, "cpu": cpu, "mem": mem, "prio": 1, "t_enq": T0 + t, "grp": "g" + i, "label": "L" + i}


def R(i, mem=1024, cpu=1):
    return {"id": i, "cpu": cpu, "mem": mem, "grp": "r", "t_start": time.time() - 100, "kind": "task"}


try:
    why = {}
    go = lq.decide([W("a", mem=3000, t=1), W("b", t=2)], [R("r1")], cfg, {"avail_mb": 9000, "commit_ratio": 1.9},
                   time.time(), why)
    # owner decision 2026-11-18 ("Yes, let small pass"): a big request held ONLY by the memory gauges no longer
    # holds the lane: 15 runs waited behind one 3.5 GB job at commit 1.93x while 8 of 10 CPU tokens were free
    check("decide: a big request held only by memory gets its reason; a small one behind it passes in the lane",
          go == ["b"] and "memory commit 1.9x" in why.get("a", "") and "too big for the lane" in why.get("a", "")
          and why.get("b") == "admitted: lane", json.dumps(why)[:220])
    why = {}
    # consult round 16 (2026-12-17): a request held by CPU tokens gets a reserved start time instead of holding
    # the whole line; a later run starts only if it fits beside it then (here: r1 ends, 6 tokens are left over)
    go = lq.decide([W("a", cpu=4, t=1), W("b", t=2)], [R("r1", cpu=8)], cfg, {"avail_mb": 20000, "commit_ratio": 1.0},
                   time.time(), why)
    check("decide: a request held by CPU tokens gets a reservation; a run that fits beside it still starts",
          go == ["b"] and "reserved: starts within ~" in why.get("a", ""), json.dumps(why)[:220])
    why = {}
    r_short = dict(R("r2", cpu=2), ttl_s=600)  # ends in ~8 min; then a fits exactly, with nothing left over
    go = lq.decide([W("a", cpu=6, t=1), W("b", t=2)], [R("r1", cpu=4), r_short], cfg,
                   {"avail_mb": 20000, "commit_ratio": 1.0}, time.time(), why)
    check("decide: control - a run that would take the reserved request's tokens waits (big jobs are not starved)",
          go == [] and why.get("b", "").startswith("behind a"), json.dumps(why)[:220])
    why = {}
    go = lq.decide([W("big", mem=7000, t=1), W("mid", mem=2500, t=2)], [R("r1")], cfg,
                   {"avail_mb": 9000, "commit_ratio": 1.0}, time.time(), why)
    check("decide: control - a medium request (too big for the lane) does not pass a memory-held big one",
          go == [] and "RAM free" in why.get("big", "") and why.get("mid", "").startswith("behind big"), json.dumps(why)[:220])
    why = {}
    go = lq.decide([W("a", mem=3000, t=1), W("b", t=2)], [R("r1"), R("r2")], cfg, {"avail_mb": 9000, "commit_ratio": 1.9},
                   time.time(), why)
    check("decide: control - with both lane places taken, the small one waits behind the big one",
          go == [] and why.get("b", "").startswith("behind a"), json.dumps(why)[:220])
    why = {}
    go = lq.decide([W("a", t=1)], [R("r1")], cfg, {"avail_mb": 1000, "commit_ratio": 1.9}, time.time(), why)
    check("decide: control - a small task in the lane starts despite the gauges, and says so",
          go == ["a"] and why.get("a") == "admitted: lane", json.dumps(why))
    why = {}
    go = lq.decide([W("a", cpu=4, t=1)], [R("r1", cpu=8)], cfg, {"avail_mb": 20000, "commit_ratio": 1.0}, time.time(), why)
    check("decide: CPU tokens named when they are the reason", go == [] and "CPU tokens 8+4 > 10" in why.get("a", ""), json.dumps(why))
except TypeError as e:
    check("decide: a held request gets the rule that held it", False, f"no reasons: {e}")

# --- a queued request's trace: enqueue -> the reason it waits -> gives up; no program is started
tq = fresh()
c = lq.db()
c.execute("INSERT INTO lease(id,pid,ctime,grp,parent,cpu,mem,prio,label,state,t_enq,t_start,kind,ver) VALUES"
          "('holder',?,?,'z',NULL,1,1024,1,'holder','run',?,?,'task',?)",
          (os.getpid(), lq.proc_ctime(os.getpid()), time.time(), time.time(), lq.PROTO))
with open(os.path.join(lq.home(), "config.json"), "w", encoding="utf-8") as fh:
    json.dump({"commit_ratio_ceiling": 1.5}, fh)
real_p = lq.pressure
lq.pressure = lambda: {"avail_mb": 9000, "commit_ratio": 1.9}
try:
    rc_q = lq.main(["run", "--max-wait", "1.5", "--mem", "3000", "--label", "probe", "--", "no-such-program-xyz"])
finally:
    lq.pressure = real_p
ev = tlines(tq)[0]
kinds = [e["ev"] for e in ev]
wt_ = [e for e in ev if e["ev"] == "waiting"]
check("trace: a held request shows call -> enq -> waiting (the real reason) -> giveup",
      rc_q == 75 and kinds[:2] == ["call", "enq"] and bool(wt_) and "memory commit 1.9x" in wt_[0].get("why", "")
      and "giveup" in kinds, f"rc {rc_q} {kinds[:6]} {wt_[0].get('why') if wt_ else ''}")
check("trace: the reason is written once per change, not once a second", len(wt_) == 1, f"{len(wt_)} waiting events: " + " | ".join(str(e.get("why")) for e in wt_))
c.execute("DELETE FROM lease")
real_popen = lq.subprocess.Popen


def no_start(*x, **k):
    raise FileNotFoundError("no-such-program-xyz")


lq.subprocess.Popen = no_start
try:
    rc_s = lq.main(["run", "--label", "probe2", "--", "no-such-program-xyz"])
finally:
    lq.subprocess.Popen = real_popen
ev2 = tlines(tq)[0]
adm = [e for e in ev2 if e["ev"] == "admit"]
k2 = [e["ev"] for e in ev2]
check("trace: an admitted request shows admit (its path and the gauges) -> start -> notfound -> end",
      rc_s == 127 and bool(adm) and adm[-1].get("path") == "admitted: progress" and "commit" in adm[-1]
      and all(k in k2 for k in ("start", "notfound", "end")), f"rc {rc_s} {k2[-6:]}")
endev = [e for e in ev2 if e["ev"] == "end"]
check("trace: the end event carries exit code and run time", bool(endev) and endev[-1].get("rc") == 127 and "run_s" in endev[-1],
      json.dumps(endev[-1:])[:200])

# --- wait calls are traced, and a polling loop is found
tw = fresh()
lq.ticket_read, lq.ticket_alive = (lambda t: seq[1]), (lambda st: True)
so = sys.stdout
try:
    sys.stdout = io.StringIO()
    for _ in range(3):
        lq.main(["wait", "--timeout", "1", "T1"])
finally:
    sys.stdout = so
    lq.ticket_read, lq.ticket_alive = real_tr, real_ta
evw = tlines(tw)[0]
check("trace: every wait call and its result are traced", sum(e["ev"] == "wait" for e in evw) == 3
      and sum(e["ev"] == "waited" for e in evw) == 3, f"{[e['ev'] for e in evw]}")
fs = getattr(lq, "find_spins", None)
now = time.time()
if fs:
    loop = [{"t": now - 300 + i, "ev": "wait", "ticket": "S", "ses": "abc"} for i in range(25)]
    calm = [{"t": now - 300 + i * 100, "ev": "wait", "ticket": "C", "ses": "abc"} for i in range(4)]
    after = [{"t": now - 200 + i, "ev": e_, "ticket": "D", "rc": 124} for i in range(4) for e_ in ("wait", "waited")]
    sp = {x["ticket"] for x in fs(loop + calm + after, now)}
    check("spin: 25 waits on one ticket in 10 min is a polling loop; asking 4x after the result is one too",
          sp == {"S", "D"}, str(sp))
    check("spin: control - 4 waits in 10 min is not", "C" not in sp)
    for e in loop:
        lq.trace("wait", ticket=e["ticket"])
    iss = " ".join(lq.doctor(fix=False)["issues"])
    check("spin: the self-check reports a polling loop", "polling loop: ticket S" in iss, iss[:160])
else:
    check("spin: polling loops are found", False, "no find_spins")

# --- a loop around `wait` on a finished ticket is slowed down, the answer unchanged
tb = fresh()
held = []
real_sleep = time.sleep
lq.ticket_read, lq.ticket_alive = (lambda t: seq[1]), (lambda st: True)
so = sys.stdout
try:
    sys.stdout = io.StringIO()
    time.sleep = lambda s_: held.append(s_)
    rcs = [lq.main(["wait", "--timeout", "300", "TB"]) for _ in range(3)]
    n_before = len([h for h in held if h >= 59])
    rcs.append(lq.main(["wait", "--timeout", "300", "TB"]))
finally:
    time.sleep = real_sleep
    sys.stdout = so
    lq.ticket_read, lq.ticket_alive = real_tr, real_ta
check("backoff: control - the first 3 answers for a finished ticket come at once", n_before == 0, f"held {held[:3]}")
check("backoff: the 4th within 10 min is held 60 s, and still gives the command's exit code",
      len([h for h in held if h >= 59]) == 1 and rcs == [0, 0, 0, 0], f"held {held} rcs {rcs}")

# --- leftover-process check: the transcript walk (~2.8 s CPU) happens only when a tree needs it, same verdicts
U = "0123abcd-0000-4000-8000-00000000abcd"
T = f"tail -f C:/Users/x/AppData/Local/Temp/claude/1a4ad3/{U}/tasks/b1.output"
P = lambda pid, ppid, name, ct, cmd="": {"pid": pid, "ppid": ppid, "name": name, "ctime": ct, "cmd": cmd, "priv": 2**20}
tbl = [P(10, 1, "explorer.exe", 0), P(20, 999, "tail.exe", 100, T), P(30, 998, "python.exe", 100, "python -m http.server")]
walks = []


def lazy(v):
    def f():
        walks.append(1)
        return v
    return f


for label_, val in (("idle 3 h", {U: 10000 - 3 * 3600}), ("wrote 10 min ago", {U: 10000 - 600})):
    d1 = {r["pid"]: r["owner"] for r in lq.classify(tbl, 10000, 3600, val)}
    d2 = {r["pid"]: r["owner"] for r in lq.classify(tbl, 10000, 3600, lazy(val))}
    check(f"orphans: a transcript-times function gives the same verdicts as the dict (session {label_})", d1 == d2, f"{d1} vs {d2}")
live_tbl = tbl + [P(5, 1, "claude.exe", 50, f"claude --resume={U}")]
walks.clear()
lq.classify(live_tbl, 10000, 3600, lazy({}))
check("orphans: no transcript walk when the tree's session is running", walks == [], f"{len(walks)} walks")
walks.clear()
lq.classify(tbl, 10000, 3600, lazy({U: 0}))
check("orphans: control - the walk happens when the session is not running", len(walks) == 1, f"{len(walks)} walks")

# --- hook: advice is traced (one line per advice, nothing for the thousands of light calls)
th_ = fresh()
real_stdin = sys.stdin
try:
    for cmd_ in ("pytest -q tests", "git status"):
        sys.stdin = io.StringIO(json.dumps({"tool_name": "Bash", "session_id": "s1", "tool_input": {"command": cmd_}}))
        so, sys.stdout = sys.stdout, io.StringIO()
        try:
            lq.main(["hook", "pre-tool"])
        finally:
            sys.stdout = so
finally:
    sys.stdin = real_stdin
eh = tlines(th_)[0]
check("hook: advice is traced once; a light command leaves no trace line",
      [e["ev"] for e in eh] == ["advise"] and "pytest" in eh[0].get("core", ""), str([e["ev"] for e in eh]))

# --- a message's count and its list never disagree (doctor said "4 tickets" and named 3, QA 2026-12-17)
if hasattr(lq, "listed"):
    four = lq.listed(["a", "b", "c", "d"], 3)
    check("listed: a cut list says how many more it left out", four == "a, b, c, and 1 more", four)
    check("listed: control - a list within the limit is named whole", lq.listed(["a", "b"], 3) == "a, b")
else:
    check("listed: a cut list says how many more it left out", False, "no listed()")

# --- who: names who starts programs, and costs little
if hasattr(lq, "cmd_who"):
    so, sys.stdout = sys.stdout, io.StringIO()
    try:
        c0 = time.process_time()
        rc_who = lq.main(["who", "--seconds", "5"])
        cost = time.process_time() - c0
        txt = sys.stdout.getvalue()
    finally:
        sys.stdout = so
    check("who: reports starts per minute by starter and its own cost, under 10% of one core",
          rc_who == 0 and "per minute" in txt and "this look used" in txt and cost / 5 < 0.10,
          f"cost {cost / 5 * 100:.1f}% of a core; " + (txt.splitlines()[0][:80] if txt else ""))
else:
    check("who: exists", False)

n = len(res)
print(f"\n{sum(res)}/{n} pass  (this check run used {time.process_time() - t_cpu0:.2f} s CPU, no programs started)")
sys.exit(0 if all(res) else 1)
