"""Feature walk (2026-12-17, the owner: "check all features within loadq to make sure they're working as intended").
Every one of loadq's commands, run through the real command line the way a person or a session runs it, in a
throwaway state folder and a throwaway Claude settings folder, each with what it must do. Four commands had no
check that ran them at all (analyze, width, orphans, hogs). `install` is covered by install_checks.py and the
installer by packaging/test_install.py; this walk does not install anything, create a scheduled task, or stop a
process it did not start (orphans and hogs only list).

Usage: python measure/r28_features.py [path to loadq.py]   ~90 s.
"""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__))); import scratch  # d-3914e5
import json
import os
import subprocess
import sys
import time
import uuid
import zipfile

here = os.path.dirname(os.path.abspath(__file__))
repo = os.path.dirname(here)
path = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else os.path.join(repo, "src", "loadq.py"))
for v in ("LOADQ_LEASE", "LOADQ_GROUP", "CLAUDE_PID", "CLAUDE_CODE_SESSION_ID", "LOADQ_WIDTH", "LOADQ_PROJECTS_ROOT"):
    os.environ.pop(v, None)
HOME = scratch.mkdtemp("loadq-r28-")
WORK = scratch.mkdtemp("loadq-r28-work-")
CDIR = os.environ["CLAUDE_CONFIG_DIR"]  # the helper's throwaway folder
os.environ["LOADQ_HOME"] = HOME
with open(os.path.join(HOME, "config.json"), "w") as fh:
    json.dump({"cpu_tokens": 1, "min_lane": 1, "mem_floor_mb": 0, "commit_ratio_ceiling": 99, "poll_s": 0.2,
               "default_mem_mb": 1, "commit_reserve_mb": 0, "projects_root": WORK, "quick_mem_mb": 1}, fh)
A = os.path.join(WORK, "ProjA")
B = os.path.join(WORK, "ProjB")
for d in (A, B):
    os.makedirs(os.path.join(d, ".git"))
PY = sys.executable
NOWIN = 0x08000000 if os.name == "nt" else 0
S1, S2 = str(uuid.uuid4()), str(uuid.uuid4())
fails, n = [], 0
started = []


def check(name, cond, detail=""):
    global n
    n += 1
    print(("PASS " if cond else "FAIL ") + name + (f"  [{str(detail)[:260]}]" if detail else ""), flush=True)
    if not cond:
        fails.append(name)


def lq(args, cwd=None, sid=None, stdin=None, timeout=90, extra=None):
    env = dict(os.environ, **(extra or {}))
    env.pop("CLAUDE_CODE_SESSION_ID", None)
    if sid:
        env["CLAUDE_CODE_SESSION_ID"] = sid
    r = subprocess.run([PY, path] + args, capture_output=True, text=True, encoding="utf-8", errors="replace",
                       creationflags=NOWIN, timeout=timeout, cwd=cwd or WORK, env=env, input=stdin,
                       stdin=None if stdin is not None else subprocess.DEVNULL)
    return r


def js(args, **k):
    r = lq(args + ["--json"], **k)
    try:
        return r, json.loads(r.stdout)
    except ValueError:
        return r, None


def ticket(r):
    t = (r.stdout or "").split()[0] if (r.stdout or "").split() else None
    if t:
        started.append(t)
    return t


def row_of(st, t):
    return next((x for x in (st or {}).get("leases", []) if x.get("ticket") == t), None)


def wait_state(t, want, secs=20):
    for _ in range(int(secs / 0.25)):
        _, st = js(["status", "--fast"])
        rw = row_of(st, t)
        if rw and rw.get("state") == want:
            return rw
        time.sleep(0.25)
    return None


SLEEP = lambda s: [PY, "-c", f"import time; time.sleep({s})"]
real_settings = os.path.join(os.path.expanduser("~"), ".claude", "settings.json")
real_before = open(real_settings, "rb").read() if os.path.exists(real_settings) else None

# ---- version, status, width
r = lq(["version"])
check("version: prints the version", r.returncode == 0 and r.stdout.split()[-1][:1].isdigit(), r.stdout)
r = lq(["status"])
check("status: the text view runs", r.returncode == 0 and "budget" in r.stdout, r.stdout[:200] + r.stderr[-200:])
r, st = js(["status"])
check("status --json: parses, with leases, levels and priorities", r.returncode == 0 and st is not None
      and {"leases", "levels", "priorities", "config", "pressure"} <= set(st), (r.returncode, r.stderr[-200:]))
