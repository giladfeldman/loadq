"""Quick lane (d-8e9bcc, 2026-12-04): a short, small run declared --quick may start while the memory gauges or a
full lane hold the line. Mechanism of the class: a request that would finish in seconds was held for the whole
time the queue was closed to it - by the free-RAM floor, by a full lane, or behind a request held by memory -
because nothing let a known-short job through (2-3 Dec 2026: a 15 s R run waited 68 min and a second one over
20 min; 316 of 858 runs of <= 60 s and <= 300 MB in the history waited over 10 min, and label history predicted
only 7 of those 316, so the lane must be declared, not guessed).

One check per member of the class (each closed gate, each path a quick request can meet) and a control for each
place the rule must NOT loosen: CPU tokens, the one quick place, the quick RAM floor, a non-quick request, a quick
request above the size limit. Watched FAILING on the code before the lane (tmp/r11-frozen/loadq.py).

Usage: python measure/r11_checks.py [path to loadq.py]   (default: src/loadq.py)
Pure checks of decide() plus four short queued runs in temporary LOADQ_HOMEs (~20 s).
"""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__))); import scratch  # d-3914e5
import importlib.util
import json
import os
import subprocess
import sys
import time

here = os.path.dirname(os.path.abspath(__file__))
repo = os.path.dirname(here)
path = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else os.path.join(repo, "src", "loadq.py"))
for v in ("LOADQ_LEASE", "LOADQ_GROUP"):
    os.environ.pop(v, None)
os.environ["LOADQ_HOME"] = scratch.mkdtemp("loadq-r11-")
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
    """A block that raises (a key or function the old code lacks) is a FAIL, never a crash of the suite."""
    try:
        fn()
    except Exception as e:
        check(name, False, f"raised {type(e).__name__}: {str(e)[:200]}")


now = time.time()
cfg = dict(lq.DEFAULTS)
QMEM = cfg.get("quick_mem_mb", 512)


def W(i, mem=300, cpu=1, quick=True, waited_min=1.0, prio=0):
    return {"id": i, "cpu": cpu, "mem": mem, "prio": prio, "t_enq": now - waited_min * 60, "grp": "g" + i,
            "label": "L" + i, "kind": "quick" if quick else "task"}


def R(i, mem=300, cpu=1, kind="task", ran_s=600):
    return {"id": i, "cpu": cpu, "mem": mem, "grp": "r" + i, "t_start": now - ran_s, "kind": kind, "label": "R" + i}


# The 2 Dec situation: two small tasks hold both lane places, RAM free under the 3 GB floor.
LOW = {"avail_mb": 2000, "commit_ratio": 2.2, "headroom_mb": 13000}
lane_full = [R("a"), R("b")]


def decide(waiting, running, pres=LOW, c=None):
    why = {}
    go = lq.decide(waiting, running, c or cfg, pres, now, why)
    return go, why


