"""Round 23 checks (2026-12-14): notes to Claude Code sessions about their queued work.
Members: the store (post/take: once only, bounded, expiry, own actions skipped, unsafe ids refused), the hook's
shell filter (a session with a note reaches loadq on a light command; without one nothing starts), the hook's
output (note alone, note with advice), the writers (start-now, cancel), `wait` printing the caller's notes, and
`setup hooks` writing the notes folder into the hook. The hook command runs in a real bash (as Claude Code runs it).
Runs in a throwaway LOADQ_HOME. Each check has a control.
Usage: python r23_checks.py PATH_TO_loadq.py"""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__))); import scratch
import contextlib, importlib.util, io, json, os, shutil, subprocess, sys, time

path = os.path.abspath(sys.argv[1])
res = []


def check(name, ok, detail=""):
    res.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail else ""))


d = scratch.mkdtemp(prefix="loadq-r23-")
os.environ["LOADQ_HOME"] = d
os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
spec = importlib.util.spec_from_file_location("lq", path)
lq = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lq)
lq.pressure = lambda: {"avail_mb": 9000, "total_mb": 16000, "commit_ratio": 1.0, "headroom_mb": 9000}
NW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
S1, S2, S3 = ("11111111-2222-4333-8444-555555555555", "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
              "99999999-8888-4777-8666-555555555555")


def run(argv, env_sid=None):
    old = os.environ.get("CLAUDE_CODE_SESSION_ID")
    if env_sid:
        os.environ["CLAUDE_CODE_SESSION_ID"] = env_sid
    try:
        with contextlib.redirect_stdout(io.StringIO()) as o, contextlib.redirect_stderr(io.StringIO()) as e:
            rc = lq.main(argv)
    finally:
        if old is None:
            os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
        else:
            os.environ["CLAUDE_CODE_SESSION_ID"] = old
    return rc, o.getvalue(), e.getvalue()


# ---- the store
check("store: a note is kept for a session", lq.post_notice(S1, "first note") and
      any(n.startswith(S1 + ".") for n in os.listdir(lq.notice_dir())))
got = lq.take_notices(S1)
check("store: taking returns it", got == ["first note"], got)
check("store: ...and only once", lq.take_notices(S1) == [])
for i in range(20):
    lq.post_notice(S1, f"n{i}")
got = lq.take_notices(S1)
check("store: bounded to the last NOTICE_MAX notes", len(got) == lq.NOTICE_MAX and got[-1] == "n19", len(got))
lq.post_notice(S1, "old one")
check("store: notes past the expiry are dropped", lq.take_notices(S1, now=time.time() + lq.NOTICE_TTL_S + 5) == [])
os.environ["CLAUDE_CODE_SESSION_ID"] = S1
check("store: a session is not told about its own action", lq.post_notice(S1, "self") is False)
check("store: control - unless asked (long waits)", lq.post_notice(S1, "self ok", skip_self=False))
os.environ.pop("CLAUDE_CODE_SESSION_ID")
lq.take_notices(S1)
check("store: an unsafe session id is refused", lq.post_notice("../../x", "evil") is False and
      lq.post_notice("", "none") is False and lq.take_notices("..\\x") == [])

# ---- the store under concurrency and damage (consult round 14: one shared file was read-modified-written, so two
# writers lost a note and a reader between a writer's read and replace got the same note twice)
S4 = "44444444-2222-4333-8444-555555555555"
code = ("import importlib.util,sys,os; s=importlib.util.spec_from_file_location('lq',sys.argv[1]); "
        "m=importlib.util.module_from_spec(s); s.loader.exec_module(m); "
        "[m.post_notice(sys.argv[2], sys.argv[3]+str(i)) for i in range(5)]")
ps = [subprocess.Popen([sys.executable, "-c", code, path, S4, f"w{k}-"], creationflags=NW) for k in range(2)]
seen = []
while any(p.poll() is None for p in ps):
    seen += lq.take_notices(S4)
