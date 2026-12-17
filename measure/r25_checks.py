"""Project and session priority (owner request 2026-12-14: "get all sessions associated with a specific project to
higher priority in the queue ... and it will also handle incoming new sessions"). Mechanism: a priority set on a
project folder or a session id is looked up whenever the line is ordered, so it reaches every run queued there, now
or later, by any session. Members, one check each with a control:
  the arithmetic (eff_prio): up, down, clamped at both ends, no level = own priority;
  matching (level_of): a run inside the project folder, a sub-folder and a worktree; a sibling folder whose name only
  starts the same is NOT matched; the deepest of nested projects wins; a session setting wins over its project's; a
  row with no folder; an old row whose session is only its group;
  project_folder: a worktree (.git file) resolves to its repository (.git folder);
  the CLI: --project FOLDER / NAME under projects_root / with an entry id; --session ID / prefix / with an entry id;
  --list; --clear; --hours that has run out no longer applies; wrong combinations refused;
  status --json: `level` and `eff_prio` on each entry, `levels` at the top, `why` computed in the raised order;
  status text: both priorities on the entry's line;
  the waiting clients (end to end, real runs on a 1-token queue): without a level the earlier request starts first
  (control); with the project raised a later request queued there starts first; with its session raised, likewise.

Usage: python measure/r25_checks.py [path to loadq.py]   (default: src/loadq.py)   ~1.5 min, starts small Python runs.
"""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__))); import scratch  # d-3914e5
import importlib.util
import json
import os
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
HOME = scratch.mkdtemp("loadq-r25-")
WORK = scratch.mkdtemp("loadq-r25-work-")  # the throwaway "projects root"
os.environ["LOADQ_HOME"] = HOME
with open(os.path.join(HOME, "config.json"), "w") as fh:
    json.dump({"cpu_tokens": 1, "min_lane": 1, "mem_floor_mb": 0, "commit_ratio_ceiling": 99, "poll_s": 0.2,
               "default_mem_mb": 1, "commit_reserve_mb": 0, "projects_root": WORK}, fh)
spec = importlib.util.spec_from_file_location("lq", path)
lq = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lq)
PY = sys.executable
NOWIN = 0x08000000 if os.name == "nt" else 0

fails, n = [], 0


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


def mk(*parts):
    p = os.path.join(WORK, *parts)
    os.makedirs(p, exist_ok=True)
    return p


PROJ = mk("Tools", "alpha")
os.makedirs(os.path.join(PROJ, ".git"), exist_ok=True)          # a repository
WT = mk("Tools", "alpha", ".claude", "worktrees", "w1")
with open(os.path.join(WT, ".git"), "w") as fh:                  # a worktree: .git is a file
    fh.write("gitdir: elsewhere\n")
SUB = mk("Tools", "alpha", "src", "deep")
SIB = mk("Tools", "alpha2")                                      # a sibling whose name starts the same
os.makedirs(os.path.join(SIB, ".git"), exist_ok=True)
NEST = mk("Tools", "alpha", "vendor", "inner")                   # a nested project
OTHER = mk("Other")
S1, S2 = str(uuid.uuid4()), str(uuid.uuid4())


def lqrun(args, cwd=None, env=None, timeout=60):
    return subprocess.run([PY, path] + args, capture_output=True, text=True, creationflags=NOWIN, timeout=timeout,
                          cwd=cwd, env=env)


def lv(kind, folder_or_sid, prio, until=None):
    key = lq.norm_folder(folder_or_sid) if kind == "project" else folder_or_sid
    return {"kind": kind, "key": key, "name": "x", "prio": lq.PRIO[prio], "until": until}