def t_pure():
    # member 1: lane full, the request itself held by the RAM floor (full path)
    go, why = decide([W("q")], lane_full)
    check("lane full + RAM under the floor: a --quick request starts (quick path)",
          go == ["q"] and "quick" in why.get("q", ""), f"{go} {why}")
    # control for member 1: the same request without --quick still waits (the rule is not loosened for all)
    go, why = decide([W("t", quick=False)], lane_full)
    check("control: the same small request without --quick still waits", go == [], f"{go} {why}")
    # member 2: behind a big request held by memory, lane full
    big = W("big", mem=6000, quick=False, waited_min=5)
    go, why = decide([big, W("q", waited_min=1)], lane_full)
    check("behind a request held by memory, lane full: a --quick request passes it", go == ["q"], f"{go} {why}")
    check("...and the request held by memory keeps its place (not admitted, says why)",
          "big" not in go and why.get("big"), str(why.get("big"))[:120])
    # member 3: big slot draining (lane shrinks to 1)
    old_big = W("old", mem=6000, quick=False, waited_min=70)
    go, why = decide([old_big, W("q")], [R("a")], pres={"avail_mb": 1500, "commit_ratio": 2.2, "headroom_mb": 13000})
    check("big slot draining (lane 1, taken): a --quick request still starts", "q" in go and "old" not in go,
          f"{go} {why}")
    check("...and the draining big request keeps its place and says why", "big slot" in why.get("old", ""),
          str(why.get("old"))[:120])
    # member 4: a quick request first in line, enough RAM for the full rule: admitted by the full path (no quick
    # place used), so the quick place stays free
    go, why = decide([W("q")], lane_full, pres={"avail_mb": 9000, "commit_ratio": 1.0, "headroom_mb": 20000})
    check("RAM fine, lane full: a --quick request goes by the full path (quick place kept free)",
          go == ["q"] and "quick" not in why.get("q", ""), f"{go} {why}")
    # control: CPU tokens full - strict order, no quick start
    tok = cfg["cpu_tokens"]
    go, why = decide([W("q")], [R("a", cpu=tok)])
    check("control: CPU tokens full - a --quick request waits (tokens keep strict order)", go == [], f"{go} {why}")
    # control: the one quick place is taken
    go, why = decide([W("q")], lane_full + [R("q0", kind="quick", ran_s=20)])
    check("control: one quick run already running - a second --quick request waits",
          go == [] and "quick place" in why.get("q", ""), f"{go} {why}")
    # control: two quick requests, one place: only one starts in a round
    go, why = decide([W("q1", waited_min=2), W("q2", waited_min=1)], lane_full)
    check("control: two --quick requests and one quick place - only the first starts", go == ["q1"], f"{go} {why}")
    # control: RAM under the quick floor
    floor = cfg.get("quick_floor_mb", 1024)
    go, why = decide([W("q")], lane_full, pres={"avail_mb": floor + 100, "commit_ratio": 2.2, "headroom_mb": 13000})
    check(f"control: RAM free - asked < quick floor ({floor} MB) - a --quick request waits",
          go == [] and "quick floor" in why.get("q", ""), f"{go} {why}")
    # control: memory promised to a just-started run counts against the quick floor
    go, why = decide([W("q")], [R("a"), R("b", mem=900, ran_s=5)], pres={"avail_mb": floor + 900, "commit_ratio": 2.2,
                                                                         "headroom_mb": 13000})
    check("control: memory promised to a run started seconds ago counts against the quick floor",
          go == [] and "quick floor" in why.get("q", ""), f"{go} {why}")
    # control (consult round 11 F3): commit headroom under the quick floor holds a quick request too
    go, why = decide([W("q")], lane_full, pres={"avail_mb": 2000, "commit_ratio": 2.2, "headroom_mb": floor + 100})
    check("control: commit headroom - asked < quick floor - a --quick request waits",
          go == [] and "commit headroom" in why.get("q", "") and "quick floor" in why.get("q", ""), f"{go} {why}")
    # consult round 11 F1: the quick place taken, a lane place free - the quick request takes the lane place
    go, why = decide([W("q")], [R("a"), R("q0", kind="quick", ran_s=20)])
    check("quick place taken, a lane place free: a --quick request starts by the lane path",
          go == ["q"] and why.get("q", "").startswith("admitted: lane"), f"{go} {why}")
    # control: a quick row above the size limit is not quick in decide() either (a row an older client wrote)
    go, why = decide([W("q", mem=QMEM + 1)], lane_full)
    check(f"control: a quick row above quick_mem_mb ({QMEM} MB) is not let through", go == [], f"{go} {why}")
    # member 5: a running quick run does not take a lane place from small queued work
    go, why = decide([W("t", quick=False)], [R("a"), R("q0", kind="quick", ran_s=20)])
    check("a running quick run holds no lane place: a small task still gets the second lane place",
          go == ["t"], f"{go} {why}")
    # member 6: the setting is real - quick_slots 2 lets two start
    c2 = dict(cfg, quick_slots=2)
    go, why = decide([W("q1", waited_min=2), W("q2", waited_min=1)], lane_full, c=c2)
    check("quick_slots 2 lets two --quick requests start", go == ["q1", "q2"], f"{go} {why}")


def t_kind():
    # consult round 11 F1: the kind a started request runs under decides which place it holds
    ak = lq.admitted_kind
    check("admitted kind: quick by the quick path stays quick (holds the quick place)",
          ak("quick", "admitted: quick (300 MB, quick place 1 of 1)") == "quick")
    check("admitted kind: quick by the lane / full / progress path becomes task (holds a lane place)",
          [ak("quick", p_) for p_ in ("admitted: lane", "admitted: full (lane full)", "admitted: progress", None)]
          == ["task"] * 4)
    check("admitted kind: task and service are unchanged", (ak("task", "admitted: quick"), ak("service", "admitted: lane"))
          == ("task", "service"))


