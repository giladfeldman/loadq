"""Round 22 checks (2026-12-14): `start-now` on a run that waits inside an OLDER loadq.
The window marked two runs start-now; their waiting programs (an older installed loadq, row version 2) never read
the mark, and the window showed them "Starting" with "~0 s" for hours. Mechanism: a control written by a newer
loadq into a row whose waiting program is older is silently ignored. Members: the start-now command, the admission
round (apply_controls), the start estimates, `status` (text and --json) and the window's own test of the row.
Pure: runs in this process in a throwaway LOADQ_HOME and starts no other program. Each check has a control.
Usage: python r22_checks.py PATH_TO_loadq.py"""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__))); import scratch
import contextlib, importlib.util, io, json, os, sys, time

path = os.path.abspath(sys.argv[1])
res = []


def check(name, ok, detail=""):
    res.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail else ""))


d = scratch.mkdtemp(prefix="loadq-r22-")
os.environ["LOADQ_HOME"] = d
spec = importlib.util.spec_from_file_location("lq", path)
lq = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lq)
lq.pressure = lambda: {"avail_mb": 9000, "total_mb": 16000, "commit_ratio": 1.0, "headroom_mb": 9000}


def run(argv):
    with contextlib.redirect_stdout(io.StringIO()) as o, contextlib.redirect_stderr(io.StringIO()) as e:
        rc = lq.main(argv)
    return rc, o.getvalue() + e.getvalue()


now = time.time()
c = lq.db()
me, mect = os.getpid(), lq.proc_ctime(os.getpid())  # a live waiter, so status does not reap the rows


def add(i, ver, force=0, label=None):
    c.execute("INSERT INTO lease(id,pid,ctime,grp,cpu,mem,prio,label,state,t_enq,t_start,kind,ver,ack,ticket,force) "
              "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?)",
              (i, me, mect, "g", 1, 500, 1, label or i, "wait", now - 60, None, "task", ver, "tk-" + i[:4], force))


add("01d000000001", 2, label="old-waiter")
add("0ee000000001", lq.PROTO, label="new-waiter")
add("01d0f0ced001", 2, force=1, label="old-forced")   # what the window left behind on 2026-12-14
add("0aa000000001", lq.PROTO, label="busy")
c.execute("UPDATE lease SET state='run', t_start=? WHERE id='0aa000000001'", (now - 30,))

check("version: rows written now carry a version that honours start-now", lq.PROTO >= lq.FORCE_VER)

# 1. the command
# start-now waits a few seconds for an older waiter to pick its start up; none runs here
rc, out = run(["start-now", "01d000000001"])
row = dict(c.execute("SELECT state, ack, force, t_start FROM lease WHERE id='01d000000001'").fetchone())
check("start-now: a run waiting in an older loadq is admitted directly (state run, ack 0), not marked",
      rc == 0 and row["state"] == "run" and row["ack"] == 0 and not row["force"] and row["t_start"], f"rc {rc} {row} {out[:200]}")
check("start-now: ...and says when its waiting program has not picked it up", "not picked it up yet" in out, out[:300])
rc, out = run(["start-now", "0ee000000001"])
f = c.execute("SELECT force FROM lease WHERE id='0ee000000001'").fetchone()[0]
check("start-now: control - a run waiting in this version is marked", rc == 0 and f == 1, f"rc {rc} {out[:160]}")

# 2. the admission round
cands = [dict(r) for r in c.execute("SELECT * FROM lease WHERE state='wait'")]
why = {}
go = lq.apply_controls([], cands, why, None)
check("admission: an old row's mark is not counted as a start", "01d0f0ced001" not in go, go)
check("admission: control - a current row's mark starts it", "0ee000000001" in go, go)
why = {}
lq.apply_controls([], cands, why, "by test")
check("admission (paused): an old marked row is told it is paused, not left unexplained",
      "paused" in why.get("01d0f0ced001", ""), why)

# 3. the estimates
rows = [dict(r) for r in c.execute("SELECT * FROM lease")]
e = lq.wait_estimates(rows, lambda r: 600, now)
check("estimate: an old marked row is not 'starts in 0 s'", e["01d0f0ced001"]["start_in_s"] not in (0, None),
      json.dumps(e.get("01d0f0ced001")))
check("estimate: control - a current marked row starts at once", e["0ee000000001"]["start_in_s"] == 0,
      json.dumps(e.get("0ee000000001")))