# ---------------------------------------------------------------- the arithmetic and the matching
def t_pure():
    e, P = lq.eff_prio, lq.PRIO
    check("eff: a raised project lifts a normal run to interactive", e(P["normal"], {"prio": P["interactive"]}) == 0)
    check("eff: a raised project lifts a batch run to normal", e(P["batch"], {"prio": P["interactive"]}) == 1)
    check("eff: clamped at the top (interactive stays interactive)", e(P["interactive"], {"prio": P["interactive"]}) == 0)
    check("eff: a lowered project drops a normal run to batch", e(P["normal"], {"prio": P["batch"]}) == 2)
    check("eff: clamped at the bottom", e(P["batch"], {"prio": P["batch"]}) == 2)
    check("eff: control - no level is the run's own priority", e(P["batch"], None) == 2 and e(None, None) == 1)
    L = [lv("project", PROJ, "interactive")]
    check("match: a run in the project folder", lq.level_of({"cwd": PROJ}, L) is not None)
    check("match: a run in a sub-folder", lq.level_of({"cwd": SUB}, L) is not None)
    check("match: a run in a worktree inside it", lq.level_of({"cwd": WT}, L) is not None)
    check("match: control - a sibling folder whose name starts the same is not", lq.level_of({"cwd": SIB}, L) is None)
    check("match: control - another folder is not", lq.level_of({"cwd": OTHER}, L) is None)
    check("match: a row without a folder gets no project level", lq.level_of({"cwd": None}, L) is None)
    L2 = L + [lv("project", NEST, "batch")]
    check("match: the deepest nested project wins", (lq.level_of({"cwd": NEST}, L2) or {}).get("prio") == 2)
    check("match: control - the outer project still applies outside the inner one",
          (lq.level_of({"cwd": SUB}, L2) or {}).get("prio") == 0)
    L3 = L + [lv("session", S1, "batch")]
    check("match: a session setting wins over its project's",
          (lq.level_of({"cwd": PROJ, "sid": S1}, L3) or {}).get("kind") == "session")
    check("match: control - another session in the project gets the project's",
          (lq.level_of({"cwd": PROJ, "sid": S2}, L3) or {}).get("kind") == "project")
    check("match: an older row whose session is only its group", lq.level_of({"grp": S1}, L3) is not None)
    check("project_folder: a worktree resolves to its repository", lq.norm_folder(lq.project_folder(WT)) == lq.norm_folder(PROJ))
    check("project_folder: a sub-folder resolves to its repository", lq.norm_folder(lq.project_folder(SUB)) == lq.norm_folder(PROJ))
    check("project_folder: control - no repository: the first folder under the projects root",
          lq.norm_folder(lq.project_folder(mk("Other", "x", "y"))) == lq.norm_folder(OTHER))
    rows = [{"id": "a", "prio": 1, "cwd": OTHER}, {"id": "b", "prio": 1, "cwd": SUB}]
    w = lq.with_levels(rows, L)
    check("with_levels: copies carry the effective priority, the rows keep their own",
          [r["prio"] for r in w] == [1, 0] and [r["prio"] for r in rows] == [1, 1])


guard("pure block", t_pure)


# ---------------------------------------------------------------- the admission rule sees it
def t_decide():
    now = time.time()
    cfg = dict(lq.DEFAULTS, cpu_tokens=1, mem_floor_mb=0, commit_ratio_ceiling=99, commit_reserve_mb=0, min_lane=1)
    pres = {"avail_mb": 10 ** 6, "commit_ratio": 1.0, "headroom_mb": 10 ** 6, "presenting": None}

    def W(i, t, cwd):
        return {"id": i, "cpu": 1, "mem": 1, "prio": 1, "grp": "g", "t_enq": t, "state": "wait", "kind": "task",
                "cwd": cwd, "ver": lq.PROTO}
    ws = [W("early", now - 50, OTHER), W("late", now - 5, SUB)]
    check("decide: control - without a level the earlier request goes first", lq.decide(ws, [], cfg, pres, now) == ["early"])
    check("decide: with the project raised its later request goes first",
          lq.decide(lq.with_levels(ws, [lv("project", PROJ, "interactive")]), [], cfg, pres, now) == ["late"])


guard("decide block", t_decide)


# ---------------------------------------------------------------- the CLI and status
def insert(lid, cwd, sid=None, t=None):
    c = sqlite3.connect(os.path.join(HOME, "state.db"), timeout=10)
    try:
        c.execute("INSERT INTO lease(id,pid,ctime,grp,parent,cpu,mem,prio,label,state,t_enq,t_start,kind,ver,cwd,sid) "
                  "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (lid, os.getpid(), int(lq.proc_ctime(os.getpid()) or 0), "g", None, 1, 1, 1, "r25-" + lid, "wait",
                   t or time.time(), None, "task", lq.PROTO, cwd, sid))
        c.commit()
    finally:
        c.close()


def status():
    r = lqrun(["status", "--json", "--fast"])
    return json.loads(r.stdout)


def by_id(st):
    return {x["id"]: x for x in st["leases"]}


