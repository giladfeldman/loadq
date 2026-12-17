"""Consult round 2 (Fable 5.2 + Sol 6.1, 2026-11-17) regression checks, one per confirmed finding.
Usage: python r2_checks.py PATH_TO_loadq.py   (run against the old commit to watch them fail)."""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__))); import scratch  # d-3914e5
import importlib.util, json, os, subprocess, sys, time

path = os.path.abspath(sys.argv[1])
tmp = scratch.mkdtemp(prefix="loadq-r2-")
os.environ["LOADQ_HOME"] = tmp
spec = importlib.util.spec_from_file_location("lq", path)
lq = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lq)
res = []


def check(name, ok, detail=""):
    res.append(ok)
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail else ""))


def safe(f, *a):
    try:
        return f(*a)
    except Exception as e:
        return f"error {type(e).__name__}: {e}"


iw = lq.infer_width
check("width: `pytest -q | tail -n 40` is not 40 workers", iw(["bash", "-c", "python -m pytest -q 2>&1 | tail -n 40"], 10) in (None, 1),
      str(iw(["bash", "-c", "python -m pytest -q 2>&1 | tail -n 40"], 10)))
check("width: control - `pytest -n 6` is 6", iw(["python", "-m", "pytest", "-n", "6"], 10) == 6)
check("width: `pytest -n6` (no space) is 6", iw(["python", "-m", "pytest", "-n6"], 10) == 6, str(iw(["python", "-m", "pytest", "-n6"], 10)))
check("width: `-n auto` is a fair share, not the whole budget", iw(["pytest", "-n", "auto"], 10) == 4, str(iw(["pytest", "-n", "auto"], 10)))

cfg = dict(lq.DEFAULTS, cpu_tokens=10, mem_floor_mb=3000, commit_ratio_ceiling=1.5)
now = 10000.0
R = lambda cpu, ts, mem=500: {"id": "r", "cpu": cpu, "mem": mem, "grp": "a", "t_start": ts, "kind": "task", "prio": 1}
W = lambda i, mem, cpu=1: {"id": i, "cpu": cpu, "mem": mem, "grp": "b", "t_enq": now - 5, "prio": 1}
full = {"avail_mb": 1000, "commit_ratio": 2.0}
check("lane: a 6 GB task is not admitted memory-blind on a full machine",
      lq.decide([W("big", 6000)], [R(1, now - 10)], cfg, full, now) == [])
check("lane: control - a 500 MB task is", lq.decide([W("small", 500)], [R(1, now - 10)], cfg, full, now) == ["small"])
check("progress: old runs holding every token do not let another start",
      lq.decide([W("x", 100)], [R(10, now - 7200)], cfg, {"avail_mb": 20000, "commit_ratio": 1.0}, now) == [],
      str(lq.decide([W("x", 100)], [R(10, now - 7200)], cfg, {"avail_mb": 20000, "commit_ratio": 1.0}, now)))
check("progress: control - with nothing running, one starts", lq.decide([W("x", 9000)], [], cfg, full, now) == ["x"])

with open(os.path.join(tmp, "config.json"), "w") as fh:
    json.dump({"max_ttl_min": 0, "task_ttl_min": None, "mem_floor_mb": 0}, fh)
c1 = safe(lq.config)
check("config: max_ttl_min 0 / null fall back to 60", isinstance(c1, dict) and c1["max_ttl_min"] == 60 and c1["task_ttl_min"] == 60, str(c1)[:120])
check("config: control - mem_floor_mb 0 (no floor) is kept", isinstance(c1, dict) and c1.get("mem_floor_mb") == 0, str(c1)[:120])
with open(os.path.join(tmp, "config.json"), "w") as fh:
    fh.write("{broken")
c2 = safe(lq.config)
check("config: a malformed file gives defaults, not a crash", isinstance(c2, dict) and c2["cpu_tokens"] == lq.DEFAULTS["cpu_tokens"], str(c2)[:120])
os.remove(os.path.join(tmp, "config.json"))