r = lq(["width"])
check("width: prints how many workers a pool may use now", r.returncode == 0 and r.stdout.strip().split()[0].isdigit(), r.stdout)

# ---- set-floor, pause/resume, present
r = lq(["set-floor", "0.5"])
_, st = js(["status", "--fast"])
check("set-floor: the memory floor becomes 512 MB", r.returncode == 0 and st["config"]["mem_floor_mb"] == 512,
      (r.stdout, st["config"].get("mem_floor_mb")))
lq(["set-floor", "0"])
r = lq(["pause", "--hours", "1"])
_, st = js(["status", "--fast"])
check("pause: status shows the queue paused", r.returncode == 0 and bool(st.get("paused")), (r.stdout, st.get("paused")))
r = lq(["resume"])
_, st = js(["status", "--fast"])
check("resume: no longer paused", r.returncode == 0 and not st.get("paused"), (r.stdout, st.get("paused")))
r = lq(["present", "on", "--hours", "1"])
r2 = lq(["present", "status"])
check("present on: presenting mode is on", r.returncode == 0 and "on" in r2.stdout.lower(), r2.stdout)
r = lq(["present", "off"])
r2 = lq(["present", "status"])
check("present off: presenting mode is off", r.returncode == 0 and "off" in r2.stdout.lower(), r2.stdout)

# ---- submit, wait, the line, project priority, bump, start-now, cancel
r = lq(["submit", "--label", "f-hold", "--", *SLEEP(40)], cwd=A, sid=S1)
t_hold = ticket(r)
check("submit: returns a ticket", r.returncode == 0 and t_hold and "-" in t_hold, r.stdout + r.stderr)
check("submit: the first run starts (one CPU token free)", wait_state(t_hold, "run") is not None)
r = lq(["submit", "--label", "f-b", "--", *SLEEP(31)], cwd=B, sid=S2)
t_b = ticket(r)
time.sleep(0.3)
r = lq(["submit", "--label", "f-a", "--", *SLEEP(32)], cwd=A, sid=S1)
t_a = ticket(r)
wa, wb = wait_state(t_a, "wait"), wait_state(t_b, "wait")
check("submit: later runs wait while the token is taken", wa is not None and wb is not None)
r = lq(["submit", "--label", "f-a", "--", *SLEEP(32)], cwd=A, sid=S1)
check("submit: the same work again attaches to its ticket (no second copy)", "attached" in r.stdout and t_a in r.stdout, r.stdout)
_, st = js(["status"])
pa, pb = (row_of(st, t_a) or {}).get("queue_pos"), (row_of(st, t_b) or {}).get("queue_pos")
check("line: without priorities the older waiting run is first", pb is not None and pa is not None and pb < pa, (pa, pb))
r = lq(["bump", "--project"], cwd=os.path.join(A))
_, st = js(["status"])
ra, rb = row_of(st, t_a) or {}, row_of(st, t_b) or {}
check("bump --project (this folder): the project's waiting run ranks higher and moves ahead",
      r.returncode == 0 and ra.get("eff_prio") == 0 and ra.get("queue_pos", 9) < rb.get("queue_pos", 0),
      (r.stdout.strip(), ra.get("eff_prio"), ra.get("queue_pos"), rb.get("queue_pos")))
proj = {p["name"]: p for p in st["priorities"]["projects"]}
check("priorities: ProjA shows its setting and its runs, ProjB none",
      proj.get("ProjA", {}).get("level") is not None and proj["ProjA"]["waiting"] == 1 and proj["ProjA"]["running"] == 1
      and proj.get("ProjB", {}).get("level") is None, proj)
r = lq(["bump", "--list"])
check("bump --list: names the project setting", r.returncode == 0 and "ProjA" in r.stdout, r.stdout)
r = lq(["bump", "--session", S2, "--prio", "interactive"])
_, st = js(["status"])
rb = row_of(st, t_b) or {}
check("bump --session ID: that session's run ranks higher", r.returncode == 0 and rb.get("eff_prio") == 0,
      (r.stdout, r.stderr, rb.get("eff_prio")))
r = lq(["bump", "--session", S2, "--clear"])
r2 = lq(["bump", "--project", "ProjA", "--clear"])
_, st = js(["status"])
check("bump --clear: both settings removed (project by name)", r.returncode == 0 and r2.returncode == 0
      and not st["levels"], (r.stdout, r2.stdout, st["levels"]))