def t_cli():
    lq.db().close()  # create the state file and its tables
    # a running blocker holds the only token, so the inserted entries stay waiting
    c = sqlite3.connect(os.path.join(HOME, "state.db"), timeout=10)
    c.execute("INSERT INTO lease(id,pid,ctime,grp,parent,cpu,mem,prio,label,state,t_enq,t_start,kind,ver) "
              "VALUES('blk',?,?, 'g', NULL, 1, 1, 1, 'r25-blk', 'run', ?, ?, 'task', ?)",
              (os.getpid(), int(lq.proc_ctime(os.getpid()) or 0), time.time(), time.time(), lq.PROTO))
    c.commit(); c.close()
    insert("aaaaaaaaaaaa", OTHER, S2, time.time() - 30)
    insert("bbbbbbbbbbbb", SUB, S1, time.time() - 20)
    r = lqrun(["bump", "--project", PROJ])
    check("cli: --project FOLDER sets the project's priority", r.returncode == 0 and "interactive" in r.stdout, r.stdout + r.stderr)
    st = by_id(status())
    b, a = st.get("bbbbbbbbbbbb", {}), st.get("aaaaaaaaaaaa", {})
    check("status: the entry in the project shows the project level and ranks interactive",
          (b.get("level") or {}).get("kind") == "project" and b.get("eff_prio") == 0 and b.get("prio") == 1, str(b.get("level")))
    check("status: control - the entry elsewhere has no level and keeps normal",
          a.get("level") is None and a.get("eff_prio") == 1, str(a.get("level")))
    insert("cccccccccccc", WT, str(uuid.uuid4()))  # a NEW session in a worktree of the project, queued afterwards
    st = by_id(status())
    check("status: a run queued later by a new session in the project gets the project level",
          (st.get("cccccccccccc", {}).get("level") or {}).get("kind") == "project")
    full = lqrun(["status", "--json"])
    js = json.loads(full.stdout) if full.returncode == 0 else {}
    check("status --json: the levels in force are listed at the top", any(x.get("kind") == "project" for x in js.get("levels") or []))
    txt = lqrun(["status", "--fast"]).stdout
    line_b = [ln for ln in txt.splitlines() if "r25-bbbbbbbbbbbb" in ln]
    check("status text: the entry's line shows its own and its ranked priority with the project",
          bool(line_b) and "prio normal -> interactive (project Tools/alpha" in line_b[0], (line_b or [txt[:300]])[0])
    lst = lqrun(["bump", "--list"]).stdout
    check("cli: --list shows the project", "project" in lst and "Tools/alpha" in lst, lst)
    r = lqrun(["bump", "--project", PROJ, "--clear"])
    st = by_id(status())
    check("cli: --clear removes it", r.returncode == 0 and st.get("bbbbbbbbbbbb", {}).get("level") is None, r.stdout + r.stderr)
    r = lqrun(["bump", "--project", "Tools/alpha"])
    check("cli: a project NAME under projects_root works", r.returncode == 0 and
          (by_id(status()).get("bbbbbbbbbbbb", {}).get("level") or {}).get("kind") == "project", r.stdout + r.stderr)
    lqrun(["bump", "--project", PROJ, "--clear"])
    r = lqrun(["bump", "bbbbbbbbbbbb", "--project"])
    check("cli: an entry id with --project raises that entry's project (its repository, not its sub-folder)",
          r.returncode == 0 and (by_id(status()).get("cccccccccccc", {}).get("level") or {}).get("kind") == "project",
          r.stdout + r.stderr)
    lqrun(["bump", "--project", PROJ, "--clear"])
    lqrun(["bump", "--project", os.path.join(WORK, "Tools")])  # set on a parent folder
    r = lqrun(["bump", "bbbbbbbbbbbb", "--project", "--clear"])
    check("cli: clearing through an entry removes the setting that applies to it, even one set on a parent folder",
          r.returncode == 0 and by_id(status()).get("bbbbbbbbbbbb", {}).get("level") is None, r.stdout + r.stderr)
    lqrun(["bump", "--project", os.path.join(WORK, "Tools"), "--clear"])
    r = lqrun(["bump", "--session", S1, "--prio", "interactive"])
    st = by_id(status())
    check("cli: --session ID raises that session's runs", r.returncode == 0 and
          (st.get("bbbbbbbbbbbb", {}).get("level") or {}).get("kind") == "session", r.stdout + r.stderr)
    check("cli: control - another session's run is untouched", st.get("aaaaaaaaaaaa", {}).get("level") is None)
    lqrun(["bump", "--session", S1, "--clear"])
    r = lqrun(["bump", "--session", S2[:8]])
    check("cli: --session with an id prefix of a queued session", r.returncode == 0 and
          (by_id(status()).get("aaaaaaaaaaaa", {}).get("level") or {}).get("kind") == "session", r.stdout + r.stderr)
    lqrun(["bump", "--session", S2, "--clear"])
    r = lqrun(["bump", "aaaaaaaaaaaa", "--session"])
    check("cli: an entry id with --session raises that entry's session", r.returncode == 0 and
          (by_id(status()).get("aaaaaaaaaaaa", {}).get("level") or {}).get("kind") == "session", r.stdout + r.stderr)
    lqrun(["bump", "--session", S2, "--clear"])
    env = dict(os.environ, CLAUDE_CODE_SESSION_ID=S1)
    r = lqrun(["bump", "--session"], env=env)
    check("cli: --session alone means this session", r.returncode == 0 and
          (by_id(status()).get("bbbbbbbbbbbb", {}).get("level") or {}).get("kind") == "session", r.stdout + r.stderr)
    lqrun(["bump", "--session", S1, "--clear"])
    lqrun(["bump", "--project", PROJ, "--hours", "1"])
    c = sqlite3.connect(os.path.join(HOME, "state.db"), timeout=10)
    c.execute("UPDATE level SET until=?", (time.time() - 1,)); c.commit(); c.close()
    check("cli: a --hours setting that has run out no longer applies", by_id(status()).get("bbbbbbbbbbbb", {}).get("level") is None)
    lqrun(["bump", "--project", PROJ, "--clear"])
    for args, why in ((["bump", "bbbbbbbbbbbb", "--project", OTHER], "an entry id and a folder"),
                      (["bump", "--project", os.path.join(WORK, "nope")], "a folder that does not exist"),
                      (["bump"], "no entry id and no project or session"),
                      (["bump", "bbbbbbbbbbbb", "--clear"], "--clear without a project or session"),
                      (["bump", "--session", "zz"], "a session prefix that matches nothing")):
        r = lqrun(args)
        check(f"cli: refused - {why}", r.returncode == 2, f"rc {r.returncode} {r.stdout}{r.stderr}"[:200])
    r = lqrun(["bump", "bbbbbbbbbbbb"])
    check("cli: control - a plain bump of an entry still works", r.returncode == 0, r.stdout + r.stderr)
    c = sqlite3.connect(os.path.join(HOME, "state.db"), timeout=10)
    c.execute("DELETE FROM lease"); c.execute("DELETE FROM level"); c.commit(); c.close()