def t_config():
    for k, v in (("quick_mem_mb", 512), ("quick_ttl_min", 5), ("quick_floor_mb", 1024), ("quick_slots", 1)):
        check(f"default {k} = {v}", lq.DEFAULTS.get(k) == v, str(lq.DEFAULTS.get(k)))
    check("quick settings are positive-only (0 / null cannot switch the limits off)",
          {"quick_mem_mb", "quick_ttl_min", "quick_floor_mb", "quick_slots"} <= lq.POSITIVE_KEYS)
    check("submit passes --quick to the runner (and a quick resubmit is new work)", "quick" in lq.RUN_OPTS)


def fresh_home(tag, conf=None):
    d = scratch.mkdtemp(f"loadq-r11{tag}-")
    os.environ["LOADQ_HOME"] = d
    with open(os.path.join(d, "config.json"), "w") as fh:
        json.dump(dict({"mem_floor_mb": 0, "commit_ratio_ceiling": 99, "poll_s": 0.2}, **(conf or {})), fh)
    return d


def run(args, d, timeout=60):
    return subprocess.run([PY, path, "run"] + args, env=dict(os.environ, LOADQ_HOME=d), capture_output=True,
                          text=True, timeout=timeout, creationflags=NOWIN)


def enq(d):
    p = os.path.join(d, "trace.jsonl")
    if not os.path.exists(p):
        return []
    with open(p, encoding="utf-8") as fh:
        return [e for e in map(json.loads, fh) if e.get("ev") == "enq"]