import io
rows = getattr(lq, "jsonl", None)
txt = '{"t": 1, "a": 1}\n{"t": 2, "a"\n{"t": 3}\n'
got = safe(rows, io.StringIO(txt)) if rows else safe(lambda: [json.loads(l) for l in io.StringIO(txt) if l.strip()])
check("report: a torn log line is skipped, not fatal", isinstance(got, list) and len(got) == 2, str(got)[:80])

u = lambda: {"key": "k", "cores": 1.0, "mem_mb": 2000, "kind": "tool", "name": "x", "cmd": ""}
far = [{"t": t, "units": [u()]} for t in (0, 4 * 3600, 8 * 3600)]
near = [{"t": t * 900, "units": [u()]} for t in range(6)]
check("hogs: three samples across an 8-hour gap are not an 8-hour hog", lq.find_hogs(far, cfg) == [], str(lq.find_hogs(far, cfg))[:80])
check("hogs: control - samples every 15 min for 75 min are a hog", len(lq.find_hogs(near, cfg)) == 1)

P = lambda pid, ppid, ct: {"pid": pid, "ppid": ppid, "name": "x.exe", "ctime": ct}
check("stop: a root with no creation time is never tree-stopped", lq.safe_tree([P(5, 1, 0), P(6, 5, 0)], 5) == [])

core = "python C:/x/loadq.py status && python -m pytest -q"
check("hook: `loadq status && pytest` is still flagged", bool(lq.is_heavy(core)), str(lq.is_heavy(core)))
check("hook: control - a queued pytest is not", not lq.is_heavy("python C:/x/loadq.py run -- python -m pytest -q"))

# process stop through the handle: wrong creation time -> untouched; right one -> stopped
sl = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(60)"])
time.sleep(0.5)
ct = lq.proc_ctime(sl.pid)
term = getattr(lq, "terminate_if", None)
if term:
    term(sl.pid, ct + 10_000_000)
    check("stop: a pid whose creation time differs is left alone", sl.poll() is None)
    term(sl.pid, ct)
    # wait for the stop, never a fixed 0.5 s: on a loaded machine the stopped process took longer to be reaped
    # (2026-11-30, the final suite pass under the queue)
    for _ in range(100):
        if sl.poll() is not None:
            break
        time.sleep(0.1)
    check("stop: control - the right creation time stops it", sl.poll() is not None)
else:
    check("stop: a pid whose creation time differs is left alone", False, "no handle-checked stop")
    sl.kill()

# list_procs: a failed scan must raise, not return an empty machine
# (2026-11-18: the scan reads the kernel natively and falls back to PowerShell; both paths must fail loudly)
class FailedPS:
    returncode, args, _handle = 1, [], 0

    def __init__(self, *a, **k):
        pass

    def communicate(self, timeout=None):
        return "", "WMI failure"

    def kill(self):
        pass


def native_broken():
    raise OSError("native scan failed")


real_np, real_po = getattr(lq, "native_procs", None), lq.subprocess.Popen
lq.subprocess.Popen = FailedPS
try:
    for label_, fake in (("native scan raises", native_broken), ("native scan returns nothing", lambda: [])):
        if real_np is not None:
            lq.native_procs = fake
        r = safe(lq.list_procs)
        check(f"scan: {label_} and PowerShell fails -> an error, not 0 processes", isinstance(r, str) and "error" in r, str(r)[:80])
finally:
    lq.subprocess.Popen = real_po
    if real_np is not None:
        lq.native_procs = real_np
r = safe(lq.list_procs)
check("scan: control - the real scan returns the machine's processes", isinstance(r, list) and len(r) > 20, str(type(r)))

# ticket whose runner died before its creation time was read: reported lost (4), not 'still running' forever
me = [sys.executable, path]
env = dict(os.environ, LOADQ_HOME=tmp)
os.makedirs(os.path.join(tmp, "tickets"), exist_ok=True)
dead = subprocess.Popen([sys.executable, "-c", "pass"]); dead.wait()
with open(os.path.join(tmp, "tickets", "bh.json"), "w") as fh:
    json.dump({"state": "running", "runner_pid": dead.pid, "runner_ctime": None, "t_update": time.time()}, fh)
