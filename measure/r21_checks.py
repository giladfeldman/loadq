"""Round 21 checks (public release decoupling, 2026-12-14): the settings that replaced this machine's folder layout.
`advice_cmd` (how the hook's advice names loadq), `projects_root`, `issue_logger`. Runs in a throwaway LOADQ_HOME
and a fake home; no program is started. Usage: python r21_checks.py PATH_TO_loadq.py"""
import re
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__))); import scratch
import importlib.util, json, os, shutil, sys

path = os.path.abspath(sys.argv[1])
res = []


def check(name, ok, detail=""):
    res.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail else ""))


d = scratch.mkdtemp(prefix="loadq-r21-")
os.environ["LOADQ_HOME"] = d
os.environ.pop("LOADQ_LEASE", None)
os.environ.pop("LOADQ_PROJECTS_ROOT", None)
os.environ["USERPROFILE"] = os.environ["HOME"] = os.path.join(d, "home")
os.makedirs(os.environ["HOME"])
spec = importlib.util.spec_from_file_location("lq", path)
lq = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lq)
fwd = path.replace("\\", "/")

# ---- advice_cmd
check("advice: a Python install names this file, bash form", lq.advice_cmd(False, {}) == f'python "{fwd}"', lq.advice_cmd(False, {}))
check("advice: ...PowerShell form uses backslashes", lq.advice_cmd(True, {}) == 'python "' + fwd.replace("/", "\\") + '"')
cfg = {"launcher": "D:/tools/loadq/loadq.py"}
check("advice: the launcher setting wins", lq.advice_cmd(False, cfg) == 'python "D:/tools/loadq/loadq.py"'
      and lq.advice_cmd(True, cfg) == 'python "D:\\tools\\loadq\\loadq.py"')
exe = os.path.join(d, "bin", "loadq.exe")
os.makedirs(os.path.dirname(exe))
open(exe, "wb").close()
old_exe, old_which = sys.executable, shutil.which
sys.frozen, sys.executable = True, exe
try:
    shutil.which = lambda n, *a, **k: None
    bash_full, ps_full = lq.advice_cmd(False, {}), lq.advice_cmd(True, {})
    shutil.which = lambda n, *a, **k: exe if n == "loadq" else None
    short = lq.advice_cmd(False, {})
    other = os.path.join(d, "other", "loadq.exe")
    os.makedirs(os.path.dirname(other))
    open(other, "wb").close()
    shutil.which = lambda n, *a, **k: other if n == "loadq" else None
    not_same = lq.advice_cmd(False, {})
finally:
    del sys.frozen
    sys.executable, shutil.which = old_exe, old_which
check("advice: a frozen exe off PATH is named by its full path (bash)", bash_full == '"' + exe.replace("\\", "/") + '"', bash_full)
check("advice: ...and called with & in PowerShell", ps_full == '& "' + exe.replace("/", "\\") + '"', ps_full)
check("advice: on PATH and the same program -> plain `loadq`", short == "loadq", short)
check("advice: control - a different loadq on PATH is not trusted", not_same != "loadq", not_same)
# consult round 14: a path with $ was put in double quotes, where both shells expand it
cfg = {"launcher": "C:/Tools/$Team/it's/loadq.py"}
b, p_ = lq.advice_cmd(False, cfg), lq.advice_cmd(True, cfg)
check("advice: a path with $ goes in single quotes (bash, quote escaped)", b == "python 'C:/Tools/$Team/it'\\''s/loadq.py'", b)
check("advice: ...and in PowerShell ('' for a quote)", p_ == "python 'C:\\Tools\\$Team\\it''s\\loadq.py'", p_)
check("advice: the single-quoted form is still read as queued by the hook",
      not lq.is_heavy(b + " submit --prio batch -- pytest -q") and not lq.is_heavy(p_ + " submit -- pytest -q", True))
check("advice: control - the same pytest outside loadq is heavy", bool(lq.is_heavy("pytest -q")))
src = open(path, encoding="utf-8").read()
roots = sorted(set(re.findall(r"""environ\.get\(\s*["']([A-Z_]*ROOT[A-Z_]*)["']""", src)))
check("advice: the projects folder is read only from loadq's own setting (no other tool's *ROOT variable)",
      roots == ["LOADQ_PROJECTS_ROOT"], roots)

# ---- projects_root
check("projects_root: unset is empty", lq.projects_root({}) == "")
check("projects_root: the setting, trailing slash dropped", lq.projects_root({"projects_root": "C:/P/"}) == "C:/P")
os.environ["LOADQ_PROJECTS_ROOT"] = "D:\\Work\\"
try:
    check("projects_root: LOADQ_PROJECTS_ROOT when no setting", lq.projects_root({}) == "D:\\Work")
    check("projects_root: control - the setting beats the variable", lq.projects_root({"projects_root": "C:/P"}) == "C:/P")
finally:
    os.environ.pop("LOADQ_PROJECTS_ROOT")

# ---- issue_logger
seen = []


class R:
    returncode, stdout, stderr = 0, "", ""


def fake(argv, **kw):
    seen.append(argv)
    return R()


out = lq.log_debt(["mytool", "issues"], "kindA", run=fake)
check("issue_logger: a list command gets `add --title ...` appended", out == "logged as debt: kindA"
      and seen[-1][:3] == ["mytool", "issues", "add"] and "Self-check recurring: kindA" in seen[-1], seen[-1][:6])
check("issue_logger: the report logs only when the setting is a non-empty list",
      'dbt = config().get("issue_logger")' in src and "isinstance(dbt, list) and dbt" in src
      and '".claude", "skills"' not in src)
check("canary: a release without measure/history.py says so instead of failing",
      "not available in this install" in src)

print(f"\n{sum(res)}/{len(res)} passed")
sys.exit(0 if all(res) else 1)
