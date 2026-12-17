"""Round 24 checks (consult round 14, 2026-12-14): loadq writing to things that are not its own.
Members: settings.json (a user's command inside loadq's hook entry, a "hooks" value of another shape, an edit saved
while loadq writes, the file kept readable), the scheduled task (a task of the same name that is not loadq's is
neither replaced nor removed; removing loadq's own works and reports failure), the session-end Docker default, a
released loadq.exe's self-check. Runs in a throwaway LOADQ_HOME; the task checks use a throwaway task name and
remove what they made. Usage: python r24_checks.py PATH_TO_loadq.py"""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__))); import scratch
import contextlib, importlib.util, io, json, os, subprocess, sys, uuid

path = os.path.abspath(sys.argv[1])
res = []


def check(name, ok, detail=""):
    res.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail else ""))


d = scratch.mkdtemp(prefix="loadq-r24-")
os.environ["LOADQ_HOME"] = d
spec = importlib.util.spec_from_file_location("lq", path)
lq = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lq)
NW = 0x08000000


def setup(*args):
    with contextlib.redirect_stdout(io.StringIO()) as o, contextlib.redirect_stderr(io.StringIO()) as e:
        rc = lq.main(["setup", *args])
    return rc, o.getvalue() + e.getvalue()


sp = os.path.join(d, "settings.json")
USER_CMD = {"type": "command", "command": "echo my-own-hook"}
# ---- a user's command in the same entry as loadq's
lq.main  # noqa
ent = lq.hook_entries(lq.self_cmd(), lq.notice_dir())["PreToolUse"]
shared = {"hooks": {"PreToolUse": [{"matcher": ent["matcher"], "hooks": [USER_CMD] + ent["hooks"]}]}, "theme": "dark"}
with open(sp, "w", encoding="utf-8") as fh:
    json.dump(shared, fh)
rc, out = setup("hooks", "--remove", "--settings", sp)
after = json.load(open(sp, encoding="utf-8"))
pre = (after.get("hooks") or {}).get("PreToolUse") or []
check("hooks --remove: a user's command in loadq's entry stays", rc == 0 and len(pre) == 1 and pre[0]["hooks"] == [USER_CMD],
      json.dumps(after)[:200])
check("hooks --remove: ...and loadq's own command is gone", lq.HOOK_TAG not in json.dumps(after))
check("hooks --remove: control - other settings untouched", after.get("theme") == "dark")
rc, out = setup("hooks", "--settings", sp)
after = json.load(open(sp, encoding="utf-8"))
check("hooks: install then keeps the user's command and adds loadq's", rc == 0 and "my-own-hook" in json.dumps(after)
      and lq.HOOK_TAG in json.dumps(after))
check("hooks: the file stays readable (indented)", "\n  " in open(sp, encoding="utf-8").read())
rc, out = setup("hooks", "--settings", sp)
check("hooks: a re-run does not duplicate", json.dumps(json.load(open(sp, encoding="utf-8"))).count(lq.HOOK_TAG) == 2)

# ---- a hooks value of another shape: refused, nothing written
for bad in ({"hooks": ["x"]}, {"hooks": {"PreToolUse": {"a": 1}}}):
    with open(sp, "w", encoding="utf-8") as fh:
        json.dump(bad, fh)
    before = open(sp, encoding="utf-8").read()
    rc, out = setup("hooks", "--settings", sp)
    check(f"hooks: odd shape {json.dumps(bad)} refused, file unchanged", rc == 1 and open(sp, encoding="utf-8").read() == before, out[:120])

# ---- an edit saved by another program while loadq writes
with open(sp, "w", encoding="utf-8") as fh:
    json.dump({"theme": "light"}, fh)
real_apply, calls = lq.apply_hooks, []


def racing_apply(settings, argv, remove=False):
    calls.append(1)
    if len(calls) == 1:  # someone saves the file between loadq's read and its write
        with open(sp, "w", encoding="utf-8") as fh:
            json.dump({"theme": "light", "model": "edited-meanwhile"}, fh, indent=4)
    return real_apply(settings, argv, remove)


lq.apply_hooks = racing_apply
try:
    rc, out = setup("hooks", "--settings", sp)
finally:
    lq.apply_hooks = real_apply
after = json.load(open(sp, encoding="utf-8"))
check("hooks: an edit saved meanwhile is kept (loadq starts again from it)",
      rc == 0 and after.get("model") == "edited-meanwhile" and lq.HOOK_TAG in json.dumps(after), json.dumps(after)[:160])
check("hooks: ...it took a second pass", len(calls) == 2, len(calls))

# ---- the session-end Docker default and a released exe's self-check
check("session_end_docker: default is report (ownership is only inferred)", lq.DEFAULTS["session_end_docker"] == "report")
sys.frozen = True
try:
    frozen_issues = lq.install_issues(0)
finally:
    del sys.frozen
check("self-check: a released loadq.exe reports no 'installed copy' issue", frozen_issues == [], frozen_issues)

# ---- the scheduled task: a same-named task that is not loadq's
name = "loadq-r24-" + uuid.uuid4().hex[:8]
os.environ["LOADQ_TASK_NAME"] = name