r = lq(["bump", t_b, "--prio", "interactive"])
_, st = js(["status"])
check("bump ID --prio: the entry's own priority changes", r.returncode == 0 and (row_of(st, t_b) or {}).get("prio") == 0,
      (r.stdout, r.stderr))
r = lq(["bump", t_b, "--hours", "0", "--project"])
check("bump: --hours 0 is refused", r.returncode == 2, r.stderr)
r, det = js(["detail", t_a])
check("detail ID --json: the entry with why it waits and its command", r.returncode == 0 and det
      and det.get("entry", {}).get("why") and "sleep" in json.dumps(det.get("entry", {}).get("cmd") or ""),
      (r.returncode, r.stderr[-200:], (det or {}).get("entry", {}).get("why")))
r, an = js(["analyze"])
check("analyze --json: runs and lists findings about the queue", r.returncode == 0 and isinstance(an, list) and an,
      (r.returncode, r.stderr[-200:]))
r = lq(["analyze"])
check("analyze: the text view runs", r.returncode == 0 and r.stdout.strip(), r.stderr[-200:])
r = lq(["start-now", t_a])
check("start-now: the waiting run starts at once", r.returncode == 0 and wait_state(t_a, "run") is not None,
      r.stdout + r.stderr)
notes_dir = os.path.join(HOME, "notices")
nt = [f for f in os.listdir(notes_dir)] if os.path.isdir(notes_dir) else []
check("start-now: the session that queued it gets a note", any(f.startswith(S1 + ".") for f in nt), nt)
r = lq(["cancel", t_b])
r2 = lq(["wait", t_b, "--timeout", "10"])
check("cancel + wait: the cancelled ticket reports exit 130", r.returncode == 0 and r2.returncode == 130,
      (r.stdout, r2.returncode, r2.stdout[-200:]))
r = lq(["submit", "--label", "f-b", "--", *SLEEP(31)], cwd=B, sid=S2)
check("cancel: the same command queued again by the session is refused (the user cancelled it)",
      r.returncode == 2 and "cancelled" in r.stderr, (r.returncode, r.stderr))
for t in (t_hold, t_a):
    lq(["cancel", t], sid=S1)  # the session's own cancels: nothing sticks

# ---- a quick run end to end: run, wait, history, trace
r = lq(["submit", "--quick", "--label", "f-quick", "--", PY, "-c", "print('feature-walk-ok')"], cwd=A, sid=S1)
t_q = ticket(r)
r2 = lq(["wait", t_q, "--timeout", "60"])
check("submit --quick + wait: exit 0 and the command's output", r2.returncode == 0 and "feature-walk-ok" in r2.stdout,
      (r2.returncode, r2.stdout[-300:]))
r = lq(["run", "--quick", "--", PY, "-c", "import sys; print('fg'); sys.exit(7)"], cwd=A, sid=S1)
check("run (foreground): the command's own exit code and output", r.returncode == 7 and "fg" in r.stdout, (r.returncode, r.stdout))
r, hist = js(["history", "--n", "20"])
labels = [h.get("label") for h in (hist if isinstance(hist, list) else (hist or {}).get("rows", []))]
check("history --json: the finished quick run is recorded", r.returncode == 0 and "f-quick" in labels, labels)
r = lq(["history", "--n", "5"])
check("history: the text view runs", r.returncode == 0 and r.stdout.strip(), r.stderr[-200:])
r = lq(["trace", "--ticket", t_q, "--json"])
check("trace --ticket: that ticket's events", r.returncode == 0 and "admit" in r.stdout or "start" in r.stdout, r.stdout[:200])
r = lq(["trace", "--spin"])
check("trace --spin: runs", r.returncode == 0, r.stderr[-200:])

