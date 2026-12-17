"""Checks for the 2026-11-18 debt round (owner: "address all remaining issues"). Each was watched failing on
7fc8c21. Usage: python r4_checks.py PATH_TO_src/loadq.py   (starts 1 short sleeper process; ~5 s CPU)."""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__))); import scratch  # d-3914e5
import argparse
import builtins
import importlib.util
import io
import json
import os
import pathlib
import subprocess
import sys
import time
from contextlib import redirect_stdout, redirect_stderr

os.environ["LOADQ_HOME"] = scratch.mkdtemp("loadq-r4-")
spec = importlib.util.spec_from_file_location("lq", os.path.abspath(sys.argv[1]))
lq = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lq)
n, fails = 0, []


def check(name, ok, detail=""):
    global n
    n += 1
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail else ""))
    if not ok:
        fails.append(name)


def safe(f, *a, **k):
    try:
        return f(*a, **k)
    except Exception as e:
        return f"error {type(e).__name__}: {e}"


def quiet(f, *a):
    o, e = io.StringIO(), io.StringIO()
    with redirect_stdout(o), redirect_stderr(e):
        rc = safe(f, *a)
    return rc, o.getvalue(), e.getvalue()


td = lq.tickets_dir()

# d-7961d0 / d-cea233: a ticket read that fails for an instant is retried, not answered 'no ticket'
with open(os.path.join(td, "aaaa11112222-bbbbbb.json"), "w", encoding="utf-8") as f:
    json.dump({"state": "queued"}, f)
calls = {"n": 0}
real_open = builtins.open


def flaky_open(p, *a, **k):
    if str(p).endswith("aaaa11112222-bbbbbb.json") and calls["n"] < 3:
        calls["n"] += 1
        raise PermissionError(13, "sharing violation")
    return real_open(p, *a, **k)


lq.open = flaky_open
r = safe(lq.ticket_read, "aaaa11112222-bbbbbb")
del lq.open
check("ticket: a read that fails for an instant is retried", isinstance(r, dict) and r.get("state") == "queued", str(r)[:60])
t0 = time.time()
r = safe(lq.ticket_read, "ffff00000000-000000")
# 1.2 s: the fixed read gives up after three looks (~0.1 s), the old one retried for ~2 s; room for a loaded machine
check("ticket: control - a missing ticket is None at once", r is None and time.time() - t0 < 1.2, f"{r} {time.time() - t0:.2f}s")

# d-cea233: the bare key (what a loop kept from KEY-SUFFIX) resolves to the ticket
r = safe(lambda: lq.resolve_ticket("aaaa11112222"))
check("wait: a bare key resolves to its ticket", isinstance(r, tuple) and r[0] == "aaaa11112222-bbbbbb" and r[1], str(r)[:80])
r = safe(lambda: lq.resolve_ticket("9999aaaa0000"))
check("wait: control - an unknown id stays as given", isinstance(r, tuple) and r == ("9999aaaa0000", None), str(r)[:80])

# d-cea233: cancel stops a running ticket's runner and marks it done
sl = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], creationflags=0x08000000)
time.sleep(0.3)
ct = lq.proc_ctime(sl.pid)
with open(os.path.join(td, "cccc11112222-dddddd.json"), "w", encoding="utf-8") as f:
    json.dump({"state": "running", "runner_pid": sl.pid, "runner_ctime": ct}, f)
has_cancel = hasattr(lq, "cmd_cancel")
rc, out, err = quiet(lq.cmd_cancel, argparse.Namespace(ticket="cccc11112222-dddddd")) if has_cancel else ("no cancel", "", "")
# wait for the stop, never a fixed sleep: on a loaded machine a stopped process took longer than 1 s to be
# reaped (2026-11-30, second final pass); a control that must stay running is checked after this wait
for _ in range(100):
    if sl.poll() is not None:
        break
    time.sleep(0.1)

st = lq.ticket_read("cccc11112222-dddddd") or {}
check("cancel: stops the runner and marks the ticket cancelled", rc == 0 and sl.poll() is not None and st.get("state") == "done"
      and st.get("cancelled"), f"rc {rc} poll {sl.poll()} {st} {err[-80:]}")
if sl.poll() is None:
    sl.kill()