# 4. status --json and text
rc, out = run(["status", "--json", "--fast"])
js = json.loads(out[out.index("{"):]) if "{" in out else {}
L = {r["id"]: r for r in js.get("leases", [])}
o = L.get("01d0f0ced001", {})
check("status --json: an old marked row is shown unmarked, with force_ignored",
      o.get("force") == 0 and o.get("force_ignored") == 1, {k: o.get(k) for k in ("force", "force_ignored", "ver")})
n = L.get("0ee000000001", {})
check("status --json: control - a current marked row keeps its mark", n.get("force") == 1 and not n.get("force_ignored"),
      {k: n.get(k) for k in ("force", "force_ignored")})
check("status --json: every row carries its version (the window decides start-now from it)",
      all("ver" in r for r in js.get("leases", [])) and len(L) == 4, len(L))
rc, out = run(["status", "--fast"])
line = next((l for l in out.splitlines() if "old-forced" in l), "")
check("status text: the old marked row says its mark was not read and to start it again",
      "not read by its older loadq" in line, line)

# 5. the window's own rule (gui/ui/app.js): same version threshold as the core, and start-now offered only by it
js_path = os.path.join(os.path.dirname(os.path.dirname(path)), "gui", "ui", "app.js")
if os.path.exists(js_path):
    src = open(js_path, encoding="utf-8").read()
    check("window: a mark the older loadq did not read is explained (force_ignored)", "r.force_ignored" in src)
    check("window: every start-now offer goes through canStartNow (menu, batch, detail button)",
          src.count("canStartNow(") >= 3 and "!r.force)" not in src and "!!r.force" not in src)
else:
    print("SKIP window checks: no gui/ui/app.js beside this loadq.py")

c.close()

# 6. end to end against a REAL older loadq (optional second argument: that copy's loadq.py). It waits behind a
# blocker holding every CPU token; this version's start-now must make it run its command.
old_path = sys.argv[2] if len(sys.argv) > 2 else ""
if old_path and os.path.exists(old_path):
    import subprocess
    d2 = scratch.mkdtemp(prefix="loadq-r22-e2e-")
    with open(os.path.join(d2, "config.json"), "w", encoding="utf-8") as fh:
        json.dump({"cpu_tokens": 2}, fh)
    env = dict(os.environ, LOADQ_HOME=d2)
    NW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    # an empty queue always lets one run start, so a blocker holds every CPU token first
    blk = subprocess.Popen([sys.executable, old_path, "run", "--cpu", "2", "--label", "r22-blocker", "--",
                            sys.executable, "-c", "import time; time.sleep(120)"], env=env,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=NW)
    time.sleep(4)
    w = subprocess.Popen([sys.executable, old_path, "run", "--label", "r22-old-waiter", "--", sys.executable, "-c",
                          "print('r22-ran')"], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                         creationflags=NW)
    lid, t0 = None, time.time()
    while lid is None and time.time() - t0 < 30 and w.poll() is None:
        st = subprocess.run([sys.executable, path, "status", "--json", "--fast"], env=env, capture_output=True,
                            text=True, creationflags=NW)
        try:
            js2 = json.loads(st.stdout)
            lid = next((r["id"] for r in js2["leases"] if r.get("label") == "r22-old-waiter" and r["state"] == "wait"), None)
            ver2 = next((r.get("ver") for r in js2["leases"] if r.get("id") == lid), None)
        except Exception:
            pass
        time.sleep(0.5)
    check("e2e: the older loadq queues and waits (control: it does not start on its own)",
          lid is not None and w.poll() is None, f"lid {lid} poll {w.poll()}")
    if lid:
        check("e2e: the waiting row is an older version", (ver2 or 0) < lq.FORCE_VER, ver2)
        sn = subprocess.run([sys.executable, path, "start-now", lid], env=env, capture_output=True, text=True,
                            creationflags=NW)
        try:
            out2, _ = w.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            w.kill()
            out2, _ = w.communicate()
        check("e2e: start-now makes the older waiter run its command", w.returncode == 0 and "r22-ran" in out2,
              f"rc {w.returncode} start-now rc {sn.returncode} {sn.stderr[-200:]} | {out2[-200:]}")
        check("e2e: start-now saw the pickup (no 'not picked up' note)", "not picked it up" not in sn.stderr, sn.stderr[-200:])
    else:
        w.kill()
    blk.kill()  # its Job Object ends the sleeping child with it
    blk.wait()
else:
    print("SKIP e2e with an older loadq: pass its loadq.py as the second argument")

print(f"{sum(res)}/{len(res)} passed")
sys.exit(0 if all(res) else 1)