for p in ps:
    p.wait()
seen += lq.take_notices(S4)
want = sorted(f"w{k}-{i}" for k in range(2) for i in range(5))
check("store: two writers and a reader at once - every note delivered exactly once", sorted(seen) == want,
      f"{len(seen)} delivered, {len(set(seen))} distinct, want 10")
with open(os.path.join(lq.notice_dir(), S4 + ".bad.n"), "w", encoding="utf-8") as fh:
    fh.write('[]\n{"t": "x"}\n{"text": "no time"}\n')
lq.post_notice(S4, "good")
got = lq.take_notices(S4)
check("store: records that are not notes are skipped, the real note still delivered", got == ["good"], got)
lq.post_notice(S4, "line one\nline two\r\n\tend")
got = lq.take_notices(S4)
check("store: a note reaches the session as one line", got == ["line one line two end"], got)
lq.post_notice(S4, "stranded")
f = [n for n in os.listdir(lq.notice_dir()) if n.startswith(S4 + ".")][0]
os.replace(os.path.join(lq.notice_dir(), f), os.path.join(lq.notice_dir(), f + ".taking-1-dead"))
check("store: a claim held by a live reader is left alone", lq.take_notices(S4) == [])
old_t = time.time() - lq.NOTICE_CLAIM_S - 10
os.utime(os.path.join(lq.notice_dir(), f + ".taking-1-dead"), (old_t, old_t))
got = lq.take_notices(S4)
check("store: a claim left by a reader that died is taken over", got == ["stranded"], got)
lq.post_notice(S4, "never read")
for n in os.listdir(lq.notice_dir()):
    old_t = time.time() - lq.NOTICE_TTL_S - 10
    os.utime(os.path.join(lq.notice_dir(), n), (old_t, old_t))
lq.post_notice(S1, "fresh")  # any post sweeps notes nobody collected (a cleared or ended session)
left = [n for n in os.listdir(lq.notice_dir()) if n.startswith(S4 + ".")]
check("store: notes nobody collected within a day are removed", left == [], left)
lq.take_notices(S1)

# ---- the hook in a real bash
bash = shutil.which("bash")
nd = lq.notice_dir()
real = lq.hook_entries([sys.executable, path], nd)["PreToolUse"]["hooks"][0]["command"]
bogus = lq.hook_entries([os.path.join(d, "no-such-program.exe")], nd)["PreToolUse"]["hooks"][0]["command"]


def hook(cmd_text, payload, spaced=False):
    body = json.dumps(payload, separators=(", ", ": ") if spaced else (",", ":"))
    r = subprocess.run([bash, "-c", cmd_text], input=body, capture_output=True, text=True, timeout=60,
                       env=dict(os.environ), creationflags=NW)
    return r.returncode, r.stdout.strip(), r.stderr.strip()


