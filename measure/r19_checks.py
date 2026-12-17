"""Round 19 checks (installer wiring, 2026-12-14): self_cmd for frozen and Python installs, the Claude Code hook
entries `loadq setup hooks` writes (run for real in bash with a recorder in place of loadq), idempotent apply and
remove that keep other hooks, refusal of an unreadable settings file, the backup, and the scheduled-task script.
Runs in a throwaway LOADQ_HOME and a throwaway settings.json; no scheduled task is registered. Each check has a
control. Usage: python r19_checks.py PATH_TO_loadq.py"""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__))); import scratch
import contextlib, glob, importlib.util, io, json, os, shutil, subprocess, sys

path = os.path.abspath(sys.argv[1])
res = []


def check(name, ok, detail=""):
    res.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail else ""))


d = scratch.mkdtemp(prefix="loadq-r19-")
os.environ["LOADQ_HOME"] = d
os.environ.pop("LOADQ_LEASE", None)
# A fake home for the whole suite: run against older code (the must-fail control), `setup hooks` without
# --settings ignored CLAUDE_CONFIG_DIR and wrote into the real ~/.claude/settings.json (2026-12-14). With home
# pointed here, code that ignores every override still writes only into this folder.
fake_home = os.path.join(d, "home")
os.makedirs(fake_home)
os.environ["USERPROFILE"] = os.environ["HOME"] = fake_home
os.environ.pop("CLAUDE_CONFIG_DIR", None)
spec = importlib.util.spec_from_file_location("lq", path)
lq = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lq)


def run(argv):
    with contextlib.redirect_stdout(io.StringIO()) as o, contextlib.redirect_stderr(io.StringIO()) as e:
        try:
            rc = lq.main(argv)
        except SystemExit as x:
            rc = x.code
    return rc, o.getvalue(), e.getvalue()


# ---- self_cmd
sc = lq.self_cmd()
check("self_cmd: a Python install re-launches this Python with this file",
      sc == [sys.executable, path], str(sc))
sys.frozen = True
try:
    check("self_cmd: a frozen build re-launches only its own exe (no .py it lacks)", lq.self_cmd() == [sys.executable])
finally:
    del sys.frozen
check("self_cmd: control - unfrozen again gives two parts", len(lq.self_cmd()) == 2)
sys.frozen = True
try:
    rcs = [run([c])[0] for c in ("--self-test", "install")]
    rc_v = run(["version"])[0]
finally:
    del sys.frozen
check("frozen: --self-test and install refuse (they need the .py scripts and Python)", rcs == [2, 2], str(rcs))
check("frozen: control - other commands still run", rc_v == 0, str(rc_v))
src = open(path, encoding="utf-8").read()
check("self_cmd: no re-launch site builds [sys.executable, __file__] by hand any more",
      src.count("[sys.executable, os.path.abspath(__file__)]") == 1)

# ---- hook entries (pure)
argv = [sys.executable, path]
he = lq.hook_entries(argv)
cmds = [h["command"] for ev in he.values() for h in ev["hooks"]]
check("hook_entries: one PreToolUse and one SessionEnd entry, each tagged",
      set(he) == {"PreToolUse", "SessionEnd"} and all(lq.HOOK_TAG in c for c in cmds))
check("hook_entries: PreToolUse covers Bash and PowerShell", he["PreToolUse"]["matcher"] == "Bash|PowerShell")
check("hook_entries: no Windows backslash reaches the bash command", all("\\\\" not in c for c in cmds))

# ---- run the generated commands for real in bash, with a recorder standing in for loadq
bash = shutil.which("bash")
rdir = os.path.join(d, "it's a dir")  # a space and an apostrophe: the quoting has to survive both
os.makedirs(rdir)
rec = os.path.join(rdir, "rec.py")
log = os.path.join(d, "rec.log")
with open(rec, "w", encoding="utf-8") as fh:
    fh.write("import sys, json\nopen(sys.argv[1], 'a', encoding='utf-8').write(json.dumps([sys.argv[2:], "
             "sys.stdin.read() if not sys.stdin.isatty() else '']) + '\\n')\n")


def bash_run(cmd, stdin):
    if os.path.exists(log):
        os.remove(log)
    r = subprocess.run([bash, "-c", cmd], input=stdin, capture_output=True, text=True, timeout=60)
    calls = [json.loads(x) for x in open(log, encoding="utf-8")] if os.path.exists(log) else []
    return r.returncode, calls, r.stderr


