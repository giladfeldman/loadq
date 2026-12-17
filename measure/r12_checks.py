"""Presenting mode (owner 2026-12-04: he teaches and presents from this laptop; ~30 sessions and the queue made it
lag). Mechanism of the class: heavy queued work was admitted by the same rules whether or not the machine was
projecting, so a lecture shared the CPU and RAM with whatever the sessions started. While presenting, a queued
request above a small size is held, the CPU budget is smaller, running jobs are never stopped.

One check per member of the class: each signal that switches it on (the manual switch, the flag file and its expiry,
Windows presentation mode / busy / D3D full screen / Focus, a duplicated or projector-only display, an extended
display only when asked), each place it must show (decide's reason, status, wait, tick), and a CONTROL for each:
detection off, the small request that still passes, the quick run, a non-presenting display, the released queue.
Live Windows answers could not be produced without a projector or a presentation: those run by simulation
(LOADQ_PRESENT_SIM, the same code path); the live ones are only checked to answer (never to be presenting).

Usage: python measure/r12_checks.py [path to loadq.py]   (default: src/loadq.py)
Pure checks of decide()/presenting() plus a few short queued runs in temporary LOADQ_HOMEs (~25 s).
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
for v in ("LOADQ_LEASE", "LOADQ_GROUP", "LOADQ_PRESENT_SIM"):
    os.environ.pop(v, None)
os.environ["LOADQ_HOME"] = scratch.mkdtemp("loadq-r12-")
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
ROOMY = {"avail_mb": 30000, "commit_ratio": 0.5, "headroom_mb": 30000}
ON = {"source": "manual", "reason": "test"}


def W(i, mem=300, cpu=1, quick=False, t=0):
    return {"id": i, "cpu": cpu, "mem": mem, "prio": 1, "t_enq": now - 60 + t, "grp": "g" + i, "label": "L" + i,
            "kind": "quick" if quick else "task"}


def R(i, cpu=1, mem=300):
    return {"id": i, "cpu": cpu, "mem": mem, "grp": "r" + i, "t_start": now - 600, "kind": "task", "label": "R" + i}


def dec(waiting, running=(), presenting=None, c=None):
    why = {}
    go = lq.decide(list(waiting), list(running), c or cfg, dict(ROOMY, presenting=presenting), now, why)
    return go, why


def t_decide():
    heavy_mem, heavy_cpu = W("hm", mem=4000), W("hc", cpu=3, mem=300)
    small, quick = W("s", mem=300), W("q", mem=300, quick=True)
    go, why = dec([heavy_mem, heavy_cpu, small, quick], presenting=ON)
    check("presenting: a request above the memory size is held", "hm" not in go, str(go))
    check("presenting: a request above the CPU size is held", "hc" not in go, str(go))
    check("presenting: the hold is named in the reason (PRESENTING MODE, size, how to release)",
          all("PRESENTING MODE" in why.get(i, "") and "loadq present off" in why.get(i, "") for i in ("hm", "hc")),
          str(why.get("hm")))
    check("presenting: a small request still passes", "s" in go, str(go))
    check("presenting: a quick request still passes", "q" in go, str(go))
    go, why = dec([heavy_mem, heavy_cpu, small, quick], presenting=None)
    check("control - not presenting: the same heavy requests start", "hm" in go and "hc" in go, str(go))
    check("control - not presenting: no reason mentions presenting",
          not any("PRESENTING" in v for v in why.values()), str(why))
    go, _ = dec([heavy_mem], presenting=ON)
    check("presenting: a heavy request alone is held even on an idle queue (the progress guarantee does not override)",
          go == [], str(go))
    go, _ = dec([heavy_mem], presenting=None)
    check("control - the same lone heavy request starts when not presenting", go == ["hm"], str(go))
    # smaller CPU budget: running work is counted, never stopped
    go, why = dec([W("a"), W("b"), W("c")], presenting=ON)
    check(f"presenting: at most present_tokens ({cfg['present_tokens']}) CPU tokens are used", len(go) == 2, str(go))
    check("presenting: a request held only by the smaller budget says so", "presenting mode: CPU budget" in why.get("c", ""),
          str(why.get("c")))
    go, _ = dec([W("a"), W("b"), W("c")], presenting=None)
    check("control - not presenting: three small requests all start", len(go) == 3, str(go))
    go, _ = dec([W("a")], running=[R("r1"), R("r2")], presenting=ON)
    check("presenting: two jobs already running fill the budget (nothing is stopped; a third waits)", go == [], str(go))
    go, _ = dec([W("a")], running=[R("r1"), R("r2")], presenting=None)
    check("control - not presenting: the same third job starts", go == ["a"], str(go))
    # a waiter still running older code borrows this decide() and config() but never sets pres["presenting"]
    os.environ["LOADQ_PRESENT_SIM"] = "clone"
    lq._PRESENT_CACHE.update(t=0.0, key=None, val=None)
    old_pres = dict(ROOMY)  # no "presenting" key, as an older run loop builds it
    go = lq.decide([W("hm", mem=4000), W("s")], [], lq.config(), old_pres, time.time(), {})
    check("older waiter (no presenting key) using this config(): the heavy request is held, the small one passes",
          go == ["s"], str(go))
    go = lq.decide([W("hm", mem=4000), W("s")], [], dict(cfg), old_pres, time.time(), {})
    check("control - a plain DEFAULTS dict without the mark never reads the machine (both start)", go == ["hm", "s"], str(go))
    os.environ.pop("LOADQ_PRESENT_SIM")
    lq._PRESENT_CACHE.update(t=0.0, key=None, val=None)
    # settings
    go, _ = dec([W("m", mem=900)], presenting=ON, c=dict(cfg, present_mem_mb=1000))
    check("present_mem_mb raises the small size", go == ["m"], str(go))
    go, _ = dec([W("m", mem=900)], presenting=ON)
    check("control - at the default size the same 900 MB request is held", go == [], str(go))


def t_detect():
    P = lambda qun=5, topo=1: {"qun": qun, "topology": topo}
    off = lq.presenting(cfg, now, probes=P(), flag=None)
    check("detection: nothing on (accepts notifications, internal display) -> not presenting", off is None, str(off))
    for qun, word in ((4, "presentation mode"), (3, "Direct3D"), (2, "full-screen"), (6, "Focus")):
        v = lq.presenting(cfg, now, probes=P(qun=qun), flag=None)
        check(f"detection: notification state {qun} -> presenting ({word})", bool(v) and word in v["reason"], str(v))
    for qun in (1, 5, 7):
        check(f"control - notification state {qun} is not presenting",
              lq.presenting(cfg, now, probes=P(qun=qun), flag=None) is None)
    v = lq.presenting(cfg, now, probes=P(topo=2), flag=None)
    check("detection: duplicated display -> presenting", bool(v) and "duplicated" in v["reason"], str(v))
    v = lq.presenting(cfg, now, probes=P(topo=8), flag=None)
    check("detection: projector-only (external) display -> presenting", bool(v) and "external" in v["reason"], str(v))
    check("control - an extended display alone is not presenting",
          lq.presenting(cfg, now, probes=P(topo=4), flag=None) is None)
    check("extended display counts when present_extended is set",
          lq.presenting(dict(cfg, present_extended=True), now, probes=P(topo=4), flag=None) is not None)
    check("detection off (present_auto false): a duplicated display is ignored",
          lq.presenting(dict(cfg, present_auto=False), now, probes=P(topo=2), flag=None) is None)
    v = lq.presenting(dict(cfg, present_auto=False), now, probes=P(), flag={"until": now + 60})
    check("detection off: the manual switch still works", bool(v) and v["source"] == "manual", str(v))
    # the flag file
    d = scratch.mkdtemp("loadq-r12flag-")
    os.environ["LOADQ_HOME"] = d
    check("flag file: absent -> off", lq.present_flag(now) is None)
    with open(lq.present_flag_path(), "w") as fh:
        json.dump({"set": now, "until": now + 3600}, fh)
    check("flag file: on within its time", lq.present_flag(now) is not None)
    check("flag file: expired -> off (a forgotten switch does not hold the queue)", lq.present_flag(now + 7200) is None)
    for junk in ("", "not json", "[]", '{"until": "soon"}'):
        with open(lq.present_flag_path(), "w") as fh:
            fh.write(junk)
        check(f"flag file: unreadable content {junk!r} -> off, no crash", lq.present_flag(now) is None)
    # simulation switch (what the live runs below use)
    for sim, want in (("off", False), ("clone", True), ("extend", False), ("external", True), ("qun:4", True), ("qun:5", False)):
        os.environ["LOADQ_PRESENT_SIM"] = sim
        lq._PRESENT_CACHE.update(t=0.0, key=None, val=None)
        got = lq.presenting(cfg, time.time()) is not None
        check(f"simulation {sim!r} -> presenting {want}", got == want, str(got))
    os.environ.pop("LOADQ_PRESENT_SIM")
    lq._PRESENT_CACHE.update(t=0.0, key=None, val=None)
    live = lq.present_probes()
    check("live probes answer (a state number; a known topology or None when Windows gives none), whatever they say",
          isinstance(live.get("qun"), int) and live.get("topology") in (None, *lq.TOPOLOGY_NAMES), str(live))
    rec = lambda lid, sid: lid.to_bytes(8, "little") + sid.to_bytes(4, "little") + bytes(60)
    check("topology from active paths: two paths from one source -> duplicated (2)",
          lq.topology_from_paths(rec(7, 0) + rec(7, 0)) == 2)
    check("topology from active paths: two sources -> extended (4); one path -> internal (1); none -> None",
          (lq.topology_from_paths(rec(7, 0) + rec(7, 1)), lq.topology_from_paths(rec(7, 0)), lq.topology_from_paths(b"")) == (4, 1, None))
    check("present settings are positive-only and in the defaults",
          {"present_mem_mb", "present_cpu", "present_tokens", "present_default_h"} <= lq.POSITIVE_KEYS
          and lq.DEFAULTS["present_auto"] is True and lq.DEFAULTS["present_extended"] is False)


def fresh_home(tag):
    d = scratch.mkdtemp(f"loadq-r12{tag}-")
    with open(os.path.join(d, "config.json"), "w") as fh:
        json.dump({"mem_floor_mb": 0, "commit_ratio_ceiling": 99, "poll_s": 0.2}, fh)
    return d


def lqrun(args, d, sim=None, timeout=60):
    env = dict(os.environ, LOADQ_HOME=d)
    env.pop("LOADQ_PRESENT_SIM", None)
    env["LOADQ_PRESENT_SIM"] = sim if sim is not None else "off"  # never the owner's real display
    return subprocess.run([PY, path] + args, env=env, capture_output=True, text=True, timeout=timeout,
                          creationflags=NOWIN)


def submit(d, extra, sim=None):
    r = lqrun(["submit", "--group", "r12"] + extra + ["--", PY, "-c", "print('ran')"], d, sim)
    return (r.stdout.split() or [""])[0], r


def t_live():
    # manual switch: heavy waits, quick passes, off releases
    d = fresh_home("m")
    r = lqrun(["present", "on", "--hours", "1"], d)
    check("present on: exits 0 and says when it ends", r.returncode == 0 and "ON until" in r.stdout, r.stdout + r.stderr)
    r = lqrun(["present", "status"], d)
    check("present status: shows the switch on", "PRESENTING MODE" in r.stdout and "flag file: on" in r.stdout, r.stdout)
    q, _ = submit(d, ["--quick"])
    w = lqrun(["wait", "--timeout", "30", q], d)
    check("manual switch on: a --quick run still passes (exit 0, ran)", w.returncode == 0 and "ran" in w.stdout,
          f"rc {w.returncode} {w.stdout[-160:]} {w.stderr[-160:]}")
    h, _ = submit(d, ["--mem", "4000"])
    w = lqrun(["wait", "--timeout", "4", h], d)
    check("manual switch on: a heavy run waits, and `wait` says PRESENTING MODE", w.returncode == 3 and "PRESENTING MODE" in w.stdout,
          f"rc {w.returncode} {w.stdout[-240:]}")
    s = lqrun(["status"], d)
    check("status: shows presenting mode and the held count (1)",
          "PRESENTING MODE" in s.stdout and "held by presenting mode: 1" in s.stdout, s.stdout[-400:])
    s = lqrun(["status", "--json"], d)
    check("status --json: carries presenting", json.loads(s.stdout).get("presenting", {}).get("source") == "manual", s.stdout[:200])
    tk = lqrun(["tick"], d, timeout=120)
    check("tick: reads the flag and records the presenting state (trace event)",
          any(json.loads(ln).get("ev") == "presenting" for ln in open(os.path.join(d, "trace.jsonl"), encoding="utf-8")),
          f"rc {tk.returncode} {tk.stderr[-200:]}")
    r = lqrun(["present", "off"], d)
    check("present off: exits 0", r.returncode == 0 and "OFF" in r.stdout, r.stdout)
    w = lqrun(["wait", "--timeout", "30", h], d)
    check("present off: the held heavy run is released and finishes (exit 0, ran)", w.returncode == 0 and "ran" in w.stdout,
          f"rc {w.returncode} {w.stdout[-200:]}")
    # expired flag: tick removes it
    d = fresh_home("x")
    with open(os.path.join(d, "present.flag"), "w") as fh:
        json.dump({"set": now - 7200, "until": now - 3600}, fh)
    lqrun(["tick"], d, timeout=120)
    check("tick: removes an expired flag file", not os.path.exists(os.path.join(d, "present.flag")))
    # duplicated display (simulated): heavy waits, quick passes
    d = fresh_home("c")
    h, _ = submit(d, ["--mem", "4000"], sim="clone")
    w = lqrun(["wait", "--timeout", "4", h], d, sim="clone")
    check("duplicated display (simulated): a heavy run waits, reason names the display",
          w.returncode == 3 and "PRESENTING MODE" in w.stdout and "duplicated" in w.stdout, f"rc {w.returncode} {w.stdout[-240:]}")
    q, _ = submit(d, ["--quick"], sim="clone")
    w = lqrun(["wait", "--timeout", "30", q], d, sim="clone")
    check("duplicated display (simulated): a --quick run passes", w.returncode == 0 and "ran" in w.stdout, f"rc {w.returncode} {w.stdout[-160:]}")
    lqrun(["cancel", h], d, sim="clone")
    # control: no signal -> heavy runs
    d = fresh_home("n")
    h, _ = submit(d, ["--mem", "4000"], sim="off")
    w = lqrun(["wait", "--timeout", "30", h], d, sim="off")
    check("control - detection quiet: the same heavy run starts and finishes (exit 0)", w.returncode == 0 and "ran" in w.stdout,
          f"rc {w.returncode} {w.stdout[-160:]}")
    r = lqrun(["present", "on", "--hours", "99"], d)
    check("present on --hours above 24 is refused (exit 2)", r.returncode == 2, f"rc {r.returncode}")


guard("decide() presenting mode", t_decide)
guard("detection and the flag file", t_detect)
guard("live queued runs", t_live)
print(f"\n{n - len(fails)}/{n} pass")
sys.exit(1 if fails else 0)
