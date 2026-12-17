"""Big slot and commit-headroom guard (owner 2026-11-19, consult round 4: Fable 5.2 + Sol 6.2).

Pure checks of decide(): no programs started, nothing written outside a temporary home.
Usage: python measure/r5_checks.py [path to loadq.py]   (default: src/loadq.py)
Each check names the 2026-11-19 situation it reproduces; on the code before the big slot the starvation
checks fail (a request above the lane size waited 16.8 h because the progress guarantee needs an empty queue).
"""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__))); import scratch  # d-3914e5
import importlib.util
import json
import os
import sys
import time

here = os.path.dirname(os.path.abspath(__file__))
path = sys.argv[1] if len(sys.argv) > 1 else os.path.join(here, "..", "src", "loadq.py")
os.environ["LOADQ_HOME"] = scratch.mkdtemp("loadq-r5-")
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


now = time.time()
cfg = dict(lq.DEFAULTS)
M = 60


def W(i, mem=1024, cpu=1, waited_min=1.0):
    return {"id": i, "cpu": cpu, "mem": mem, "prio": 1, "t_enq": now - waited_min * M, "grp": "g" + i, "label": "L" + i}


def R(i, mem=1024, cpu=1, ran_min=5):
    return {"id": i, "cpu": cpu, "mem": mem, "grp": "r" + i, "t_start": now - ran_min * M, "kind": "task"}


# The machine as measured 2026-11-19 07:17: RAM free ~4,000 MB, commit 1.84x, headroom ~18,600 MB
live = {"avail_mb": 4004, "commit_ratio": 1.84, "headroom_mb": 18600}
two_small = [R("s1"), R("s2")]


def run(waiting, running, pres=live, c=cfg):
    why = {}
    try:
        go = lq.decide(waiting, running, c, pres, now, why)
    except Exception as e:  # an older decide may not know a key
        return ["error " + repr(e)], {}
    return go, why


go, why = run([W("ref", mem=2865, waited_min=125)], two_small)
check("big slot: a 2,865 MB request waiting 2 h starts at 4 GB free, 1.84x, lane full (16.8 h on 2026-11-19)",
      go == ["ref"] and "big slot" in why.get("ref", ""), json.dumps(why)[:240])
go, why = run([W("ref", mem=2865, waited_min=30)], two_small)
check("big slot: control - the same request after 30 min still waits", go == [], json.dumps(why)[:240])
go, why = run([W("ref", mem=2865, waited_min=70)], two_small)
check("big slot: control - at 70 min the floor has eased only a little (4,004 - 2,865 < ~2,730), so it waits",
      go == [] and "big-slot floor" in why.get("ref", ""), json.dumps(why)[:240])
go, why = run([W("a", mem=2865, waited_min=300), W("b", mem=2500, waited_min=200)], [], dict(live, avail_mb=12000))
check("big slot: one at a time - two old big requests, only the longest waiter starts", go[:1] == ["a"] and "b" not in go,
      json.dumps(why)[:240])
go, why = run([W("ref", mem=2865, waited_min=300)], [R("big", mem=3000), R("s1")])
check("big slot: never while another request above the lane size runs", go == [], json.dumps(why)[:240])
check("big slot: the reason names the running big request that holds the slot",
      "big slot taken by" in why.get("ref", ""), json.dumps(why)[:240])
go, why = run([W("ref", mem=2865, waited_min=30)], [R("big", mem=3000), R("s1")])
check("big slot: control - a request not yet 60 min old is not told the slot is taken",
      "big slot taken" not in why.get("ref", ""), json.dumps(why)[:240])
go, why = run([W("ref", mem=2865, waited_min=300)], two_small, dict(live, headroom_mb=6000))
check("big slot: the commit headroom guard holds it (6,000 - 2,865 < 4,096)", go == [] and "headroom" in why.get("ref", ""),
      json.dumps(why)[:240])
go, why = run([W("ref", mem=2865, waited_min=300, cpu=4)], [R("s1", cpu=8)])
check("big slot: CPU tokens still count, and hold the line behind it",
      go == [] and "CPU tokens" in why.get("ref", ""), json.dumps(why)[:240])
# drain: the first big request (cannot fit yet) shrinks the lane to 1 place for an hour
go, why = run([W("front", mem=5737, waited_min=70), W("small", waited_min=5)], [R("s1")])
check("drain: while the first big request waits 60-120 min, the lane has 1 place (a 2nd small task waits)",
      "small" not in go, json.dumps(why)[:240])
go, why = run([W("front", mem=5737, waited_min=20), W("small", waited_min=5)], [R("s1")])
check("drain: control - before 60 min the lane keeps 2 places", go == ["small"], json.dumps(why)[:240])
go, why = run([W("front", mem=5737, waited_min=200), W("small", waited_min=5)], [R("s1")])
check("drain: after it (futile, 120+ min) small work runs normally again", "small" in go, json.dumps(why)[:240])
go, why = run([W("front", mem=5737, waited_min=200), W("ref", mem=2865, waited_min=150)], [R("s1")])
check("big slot: after the first one's drain, a later big request that fits may start (5.7 GB never fits in 4 GB)",
      go == ["ref"], json.dumps(why)[:240])
go, why = run([W("front", mem=5737, waited_min=70), W("ref", mem=2865, waited_min=65)], [R("s1")], dict(live, avail_mb=6000))
check("drain: during the first one's drain no later big request takes its memory", "ref" not in go, json.dumps(why)[:240])
# the ratio ceiling is retired as the default gate; headroom guards the full path
go, why = run([W("mid", mem=1500, waited_min=2)], two_small, dict(live, avail_mb=8000))
check("full path: 1.84x commit alone no longer blocks a request that fits in RAM", go == ["mid"], json.dumps(why)[:240])
go, why = run([W("mid", mem=1500, waited_min=2)], two_small, dict(live, avail_mb=8000, headroom_mb=5000))
check("full path: control - low commit headroom blocks it (5,000 - 1,500 < 4,096)", go == [] and "headroom" in why.get("mid", ""),
      json.dumps(why)[:240])
go, why = run([W("mid", mem=1500, waited_min=2)], two_small, dict(live, avail_mb=8000), dict(cfg, commit_ratio_ceiling=1.5))
check("full path: a 1.5x ceiling set in config still applies", go == [], json.dumps(why)[:240])
go, why = run([W("a", waited_min=2)], [])
check("progress guarantee unchanged: an idle queue starts one request", go == ["a"], json.dumps(why)[:240])
go, why = run([W("huge", mem=5737, waited_min=200)], [])
check("progress guarantee: an idle queue starts even a big-slot candidate that does not fit", go == ["huge"], json.dumps(why)[:240])

print(f"\n{n - len(fails)}/{n} pass")
sys.exit(1 if fails else 0)