if not bash:
    check("bash is available to run the hook commands", False, "no bash on PATH")
else:
    rh = lq.hook_entries([sys.executable, rec, log])
    pre, end = rh["PreToolUse"]["hooks"][0]["command"], rh["SessionEnd"]["hooks"][0]["command"]
    heavy = json.dumps({"tool_name": "Bash", "tool_input": {"command": "python -m pytest -q tests"}})
    rc, calls, err = bash_run(pre, heavy)
    check("hook run: a pytest command reaches loadq with `hook pre-tool --enforce-servers`",
          rc == 0 and len(calls) == 1 and calls[0][0] == ["hook", "pre-tool", "--enforce-servers"], f"{rc} {calls} {err[:200]}")
    check("hook run: loadq gets the tool call on stdin unchanged", calls and calls[0][1] == heavy)
    rc, calls, err = bash_run(pre, json.dumps({"tool_name": "Bash", "tool_input": {"command": "ls -la"}}))
    check("hook run: control - `ls` never starts loadq, and exits 0", rc == 0 and calls == [], f"{rc} {calls} {err[:200]}")
    for c in ("Rscript a.R", "R CMD check .", "npm test", "vercel dev", "bun run x", "uvicorn app:app"):
        rc, calls, _ = bash_run(pre, json.dumps({"tool_input": {"command": c}}))
        check(f"hook run: `{c}` reaches loadq", rc == 0 and len(calls) == 1)
    rc, calls, _ = bash_run(pre, json.dumps({"tool_input": {"command": "make_report.py"}}))
    check("hook run: control - `make_report.py` (no `make `) does not", calls == [])
    rc, calls, err = bash_run(end, "")
    check("hook run: SessionEnd calls `session-end` and exits 0", rc == 0 and len(calls) == 1 and calls[0][0] == ["session-end"],
          f"{rc} {calls} {err[:200]}")