rc, out, err = quiet(lq.cmd_cancel, argparse.Namespace(ticket="cccc11112222-dddddd")) if has_cancel else ("no cancel", "", "")
check("cancel: control - a finished ticket is left as it is", rc == 0 and "already finished" in out, f"{rc} {out[-80:]}")

# d-73491e: a resubmit with other options is a new run, the same options re-attach
k32 = lq.k32 if hasattr(lq, "k32") else None


class FakePopen:
    def __init__(self, *a, **k):
        self.pid = os.getpid()
        self._handle = k32.OpenProcess(0x1000, False, os.getpid())


real_popen = lq.subprocess.Popen
lq.subprocess.Popen = FakePopen
base = dict(cpu=None, mem=None, prio="normal", group="g4", label=None, max_wait=None, hard_cap=False, service=False,
            ttl_min=None, mem_cap_mb=None, new=False, command=["python", "-c", "pass"])
try:
    _, o1, _ = quiet(lq.cmd_submit, argparse.Namespace(**base))
    _, o2, _ = quiet(lq.cmd_submit, argparse.Namespace(**dict(base, cpu=4)))
    _, o3, _ = quiet(lq.cmd_submit, argparse.Namespace(**base))
finally:
    lq.subprocess.Popen = real_popen
check("submit: a resubmit with another --cpu is a new run", "submitted" in o2 and "attached" not in o2, o2[:80])
check("submit: control - the same options re-attach", "attached" in o3, o3[:80])

# d-07e9c9: commands equal in their first 80 characters keep separate history keys
long1, long2 = ["python", "-m", "pytest", "x" * 90 + "A"], ["python", "-m", "pytest", "x" * 90 + "B"]
l1 = lq.label_of(argparse.Namespace(label=None, command=long1))
l2 = lq.label_of(argparse.Namespace(label=None, command=long2))
check("label: long commands differing past char 80 get different keys", l1 != l2, f"{l1[-12:]} vs {l2[-12:]}")
check("label: control - a short command's label is unchanged",
      lq.label_of(argparse.Namespace(label=None, command=["pytest", "-q"])) == f"{os.path.basename(os.getcwd())}: pytest -q")

# d-67513d: aging counts awake time, not standby
now, anow = time.time(), 10000.0
cfg = lq.config()


def W(i, prio, t_enq, a_enq):
    return dict(id=i, cpu=1, mem=100, prio=prio, grp=i, t_enq=t_enq, a_enq=a_enq, label=i, state="wait", kind="task")


R = [dict(id="r", cpu=cfg["cpu_tokens"] - 1, mem=100, prio=1, grp="r", t_start=now - 10, a_start=anow - 10, kind="task")]
roomy = {"avail_mb": 60000, "commit_ratio": 0.5}
r = safe(lq.decide, [W("old", 2, now - 1300, anow - 5), W("new", 1, now - 1, anow - 1)], R, cfg, roomy, now, anow=anow)
check("decide: a request queued before standby does not age while asleep", r == ["new"], str(r))
r = safe(lq.decide, [W("old", 2, now - 1300, anow - 1300), W("new", 1, now - 1, anow - 1)], R, cfg, roomy, now, anow=anow)
check("decide: control - 1300 awake seconds do age it", r == ["old"], str(r))
r = safe(lq.health_age_min, {"t": now - 3600, "a": anow - 600}, now, anow) if hasattr(lq, "health_age_min") else "missing"
check("status: self-check age counts awake minutes (no STALE after standby)", r == 10, str(r))

# d-4b3065 / d-d19570: the live charge does not fall while the machine is saturated
nc = getattr(lq, "next_charge", None)
check("charge: held while the CPU is saturated", nc is not None and nc(4, 0.5, 8, 0.95) == 4, str(nc and nc(4, 0.5, 8, 0.95)))
# quarter tokens since 2026-12-17 (owner chose "count real use", consult round 16): 0.5 cores x 1.25 -> 0.75
check("charge: control - falls to measured use on an idle machine", nc is not None and nc(4, 0.5, 8, 0.3) == 0.75,
      str(nc and nc(4, 0.5, 8, 0.3)))
check("charge: control - rises on a saturated machine", nc is not None and nc(2, 5.0, 8, 0.95) == 6.25,
      str(nc and nc(2, 5.0, 8, 0.95)))