def ps(script):
    return subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], capture_output=True,
                          text=True, creationflags=NW, timeout=120)


def task_desc():
    r = ps(f"(Get-ScheduledTask -TaskName '{name}' -ErrorAction SilentlyContinue).Description")
    return r.stdout.strip()


if os.name == "nt":
    mk = ps(f"$a = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument '/c exit 0'; "
            f"Register-ScheduledTask -TaskName '{name}' -Action $a -Description 'someone else' | Out-Null")
    try:
        check("task: control - the other program's task exists", mk.returncode == 0 and task_desc() == "someone else", mk.stderr[:160])
        rc, out = setup("tick")
        check("task: setup does not replace a task of that name that is not loadq's", rc == 1 and task_desc() == "someone else", out[:160])
        rc, out = setup("tick", "--remove")
        check("task: --remove leaves it too, and says it failed", rc == 1 and task_desc() == "someone else", out[:160])
        ps(f"Unregister-ScheduledTask -TaskName '{name}' -Confirm:$false")
        rc, out = setup("tick")
        check("task: with no such task, setup registers loadq's", rc == 0 and task_desc().startswith("loadq:"), out[:160])
        rc, out = setup("tick", "--remove")
        check("task: --remove removes loadq's own", rc == 0 and task_desc() == "", out[:160])
        rc, out = setup("tick", "--remove")
        check("task: --remove with nothing there is fine", rc == 0, out[:160])
    finally:
        ps(f"Unregister-ScheduledTask -TaskName '{name}' -Confirm:$false -ErrorAction SilentlyContinue")
# ---- what hooks and the task are told to run: the stable bin path, not the versioned app folder an update removes
if os.name == "nt":
    app = os.path.join(d, "app-1.0.0-abc")
    os.makedirs(app)
    exe = os.path.join(app, "loadq.exe")
    open(exe, "wb").close()
    j = subprocess.run(["cmd", "/c", "mklink", "/J", os.path.join(d, "bin"), app], capture_output=True, creationflags=NW)
    sys.frozen, old_exe = True, sys.executable
    try:
        sys.executable = exe
        via_bin = lq.self_cmd()
        sys.executable = os.path.join(d, "elsewhere", "loadq.exe")
        other = lq.self_cmd()
    finally:
        del sys.frozen
        sys.executable = old_exe
    check("self_cmd: an installed loadq.exe is named by the stable bin path", j.returncode == 0
          and via_bin == [os.path.join(d, "bin", "loadq.exe")], via_bin)
    check("self_cmd: control - an exe not under an app- folder is named as it is",
          other == [os.path.join(d, "elsewhere", "loadq.exe")], other)
# ---- a round that starts a start-now run starts nothing else (the rule decided without counting it)
cands = [{"id": "aaa", "force": 0, "ver": lq.PROTO}, {"id": "bbb", "force": 1, "ver": lq.PROTO}]
why = {}
go = lq.apply_controls(["aaa"], cands, why, None)
check("start-now round: only the forced run starts this round", go == ["bbb"] and "next round" in why.get("aaa", ""), (go, why))
check("start-now round: control - with no forced run, the rule's choice stands",
      lq.apply_controls(["aaa"], cands[:1], {}, None) == ["aaa"])
# ---- bump reaches the run itself: a batch run bumped while it waits runs (and is recorded) at the new priority
import time
with open(os.path.join(d, "config.json"), "w", encoding="utf-8") as fh:
    json.dump({"cpu_tokens": 1, "mem_floor_mb": 1}, fh)
env = dict(os.environ, LOADQ_HOME=d)
env.pop("CLAUDE_CODE_SESSION_ID", None)
env.pop("LOADQ_LEASE", None)
blk = subprocess.Popen([sys.executable, path, "run", "--cpu", "1", "--mem", "10", "--label", "r24-blocker", "--",
                        sys.executable, "-c", "import time; time.sleep(8)"], env=env, creationflags=NW,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
time.sleep(2.5)
wtr = subprocess.Popen([sys.executable, path, "run", "--cpu", "1", "--mem", "10", "--prio", "batch", "--label", "r24-bumped",
                        "--", sys.executable, "-c", "pass"], env=env, creationflags=NW,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
lid = None
for _ in range(40):
    c = lq.db()
    row = c.execute("SELECT id, state FROM lease WHERE label='r24-bumped'").fetchone()
    c.close()
    if row and row["state"] == "wait":
        lid = row["id"]
        break
    time.sleep(0.25)
rc_b = lq.main(["bump", lid, "--prio", "interactive"]) if lid else None
blk.wait(60)
wtr.wait(60)
c = lq.db()
h = c.execute("SELECT prio FROM history WHERE label='r24-bumped'").fetchone()
c.close()
os.remove(os.path.join(d, "config.json"))
check("bump: control - the run really waited behind the blocker and was bumped", lid is not None and rc_b == 0, lid)
check("bump: the run is recorded at the bumped priority (interactive)", h is not None and h["prio"] == 0,
      None if h is None else h["prio"])
print(f"\n{sum(res)}/{len(res)} passed")
sys.exit(0 if all(res) else 1)