# ---- apply / remove (pure)
foreign = {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo mine"}]}
base = {"model": "x", "hooks": {"PreToolUse": [foreign], "Stop": [{"hooks": [{"type": "command", "command": "s"}]}]}}
once, rm0, add0 = lq.apply_hooks(base, argv)
twice, rm1, add1 = lq.apply_hooks(once, argv)
check("apply: adds 2 entries to a settings file with none of loadq's", (rm0, add0) == (0, 2))
check("apply: a second run replaces, never duplicates", twice == once and (rm1, add1) == (2, 2))
check("apply: other hooks and settings are kept exactly",
      once["hooks"]["PreToolUse"][0] == foreign and once["hooks"]["Stop"] == base["hooks"]["Stop"] and once["model"] == "x")
check("apply: the input dict is not modified", base["hooks"]["PreToolUse"] == [foreign] and "SessionEnd" not in base["hooks"])
gone, rm2, add2 = lq.apply_hooks(once, argv, remove=True)
check("remove: takes out only loadq's entries", gone == base and (rm2, add2) == (2, 0))
empty, _, _ = lq.apply_hooks(lq.apply_hooks({}, argv)[0], argv, remove=True)
check("remove: leaves no empty hooks object behind", empty == {})

# ---- `loadq setup hooks` end to end on a throwaway settings.json
sp = os.path.join(d, "claude", "settings.json")
rc, out, err = run(["setup", "hooks", "--settings", sp])
check("setup hooks: a missing settings.json is created with the hooks", rc == 0 and os.path.exists(sp)
      and len(json.load(open(sp, encoding="utf-8"))["hooks"]) == 2, out + err)
check("setup hooks: no backup when there was nothing to back up", not glob.glob(sp + ".bak-*"))
rc, out, _ = run(["setup", "hooks", "--settings", sp])
check("setup hooks: a re-run changes nothing", rc == 0 and "nothing to change" in out, out)
with open(sp, "w", encoding="utf-8") as fh:
    json.dump(base, fh)
rc, out, _ = run(["setup", "hooks", "--settings", sp])
baks = glob.glob(sp + ".bak-*")
check("setup hooks: an existing settings.json is backed up first", rc == 0 and len(baks) == 1
      and json.load(open(baks[0], encoding="utf-8")) == base, out)
check("setup hooks: the user's own hooks survive", json.load(open(sp, encoding="utf-8"))["hooks"]["PreToolUse"][0] == foreign)
rc, out, _ = run(["setup", "hooks", "--remove", "--settings", sp])
check("setup hooks --remove: back to the user's own file", rc == 0 and json.load(open(sp, encoding="utf-8")) == base, out)
check("setup hooks: a second backup in the same second keeps the first", len(glob.glob(sp + ".bak-*")) == 2
      and json.load(open(baks[0], encoding="utf-8")) == base, str(glob.glob(sp + ".bak-*")))
bad = os.path.join(d, "bad.json")
with open(bad, "w", encoding="utf-8") as fh:
    fh.write("{not json")
rc, out, err = run(["setup", "hooks", "--settings", bad])
check("setup hooks: a malformed settings.json is refused and left untouched",
      rc == 1 and open(bad, encoding="utf-8").read() == "{not json" and not glob.glob(bad + ".bak-*"), err)
with open(bad, "w", encoding="utf-8") as fh:
    fh.write("[1, 2]")
rc, _, err = run(["setup", "hooks", "--settings", bad])
check("setup hooks: a settings.json that is not an object is refused", rc == 1, err)

# ---- scheduled task script (pure; nothing is registered)
ps_py = lq.tick_task_ps([sys.executable, path])
check("tick: a Python install runs `tick` with no console (pythonw when present)",
      "tick" in ps_py and "conhost" not in ps_py
      and ("pythonw.exe" in ps_py or not os.path.exists(os.path.join(os.path.dirname(sys.executable), "pythonw.exe"))))
ps_exe = lq.tick_task_ps([r"C:\Program Files\it's\loadq.exe"])
check("tick: a frozen exe runs under `conhost.exe --headless`",
      "-Execute 'conhost.exe'" in ps_exe and "--headless" in ps_exe and " tick'" in ps_exe)
check("tick: an apostrophe in the path is doubled for PowerShell", "it''s" in ps_exe and "it's" not in ps_exe)
check("tick: never two at once, stopped after 30 min",
      "MultipleInstances IgnoreNew" in ps_exe and "Minutes 30" in ps_exe)
check("tick --remove: unregisters loadq-tick only", "Unregister-ScheduledTask -TaskName 'loadq-tick'" in
      lq.tick_task_ps(argv, remove=True))

# ---- a custom Claude config folder, a test task name, --show
cfgd = os.path.join(d, "claude-config")
os.environ["CLAUDE_CONFIG_DIR"] = cfgd
try:
    rc, out, err = run(["setup", "hooks"])
    check("CLAUDE_CONFIG_DIR: setup hooks writes into it", rc == 0 and os.path.exists(os.path.join(cfgd, "settings.json")),
          out + err)
    check("CLAUDE_CONFIG_DIR: claude_dir() follows it", lq.claude_dir() == cfgd)
finally:
    os.environ.pop("CLAUDE_CONFIG_DIR")
check("claude_dir: control - unset gives ~/.claude", lq.claude_dir() == os.path.join(os.path.expanduser("~"), ".claude"))
src = open(path, encoding="utf-8").read()
check("claude_dir: no other place builds ~/.claude/settings.json or ~/.claude/projects by hand",
      'expanduser("~"), ".claude", "settings.json"' not in src and 'expanduser("~"), ".claude", "projects"' not in src)
os.environ["LOADQ_TASK_NAME"] = "loadq-tick-test-r19"
try:
    t_add, t_rm = lq.tick_task_ps(argv), lq.tick_task_ps(argv, remove=True)
finally:
    os.environ.pop("LOADQ_TASK_NAME")
check("LOADQ_TASK_NAME: register and remove both use the test name",
      "-TaskName 'loadq-tick-test-r19'" in t_add and "-TaskName 'loadq-tick-test-r19'" in t_rm and "loadq-tick'" not in t_add)
check("task name: control - unset is loadq-tick", "-TaskName 'loadq-tick'" in lq.tick_task_ps(argv))
sp2 = os.path.join(d, "show", "settings.json")
rc, out, _ = run(["setup", "hooks", "--show", "--settings", sp2])
check("setup hooks --show: prints the entries and writes nothing",
      rc == 0 and json.loads(out) == lq.hook_entries(argv, lq.notice_dir()) and not os.path.exists(sp2))

print(f"\n{sum(res)}/{len(res)} passed")
sys.exit(0 if all(res) else 1)