mb = getattr(lq, "machine_busy", None)
v1, v2 = (mb(), (time.sleep(0.3), mb())[1]) if mb else (None, None)
check("machine_busy: a share of the CPU between 0 and 1", isinstance(v2, float) and 0 <= v2 <= 1, f"{v1} {v2}")

# d-96ffa4: memory cap from measured peak
mc = getattr(lq, "mem_cap_for", None)
check("memory cap: 3x the measured peak", mc is not None and mc(12288, None, 2000) == 6000)
check("memory cap: never under 4 GB, never over the flat cap", mc is not None and mc(12288, None, 500) == 4096 and mc(12288, None, 9000) == 12288)
check("memory cap: control - --mem-cap-mb wins; no history keeps the flat cap", mc is not None and mc(12288, 3000, 2000) == 3000
      and mc(12288, None, None) == 12288)

# d-2fb4a6: a command that starts containers is told they are outside the job
sc = getattr(lq, "starts_containers", None)
check("docker: commands that start containers are recognised",
      sc is not None and all(sc(c.split()) for c in ("docker compose up -d", "docker run --rm img", "docker-compose up", "docker start db")))
check("docker: control - docker commands that start nothing are not", sc is not None and not any(
    sc(c.split()) for c in ("docker ps", "docker compose down", "docker build .", "pytest -q")))

# d-02751d: a failed resume is an error, not a command left suspended
r = safe(lq.resume, 4)  # pid 4 (System) cannot be opened for resume
check("resume: a process that cannot be resumed raises", isinstance(r, str) and r.startswith("error"), str(r)[:80])

# d-60a4aa: a command's own exit 124 is not a time-limit stop
ls = getattr(lq, "limit_stops", None)
rows = [{"rc": 124, "stop": "limit"}, {"rc": 124, "stop": ""}, {"rc": 124, "stop": None}, {"rc": 0, "stop": ""}]
check("report: limit stops, own exit 124 and unrecorded older runs are told apart", ls is not None and ls(rows) == (1, 1, 1),
      str(ls and ls(rows)))
c = lq.db()
cols = [r[1] for r in c.execute("PRAGMA table_info(history)")]
check("history: records why a run stopped", "stop" in cols, str(cols))
cols = [r[1] for r in c.execute("PRAGMA table_info(lease)")]
check("lease: records awake time at enqueue", "a_enq" in cols, str(cols))

# d-79ab9a: a ticket whose runner died is marked lost by the self-check
with open(os.path.join(td, "eeee11112222-ffffff.json"), "w", encoding="utf-8") as f:
    json.dump({"state": "queued", "runner_pid": 999999, "runner_ctime": 1, "t_update": time.time() - 3600}, f)
with open(os.path.join(td, "eeee33334444-ffffff.json"), "w", encoding="utf-8") as f:
    json.dump({"state": "queued", "runner_pid": os.getpid(), "runner_ctime": lq.proc_ctime(os.getpid()),
               "t_update": time.time() - 3600}, f)
res = safe(lq.doctor, fix=True, now=time.time())
st1, st2 = lq.ticket_read("eeee11112222-ffffff") or {}, lq.ticket_read("eeee33334444-ffffff") or {}
check("doctor: a ticket whose runner is gone is marked lost", st1.get("state") == "lost", str(st1)[:80])
check("doctor: control - a ticket whose runner lives is left queued", st2.get("state") == "queued", str(st2)[:80])

# d-de20e5: trees with no session marker are attributed (queued runner; working folder)
proot = os.path.join(os.path.expanduser("~"), "Projects")
os.environ["LOADQ_PROJECTS_ROOT"] = proot  # the projects-root setting: a session there claims no project beneath
cwds = {1: os.path.join(proot, "ProjA"), 2: proot, 10: os.path.join(proot, "ProjA", "frontend"), 11: os.path.join(proot, "ProjB"),
        12: proot, 13: os.path.join(proot, "ProjC")}
real_cwd = lq.proc_cwd
lq.proc_cwd = lambda pid: cwds.get(pid)
t_old = time.time() - 7200
P = lambda pid, name, cmd, ppid=0: {"pid": pid, "ppid": ppid, "name": name, "ctime": t_old, "cmd": cmd, "priv": 1 << 20, "cpu": 0}
procs = [P(1, "claude.exe", "claude --resume=11111111-2222-3333-4444-555555555555"), P(2, "claude.exe", "claude"),
         P(10, "node.exe", "node vite"), P(11, "node.exe", "node server.js"), P(12, "tail.exe", "tail -f x"),
         P(13, "python.exe", 'C:/Python314/python.exe "C:/x/loadq.py" run --ticket abc --cpu 2 -- pytest'),
         P(14, "python.exe", "python worker.py")]
