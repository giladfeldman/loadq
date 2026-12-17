"""Code review of 2026-12-14 (`/code-review high` on the project/session priority commit). One block per finding, each
with its control, each seen failing on the code before the fix:
  1 notes: a claim keeps the note's old mtime, so a second reader took over a claim made a moment ago and the note
    was delivered twice. Members: a fresh claim (new name form) is left alone; a stale claim (new name form) and an
    old-form claim (mtime) are taken over; the race itself (a second reader between A's read and A's remove).
  2 hooks: loadq's own hook written by an older version is never rewritten. Members: stale PreToolUse, stale
    SessionEnd, a current hook naming another copy of loadq (not stale, control), the doctor reports it, the
    15-minute tick does not rewrite settings.json, `doctor --fix` does (backup first, the user's hook kept).
  4 --hours: 0 meant "for good"; negative, NaN and infinity were accepted. Members: bump --project, bump --session,
    pause; a valid value still works (control).
  5 the hook's shell filter: `*-enc*` let `-e` / `-ec` / `-en` through and caught every `-Encoding` / `--encoding`.
    Members: each spelling PowerShell accepts (and ENCODED decodes), for powershell and pwsh, any letter case; the
    light commands; the real bash `case` line on one of each.
  6 status --json carried no `queue_pos`, so the window's "Next in line" banner never used the runner's order.
    Members: present on every waiting entry, in the raised order; `detail` reports `why` with the levels applied
    (the second caller of the same rule, found while fixing this).
(Finding 3 is the installer: packaging/test_install.py --stub, blocks 8 and 9. Finding 7 concerned review records
that are not part of this repository.)

Usage: python measure/r26_checks.py [path to loadq.py]   (default: src/loadq.py)   ~30 s.
"""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__))); import scratch  # d-3914e5
import base64
import fnmatch
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import uuid

here = os.path.dirname(os.path.abspath(__file__))
repo = os.path.dirname(here)
path = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else os.path.join(repo, "src", "loadq.py"))
for v in ("LOADQ_LEASE", "LOADQ_GROUP", "CLAUDE_PID", "CLAUDE_CODE_SESSION_ID", "LOADQ_WIDTH", "LOADQ_PROJECTS_ROOT"):
    os.environ.pop(v, None)
HOME = scratch.mkdtemp("loadq-r26-")
WORK = scratch.mkdtemp("loadq-r26-work-")
CDIR = scratch.mkdtemp("loadq-r26-claude-")  # a throwaway Claude settings folder: the real one is never read or written
os.environ["LOADQ_HOME"] = HOME
os.environ["CLAUDE_CONFIG_DIR"] = CDIR
with open(os.path.join(HOME, "config.json"), "w") as fh:
    json.dump({"cpu_tokens": 1, "min_lane": 1, "mem_floor_mb": 0, "commit_ratio_ceiling": 99, "poll_s": 0.2,
               "default_mem_mb": 1, "commit_reserve_mb": 0, "projects_root": WORK}, fh)
spec = importlib.util.spec_from_file_location("lq", path)
lq = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lq)
PY = sys.executable
NOWIN = 0x08000000 if os.name == "nt" else 0
REAL_SETTINGS = os.path.join(os.path.expanduser("~"), ".claude", "settings.json")
REAL_BEFORE = open(REAL_SETTINGS, "rb").read() if os.path.exists(REAL_SETTINGS) else None

fails, n = [], 0


def check(name, cond, detail=""):
    global n
    n += 1
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail else ""), flush=True)
    if not cond:
        fails.append(name)


def guard(name, fn):
    try:
        fn()
    except Exception as e:
        check(name, False, f"raised {type(e).__name__}: {str(e)[:200]}")


def lqrun(args, cwd=None, env=None, timeout=60):
    return subprocess.run([PY, path] + args, capture_output=True, text=True, creationflags=NOWIN, timeout=timeout,
                          cwd=cwd, env=env)


S1 = str(uuid.uuid4())