# ---- session end: a session's waiting runs go when it ends
r = lq(["submit", "--label", "f-hold2", "--", *SLEEP(40)], cwd=A, sid=S1)
t_h2 = ticket(r)
wait_state(t_h2, "run")
# the session process: a stand-in that exits shortly (the hook acts only once that process is really gone); a
# session's commands carry its process id (CLAUDE_PID), which is how its runs are found
ses_proc = subprocess.Popen(SLEEP(300), creationflags=NOWIN)  # ended by the walk right after the hook ran
r = lq(["submit", "--label", "f-s2", "--", *SLEEP(33)], cwd=B, sid=S2, extra={"CLAUDE_PID": str(ses_proc.pid)})
t_s2 = ticket(r)
wait_state(t_s2, "wait")
os.environ["LOADQ_SESSION_PID"] = str(ses_proc.pid)
r = lq(["session-end"], sid=S2, stdin=json.dumps({"session_id": S2, "cwd": B}))
os.environ.pop("LOADQ_SESSION_PID", None)
ses_proc.kill()  # the session ends AFTER its hook ran (a 4 s stand-in had exited before the hook read it, under load)
ses_proc.wait()
r2 = lq(["wait", t_s2, "--timeout", "30"])
check("session-end: the ended session's waiting run is cancelled", r.returncode == 0 and r2.returncode == 130,
      (r.returncode, r.stdout[-200:], r2.returncode))
lq(["cancel", t_h2], sid=S1)

# ---- the hook: heavy commands are sent to the queue, light ones pass
heavy = {"tool_name": "Bash", "tool_input": {"command": "pytest -q tests"}, "session_id": S1, "cwd": A}
light = {"tool_name": "Bash", "tool_input": {"command": "git status"}, "session_id": S1, "cwd": A}
r = lq(["hook", "pre-tool"], stdin=json.dumps(heavy), sid=S1)
r2 = lq(["hook", "pre-tool"], stdin=json.dumps(light), sid=S1)
check("hook pre-tool: a heavy command gets the queue advice", r.returncode == 0 and "submit" in r.stdout, r.stdout[:200])
check("hook pre-tool: control - a light command passes silently", r2.returncode == 0 and "submit" not in r2.stdout, r2.stdout[:200])

# ---- setup (into the throwaway Claude folder only), doctor, report, tick, housekeeping views
r = lq(["setup", "hooks", "--show"])
check("setup hooks --show: prints the hooks, writes nothing", r.returncode == 0 and "pre-tool" in r.stdout
      and not os.path.exists(os.path.join(CDIR, "settings.json")), r.stdout[:200])
r = lq(["setup", "hooks"])
sp = os.path.join(CDIR, "settings.json")
txt = open(sp, encoding="utf-8").read() if os.path.exists(sp) else ""
check("setup hooks: writes loadq's hooks into the Claude settings folder", r.returncode == 0 and "pre-tool" in txt
      and "session-end" in txt, r.stdout[-200:] + r.stderr[-200:])
r = lq(["doctor"])
check("doctor: with the hooks in place it does not report them missing", "hook missing" not in r.stdout, r.stdout[-300:])
r = lq(["setup", "hooks", "--remove"])
txt = open(sp, encoding="utf-8").read() if os.path.exists(sp) else ""
check("setup hooks --remove: loadq's hooks are gone", r.returncode == 0 and "pre-tool" not in txt, txt[:200])
r = lq(["setup", "tick", "--show"])
check("setup tick --show: the task runs headless (conhost --headless or pythonw), writes nothing",
      r.returncode == 0 and ("--headless" in r.stdout or "pythonw" in r.stdout), r.stdout[:300])
bdir = scratch.mkdtemp("loadq-r28-bundle-")
r = lq(["doctor", "--bundle"], cwd=bdir)
zips = [f for f in os.listdir(bdir) if f.endswith(".zip")]
ok_zip = False
if zips:
    with zipfile.ZipFile(os.path.join(bdir, zips[0])) as z:
        ok_zip = len(z.namelist()) > 0
check("doctor --bundle: writes a report zip for an issue", r.returncode == 0 and ok_zip, (r.stdout[-200:], zips))
r = lq(["report", "--no-canary"])
check("report: the daily report runs", r.returncode == 0 and r.stdout.strip(), r.stderr[-300:])
r = lq(["tick"], timeout=300)
check("tick: the 15-minute job runs to the end", r.returncode == 0, r.stderr[-300:])
for cmd in (["reap"], ["orphans"], ["hogs", "--hours", "1"], ["who", "--seconds", "1"]):
    r = lq(cmd, timeout=120)
    check(f"{cmd[0]}: runs and prints a result (lists only)", r.returncode == 0 and (r.stdout.strip() or cmd[0] == "reap"),
          (r.returncode, r.stdout[:120], r.stderr[-200:]))

for t in started:
    lq(["cancel", t], sid=S1)
after = open(real_settings, "rb").read() if os.path.exists(real_settings) else None
check("this machine's real Claude settings were never touched", after == real_before)
print(f"{n - len(fails)}/{n} pass")
sys.exit(1 if fails else 0)
