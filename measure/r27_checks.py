"""Round 27 (2026-12-17, the owner's reports from the live window). One block per report, each check with its control,
each seen failing on the code before the fix:
  1 a run the user cancelled came back: the session queued the same command again the next day under a new ticket,
    and the note it got even said "Run it again if it is still needed". Members: submit and foreground run of the
    same command in the same folder are refused for 24 h; a different command, another folder, --after-cancel, a
    cancel by the session that queued it, and a cancel older than 24 h are not; the note says not to queue it again.
  2 `bump --project` through an entry queued by an older loadq failed ("no recorded folder"): the folder is in its
    ticket. Members: the bump finds it; an entry with neither says what to give instead; the message counts entries
    an older copy queued (their own waiting loop keeps their order); the window marks such a level "not applied"
    and ranks the entry by its own priority; a new-version entry is raised (control).
  3 the window showed "running 21 h" for a run that had used 53 awake minutes (the limit counts awake time):
    status --json carries awake_s.
  4 project priorities could be seen and set only through one of a project's runs: status --json `priorities`
    lists every project and session with work in the queue or a setting, and `bump --project <name> --clear`
    removes a setting whose folder is gone.
  5 the suites reached the Claude settings of whoever ran them (CLAUDE_CONFIG_DIR is read before the home folder):
    the helper every suite loads points it at a throwaway folder.

Usage: python measure/r27_checks.py [path to loadq.py]   (default: src/loadq.py)   ~40 s.
"""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__))); import scratch  # d-3914e5
import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import time
import uuid

here = os.path.dirname(os.path.abspath(__file__))
repo = os.path.dirname(here)
path = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else os.path.join(repo, "src", "loadq.py"))
REAL_CDIR = os.path.join(os.path.expanduser("~"), ".claude")
check_cdir = os.environ.get("CLAUDE_CONFIG_DIR")  # what the helper set, read before anything changes it
for v in ("LOADQ_LEASE", "LOADQ_GROUP", "CLAUDE_PID", "CLAUDE_CODE_SESSION_ID", "LOADQ_WIDTH", "LOADQ_PROJECTS_ROOT"):
    os.environ.pop(v, None)