# ---------------------------------------------------------------- 1. notes are delivered once
def t_notes():
    d = lq.notice_dir()
    os.makedirs(d, exist_ok=True)
    now = time.time()
    # the race: reader A has read its claimed note; before A removes it, reader B looks. The note was written 5 min
    # ago (well inside the one-day TTL, past the 2-minute claim age).
    lq.post_notice(S1, "once only")
    f = [x for x in os.listdir(d) if x.startswith(S1 + ".")][0]
    old = now - 300
    os.utime(os.path.join(d, f), (old, old))
    real_os = lq.os
    inner = []

    class Between:
        def __getattr__(self, k):
            return getattr(real_os, k)

        def remove(self, p):
            if ".taking-" in p and not inner:
                inner.append(lq.take_notices(S1) or [])
            return real_os.remove(p)
    lq.os = Between()
    try:
        outer = lq.take_notices(S1)
    finally:
        lq.os = real_os
    got = outer + (inner[0] if inner else [])
    check("notes: a second reader between A's read and A's remove does not deliver the note again", got == ["once only"], got)
    # the claim's age: from the name (new form), from the mtime (old form)
    lq.post_notice(S1, "fresh claim")
    f = [x for x in os.listdir(d) if x.startswith(S1 + ".") and x.endswith(".n")][0]
    os.replace(os.path.join(d, f), os.path.join(d, f + f".taking-t{int(now)}-1-live"))
    os.utime(os.path.join(d, f + f".taking-t{int(now)}-1-live"), (old, old))  # an old mtime must not age it
    check("notes: a claim made just now (named so) is left alone, whatever its mtime", lq.take_notices(S1) == [])
    os.replace(os.path.join(d, f + f".taking-t{int(now)}-1-live"), os.path.join(d, f + f".taking-t{int(now) - 600}-1-dead"))
    got = lq.take_notices(S1)
    check("notes: control - a claim named 10 min old (its reader died) is taken over", got == ["fresh claim"], got)
    lq.post_notice(S1, "old form")
    f = [x for x in os.listdir(d) if x.startswith(S1 + ".") and x.endswith(".n")][0]
    os.replace(os.path.join(d, f), os.path.join(d, f + ".taking-7-dead"))
    os.utime(os.path.join(d, f + ".taking-7-dead"), (old, old))
    got = lq.take_notices(S1)
    check("notes: an old-form claim (no time in its name) is still aged by its mtime", got == ["old form"], got)


guard("notes block", t_notes)


# ---------------------------------------------------------------- 2. an older loadq's hook is found and rewritten
SP = os.path.join(CDIR, "settings.json")
USER_HOOK = {"type": "command", "command": "echo user-own-hook"}


def write_settings(pre_cmd, end_cmd):
    st = {"hooks": {"PreToolUse": [{"matcher": "Bash|PowerShell", "hooks": [USER_HOOK, {"type": "command", "command": pre_cmd, "timeout": 15}]}],
                    "SessionEnd": [{"hooks": [{"type": "command", "command": end_cmd, "timeout": 15}]}]},
          "model": "keep-me"}
    with open(SP, "w", encoding="utf-8") as fh:
        json.dump(st, fh, indent=2)
    return st


def t_hooks():
    cur = lq.hook_entries(lq.self_cmd(), lq.notice_dir())
    pre, end = cur["PreToolUse"]["hooks"][0]["command"], cur["SessionEnd"]["hooks"][0]["command"]
    check("hooks: control - the current hook is not stale", lq.stale_hooks(write_settings(pre, end), lq.notice_dir()) == [])
    other = lq.hook_entries(["C:/somewhere else/loadq.exe"], lq.notice_dir())
    check("hooks: control - a current hook naming another copy of loadq is not stale",
          lq.stale_hooks(write_settings(other["PreToolUse"]["hooks"][0]["command"],
                                        other["SessionEnd"]["hooks"][0]["command"]), lq.notice_dir()) == [])
    old_pre = pre.replace("*pytest*|", "")  # an earlier build's filter
    check("hooks: a PreToolUse hook from an older loadq is found",
          lq.stale_hooks(write_settings(old_pre, end), lq.notice_dir()) == ["PreToolUse"])
    check("hooks: a SessionEnd hook from an older loadq is found",
          lq.stale_hooks(write_settings(pre, end.replace("; exit 0", "")), lq.notice_dir()) == ["SessionEnd"])
    write_settings(old_pre, end)
    before = open(SP, "rb").read()
    res = lq.doctor(fix=False)
    check("doctor: reports the out-of-date hook", any("older loadq" in i for i in res["issues"]), res["issues"])
    res = lq.doctor(fix=True)  # what the 15-minute tick runs
    check("doctor: the tick's fix does not rewrite settings.json", open(SP, "rb").read() == before)
    res = lq.doctor(fix=True, fix_hooks=True)  # `loadq doctor --fix`
    after = json.load(open(SP, encoding="utf-8"))
    check("doctor --fix: rewrites the hook to this version's", lq.stale_hooks(after, lq.notice_dir()) == []
          and any("rewrote" in f for f in res["fixed"]), res["fixed"])
    pre_hooks = [h for e in after["hooks"]["PreToolUse"] for h in e["hooks"]]
    check("doctor --fix: the user's own hook and other settings are kept",
          USER_HOOK in pre_hooks and after.get("model") == "keep-me" and
          sum(lq.HOOK_TAG in h["command"] for h in pre_hooks) == 1, pre_hooks)
    check("doctor --fix: a backup of settings.json was written first",
          any(x.startswith("settings.json.bak-") for x in os.listdir(CDIR)), os.listdir(CDIR))