try:
    rows = {r["pid"]: r["owner"] for r in lq.classify(procs, time.time(), 60, {})}
finally:
    lq.proc_cwd = real_cwd
check("orphans: a loadq ticket runner is a queued run, not an orphan", rows.get(13) == "queued run", str(rows))
check("orphans: a tree inside a live session's project folder belongs to it", rows.get(10) == "session alive", str(rows))
check("orphans: a tree in a folder no session works in is 'probably gone'", rows.get(11) == "probably gone", str(rows))
check("orphans: control - a session at the projects root claims only its own folder", rows.get(12) == "session alive", str(rows))
check("orphans: control - with no folder known it stays unknown", rows.get(14) == "unknown", str(rows))

# d-ff3fe0 / d-f6f302: evidence for the commit ceiling - paging by commit band, and waits a headroom rule would admit
ce = getattr(lq, "ceiling_evidence", None)
evs = [{"ev": "tick", "pages_in_s": p, "commit": cr} for p, cr in ((100, 1.2), (300, 1.3), (5000, 2.2), (7000, 2.3))]
evs += [{"ev": "waiting", "why": "memory commit 2.0x RAM >= ceiling 1.5x", "headroom_mb": 15000, "asked_mb": 2000},
        {"ev": "waiting", "why": "memory commit 2.1x RAM >= ceiling 1.5x", "headroom_mb": 5000, "asked_mb": 2000},
        {"ev": "waiting", "why": "CPU tokens 8+2 > 8", "headroom_mb": 15000, "asked_mb": 100}]
out = "\n".join(safe(ce, evs) or []) if ce else ""
check("report: paging is shown per memory-commit band", "0-1.5x: n=2" in out and "2.1-x: n=2" in out, out[:160])
check("report: a commit-held wait with headroom to spare counts as one a headroom rule would admit",
      "commit ceiling: 2;" in out and "would have admitted 1" in out, out[-160:])
check("report: control - no gauge data gives no evidence lines", ce is not None and (safe(ce, [{"ev": "tick"}]) == []))
pp = getattr(lq, "pages_in_per_s", None)
v = safe(pp, 0.2) if pp else None
check("gauge: paging counter reads a number on this machine", isinstance(v, float) and v >= 0, str(v))

# 2026-11-18: `install` failed once on a brief Windows lock (WinError 5); every replace now waits it out
rr = getattr(lq, "replace_retry", None)
real_replace, calls = os.replace, {"n": 0}
def flaky(a, b, limit):
    calls["n"] += 1
    if calls["n"] <= limit:
        raise PermissionError(5, "Access is denied")
    return real_replace(a, b)
src_f, dst_f = os.path.join(td, "rr.src"), os.path.join(td, "rr.dst")
pathlib.Path(src_f).write_text("new"); pathlib.Path(dst_f).write_text("old")
lq.os.replace = lambda a, b: flaky(a, b, 3)
try:
    r = safe(rr, src_f, dst_f, pause=0.001) if rr else "missing"
finally:
    lq.os.replace = real_replace
check("replace: a brief lock is waited out", r is None and pathlib.Path(dst_f).read_text() == "new", str(r))
pathlib.Path(src_f).write_text("new2"); calls["n"] = 0
lq.os.replace = lambda a, b: flaky(a, b, 10 ** 6)
try:
    r = safe(rr, src_f, dst_f, tries=5, pause=0.001) if rr else "missing"
finally:
    lq.os.replace = real_replace
check("replace: control - a lock that stays is reported, not swallowed", isinstance(r, str) and "PermissionError" in r
      and calls["n"] == 5 and pathlib.Path(dst_f).read_text() == "new", str(r)[:80])

# d-edd9c6: a notice before the time limit; an idle run is traced once per idle stretch, never stopped
wb, ist = getattr(lq, "warn_before", None), getattr(lq, "idle_step", None)
check("limit: warned 5 min before a 60-min limit, a quarter before a short one",
      wb is not None and wb(60) == 300 and wb(4) == 60, str(wb and (wb(60), wb(4))))