def t_runs():
    d = fresh_home("a")
    r = run(["--quick", "--", PY, "-c", "pass"], d)
    e = (enq(d) or [{}])[-1]
    check("run --quick: queued as quick, charged quick_mem_mb (not the 1024 MB default), limit quick_ttl_min",
          r.returncode == 0 and e.get("quick") is True and e.get("mem") == QMEM and e.get("ttl") == 5,
          f"rc {r.returncode} {r.stderr.strip()[:120]} enq {e}")
    d = fresh_home("b")
    r = run(["--quick", "--mem", str(QMEM + 500), "--", PY, "-c", "pass"], d)
    e = (enq(d) or [{}])[-1]
    check("run --quick --mem above quick_mem_mb: runs as an ordinary task and says why",
          r.returncode == 0 and not e.get("quick") and "--quick ignored" in r.stderr,
          f"rc {r.returncode} {r.stderr.strip()[:160]} enq {e}")
    d = fresh_home("c")
    r = run(["--quick", "--service", "--", PY, "-c", "pass"], d)
    check("run --quick --service is a usage error (exit 2)", r.returncode == 2, f"rc {r.returncode} {r.stderr[:120]}")
    # history: the same command peaked above the limit before -> not quick
    d = fresh_home("d")
    lab = "r11-hist"
    c = lq.db()
    # same command in the same folder (ckey, d-168aea): an explicit --label alone no longer matches history
    ck = getattr(lq, "cmd_key", None)
    ck = ck(type("A", (), {"command": [PY, "-c", "pass"]})) if ck else None
    c.execute("INSERT INTO history(id,grp,label,cpu,prio,wait_s,run_s,rc,t_end,peak_mb,ckey) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
              ("h1", "g", lab, 1, 1, 0, 5, 0, time.time(), QMEM + 300, ck))
    c.commit()
    c.close()
    r = run(["--quick", "--label", lab, "--", PY, "-c", "pass"], d)
    e = (enq(d) or [{}])[-1]
    check("run --quick whose own history peaked above quick_mem_mb: not quick (measured memory only raises)",
          r.returncode == 0 and not e.get("quick") and e.get("mem") == QMEM + 300, f"enq {e} {r.stderr[:160]}")
    # the declaration is enforced: a --quick run past quick_ttl_min is stopped
    d = fresh_home("e", {"quick_ttl_min": 0.05})
    t0 = time.time()
    r = run(["--quick", "--", PY, "-c", "import time; time.sleep(60)"], d, timeout=90)
    check("a --quick run past quick_ttl_min is stopped (exit 124) and told to run without --quick",
          r.returncode == 124 and "--quick" in r.stderr and time.time() - t0 < 45,
          f"rc {r.returncode} {round(time.time() - t0)}s {r.stderr.strip()[-200:]}")
    # the daily report counts the lane: asked for, used, stopped (an admission by the quick path written as the
    # live queue writes it, since a live one needs outside memory pressure)
    os.environ["LOADQ_HOME"] = d  # the report reads this run's home, whatever ran before
    lq.trace("admit", lease="x", path="admitted: quick (300 MB, quick place 1 of 1)")
    lq.trace("admit", lease="y", path="admitted: lane")
    rp = subprocess.run([PY, path, "report", "--no-canary"], env=dict(os.environ, LOADQ_HOME=d), capture_output=True,
                        text=True, timeout=120, creationflags=NOWIN)
    line = next((ln for ln in rp.stdout.splitlines() if "Quick lane" in ln), "")
    check("daily report: quick lane line counts 1 queued, 1 started by the quick path, 1 stopped at its limit",
          "1 queued as quick" in line and "1 started by the quick path" in line and "1 stopped" in line,
          line or rp.stdout[-200:] + rp.stderr[-200:])
    # consult round 11 F2: a --quick run is capped at lane_mem_mb, so a wrong declaration cannot take gigabytes
    d = fresh_home("g")
    r = run(["--quick", "--", PY, "-c", "b = bytearray(3 * 1024 ** 3)"], d, timeout=90)
    check("a --quick run is memory-capped at lane_mem_mb (a 3 GB allocation fails, the cap is named)",
          r.returncode != 0 and "memory cap" in r.stderr and f"of {cfg['lane_mem_mb']} MB" in r.stderr,
          f"rc {r.returncode} {r.stderr.strip()[-220:]}")
    # control: the same allocation without --quick (cap 12 GB default, no history) succeeds
    d = fresh_home("g2")
    r = run(["--", PY, "-c", "b = bytearray(3 * 1024 ** 3)"], d, timeout=90)
    check("control: the same 3 GB allocation without --quick runs", r.returncode == 0, f"rc {r.returncode} {r.stderr[-160:]}")
    # consult round 11 F7: submit refuses --quick --service before any ticket exists
    d = fresh_home("s")
    r = subprocess.run([PY, path, "submit", "--quick", "--service", "--", PY, "-c", "pass"], env=dict(os.environ, LOADQ_HOME=d),
                       capture_output=True, text=True, timeout=60, creationflags=NOWIN)
    td = os.path.join(d, "tickets")
    check("submit --quick --service: exit 2 and no ticket written",
          r.returncode == 2 and not (os.path.isdir(td) and os.listdir(td)), f"rc {r.returncode} {r.stderr[:120]}")
    # nested: a --quick run inside a queued run starts at once on its parent's tokens, so no quick limit applies
    d = fresh_home("n", {"quick_ttl_min": 0.05})
    inner = (f"import subprocess,sys; sys.exit(subprocess.run([{PY!r}, {path!r}, 'run', '--quick', '--', {PY!r}, '-c', "
             f"'import time; time.sleep(6)']).returncode)")
    r = run(["--", PY, "-c", inner], d, timeout=90)
    check("a nested --quick run (inside a queued run) is not stopped at the quick limit", r.returncode == 0,
          f"rc {r.returncode} {r.stderr.strip()[-200:]}")
    # --ttl-min cannot lift a quick run past quick_ttl_min
    d = fresh_home("f")
    r = run(["--quick", "--ttl-min", "30", "--", PY, "-c", "pass"], d)
    e = (enq(d) or [{}])[-1]
    check("--ttl-min 30 with --quick: the limit stays quick_ttl_min", e.get("ttl") == 5, f"enq {e}")


def t_hook():
    d = fresh_home("h")
    for tool in ("Bash", "PowerShell"):
        r = subprocess.run([PY, path, "hook", "pre-tool"], input=json.dumps({"tool_name": tool, "tool_input": {
            "command": "Rscript tests/run.R"}}), env=dict(os.environ, LOADQ_HOME=d), capture_output=True, text=True,
            timeout=60, creationflags=NOWIN)
        check(f"hook advice ({tool}) names --quick for a run known to take under a minute",
              "--quick" in r.stdout and "under a minute" in r.stdout, r.stdout[:200])


guard("decide() quick lane", t_pure)
guard("admitted kind", t_kind)
guard("quick settings", t_config)
guard("queued --quick runs", t_runs)
guard("hook advice", t_hook)
print(f"\n{n - len(fails)}/{n} pass")
sys.exit(1 if fails else 0)
