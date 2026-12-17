"""Work that outlives its session (owner 2026-12-10, "build A + C"). Mechanism of the class: a program a session
starts keeps running after the session ends, because nothing that could stop it knows the session ended - queued runs
held their place until their 60-min limit, and trees outside the queue stayed up to 16 h (two R runs, 1.9 GB at once,
2026-12-09), since the 15-min orphan scan only reports. Members, one check each with a control:
  queue entries of the ended session (its process, born after it; a reused number, the id alone, the group alone and
  another session kept; a --keep-after-session ticket kept), leftover trees (tagged only with its process; a mixed tree,
  an older tree, another session's tree, a live session's tree, a queued runner and an inferred owner kept), each
  runner watching its own session process with no hook (running and waiting runs leave; kept and resumed stay), the proof (no session process, a session still
  running, /clear: nothing stopped), the hook path end to end (the worker outlives the hook and acts once the session
  process exits), and servers started outside the queue (blocked under --enforce-servers; advice without it; a heavy
  non-server command not blocked by it).

Usage: python measure/r13_checks.py [path to loadq.py]   (default: src/loadq.py)   ~40 s, starts small Python sleepers.
"""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__))); import scratch  # d-3914e5
import importlib.util
import json
import os
import subprocess
import sys
import time
import uuid

here = os.path.dirname(os.path.abspath(__file__))
repo = os.path.dirname(here)
path = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else os.path.join(repo, "src", "loadq.py"))
for v in ("LOADQ_LEASE", "LOADQ_GROUP", "CLAUDE_PID", "CLAUDE_CODE_SESSION_ID"):  # LOADQ_PRESENT_SIM stays "off" (scratch)
    os.environ.pop(v, None)
HOME = scratch.mkdtemp("loadq-r13-")
# the fake sessions are Python sleepers: they stand in for claude.exe (session program name, read by loadq)
os.environ["LOADQ_SESSION_EXE"] = os.path.basename(sys.executable).lower()
os.environ["LOADQ_HOME"] = HOME
with open(os.path.join(HOME, "config.json"), "w") as fh:
    json.dump({"cpu_tokens": 4, "mem_floor_mb": 0, "commit_ratio_ceiling": 99, "poll_s": 0.2, "default_mem_mb": 1,
               "commit_reserve_mb": 0}, fh)
spec = importlib.util.spec_from_file_location("lq", path)
lq = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lq)
PY = sys.executable
NOWIN = 0x08000000 if os.name == "nt" else 0

fails, n = [], 0
started: list = []


def check(name, cond, detail=""):
    global n
    n += 1
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail else ""), flush=True)
    if not cond:
        fails.append(name)


def guard(name, fn):
    """A block that raises (a function the old code lacks) is a FAIL, never a crash of the suite."""
    try:
        fn()
    except Exception as e:
        check(name, False, f"raised {type(e).__name__}: {str(e)[:200]}")


