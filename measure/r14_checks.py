"""Idle runs give their CPU tokens back (owner 2026-12-10, "Yes, after 10 min", d-47aa6c). Mechanism of the class:
a run keeps queue capacity it is not using, because its booking is fixed at admission and only width>1 runs were ever
re-measured - 8 idle width-1 runs held 8 of 10 tokens for ~55 min while ~25 requests waited (2026-12-10). Members, one
check each with a control:
  the rule (idle_charge): released only after the idle stretch is noted; a still-idle run stays released; it takes
  tokens back on any CPU use (its measured use if live-charged, else what it held); a run with no tokens (a service)
  gives nothing; admission counts a released run as 0; end to end: a width-1 run and a live-charged width-2 run both
  give their tokens back, a request needing them all starts while both still run, the status shows them, the width-1
  run takes its token back when it uses CPU again, and the one still idle stays released.

Usage: python measure/r14_checks.py [path to loadq.py]   (default: src/loadq.py)   ~2.5 min, starts small Python runs.
"""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__))); import scratch  # d-3914e5
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import time

here = os.path.dirname(os.path.abspath(__file__))
repo = os.path.dirname(here)
path = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else os.path.join(repo, "src", "loadq.py"))
for v in ("LOADQ_LEASE", "LOADQ_GROUP", "LOADQ_WIDTH"):  # LOADQ_PRESENT_SIM stays "off" (scratch)
    os.environ.pop(v, None)
HOME = scratch.mkdtemp("loadq-r14-")
os.environ["LOADQ_HOME"] = HOME
os.environ["LOADQ_RUN_IDLE_S"] = "5"  # idle after 5 s instead of 10 min, so the first CPU sample (~30 s) notes it
with open(os.path.join(HOME, "config.json"), "w") as fh:
    json.dump({"cpu_tokens": 3, "mem_floor_mb": 0, "commit_ratio_ceiling": 99, "poll_s": 0.2, "default_mem_mb": 1,
               "commit_reserve_mb": 0}, fh)
spec = importlib.util.spec_from_file_location("lq", path)
lq = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lq)
PY = sys.executable
NOWIN = 0x08000000 if os.name == "nt" else 0

fails, n = [], 0


def check(name, cond, detail=""):
    global n
    n += 1
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail else ""), flush=True)
    if not cond:
        fails.append(name)


def guard(name, fn):
    """A block that raises (a function the old code lacks) is a FAIL, never a crash of the suite."""
    try:
        fn()
    except Exception as e:
        check(name, False, f"raised {type(e).__name__}: {str(e)[:200]}")


def lqrun(args, timeout=60):
    return subprocess.run([PY, path] + args, capture_output=True, text=True, creationflags=NOWIN, timeout=timeout)


def leases():
    c = sqlite3.connect(os.path.join(HOME, "state.db"), timeout=10)
    try:
        return {r[0]: dict(id=r[1], cpu=r[2], state=r[3]) for r in
                c.execute("SELECT label, id, cpu, state FROM lease WHERE label LIKE 'r14-%'")}
    finally:
        c.close()


# ---------------------------------------------------------------- the rule
def t_rule():
    f = lq.idle_charge
    check("rule: an idle run whose stretch is noted gives its tokens back", f(2, None, True, 0.0, 4, True) == (0, 2))
    check("control - rule: not before the stretch is noted (under RUN_IDLE_S)", f(2, None, False, 0.0, 4, True) == (2, None))
    check("rule: a released run still idle stays released", f(0, 2, True, 0.0, 4, True) == (0, 2))
    check("rule: a live-charged run that wakes takes its measured use (1.6 cores + 25% -> 2)",
          f(0, 3, False, 1.6, 4, True) == (2, None), str(f(0, 3, False, 1.6, 4, True)))
    check("rule: a width-1 (not live) run that wakes takes back what it held", f(0, 1, False, 0.5, 1, False) == (1, None))
    check("rule: waking needs only IDLE_CORES of use", f(0, 1, False, lq.IDLE_CORES, 1, False) == (1, None))
    check("control - rule: a run with no tokens (a service) has nothing to give back", f(0, None, True, 0.0, 1, False) == (0, None))
    cfg = dict(lq.DEFAULTS, cpu_tokens=3, mem_floor_mb=0, commit_ratio_ceiling=99, commit_reserve_mb=0)
    now = time.time()
    pres = {"avail_mb": 10**6, "commit_ratio": 1.0, "headroom_mb": 10**6, "presenting": None}
    run = lambda cpu: dict(id="r", cpu=cpu, mem=1, grp="g", t_start=now - 100, kind="task", prio=0, t_enq=now - 200)
    w = dict(id="w", cpu=3, mem=1, grp="h", prio=0, t_enq=now, kind="task", label="x")
    check("admission: a released run (0 tokens) leaves the budget free", lq.decide([w], [run(0)], cfg, pres, now) == ["w"])
    check("control - admission: the same run holding 1 token holds the request", lq.decide([w], [run(1)], cfg, pres, now) == [])


