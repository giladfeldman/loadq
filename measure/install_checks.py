"""Checks for the installed copy (debt d-046f87): `install` replaces the copy every caller runs only when
the candidate is sound, the launcher runs that copy, and a bad source never reaches it.

    python measure/install_checks.py [path/to/src/loadq.py]

Everything runs in a scratch LOADQ_HOME; the real installed copy is never touched. Starts ~10 short
Python processes (each install runs measure/checks_pure.py, ~3 s CPU).
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import scratch  # noqa: E402  - a throwaway CLAUDE_CONFIG_DIR, so no step reaches the runner's Claude settings

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else os.path.join(HERE, "src", "loadq.py")
LAUNCHER = os.environ.get("LQ_LAUNCHER") or os.path.join(HERE, "loadq.py")
fails = []
n = 0


def check(name, ok, detail=""):
    global n
    n += 1
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail else ""))
    if not ok:
        fails.append(name)


def sha(p):
    with open(p, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def run(args, home):
    return subprocess.run([sys.executable] + args, env=dict(os.environ, LOADQ_HOME=home, LOADQ_DEV=""),
                          capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600,
                          stdin=subprocess.DEVNULL)


def mutant(tmp, name, old, new, binary=False):
    """A copy of the source tree (src/ + measure/) whose source has one change."""
    root = os.path.join(tmp, name)
    os.makedirs(os.path.join(root, "src"))
    shutil.copytree(os.path.join(HERE, "measure"), os.path.join(root, "measure"),
                    ignore=shutil.ignore_patterns("__pycache__"))
    with open(SRC, "rb") as f:
        s = f.read()
    assert s.count(old) == 1, (name, s.count(old))
    with open(os.path.join(root, "src", "loadq.py"), "wb") as f:
        f.write(s.replace(old, new))
    return os.path.join(root, "src", "loadq.py")


with tempfile.TemporaryDirectory() as tmp:
    home = os.path.join(tmp, "home")
    app = os.path.join(home, "app", "loadq.py")
    r = run([SRC, "install"], home)
    check("install: a sound source is installed", r.returncode == 0 and os.path.exists(app) and sha(app) == sha(SRC),
          (r.stdout + r.stderr)[-160:])
    meta = json.load(open(os.path.join(home, "app", "source.json"), encoding="utf-8")) if os.path.exists(app) else {}
    check("install: source.json names the source folder and its hash",
          os.path.normcase(meta.get("repo", "")) == os.path.normcase(HERE) and meta.get("sha256") == sha(SRC), str(meta)[:120])
    check("install: first install reports no previous copy", "previous copy" not in r.stdout, r.stdout[-120:])

    # The launcher runs the installed copy, not the source: plant a marker in the installed copy only.
    with open(app, encoding="utf-8") as f:
        body = f.read()
    fut = "from __future__ import annotations\n"
    assert body.count(fut) == 1
    with open(app, "w", encoding="utf-8", newline="") as f:
        f.write(body.replace(fut, fut + 'import sys as _s; print("INSTALLED-COPY-MARKER", file=_s.stderr)\n'))
    r = run([LAUNCHER, "status"], home)
    check("launcher: runs the installed copy", "INSTALLED-COPY-MARKER" in r.stderr and r.returncode == 0, r.stderr[-120:])
    r = subprocess.run([sys.executable, LAUNCHER, "status"], env=dict(os.environ, LOADQ_HOME=home, LOADQ_DEV="1"),
                       capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
    check("launcher: control - LOADQ_DEV=1 runs the source instead", "INSTALLED-COPY-MARKER" not in r.stderr and r.returncode == 0,
          r.stderr[-120:])
    marked = sha(app)

    # A bad source is refused and the installed copy stays exactly as it was.
    for name, old, new in (
            ("NUL byte", b"# The scheduled entry point", b"#\x00 The scheduled entry point"),
            ("syntax error", b"def cmd_install(a) -> int:", b"def cmd_install(a) -> int\n    pass\ndef _x():"),
            ("broken admission rule", b'lane = cfg.get("min_lane", 2)', b"lane = 0"),
    ):
        m = mutant(tmp, name.replace(" ", "_"), old, new)
        r = run([m, "install"], home)
        out = r.stdout + r.stderr
        check(f"install: refuses a source with a {name}; installed copy unchanged",
              r.returncode != 0 and sha(app) == marked and not os.path.exists(os.path.join(home, "app", "loadq.new.py")),
              out.strip().splitlines()[-1][:140] if out.strip() else "")

    # A good reinstall keeps the previous copy; rollback puts it back.
    r = run([SRC, "install"], home)
    prev = os.path.join(home, "app", "loadq.prev.py")
    check("install: reinstall keeps the previous copy", r.returncode == 0 and sha(app) == sha(SRC) and os.path.exists(prev)
          and sha(prev) == marked, r.stdout[-120:])
    r = run([SRC, "install", "--rollback"], home)
    check("install --rollback: puts the previous copy back", r.returncode == 0 and sha(app) == marked, r.stdout[-120:])
    r = run([app, "install"], home)
    check("install: refuses to run from the installed copy itself", r.returncode == 2, r.stdout[-120:])

    # The self-check reports a missing or stale installed copy.
    sys.path.insert(0, os.path.dirname(SRC))
    import importlib.util
    os.environ["LOADQ_HOME"] = home
    spec = importlib.util.spec_from_file_location("lqi", SRC)
    lq = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(lq)
    import time
    now = time.time()
    r = run([SRC, "install"], home)
    iss = lq.install_issues(os.path.getmtime(SRC) + 3 * 3600)
    check("doctor: control - a current install is not an issue, however old the source", r.returncode == 0 and iss == [], str(iss))
    meta = json.load(open(os.path.join(home, "app", "source.json"), encoding="utf-8"))
    meta["sha256"] = "0" * 64
    json.dump(meta, open(os.path.join(home, "app", "source.json"), "w", encoding="utf-8"))
    iss = lq.install_issues(os.path.getmtime(SRC) + 3 * 3600)
    check("doctor: a source changed 3 h ago and not installed is reported", any("not installed" in i for i in iss), str(iss))
    iss = lq.install_issues(os.path.getmtime(SRC) + 600)
    check("doctor: control - a source changed 10 min ago is an edit in progress, not an issue", iss == [], str(iss))
    os.remove(app)
    iss = lq.install_issues(now)
    check("doctor: a missing installed copy is reported", any("no installed copy" in i for i in iss), str(iss))

print(f"{n - len(fails)}/{n} pass")
sys.exit(1 if fails else 0)