r = subprocess.run(me + ["wait", "bh", "--timeout", "2"], env=env, capture_output=True, text=True, timeout=60)
check("ticket: a runner with no recorded creation time is reported lost (4)", r.returncode == 4, f"rc {r.returncode}")
# finished ticket is not handed back to a new identical submission
body = "print('fresh-run')"
r1 = subprocess.run(me + ["submit", "--group", "r2", "--", sys.executable, "-c", body], env=env, capture_output=True, text=True, timeout=60)
tid = r1.stdout.split()[0]
subprocess.run(me + ["wait", tid, "--timeout", "60"], env=env, capture_output=True, text=True, timeout=90)
r2 = subprocess.run(me + ["submit", "--group", "r2", "--", sys.executable, "-c", body], env=env, capture_output=True, text=True, timeout=60)
check("ticket: resubmitting finished work runs it again (no stale result)", "submitted" in r2.stdout, r2.stdout.strip()[:100])
tid2 = r2.stdout.split()[0] if r2.stdout.split() else ""
check("ticket: a new run of identical work gets a fresh id (d-b8c340)", tid2 and tid2 != tid, f"{tid} -> {tid2}")
w2 = subprocess.run(me + ["wait", tid2, "--timeout", "60"], env=env, capture_output=True, text=True, timeout=90)
check("ticket: the log holds one run, not every run appended", w2.stdout.count("fresh-run") == 1, f"{w2.stdout.count('fresh-run')} copies")
w1 = subprocess.run(me + ["wait", tid, "--timeout", "5"], env=env, capture_output=True, text=True, timeout=60)
check("ticket: control - the first run's ticket still reports its own finished result", w1.returncode == 0 and "fresh-run" in w1.stdout, f"rc {w1.returncode}")

# a request started by another client but never picked up goes back to waiting
c = lq.db()
hold = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(60)"]); time.sleep(0.5)
try:
    c.execute("INSERT INTO lease(id,pid,ctime,grp,parent,cpu,mem,prio,label,state,t_enq,t_start,kind,ver,ack) VALUES"
              "('frozen',?,?,'z',NULL,10,1,1,'frozen','run',?,?,'task',?,0)", (hold.pid, lq.proc_ctime(hold.pid), time.time() - 300, time.time() - 120, lq.PROTO))
    ok_insert = True
except Exception as e:
    ok_insert = False
    print("  (old schema:", e, ")")
r = subprocess.run(me + ["run", "--max-wait", "20", "--", sys.executable, "-c", "print('ran')"], env=env, capture_output=True, text=True, timeout=90)
st = c.execute("SELECT state FROM lease WHERE id='frozen'").fetchone() if ok_insert else None
check("no-block: a promoted request nobody picked up returns to waiting and frees its tokens",
      ok_insert and r.returncode == 0 and st is not None and st[0] == "wait", f"rc {r.returncode} state {st and st[0]}")
hold.kill()

# doctor: a request waiting for CPU tokens is the queue working, not a STALL (found live 2026-11-17 03:37)
c.execute("DELETE FROM lease")
busy = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(60)"])
waiter = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(60)"]); time.sleep(0.5)
ins = ("INSERT INTO lease(id,pid,ctime,grp,parent,cpu,mem,prio,label,state,t_enq,t_start,kind,ver) VALUES"
       "(?,?,?,'z',NULL,?,1,1,?,?,?,?,'task',?)")
c.execute(ins, ("busy", busy.pid, lq.proc_ctime(busy.pid), 9, "busy", "run", time.time() - 60, time.time() - 60, lq.PROTO))
c.execute(ins, ("tokwait", waiter.pid, lq.proc_ctime(waiter.pid), 8, "tokwait", "wait", time.time() - 1200, None, lq.PROTO))
res_d = lq.doctor(fix=False)
check("doctor: a request waiting 20 min for CPU tokens is not reported as STALL",
      not any("STALL" in i for i in res_d["issues"]), "; ".join(res_d["issues"])[:200])
c.execute("UPDATE lease SET cpu=1 WHERE id='busy'")
res_d = lq.doctor(fix=False)
check("doctor: control - the same request with tokens free, never started, is a STALL",
      any("STALL" in i for i in res_d["issues"]), "; ".join(res_d["issues"])[:200])
busy.kill(); waiter.kill()
print(f"\n{sum(res)}/{len(res)} pass")
sys.exit(0 if all(res) else 1)