if bash:
    light = {"session_id": S2, "tool_name": "Bash", "tool_input": {"command": "ls -la"}}
    rc, out, err = hook(bogus, light)
    check("hook: control - no note and a light command start nothing", rc == 0 and out == "" and err == "", (out, err))
    lq.post_notice(S2, "your run 'x' was started early")
    rc, out, err = hook(bogus, light)
    check("hook: with a note waiting, a light command reaches loadq (the filter's file test)",
          "no-such-program" in err or "not found" in err, err[:160])
    rc, out, err = hook(real, light)
    ctx = json.loads(out)["hookSpecificOutput"].get("additionalContext", "") if out.startswith("{") else ""
    check("hook: the note is handed to the session (light command)", "started early" in ctx and "loadq news" in ctx, out[:200])
    rc, out, err = hook(real, light)
    check("hook: ...once (the next command gets nothing)", out == "", out[:120])
    lq.post_notice(S2, "spaced json note")
    rc, out, err = hook(real, light, spaced=True)
    check("hook: the filter reads the session id from spaced JSON too", "spaced json note" in out, out[:160])
    heavy = {"session_id": S2, "tool_name": "Bash", "tool_input": {"command": "python -m pytest -q"}}
    lq.post_notice(S2, "note beside advice")
    rc, out, err = hook(real, heavy)
    ctx = json.loads(out)["hookSpecificOutput"].get("additionalContext", "") if out.startswith("{") else ""
    check("hook: with a heavy command, the advice and the note both arrive", "heavy command" in ctx and "note beside advice" in ctx, ctx[:200])
    rc, out, err = hook(real, heavy)
    ctx = json.loads(out)["hookSpecificOutput"].get("additionalContext", "") if out.startswith("{") else ""
    check("hook: control - advice alone, no news line, once the note was delivered", "heavy command" in ctx and "loadq news" not in ctx, ctx[:200])
    other = {"session_id": S3, "tool_name": "Bash", "tool_input": {"command": "ls"}}
    lq.post_notice(S2, "for S2 only")
    rc, out, err = hook(real, other)
    check("hook: another session's note is not delivered to this one", out == "" and lq.take_notices(S2) == ["for S2 only"], out[:120])
else:
    print("SKIP hook checks: no bash on PATH")

# ---- writers
c = lq.db()
c.execute("INSERT INTO lease(id,pid,ctime,grp,cpu,mem,prio,label,state,t_enq,kind,ver,ack) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,1)",
          ("abcabcabc001", os.getpid(), lq.proc_ctime(os.getpid()), S3, 1, 100, 1, "s3-job", "wait", time.time(), "task", lq.PROTO))
rc, out, err = run(["start-now", "abcabcabc001"])
got = lq.take_notices(S3)
check("start-now: the run's session is told it started early, and by whom",
      rc == 0 and len(got) == 1 and "started early" in got[0] and "the user" in got[0], (rc, got, err[-120:]))
c.execute("INSERT INTO lease(id,pid,ctime,grp,cpu,mem,prio,label,state,t_enq,kind,ver,ack) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,1)",
          ("abcabcabc002", os.getpid(), lq.proc_ctime(os.getpid()), S3, 1, 100, 1, "s3-own", "wait", time.time(), "task", lq.PROTO))
rc, out, err = run(["start-now", "abcabcabc002"], env_sid=S3)
check("start-now: control - a session starting its own run gets no note", rc == 0 and lq.take_notices(S3) == [], err[-120:])
c.close()

tid = "fedcba987654-abcdef"
lq.ticket_write(tid, state="queued", runner_pid=None, cmd=["python", "build.py"], cwd=d, t_submit=time.time(), rc=None,
                session=S3)
rc, out, err = run(["cancel", tid])
got = lq.take_notices(S3)
check("cancel: the ticket's session is told it was cancelled and did not finish",
      len(got) == 1 and tid in got[0] and "did not finish" in got[0], (rc, got, out[-120:], err[-120:]))
check("submit: a ticket records the session that submitted it (source)", "session=os.environ.get(\"CLAUDE_CODE_SESSION_ID\")"
      in open(path, encoding="utf-8").read())

lq.post_notice(S3, "news for the waiter", skip_self=False)
rc, out, err = run(["wait", tid, "--timeout", "1"], env_sid=S3)
check("wait: prints the calling session's notes", "news for the waiter" in err, err[-200:])
rc, out, err = run(["wait", tid, "--timeout", "1"], env_sid=S3)
check("wait: control - nothing more once delivered", "loadq news" not in err, err[-200:])

# ---- setup writes the notes folder into the hook
rc, out, err = run(["setup", "hooks", "--show"])
check("setup hooks --show: the hook tests this install's notes folder", lq.notice_dir().replace("\\", "/") in out.replace("\\\\", "/"),
      out[:200])

print(f"{sum(res)}/{len(res)} passed")
sys.exit(0 if all(res) else 1)