guard("cli block", t_cli)


# ---------------------------------------------------------------- end to end: the waiting clients order by it
def order_run(tag, level_args, sid_b=None):
    """A blocker holds the one token; A is queued from OTHER, then B from the project's sub-folder; the blocker
    ends; returns the order A and B started in."""
    out = os.path.join(WORK, f"order-{tag}.txt")
    gate = os.path.join(WORK, f"gate-{tag}")
    if os.path.exists(out):
        os.remove(out)
    if level_args:
        lqrun(level_args)
    base = dict(os.environ)
    procs = [subprocess.Popen([PY, path, "run", "--cpu", "1", "--label", f"r25-blk-{tag}", "--", PY, "-c",
                               f"import os,time\nwhile not os.path.exists({gate!r}): time.sleep(0.1)"],
                              cwd=OTHER, creationflags=NOWIN, env=base)]
    time.sleep(2.0)
    for name, cwd, sid in (("A", OTHER, S2), ("B", SUB, sid_b or S2)):
        env = dict(base, CLAUDE_CODE_SESSION_ID=sid)
        procs.append(subprocess.Popen([PY, path, "run", "--cpu", "1", "--label", f"r25-{name}-{tag}", "--", PY, "-c",
                                       f"open({out!r},'a').write('{name}')"], cwd=cwd, creationflags=NOWIN, env=env))
        want = f"r25-{name}-{tag}"
        t0 = time.time()
        while time.time() - t0 < 60:  # queued for real before the next one (a slow program start raced, 2026-12-14)
            c = sqlite3.connect(os.path.join(HOME, "state.db"), timeout=10)
            try:
                if c.execute("SELECT 1 FROM lease WHERE label=? AND state='wait'", (want,)).fetchone():
                    break
            finally:
                c.close()
            time.sleep(0.2)
    open(gate, "w").close()
    for p in procs:
        try:
            p.wait(timeout=90)
        except subprocess.TimeoutExpired:
            p.kill()
    return open(out).read() if os.path.exists(out) else ""


def t_e2e():
    o = order_run("none", None)
    check("e2e: control - without a level the earlier request (A) starts first", o == "AB", o)
    o = order_run("proj", ["bump", "--project", PROJ])
    check("e2e: with the project raised, the later request queued in it (B) starts first", o == "BA", o)
    lqrun(["bump", "--project", PROJ, "--clear"])
    o = order_run("ses", ["bump", "--session", S1], sid_b=S1)
    check("e2e: with B's session raised, B starts first", o == "BA", o)
    lqrun(["bump", "--session", S1, "--clear"])


guard("e2e block", t_e2e)

print(f"{n - len(fails)}/{n} pass")
sys.exit(1 if fails else 0)