# ---------------------------------------------------------------- end to end
def t_live():
    burn = ("import time;time.sleep(50);t=time.time();[0 for _ in iter(lambda: time.time()-t<40, False)];"
            "time.sleep(40)")
    subs = {}
    for name, cmd, extra in (("w1", burn, ["--cpu", "1"]), ("w2", "import time;time.sleep(150)", ["--cpu", "2"]),
                             ("big", "import time;time.sleep(5)", ["--cpu", "3"])):
        r = lqrun(["submit", "--new", "--label", f"r14-{name}"] + extra + ["--", PY, "-c", cmd])
        subs[name] = r.stdout.split()[0] if r.stdout.strip() else None
        if name == "w2":
            time.sleep(2)  # both small runs hold their tokens before the big request asks
    st = lambda k: (lq.ticket_read(subs[k]) or {}).get("state")
    deadline = time.time() + 20
    while time.time() < deadline and not (st("w1") == "running" and st("w2") == "running"):
        time.sleep(0.5)
    time.sleep(2)
    check("set-up: the two small runs run (3 of 3 tokens), the request for 3 waits",
          (st("w1"), st("w2"), st("big")) == ("running", "running", "queued"),
          f"{st('w1')} {st('w2')} {st('big')} {leases()}")
    deadline = time.time() + 70
    while time.time() < deadline and st("big") == "queued":
        time.sleep(0.5)
    ls = leases()
    check("live: the request needing all 3 tokens starts while both idle runs still run",
          st("big") in ("running", "done") and st("w1") == "running" and st("w2") == "running",
          f"big {st('big')} w1 {st('w1')} w2 {st('w2')} {ls}")
    check("live: both idle runs hold 0 tokens (width-1 and live-charged width-2)",
          ls.get("r14-w1", {}).get("cpu") == 0 and ls.get("r14-w2", {}).get("cpu") == 0, str(ls))
    out = lqrun(["status", "--fast"]).stdout
    check("status: an idle run that gave its tokens back is shown as run-idle",
          sum(1 for l in out.splitlines() if l.startswith("run-idle") and "r14-w" in l) == 2, out[-600:])
    ids = {k: v["id"] for k, v in ls.items()}
    rel = [e for e in lq.read_trace(time.time() - 600, max_bytes=None) if e.get("ev") == "idle_release"]
    check("trace: each release is traced with what it gave back",
          {(e.get("lease"), e.get("old")) for e in rel} >= {(ids.get("r14-w1"), 1), (ids.get("r14-w2"), 2)}, str(rel)[:300])
    deadline = time.time() + 90
    while time.time() < deadline and leases().get("r14-w1", {}).get("cpu") != 1:
        time.sleep(1)
    ls = leases()
    check("live: the width-1 run takes its token back when it uses CPU again (no queueing)",
          ls.get("r14-w1", {}).get("cpu") == 1 and st("w1") == "running", str(ls))
    wake = [e for e in lq.read_trace(time.time() - 600, max_bytes=None) if e.get("ev") == "idle_wake"
            and e.get("lease") == ids.get("r14-w1")]
    check("trace: the wake is traced", len(wake) >= 1, str(wake)[:200])
    check("control - live: the run still idle stays released", ls.get("r14-w2", {}).get("cpu") == 0, str(ls))
    for t in subs.values():
        if t:
            lqrun(["cancel", t])


guard("rule", t_rule)
guard("live", t_live)
print(f"\n{n - len(fails)}/{n} passed" + (f"; FAILED: {fails}" if fails else ""))
sys.exit(1 if fails else 0)