seq = []
if ist:
    st, noted, t = None, False, 0.0
    for rate in [0.5, 0.0, 0.0] + [0.0] * 20 + [0.3, 0.0]:
        st, noted, em = ist(st, t, t + 30, rate, noted); t += 30; seq.append(em)
hits = [(i, e) for i, e in enumerate(seq) if e is not None]
check("idle: traced once after 10 idle minutes", len(hits) == 1 and hits[0][1] == 10.0, str(hits))
check("idle: control - CPU use ends the stretch (no trace before 10 idle minutes)",
      ist is not None and ist(None, 0, 30, 0.5, False) == (None, False, None)
      and ist(0.0, 0, 570, 0.0, False)[2] is None, str(ist and ist(0.0, 0, 570, 0.0, False)))

# 2026-11-18: a second top-level IDLE_S (sessions, 2 h) silently replaced the run-idle one; no name twice
import ast as _ast, collections as _co
_seen = _co.defaultdict(list)
for _nd in _ast.parse(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8")).body:
    _nm = ([_nd.name] if isinstance(_nd, (_ast.FunctionDef, _ast.AsyncFunctionDef, _ast.ClassDef)) else
           [x.id for tg in _nd.targets for x in _ast.walk(tg) if isinstance(x, _ast.Name)] if isinstance(_nd, _ast.Assign) else
           [_nd.target.id] if isinstance(_nd, _ast.AnnAssign) and isinstance(_nd.target, _ast.Name) else [])
    for _x in _nm:
        _seen[_x].append(_nd.lineno)
_dup = {k: v for k, v in _seen.items() if len(v) > 1}
check("source: no top-level name is defined twice", not _dup and len(_seen) > 100, str(_dup)[:120])

# d-032000 (owner 2026-11-18 "Yes, stop them"): a tree is proven left behind when no session that could own it
# was running when it started; only proven trees are stopped, and the scheduled tick stops them
now_ = time.time()
U1 = "05ec8bce-27ff-44f5-b3c9-de154fc71057"
course = os.path.join(os.path.expanduser("~"), "Dropbox", "Teaching", "Course A")
other = os.path.join(proot, "ProjD")
TP = lambda pid, ct: {"pid": pid, "ppid": 0, "name": "tail.exe", "ctime": ct, "priv": 1 << 20, "cpu": 0,
                      "cmd": f'tail -f C:/Users/x/AppData/Local/Temp/claude/1a4ad33a1bb4f482/{U1}/tasks/b1.output'}
S = lambda pid, ct: {"pid": pid, "ppid": 0, "name": "claude.exe", "ctime": ct, "priv": 1 << 20, "cpu": 0, "cmd": "claude --output-format x"}
fold = {U1: {lq.project_folder_name(course) if hasattr(lq, "project_folder_name") else "c--x"}}
cw2 = {50: course, 51: other, 60: os.path.join(proot, "ProjE"), 61: proot}
lq.proc_cwd = lambda pid: cw2.get(pid)
def cls(procs):
    try:
        return {r["pid"]: r["owner"] for r in lq.classify(procs, now_, 60, {U1: now_ - 6 * 3600}, fold)}
    except TypeError as e:  # older classify takes no folder index
        return {"error": str(e)}
try:
    r_after = cls([TP(10, now_ - 40 * 3600), S(50, now_ - 7 * 3600)])
    r_before = cls([TP(10, now_ - 40 * 3600), S(50, now_ - 50 * 3600)])
    r_elsewhere = cls([TP(10, now_ - 40 * 3600), S(51, now_ - 50 * 3600)])
    qr = dict(TP(12, now_ - 4 * 3600), name="python.exe",
              cmd=f"python C:/x/loadq.py run --ticket ab -- bash C:/Users/x/AppData/Local/Temp/claude/8c/{U1}/scratchpad/qa.sh")
    r_queued = cls([qr, S(51, now_ - 50 * 3600)])
    FP = lambda pid, ct: {"pid": pid, "ppid": 0, "name": "tail.exe", "ctime": ct, "priv": 1 << 20, "cpu": 0, "cmd": "tail -f x.log"}
    r_cwd_new = cls([FP(60, now_ - 40 * 3600), S(61, now_ - 7 * 3600)])
    r_cwd_old = cls([FP(60, now_ - 40 * 3600), S(61, now_ - 50 * 3600)])
finally:
    lq.proc_cwd = real_cwd
check("orphans: a tree older than the only id-less session in its records folder is proven left behind",
      r_after.get(10) == "session gone", str(r_after))
check("orphans: control - an id-less session there that was already running could own it (not proven)",
      r_before.get(10) == "probably gone", str(r_before))
check("orphans: an id-less session in another folder cannot own it", r_elsewhere.get(10) == "session gone", str(r_elsewhere))
check("orphans: a loadq runner whose command names a session task folder is a queued run", r_queued.get(12) == "queued run", str(r_queued))
check("orphans: a folder-attributed tree older than every session at or above its folder is proven",
      r_cwd_new.get(60) == "session gone", str(r_cwd_new))
check("orphans: control - a session at the projects root already running then could own it",
      r_cwd_old.get(60) == "probably gone", str(r_cwd_old))

# stopping: only proven trees, each traced; the scheduled tick asks for stopping
stopped = []
real_lp, real_cl, real_st = lq.list_procs, lq.classify, lq.stop_tree
lq.list_procs = lambda: []
lq.classify = lambda *a, **k: [
    {"pid": 101, "owner": "session gone", "age_h": 40, "priv_mb": 6, "procs": 1, "cmd": "tail -f a", "name": "tail.exe"},
    {"pid": 102, "owner": "probably gone", "age_h": 40, "priv_mb": 6, "procs": 1, "cmd": "tail -f b", "name": "tail.exe"},
    {"pid": 103, "owner": "queued run", "age_h": 4, "priv_mb": 6, "procs": 1, "cmd": "loadq run", "name": "python.exe"}]
lq.stop_tree = lambda pid, procs=None: (stopped.append(pid), 1)[1]
try:
    so, sys.stdout = sys.stdout, io.StringIO()
    try:
        lq.cmd_orphans(argparse.Namespace(min_age=60, kill=True, log=False, quiet=True))
    finally:
        sys.stdout = so
finally:
    lq.list_procs, lq.classify, lq.stop_tree = real_lp, real_cl, real_st
check("orphans --kill: stops only trees proven left behind", stopped == [101], str(stopped))
seen_args = {}
saved = {k: getattr(lq, k) for k in ("cmd_orphans", "doctor", "daily_report", "pages_in_per_s")}
lq.cmd_orphans = lambda a: seen_args.update(vars(a)) or 0
lq.doctor = lambda **k: {}
lq.daily_report = lambda now, **k: ""
lq.pages_in_per_s = lambda *a: 0.0
try:
    lq.cmd_tick(argparse.Namespace())
finally:
    for k, v in saved.items():
        setattr(lq, k, v)
check("tick: the scheduled task only reports leftovers (consult r4: no stop without proof)", seen_args.get("kill") is False, str(seen_args))

# 2026-11-18: the daily report used the trace before reading it (UnboundLocalError), and no check ran the
# whole report; run it end to end in this scratch home, with the new lines fed real-shaped trace events
with open(os.path.join(lq.home(), "trace.jsonl"), "a", encoding="utf-8") as fh:
    for e in ({"ev": "limit_warn", "lease": "x"}, {"ev": "idle", "lease": "x", "idle_min": 10.0},
              {"ev": "tick", "pages_in_s": 900.0, "commit": 2.0, "headroom_mb": 15000},
              {"ev": "orphan_stop", "root": 1, "stopped": 1}):
        fh.write(json.dumps(dict(e, t=time.time() - 60)) + "\n")
rep = safe(lq.daily_report, time.time(), with_canary=False)
check("report: the whole daily report runs", isinstance(rep, str) and rep.startswith("# loadq daily report"), str(rep)[:120])
check("report: shows the limit notice and idle runs", isinstance(rep, str) and "Warned 5 min before the limit: 1" in rep
      and "10+ min: 1" in rep, str(rep)[-200:])
check("report: shows leftover trees stopped", isinstance(rep, str) and "Leftover trees stopped: " in rep, str(rep)[-200:])

# 2026-11-19 04:17: a bash in a live session's scratchpad (id only in its working folder) was stopped as
# "session gone". Class: every way the owning session's evidence can sit where the rule does not look, or a
# rule that takes a folder or a shell mark as proof. Each member below fails on the 2026-11-18 code.
U2 = "0c2bec5f-eb05-4c70-92ee-fc94720583b6"
scratch = f"C:/Users/x/AppData/Local/Temp/claude/79672d552a438cfa/{U2}/scratchpad/rcheck3"
BP = lambda pid, ppid, ct, cmd="bash -c x": {"pid": pid, "ppid": ppid, "name": "bash.exe", "ctime": ct, "priv": 1 << 20, "cpu": 0, "cmd": cmd}
cw3 = {70: scratch, 71: "C:/Users/x/Documents/Teaching", 72: scratch, 80: proot, 81: proot,
       90: "C:/Users/x/AppData/Local/Temp/elsewhere"}
lq.proc_cwd = lambda pid: cw3.get(pid)
def cls3(procs, tmt):
    return {r["pid"]: r["owner"] for r in lq.classify(procs, now_, 60, tmt, {U2: {"c--users-x-projects"}})}
try:
    fresh_t = {U2: now_ - 600}      # the session wrote to its records 10 min ago
    stale_t = {U2: now_ - 6 * 3600}
    m_alive = cls3([BP(70, 0, now_ - 4300), S(80, now_ - 16 * 3600)], fresh_t)
    m_child = cls3([BP(71, 0, now_ - 4300), BP(72, 71, now_ - 4290), S(80, now_ - 16 * 3600)], fresh_t)
    m_idgone = cls3([BP(70, 0, now_ - 4300), S(81, now_ - 1 * 3600)], stale_t)
    mark = f"bash -c source C:/Users/x/.claude/shell-snapshots/snapshot-bash-{int((now_ - 9 * 3600) * 1000)}-abc.sh"
    m_mark = cls3([BP(73, 0, now_ - 4300, mark), S(80, now_ - 20 * 3600)], stale_t)
    m_mark_ctl = cls3([BP(73, 0, now_ - 4300, mark), S(80, now_ - 1 * 3600)], stale_t)
    m_fold = cls3([BP(90, 0, now_ - 4300), S(80, now_ - 16 * 3600)], stale_t)
    m_fold_ctl = cls3([BP(90, 0, now_ - 4300), S(80, now_ - 1 * 3600)], stale_t)
finally:
    lq.proc_cwd = real_cwd
check("orphans: a tree running in a live session's scratchpad (id only in its folder) is that session's",
      m_alive.get(70) == "session alive", str(m_alive))
check("orphans: a child working in a live session's scratchpad makes the whole tree that session's",
      m_child.get(71) == "session alive", str(m_child))
check("orphans: control - scratchpad id of an ended session, no session that could own it older: proven",
      m_idgone.get(70) == "session gone", str(m_idgone))
check("orphans: a shell mark not near any session start is not proof while an older session runs",
      m_mark.get(73) == "probably gone", str(m_mark))
check("orphans: control - the same mark with no session older than the tree is proven", m_mark_ctl.get(73) == "session gone", str(m_mark_ctl))
check("orphans: a folder outside every session's folder is not proof while an older session runs",
      m_fold.get(90) == "probably gone", str(m_fold))
check("orphans: control - that folder with no session older than the tree is proven", m_fold_ctl.get(90) == "session gone", str(m_fold_ctl))

# Sol r4 #3: an attempted stop that stopped nothing was traced and counted as a stopped tree
real_lp, real_cl, real_st, real_tr = lq.list_procs, lq.classify, lq.stop_tree, lq.trace
traced = []
lq.list_procs = lambda: []
lq.classify = lambda *a, **k: [{"pid": 201, "owner": "session gone", "age_h": 2, "priv_mb": 5, "procs": 1, "cmd": "x", "name": "bash.exe"}]
lq.stop_tree = lambda pid, procs=None: 0
lq.trace = lambda ev, **k: traced.append(ev)
try:
    so, sys.stdout = sys.stdout, io.StringIO()
    try:
        lq.cmd_orphans(argparse.Namespace(min_age=60, kill=True, log=False, quiet=True))
    finally:
        sys.stdout = so
finally:
    lq.list_procs, lq.classify, lq.stop_tree, lq.trace = real_lp, real_cl, real_st, real_tr
check("orphans --kill: a stop that stopped nothing is not traced as a stop", "orphan_stop" not in traced, str(traced))

print(f"{n - len(fails)}/{n} pass")
sys.exit(1 if fails else 0)