HOME = scratch.mkdtemp("loadq-r27-")
WORK = scratch.mkdtemp("loadq-r27-work-")
os.environ["LOADQ_HOME"] = HOME
with open(os.path.join(HOME, "config.json"), "w") as fh:
    json.dump({"cpu_tokens": 2, "min_lane": 1, "mem_floor_mb": 0, "commit_ratio_ceiling": 99, "poll_s": 0.2,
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
    print(("PASS " if cond else "FAIL ") + name + (f"  [{str(detail)[:240]}]" if detail else ""), flush=True)
    if not cond:
        fails.append(name)


def guard(name, fn):
    try:
        fn()
    except Exception as e:
        check(name, False, f"raised {type(e).__name__}: {str(e)[:200]}")


def lqrun(args, cwd, sid=None, timeout=60):
    env = dict(os.environ)
    env.pop("CLAUDE_CODE_SESSION_ID", None)
    if sid:
        env["CLAUDE_CODE_SESSION_ID"] = sid
    return subprocess.run([PY, path] + args, capture_output=True, text=True, creationflags=NOWIN, timeout=timeout,
                          cwd=cwd, env=env, stdin=subprocess.DEVNULL)


def ticket_of(r):
    for tok in (r.stdout or "").split():
        if "-" in tok and len(tok) >= 15:
            return tok
    return None


def notes_for(sid):
    d = lq.notice_dir()
    out = []
    for f in sorted(os.listdir(d)) if os.path.isdir(d) else []:
        if f.startswith(sid + ".") and f.endswith(".n"):
            with open(os.path.join(d, f), encoding="utf-8") as fh:
                out.append(json.loads(fh.readline())["text"])
    return out


SLEEP = ["-c", "import time; time.sleep(60)"]


# ---------------------------------------------------------------- 5. the suites never reach the real Claude settings
check("helper: every suite starts with CLAUDE_CONFIG_DIR on a throwaway folder, never the real one",
      bool(check_cdir) and os.path.isdir(check_cdir) and os.path.normcase(os.path.abspath(check_cdir))
      != os.path.normcase(os.path.abspath(REAL_CDIR)), check_cdir)


# ---------------------------------------------------------------- 1. a cancel by the user sticks
def t_cancel():
    a = os.path.join(WORK, "projA")
    b = os.path.join(WORK, "projB")
    for d in (a, b):
        os.makedirs(d, exist_ok=True)
    s1 = str(uuid.uuid4())
    cmd = ["submit", "--label", "r27-sleep", "--", PY] + SLEEP
    r = lqrun(cmd, a, sid=s1)
    t1 = ticket_of(r)
    check("cancel: setup - a session's run is queued", r.returncode == 0 and t1, r.stdout + r.stderr)
    r = lqrun(["cancel", t1], a)  # the user: no session
    check("cancel: setup - the user cancels it", r.returncode == 0, r.stdout + r.stderr)
    notes = notes_for(s1)
    check("cancel: the session's note tells it not to queue the command again",
          any("not queue it again" in x for x in notes) and not any("Run it again if" in x for x in notes), notes)
    r = lqrun(cmd, a, sid=s1)
    check("cancel: the same command in the same folder is refused (exit 2, says the user cancelled it)",
          r.returncode == 2 and "cancelled" in r.stderr and "--after-cancel" in r.stderr, (r.returncode, r.stderr))
    r = lqrun(["run", "--", PY, "-c", "import time; time.sleep(60)"], a, sid=s1, timeout=30)
    check("cancel: ...and as a foreground run", r.returncode == 2 and "cancelled" in r.stderr, (r.returncode, r.stderr))
    r = lqrun(cmd, a)  # the person at a terminal, outside any session
    check("cancel: control - the person who cancelled may run it again from a terminal", r.returncode == 0, r.stderr)
    lqrun(["cancel", ticket_of(r) or "x"], a, sid=s1)
    started = []
    r = lqrun(["submit", "--label", "r27-other", "--", PY, "-c", "import time; time.sleep(61)"], a, sid=s1)
    check("cancel: control - a different command in that folder is queued", r.returncode == 0, r.stderr)
    started.append(ticket_of(r))
    r = lqrun(cmd, b, sid=s1)
    check("cancel: control - the same command in another folder is queued", r.returncode == 0, r.stderr)
    started.append(ticket_of(r))
    r = lqrun(["submit", "--after-cancel", "--label", "r27-sleep", "--", PY] + SLEEP, a, sid=s1)
    check("cancel: control - --after-cancel (the user agreed) queues it", r.returncode == 0, r.stderr)
    t_after = ticket_of(r)
    # the session cancels its own run: nothing is recorded, so it may queue it again
    r = lqrun(["cancel", t_after], a, sid=s1)
    started = [t for t in started if t]
    c = lq.db()
    try:
        c.execute("DELETE FROM cancelled")
    finally:
        c.close()
    r2 = lqrun(["cancel", ticket_of(lqrun(cmd, a, sid=s1)) or "x"], a, sid=s1)
    r = lqrun(cmd, a, sid=s1)
    check("cancel: control - a session cancelling its own run may queue it again", r.returncode == 0,
          (r2.returncode, r.returncode, r.stderr))
    started.append(ticket_of(r))
    # older than 24 h: the user's cancel no longer holds
    r = lqrun(["cancel", ticket_of(r)], a)
    c = lq.db()
    try:
        c.execute("UPDATE cancelled SET t=t-?", (lq.CANCEL_STICK_S + 60,))
    finally:
        c.close()
    r = lqrun(cmd, a, sid=s1)
    check("cancel: control - a cancel older than 24 h no longer refuses", r.returncode == 0, r.stderr)
    started.append(ticket_of(r))
    for t in started:
        if t:
            lqrun(["cancel", t], a, sid=s1)


guard("cancel block", t_cancel)


# ---------------------------------------------------------------- 2. bump --project through an older entry
def add_row(c, lid, ver, state="wait", cwd=None, ticket=None, prio=1, grp="g", a_start=None, t_start=None):
    pid = os.getpid()
    c.execute("INSERT INTO lease(id,pid,ctime,grp,parent,cpu,mem,prio,label,state,t_enq,t_start,kind,ver,cwd,ticket,"
              "a_start) VALUES(?,?,?,?,NULL,1,1,?,?,?,?,?,'task',?,?,?,?)",
              (lid, pid, lq.proc_ctime(pid), grp, prio, lid, state, time.time(), t_start, ver, cwd, ticket, a_start))


def quiet(argv):
    o, e = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(o), contextlib.redirect_stderr(e):
        rc = lq.main(argv)
    return rc, o.getvalue(), e.getvalue()


def t_bump():
    proj = os.path.join(WORK, "Dilay")
    sub = os.path.join(proj, "app")
    os.makedirs(os.path.join(proj, ".git"), exist_ok=True)
    os.makedirs(sub, exist_ok=True)
    c = lq.db()
    try:
        c.execute("DELETE FROM lease")
        c.execute("DELETE FROM level")
        tk = "abcdef123456-r27old"
        lq.ticket_write(tk, state="queued", cmd=["pytest"], cwd=sub, t_submit=time.time())
        add_row(c, "0aa0000000a1", lq.PROTO - 1, ticket=tk)
        add_row(c, "0bb0000000b1", lq.PROTO, cwd=sub, ticket=None)
        add_row(c, "0cc0000000c1", lq.PROTO - 1)
    finally:
        c.close()
    rc, out, err = quiet(["bump", "0aa0000000a1", "--project"])
    c = lq.db()
    try:
        lv = [dict(r) for r in c.execute("SELECT * FROM level")]
    finally:
        c.close()
    check("bump: --project through an older entry takes the folder from its ticket",
          rc == 0 and len(lv) == 1 and lv[0]["key"] == lq.norm_folder(proj), (rc, err, lv))
    check("bump: the message says how many waiting entries an older copy queued (they keep their own order)",
          "2 waiting now" in out and "1 of the 2 waiting were queued by an older loadq copy" in out, out)
    rc, out, err = quiet(["bump", "0cc0000000c1", "--project"])
    check("bump: an entry with no folder anywhere says to give the project instead",
          rc == 2 and "--project <folder>" in err, (rc, err))
    c = lq.db()
    try:
        rows = [dict(r) for r in c.execute("SELECT * FROM lease")]
        levels = lq.load_levels(c)
    finally:
        c.close()
    lq.mark_levels(rows, levels)
    by = {r["id"]: r for r in rows}
    o, nw = by["0aa0000000a1"], by["0bb0000000b1"]
    check("window: an older copy's entry shows the project level as not applied, ranked by its own priority",
          o["level"] is not None and o["level"].get("applied") is False and o["eff_prio"] == 1, (o["level"], o["eff_prio"]))
    check("window: control - a new-version entry in the project is raised",
          nw["level"] is not None and nw["level"].get("applied") is True and nw["eff_prio"] == 0, (nw["level"], nw["eff_prio"]))


guard("bump block", t_bump)


# ---------------------------------------------------------------- 3 and 4. status --json: awake time, priorities
def t_status():
    c = lq.db()
    try:
        c.execute("DELETE FROM lease")
        add_row(c, "runslept0001", lq.PROTO, state="run", cwd=os.path.join(WORK, "Dilay", "app"),
                a_start=lq.awake() - 120, t_start=time.time() - 7200, grp=str(uuid.uuid4()))
        add_row(c, "waitother001", lq.PROTO, cwd=os.path.join(WORK, "projB"))
        c.execute("INSERT OR REPLACE INTO level(kind,key,name,prio,t,until) VALUES('project',?,?,0,?,NULL)",
                  (lq.norm_folder(os.path.join(WORK, "Gone")), "Gone", time.time()))
    finally:
        c.close()
    rc, out, err = quiet(["status", "--json"])
    d = json.loads(out)
    r = [x for x in d["leases"] if x["id"] == "runslept0001"][0]
    check("status: a running entry carries its awake time (what the limit counts)",
          r.get("awake_s") is not None and 110 <= r["awake_s"] <= 400, r.get("awake_s"))
    pr = d.get("priorities") or {}
    names = {p["name"]: p for p in pr.get("projects", [])}
    check("priorities: every project with work in the queue is listed with its counts and setting",
          names.get("Dilay", {}).get("running") == 1 and names["Dilay"]["level"] is not None
          and names.get("projB", {}).get("waiting") == 1 and names["projB"]["level"] is None, names)
    check("priorities: a project with a setting and no work is listed too", "Gone" in names, list(names))
    check("priorities: the session of a run is listed", len(pr.get("sessions", [])) == 1, pr.get("sessions"))
    ses = (pr.get("sessions") or [{}])[0]
    check("priorities: each project and session names its runs, for the window's right-click actions",
          names.get("projB", {}).get("ids") == ["waitother001"] and names.get("Dilay", {}).get("ids") == ["runslept0001"]
          and ses.get("ids") == ["runslept0001"] and names.get("Gone", {}).get("ids") == [], (names, ses))
    check("priorities: a session says which project it works in", ses.get("project") == "Dilay", ses.get("project"))
    rc, out, err = quiet(["bump", "--project", "Gone", "--clear"])
    c = lq.db()
    try:
        left = [x["name"] for x in c.execute("SELECT name FROM level")]
    finally:
        c.close()
    check("priorities: a setting whose folder is gone can be removed by its name", rc == 0 and "Gone" not in left,
          (rc, err, left))
    rc, out, err = quiet(["bump", "--project", "NoSuchProject", "--clear"])
    check("priorities: control - an unknown name is still an error", rc == 2, (rc, err))


guard("status block", t_status)

# ---------------------------------------------------------------- consult round 15 (Sonnet, 2026-12-17), each member
def t_round15():
    import argparse
    a = os.path.join(WORK, "projR15")
    os.makedirs(a, exist_ok=True)
    s1 = str(uuid.uuid4())
    c = lq.db()
    try:
        c.execute("DELETE FROM cancelled")
    finally:
        c.close()
    cmd = ["submit", "--label", "r15", "--", PY, "-c", "import time; time.sleep(62)"]
    # #1 the session-end clean-up calls cmd_cancel itself: that is not the user's cancel
    t1 = ticket_of(lqrun(cmd, a, sid=s1))
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        lq.cmd_cancel(argparse.Namespace(ticket=t1))
    r = lqrun(cmd, a, sid=s1)
    check("r15#1: a cancel by session-end clean-up does not block the session's command", r.returncode == 0, r.stderr)
    t2 = ticket_of(r)
    # ... nor a cancel from another Claude Code session (an id that changed on /clear or resume)
    lqrun(["cancel", t2], a, sid=str(uuid.uuid4()))
    r = lqrun(cmd, a, sid=s1)
    check("r15#1: a cancel typed inside another session (or after /clear) does not block it", r.returncode == 0, r.stderr)
    t3 = ticket_of(r)
    notes = notes_for(s1)
    check("r15#4: an unrecorded cancel's note does not claim a 24 h refusal",
          notes and "24 h" not in notes[-1] and "still needed" in notes[-1], notes[-1:] if notes else notes)
    # #2 a live copy of the same work is attached, never refused, after the user cancels another copy
    t4 = ticket_of(lqrun(["submit", "--new"] + cmd[1:], a, sid=s1))
    lqrun(["cancel", t3], a)  # the user cancels one copy
    r = lqrun(cmd, a, sid=s1)
    check("r15#2: the same work with a live copy re-attaches to it instead of being refused",
          r.returncode == 0 and "attached" in r.stdout and t4 in r.stdout, (r.returncode, r.stdout[:120], r.stderr))
    lqrun(["cancel", t4], a, sid=s1)
    # (t4 cancelled by its own session: not recorded; the user's cancel of t3 still stands)
    r = lqrun(cmd, a, sid=s1)
    check("r15#2: control - with no live copy the user's cancel still refuses", r.returncode == 2, (r.returncode, r.stderr))
    # #3 --after-cancel lifts the block for later submits too
    r = lqrun(["submit", "--after-cancel"] + cmd[1:], a, sid=s1)
    t5 = ticket_of(r)
    lqrun(["cancel", t5], a, sid=s1)
    r = lqrun(cmd, a, sid=s1)
    check("r15#3: after --after-cancel an ordinary submit is accepted again", r.returncode == 0, (r.returncode, r.stderr))
    lqrun(["cancel", ticket_of(r) or "x"], a, sid=s1)
    # #7 the folder is compared as Windows compares it
    k1 = lq.cancel_key(r"C:\Work\Proj", ["pytest"]) if hasattr(lq, "cancel_key") else None
    k2 = lq.cancel_key("c:/work/proj/", ["pytest"]) if hasattr(lq, "cancel_key") else None
    check("r15#7: the same folder in another letter case or with / is the same command", k1 is not None and k1 == k2, (k1, k2))
    k3 = lq.cancel_key("c:/work/proj2", ["pytest"]) if hasattr(lq, "cancel_key") else None
    check("r15#7: control - another folder is another command", k3 is not None and k3 != k1, (k1, k3))


guard("round 15 block", t_round15)


def t_round15_levels():
    proj = os.path.join(WORK, "Dilay")
    sub = os.path.join(proj, "app")
    c = lq.db()
    try:
        c.execute("DELETE FROM lease")
        c.execute("DELETE FROM level")
        tk = "abcdef123456-r15old"
        lq.ticket_write(tk, state="queued", cmd=["pytest"], cwd=sub, t_submit=time.time())
        add_row(c, "0dd0000000d1", lq.PROTO - 1, ticket=tk, prio=0)
        add_row(c, "0ee0000000e1", lq.PROTO, cwd=os.path.join(WORK, "projB"), prio=1)
    finally:
        c.close()
    quiet(["bump", "--project", WORK])  # a setting on a folder ABOVE the entry's project (round 15 #5)
    # #5 clearing through an older entry finds the setting that applies to it, wherever it was set
    rc, out, err = quiet(["bump", "0dd0000000d1", "--project", "--clear"])
    c = lq.db()
    try:
        left = [dict(r) for r in c.execute("SELECT * FROM level")]
    finally:
        c.close()
    check("r15#5: bump <older entry> --project --clear removes the project's setting", rc == 0 and not left, (rc, out, err, left))
    # #8 setting through the stored lower-case key keeps the project's name
    quiet(["bump", "--project", proj])
    quiet(["bump", "--project", lq.norm_folder(proj), "--prio", "batch"])
    c = lq.db()
    try:
        names = [r["name"] for r in c.execute("SELECT name FROM level")]
    finally:
        c.close()
    check("r15#8: a setting changed through its lower-case key keeps its name", names == ["Dilay"], names)
    # #6 the older entry (own priority interactive) is not ranked ahead of the ordered line
    c = lq.db()
    try:
        rows = [dict(r) for r in c.execute("SELECT * FROM lease")]
        levels = lq.load_levels(c)
    finally:
        c.close()
    lq.mark_levels(rows, levels)
    est = lq.wait_estimates(rows + [dict(id="runx", state="run", parent=None, kind="task", t_start=time.time())],
                            lambda r: 600.0, time.time())
    o, nw = est.get("0dd0000000d1", {}), est.get("0ee0000000e1", {})
    check("r15#6: start estimates put the older copy's entry after the ordered line",
          o.get("start_in_s") is not None and nw.get("start_in_s") is not None and nw["start_in_s"] < o["start_in_s"], (o, nw))
    snap = {"config": {}, "pressure": {}, "leases": [dict(r, queue_pos=(0 if r["id"] == "0ee0000000e1" else 1)) for r in rows]}
    found = lq.analyze(snap, time.time())
    head = [f for f in found if f["kind"] == "blocked"]
    check("r15#6: analyze names the runner's first in line, not the older copy's entry",
          head and head[0]["ids"] == ["0ee0000000e1"], head)


guard("round 15 levels block", t_round15_levels)

print(f"{n - len(fails)}/{n} pass")
sys.exit(1 if fails else 0)