guard("hooks block", t_hooks)


# ---------------------------------------------------------------- 4. --hours must be a number above 0
def t_hours():
    proj = os.path.join(WORK, "Tools", "beta")
    os.makedirs(os.path.join(proj, ".git"), exist_ok=True)
    for bad in ("0", "-1", "nan", "inf"):
        r = lqrun(["bump", "--project", proj, "--hours", bad])
        check(f"bump --project --hours {bad} is refused", r.returncode == 2, (r.stdout + r.stderr)[-200:])
        r = lqrun(["bump", "--session", S1, "--hours", bad])
        check(f"bump --session --hours {bad} is refused", r.returncode == 2, (r.stdout + r.stderr)[-200:])
        r = lqrun(["pause", "--hours", bad])
        paused = os.path.exists(lq.pause_path())
        check(f"pause --hours {bad} is refused and nothing is paused", r.returncode == 2 and not paused,
              (r.stdout + r.stderr)[-200:])
        if paused:
            lqrun(["resume"])
    lst = lqrun(["bump", "--list"]).stdout
    check("bump: no level was set by a refused --hours", "Tools/beta" not in lst, lst)
    r = lqrun(["bump", "--project", proj, "--hours", "2"])
    c = sqlite3.connect(os.path.join(HOME, "state.db"))
    row = c.execute("SELECT until FROM level WHERE kind='project'").fetchone()
    c.close()
    check("control: --hours 2 sets a level that ends in 2 h", r.returncode == 0 and row and
          abs(row[0] - (time.time() + 7200)) < 60, (r.stdout + r.stderr)[-200:])
    lqrun(["bump", "--project", proj, "--clear"])
    r = lqrun(["pause", "--hours", "0.5"])
    check("control: pause --hours 0.5 pauses", r.returncode == 0 and os.path.exists(lq.pause_path()), r.stderr[-200:])
    lqrun(["resume"])


guard("hours block", t_hours)


# ---------------------------------------------------------------- 5. the hook's shell filter and -EncodedCommand
def glob_of(p):
    """A bash case pattern (as hook_entries writes it) as an fnmatch pattern (same as measure/hook_cases.py)."""
    p, out, i, q = p.replace("\\\\", "\\"), "", 0, False
    while i < len(p):
        ch = p[i]
        if ch == "\\" and i + 1 < len(p):
            nx = p[i + 1]
            out += "[" + nx + "]" if nx in "*?[" else nx
            i += 2
            continue
        if ch == '"':
            q = not q
            i += 1
            continue
        out += ("[" + ch + "]" if (q and ch in "*?[") else ch)
        i += 1
    return out