def sleeper(env=None, secs=120):
    p = subprocess.Popen([PY, "-c", f"import time;time.sleep({secs})"], env=env, creationflags=NOWIN,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    started.append(p.pid)
    return p


def orphan(env) -> int:
    """A python sleeper whose parent has exited (a tree left behind): returns its pid."""
    code = (f"import subprocess,sys;p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(120)'],"
            f"creationflags={NOWIN},stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL);print(p.pid)")
    r = subprocess.run([PY, "-c", code], env=env, capture_output=True, text=True, creationflags=NOWIN, timeout=30)
    pid = int(r.stdout.strip())
    started.append(pid)
    return pid


def alive(pid) -> bool:
    return lq.proc_look(pid)[0] == "alive"


def tags(sid, cpid):
    e = dict(os.environ, CLAUDE_CODE_SESSION_ID=sid, CLAUDE_PID=str(cpid))
    return e


def lqrun(args, env=None, stdin=None, timeout=60):
    return subprocess.run([PY, path] + args, env=env or os.environ, input=stdin, capture_output=True, text=True,
                          creationflags=NOWIN, timeout=timeout)


# ---------------------------------------------------------------- pure: which queue entries and trees are the session's
# Ownership is the session PROCESS with its start time (consult round 13, Sonnet + Sol): the session id alone is
# shared by a resumed session, the group is anyone's, and a bare process number can be reused.
def t_pure():
    S = str(uuid.uuid4())
    CT = 133_000_000_000_000_000  # the session process's creation time, 100-ns ticks
    env = {1: {"CLAUDE_PID": "500"}, 2: {"CLAUDE_PID": "500"}, 3: {"CLAUDE_PID": "501"},
           4: {"CLAUDE_CODE_SESSION_ID": S}, 5: {}, 7: {"CLAUDE_PID": "500"}}
    L = [dict(id="a", pid=1, ctime=CT + 10**7, grp="x", parent=None),
         dict(id="b", pid=2, ctime=CT - 10**9, grp="x", parent=None),
         dict(id="c", pid=3, ctime=CT + 10**7, grp="x", parent=None),
         dict(id="d", pid=4, ctime=CT + 10**7, grp=S, parent=None),
         dict(id="e", pid=5, ctime=CT + 10**7, grp=S, parent=None),
         dict(id="g", pid=7, ctime=CT + 10**7, grp="x", parent="a")]
    got = {x["id"] for x in lq.session_leases(L, 500, CT, lambda p: env.get(p))}
    check("queue: a runner born after the session process, tagged with it, is the session's", "a" in got, str(got))
    check("control - queue: a runner older than the session process (a reused number) is not", "b" not in got, str(got))
    check("control - queue: another session process is not", "c" not in got, str(got))
    check("control - queue: the session id alone is not enough (a resume shares it)", "d" not in got, str(got))
    check("control - queue: an untagged runner in the session's group is not", "e" not in got, str(got))
    check("queue: a child entry is left to its parent", "g" not in got, str(got))
    T0 = (CT - lq.FILETIME_UNIX0) / 1e7  # the session's start, Unix seconds
    R = lambda pid, owner="session gone", how="tag", pids=(500,), ct=T0 + 60: dict(
        pid=pid, owner=owner, how=how, tag_ids=[S], tag_pids=list(pids), ctime=ct)
    rows = [R(1), R(2, pids=(500, 501)), R(3, ct=T0 - 600), R(4, pids=(501,)), R(5, owner="session alive"),
            R(6, owner="queued run", how="inferred"), R(7, how="inferred"), R(8, owner="probably gone")]
    got = {r["pid"] for r in lq.session_trees(rows, 500, CT)}
    check("trees: a gone tree tagged only with the session process, born after it, is stopped", 1 in got, str(got))
    check("control - trees: a tree mixing two sessions' tags is left to the report", 2 not in got, str(got))
    check("control - trees: a tree older than the session process is not", 3 not in got, str(got))
    check("control - trees: another session process is not", 4 not in got, str(got))
    check("control - trees: a live session's tree, a queued run, an inferred and a 'probably gone' owner are not",
          not ({5, 6, 7, 8} & got), str(got))
    procs = [dict(pid=987651, ppid=1, name="python.exe", ctime=time.time() - 7200, cmd="python x.py", priv=0)]
    rows = lq.classify(procs, time.time(), 0, env=lambda pid: {"CLAUDE_CODE_SESSION_ID": S, "CLAUDE_PID": "987650"})
    check("classify: a tagged tree of an ended session carries its birth tags and start (what session_trees reads)",
          len(rows) == 1 and rows[0]["owner"] == "session gone" and rows[0].get("tag_ids") == [S]
          and rows[0].get("tag_pids") == [987650] and rows[0].get("ctime"), str(rows)[:300])


# ---------------------------------------------------------------- each runner watches its own session process
def t_owner():
    """No hook at all (a session that crashed or was killed): each runner leaves on its own (consult round 13)."""
    S, S2 = str(uuid.uuid4()), str(uuid.uuid4())
    sess, sess2 = sleeper(), sleeper()
    env = dict(tags(S, sess.pid), LOADQ_OWNER_CHECK_S="1")
    env2 = dict(tags(S2, sess2.pid), LOADQ_OWNER_CHECK_S="1")
    subs = {}
    for name, e, extra in (("run", env, []), ("kept", env, ["--keep-after-session"]),
                           ("queued", env, ["--cpu", "4"]), ("resumed", env2, [])):
        r = lqrun(["submit", "--new", "--label", f"r13o-{name}"] + extra + ["--", PY, "-c", "import time;time.sleep(120)"], env=e)
        subs[name] = r.stdout.split()[0] if r.stdout.strip() else None
    deadline = time.time() + 30
    want = {"run": "running", "kept": "running", "resumed": "running", "queued": "queued"}
    while time.time() < deadline and not all((lq.ticket_read(subs[k]) or {}).get("state") == v for k, v in want.items() if subs[k]):
        time.sleep(0.5)
    st = {k: (lq.ticket_read(t) or {}).get("state") for k, t in subs.items()}
    check("owner: set-up - three runs running, one waiting for the CPU", st == want, str(st))
    # the second session "resumes" in a new process: its id on another session program's command line
    resumer = subprocess.Popen([PY, "-c", "import time;time.sleep(120)", "--resume", S2], creationflags=NOWIN,
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    started.append(resumer.pid)
    time.sleep(1)
    sess.kill()
    sess2.kill()
    deadline = time.time() + 30
    while time.time() < deadline and any((lq.ticket_read(subs[k]) or {}).get("state") != "done" for k in ("run", "queued")):
        time.sleep(0.5)
    time.sleep(3)
    st = {k: (lq.ticket_read(t) or {}) for k, t in subs.items()}
    check("owner: a running run stops on its own once its session process exits (no hook)",
          st["run"].get("state") == "done" and st["run"].get("rc") == 130 and st["run"].get("cancelled"), str(st["run"])[:200])
    check("owner: a waiting run leaves the queue once its session process exits",
          st["queued"].get("state") == "done" and st["queued"].get("rc") == 130, str(st["queued"])[:200])
    check("control - owner: a --keep-after-session run keeps running", st["kept"].get("state") == "running", str(st["kept"])[:200])
    check("control - owner: a run whose session resumed in another process keeps running",
          st["resumed"].get("state") == "running", str(st["resumed"])[:200])
    ev = [e for e in lq.read_trace(time.time() - 300, max_bytes=None) if e.get("ev") == "owner_gone"
          and e.get("ticket") in (subs["run"], subs["queued"])]
    check("trace: each runner that left says why", len(ev) >= 2 and all("session" in (e.get("why") or "") for e in ev), str(ev)[:300])
    resumer.kill()
    for t in (subs["kept"], subs["resumed"]):
        lqrun(["cancel", t], env=dict(os.environ, CLAUDE_CODE_SESSION_ID=str(uuid.uuid4())))  # clean-up, not a person's cancel


# ---------------------------------------------------------------- the proof: nothing stops while the session runs
def t_proof():
    S = str(uuid.uuid4())
    sess = sleeper()
    left = orphan(tags(S, sess.pid))
    ct = lq.proc_ctime(sess.pid)
    r = lq.session_cleanup(S, None, None, wait_s=1)
    check("proof: no session process to watch -> nothing stopped", r.get("skipped") and alive(left), str(r))
    t0 = time.time()
    r = lq.session_cleanup(S, sess.pid, ct, wait_s=3)
    check("proof: the session process still running -> gives up, nothing stopped",
          r.get("skipped") == "session process still running" and alive(left) and time.time() - t0 < 15, str(r))
    rc = lqrun(["session-end"], env=dict(tags(S, sess.pid), LOADQ_SESSION_PID=str(sess.pid)), stdin=json.dumps({"session_id": S, "reason": "clear"}))
    time.sleep(2)
    check("proof: /clear starts no worker, nothing stopped", rc.returncode == 0 and alive(left), f"rc {rc.returncode}")
    lq.terminate_if(left, lq.proc_ctime(left))
    sess.kill()


# ---------------------------------------------------------------- end to end through the hook
def t_live():
    S, O = str(uuid.uuid4()), str(uuid.uuid4())
    sess, other_sess = sleeper(), sleeper()
    env, oenv = tags(S, sess.pid), tags(O, other_sess.pid)
    mine = orphan(env)
    mine_pid_only = orphan(dict(os.environ, CLAUDE_PID=str(sess.pid)))
    theirs = orphan(oenv)
    other_dead = sleeper()  # a session that has ended, but is not the one ending now
    theirs_gone = orphan(tags(O, other_dead.pid))
    other_dead.kill()
    # queued work: one plain, one kept, one from the other session
    subs = {}
    for name, e, extra in (("plain", env, []), ("kept", env, ["--keep-after-session"]), ("other", oenv, [])):
        r = lqrun(["submit", "--new", "--label", f"r13-{name}"] + extra + ["--", PY, "-c", "import time;time.sleep(120)"], env=e)
        subs[name] = r.stdout.split()[0] if r.stdout.strip() else None
    deadline = time.time() + 30
    while time.time() < deadline and not all((lq.ticket_read(t) or {}).get("state") == "running" for t in subs.values() if t):
        time.sleep(0.5)
    check("live: the three queued sleepers are running", all((lq.ticket_read(t) or {}).get("state") == "running"
                                                             for t in subs.values() if t) and all(subs.values()), str(subs))
    js = json.loads(lqrun(["status", "--json"], env=env).stdout or "{}")
    me = [x for x in js.get("leases", []) if x.get("ticket") == subs["plain"]]
    check("status --json: a running entry shows its tree's real memory, CPU and program count",
          bool(me) and (me[0].get("live") or {}).get("mem_mb", 0) > 0 and (me[0].get("live") or {}).get("procs", 0) >= 2
          and "cores_now" in me[0]["live"] and "session" in me[0], str(me)[:300])
    txt = lqrun(["status"], env=env).stdout
    check("status: real memory and CPU on the entry's line", any("r13-plain" in ln and "real" in ln and "CPU" in ln
                                                                  for ln in txt.splitlines()), txt[-400:])
    fast = lqrun(["status", "--fast"], env=env).stdout
    check("control - status --fast: no measurement", "r13-plain" in fast and " real " not in fast, fast[-300:])
    hk = lqrun(["session-end"], env=dict(env, LOADQ_SESSION_PID=str(sess.pid)), stdin=json.dumps({"session_id": S, "reason": "other",
                                                           "hook_event_name": "SessionEnd"}))
    check("hook: returns at once (exit 0)", hk.returncode == 0, f"rc {hk.returncode} {hk.stderr[-200:]}")
    time.sleep(3)
    check("hook: nothing stopped while the session process still runs", alive(mine)
          and (lq.ticket_read(subs["plain"]) or {}).get("state") == "running", "")
    sess.kill()
    deadline = time.time() + 60
    while time.time() < deadline and (alive(mine) or alive(mine_pid_only)
                                      or (lq.ticket_read(subs["plain"]) or {}).get("state") == "running"):
        time.sleep(0.5)
    time.sleep(1)
    st = {k: (lq.ticket_read(t) or {}) for k, t in subs.items()}
    check("live: the session's leftover tree is stopped once its process exits", not alive(mine), "")
    check("live: a leftover tagged only with the session's process number is stopped", not alive(mine_pid_only), "")
    check("live: the session's queued run is cancelled", st["plain"].get("state") == "done" and st["plain"].get("cancelled"),
          str(st["plain"])[:200])
    check("control - live: a --keep-after-session run keeps running", st["kept"].get("state") == "running", str(st["kept"])[:200])
    check("control - live: another live session's queued run keeps running", st["other"].get("state") == "running",
          str(st["other"])[:200])
    check("control - live: another live session's leftover tree keeps running", alive(theirs), "")
    check("control - live: an earlier ended session's tree is left to the orphan report", alive(theirs_gone), "")
    ev = [e for e in lq.read_trace(time.time() - 300, max_bytes=None) if e.get("ev") == "session_end" and e.get("sid") == S]
    check("trace: the clean-up is traced with what it did", bool(ev) and ev[-1].get("trees", 0) >= 2
          and subs["plain"] in (ev[-1].get("cancelled") or []) and subs["kept"] in (ev[-1].get("kept") or []), str(ev[-1:])[:300])
    for t in (subs["kept"], subs["other"]):
        lqrun(["cancel", t], env=dict(os.environ, CLAUDE_CODE_SESSION_ID=str(uuid.uuid4())))  # clean-up, not a person's cancel
    for p in (theirs, theirs_gone):
        lq.terminate_if(p, lq.proc_ctime(p))
    other_sess.kill()


# ---------------------------------------------------------------- servers outside the queue (option C)
def t_servers():
    def hook(cmd, *flags, tool="Bash"):
        r = lqrun(["hook", "pre-tool", *flags], stdin=json.dumps({"tool_name": tool, "tool_input": {"command": cmd},
                                                                 "session_id": "s1"}))
        return json.loads(r.stdout) if r.stdout.strip() else {}
    deny = lambda o: (o.get("hookSpecificOutput") or {}).get("permissionDecision") == "deny"
    o = hook("npm run dev", "--enforce-servers")
    check("servers: `npm run dev` is blocked under --enforce-servers, with the --service form", deny(o)
          and "--service" in o["hookSpecificOutput"].get("permissionDecisionReason", "")
          and "Advice only" not in o["hookSpecificOutput"].get("permissionDecisionReason", ""), str(o)[:200])
    o = hook("cd app; python -m http.server 8000", "--enforce-servers", tool="PowerShell")
    check("servers: a PowerShell `python -m http.server` is blocked", deny(o), str(o)[:200])
    o = hook("uvicorn app:app --workers 4", "--enforce-servers")
    check("servers: a heavy server (`uvicorn --workers 4`) is blocked", deny(o), str(o)[:200])
    o = hook("npm run dev")
    check("control - servers: without the flag, advice only", not deny(o) and "Advice only" in
          (o.get("hookSpecificOutput") or {}).get("additionalContext", ""), str(o)[:200])
    o = hook("python -m uvicorn app:app --port 8000", "--enforce-servers")
    check("servers: `python -m uvicorn` is blocked (consult r13)", deny(o), str(o)[:200])
    o = hook("python -m flask run", "--enforce-servers")
    check("servers: `python -m flask run` is blocked (consult r13)", deny(o), str(o)[:200])
    o = hook("npm run build && npm run dev", "--enforce-servers")
    check("servers: a server beside a heavy step (`npm run build && npm run dev`) is blocked (consult r13)", deny(o)
          and "--service" in (o.get("hookSpecificOutput") or {}).get("permissionDecisionReason", ""), str(o)[:200])
    o = hook("uvicorn --help", "--enforce-servers")
    check("control - servers: `uvicorn --help` is not a server start", not deny(o), str(o)[:200])
    o = hook("pytest -q", "--enforce-servers")
    check("control - servers: a heavy non-server command is not blocked by --enforce-servers", not deny(o)
          and o.get("hookSpecificOutput"), str(o)[:200])
    o = hook("python \"$HOME/tools/loadq/loadq.py\" run --service --label web -- bash -c 'npm run dev'",
             "--enforce-servers")
    check("control - servers: a server already under `run --service` passes", not deny(o), str(o)[:200])


def t_status_pure():
    check("status: durations read as 42s / 22m28s / 1h05m", (lq.dur(42), lq.dur(1348), lq.dur(3900)) == ("42s", "22m28s", "1h05m"),
          str((lq.dur(42), lq.dur(1348), lq.dur(3900))))
    d = scratch.mkdtemp("loadq-r13t-")
    p = os.path.join(d, "t.jsonl")
    with open(p, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "custom-title", "customTitle": "old name"}) + "\n")
        fh.write(("x" * 200 + "\n") * 20)
        fh.write(json.dumps({"type": "custom-title", "customTitle": "new name"}) + "\n")
        fh.write(json.dumps({"type": "user", "message": "custom-title mentioned in text"}) + "\n")
    check("status: the session's latest title is read", lq.transcript_title(p) == "new name", str(lq.transcript_title(p)))
    q = os.path.join(d, "big.jsonl")
    with open(q, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "custom-title", "customTitle": "only at start"}) + "\n")
        fh.write(("y" * 500 + "\n") * 3000)
    check("status: a title only at the start of a long transcript is found", lq.transcript_title(q, chunk=64 << 10) == "only at start",
          str(lq.transcript_title(q, chunk=64 << 10)))
    e = os.path.join(d, "none.jsonl")
    open(e, "w").close()
    check("control - status: no title record -> none (not a guess)", lq.transcript_title(e) is None, "")


guard("status helpers", t_status_pure)
guard("pure selection", t_pure)
guard("the proof", t_proof)
guard("end to end", t_live)
guard("owner watch", t_owner)
guard("servers", t_servers)
for pid in started:  # anything a failing check left
    try:
        ct = lq.proc_ctime(pid)
        if ct:
            lq.terminate_if(pid, ct)
    except Exception:
        pass
print(f"\n{n - len(fails)}/{n} pass")
sys.exit(1 if fails else 0)