def t_filter():
    pats = [glob_of(p) for p in lq.HEAVY_PATTERNS.split("|")]
    b64 = base64.b64encode("pytest -q".encode("utf-16-le")).decode()

    def hit(cmd, tool="Bash"):
        js = json.dumps({"tool_name": tool, "tool_input": {"command": cmd}})
        return any(fnmatch.fnmatchcase(js, p) for p in pats)
    enc = [f"powershell -e {b64}", f"powershell -ec {b64}", f"pwsh -en {b64}", f"PowerShell.exe -EncodedCommand {b64}",
           f"pwsh -ENC {b64}", f"powershell -NoProfile -enc {b64}", f"POWERSHELL -EC {b64}", f"pwsh.exe -Encoded {b64}",
           f"\"C:/Windows/System32/WindowsPowerShell/v1.0/powershell.exe\" -ec {b64}"]
    for cmd in enc:
        check(f"filter: `{cmd[:34]}` reaches loadq, and loadq reads it as heavy", hit(cmd) and bool(lq.is_heavy(cmd)),
              f"filter {hit(cmd)}, parser {lq.is_heavy(cmd)}")
    light = ["Get-Content x.txt -Encoding utf8", "python conv.py --encoding utf-8", "iconv --encoding latin1 a",
             "Set-Content -Enc utf8 y.txt", "git log --grep encoding", "sed -e s/a/b/ f.txt"]
    for cmd in light:
        check(f"filter: `{cmd}` does not start loadq", not hit(cmd) and not hit(cmd, "PowerShell"))
    bash = shutil.which("bash")
    if not bash:
        check("filter: bash found for the real case line", False, "no bash on PATH")
        return
    line = f"IFS= read -r -d '' in; case \"$in\" in {lq.HEAVY_PATTERNS.replace(chr(92) * 2, chr(92))}) echo HIT;; esac"
    for cmd, want in ((f"powershell -e {b64}", "HIT"), ("Get-Content a -Encoding utf8", "")):
        js = json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd}})
        r = subprocess.run([bash, "-c", line], input=js, capture_output=True, text=True, creationflags=NOWIN, timeout=30)
        check(f"filter (real bash): `{cmd[:30]}` -> {want or 'no hit'}", r.stdout.strip() == want, r.stdout + r.stderr)


guard("filter block", t_filter)


# ---------------------------------------------------------------- 6. queue_pos and detail use the runner's order
def insert(c, lid, state, cwd, t):
    c.execute("INSERT INTO lease(id,pid,ctime,grp,parent,cpu,mem,prio,label,state,t_enq,t_start,kind,ver,cwd,sid) "
              "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
              (lid, os.getpid(), int(lq.proc_ctime(os.getpid()) or 0), "g", None, 1, 1, 1, "r26-" + lid, state, t,
               t if state == "run" else None, "task", lq.PROTO, cwd, None))


def t_order():
    lq.db().close()
    proj = os.path.join(WORK, "Tools", "gamma")
    other = os.path.join(WORK, "Elsewhere")
    os.makedirs(os.path.join(proj, ".git"), exist_ok=True)
    os.makedirs(other, exist_ok=True)
    c = sqlite3.connect(os.path.join(HOME, "state.db"), timeout=10)
    now = time.time()
    insert(c, "blk000000000", "run", other, now)
    insert(c, "aaaa00000000", "wait", other, now - 30)
    insert(c, "bbbb00000000", "wait", proj, now - 20)
    c.commit()
    c.close()

    def pos():
        r = lqrun(["status", "--json", "--fast"])
        rows = {x["id"]: x for x in json.loads(r.stdout)["leases"]} if r.returncode == 0 else {}
        return {k: rows.get(k, {}).get("queue_pos") for k in ("aaaa00000000", "bbbb00000000")}
    p = pos()
    check("status --json: control - every waiting entry has queue_pos; the earlier one first",
          p == {"aaaa00000000": 0, "bbbb00000000": 1}, p)
    lqrun(["bump", "--project", proj])
    p = pos()
    check("status --json: queue_pos follows the raised project", p == {"aaaa00000000": 1, "bbbb00000000": 0}, p)
    r = lqrun(["detail", "aaaa00000000", "--json"])
    why = (json.loads(r.stdout)["entry"].get("why") or "") if r.returncode == 0 else r.stderr
    check("detail: why the earlier entry waits names the raised entry ahead of it", "bbbb" in why, why[:200])
    lqrun(["bump", "--project", proj, "--clear"])
    r = lqrun(["detail", "aaaa00000000", "--json"])
    why = (json.loads(r.stdout)["entry"].get("why") or "") if r.returncode == 0 else r.stderr
    check("detail: control - with the level cleared it no longer waits behind it", "bbbb" not in why and bool(why), why[:200])


guard("order block", t_order)

after = open(REAL_SETTINGS, "rb").read() if os.path.exists(REAL_SETTINGS) else None
check("this machine's real settings.json was never touched", after == REAL_BEFORE)
print(f"{n - len(fails)}/{n} pass")
sys.exit(1 if fails else 0)
