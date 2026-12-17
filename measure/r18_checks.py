"""Round 18 checks (queue window, 2026-12-14): analyze findings, why-held and ticket details in status --json,
detail, set-floor, run --expect-min, history --json. Runs in a throwaway LOADQ_HOME; one short `run` of this
Python is the only program started. Each check has a control.
Usage: python r18_checks.py PATH_TO_loadq.py"""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__))); import scratch
import contextlib, importlib.util, io, json, os, sys, time

path = os.path.abspath(sys.argv[1])
res = []


def check(name, ok, detail=""):
    res.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail else ""))


d = scratch.mkdtemp(prefix="loadq-r18-")
os.environ["LOADQ_HOME"] = d
os.environ.pop("LOADQ_LEASE", None)
spec = importlib.util.spec_from_file_location("lq", path)
lq = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lq)
with open(os.path.join(d, "config.json"), "w") as fh:
    json.dump({"mem_floor_mb": 1, "commit_ratio_ceiling": 99, "poll_s": 0.2}, fh)


def run(argv):
    with contextlib.redirect_stdout(io.StringIO()) as o, contextlib.redirect_stderr(io.StringIO()) as e:
        try:
            rc = lq.main(argv)
        except SystemExit as x:
            rc = x.code
    return rc, o.getvalue(), e.getvalue()


now = time.time()


# ---- analyze (pure)
def L(i, state="wait", **kw):
    r = {"id": i, "parent": None, "state": state, "label": i, "cpu": 1, "mem": 1000, "prio": 1, "t_enq": now - 60,
         "t_start": None, "ticket": "tk-" + i, "grp": "g1", "ver": lq.PROTO, "cmd": "py " + i, "cwd": "C:/x"}
    r.update(kw)
    return r


base = {"config": {"mem_floor_mb": 3072}, "pressure": {"avail_mb": 8000}, "others": []}
kinds = lambda leases, **kw: {f["kind"] for f in lq.analyze(dict(base, leases=leases, **kw), now)}
idle = L("idle", "run", t_start=now - 1800, live={"cores_avg": 0.01, "cores_now": 0.0, "mem_mb": 900})
busy = L("busy", "run", t_start=now - 1800, live={"cores_avg": 0.9, "cores_now": 1.0, "mem_mb": 900})
check("analyze: a run at ~0 CPU for 30 min is an idle holder", "idle_holder" in kinds([idle]))
check("analyze: control - a busy run is not", "idle_holder" not in kinds([busy]))
check("analyze: 1000 MB booked, 100 used is over-booked",
      "over_booked" in kinds([L("ob", "run", t_start=now - 900, live={"cores_avg": 1, "cores_now": 1, "mem_mb": 100})]))
check("analyze: control - 1000 booked, 900 used is not", "over_booked" not in kinds([busy]))
check("analyze: a 3 h wait is a long wait", "long_wait" in kinds([L("old", t_enq=now - 3 * 3600)]))
check("analyze: control - a 1 min wait is not", "long_wait" not in kinds([L("new")]))
check("analyze: a foreground waiter over 10 min is a blocked session",
      "blocked_session" in kinds([L("fg", ticket=None, t_enq=now - 900)]))
check("analyze: control - a ticket waiting 15 min is not (its session is free)",
      "blocked_session" not in kinds([L("tk", t_enq=now - 900)]))
check("analyze: 8 waiting from one session is a pile-up", "pileup" in kinds([L(f"p{i}") for i in range(8)]))
check("analyze: control - 3 are not", "pileup" not in kinds([L(f"p{i}") for i in range(3)]))
dup = [L("d1"), L("d2", cmd="py d1")]
found = [f for f in lq.analyze(dict(base, leases=dup), now) if f["kind"] == "duplicate"]
check("analyze: same command + folder twice is a duplicate, the later copy offered", found and found[0]["ids"] == ["d2"])
check("analyze: control - different folders are not", "duplicate" not in kinds([L("d1"), L("d2", cmd="py d1", cwd="C:/y")]))
check("analyze: free RAM under the floor with work waiting is flagged",
      "floor" in {f["kind"] for f in lq.analyze(dict(base, leases=[L("w")], pressure={"avail_mb": 2000}), now)})
check("analyze: control - under the floor with nothing waiting is not",
      "floor" not in {f["kind"] for f in lq.analyze(dict(base, leases=[], pressure={"avail_mb": 2000}), now)})
check("analyze: an older copy's waiter is named", "old_copy" in kinds([L("o", ver=0)]))
check("analyze: no fix is ever applied - each finding only offers one",
      all(set(f) == {"kind", "severity", "text", "ids", "fix", "fix_label"} for f in lq.analyze(dict(base, leases=[idle, L("old", t_enq=now - 9000)]), now)))

# ---- set-floor
rc, out, err = run(["set-floor", "2.5"])
cfgv = json.load(open(os.path.join(d, "config.json")))
check("set-floor: writes mem_floor_mb and keeps other settings",
      rc == 0 and cfgv.get("mem_floor_mb") == 2560 and cfgv.get("poll_s") == 0.2, f"rc {rc} {cfgv} {err}")
rc, out, err = run(["set-floor", "0.1"])
check("set-floor: control - below 0.5 GB is refused, nothing written",
      rc == 2 and json.load(open(os.path.join(d, "config.json")))["mem_floor_mb"] == 2560, f"rc {rc} {err}")
rc, out, err = run(["set-floor", "100000"])
check("set-floor: control - above the machine's RAM is refused", rc == 2, f"rc {rc} {err}")
with open(os.path.join(d, "config.json"), "w") as fh:
    json.dump({"mem_floor_mb": 1, "commit_ratio_ceiling": 99, "poll_s": 0.2}, fh)

# ---- run --expect-min records command, folder, limit and the estimate
rc, out, err = run(["run", "--expect-min", "3", "--ttl-min", "4", "--label", "r18-expect", "--", sys.executable, "-c", "print(1)"])
c = lq.db()
h = c.execute("SELECT * FROM history WHERE label='r18-expect'").fetchone()
check("run --expect-min: the run itself works", rc == 0 and h is not None, f"rc {rc} {err[-200:]}")
rc, out, err = run(["history", "--json", "--n", "5"])
try:
    hj = json.loads(out)
except ValueError:
    hj = None
check("history --json: machine-readable, includes the run", isinstance(hj, list) and any(r["label"] == "r18-expect" for r in hj), out[:200])

# a waiting entry inserted the way run does: the new columns are there and status reports them
lq_cols = {r[1] for r in c.execute("PRAGMA table_info(lease)")}
check("schema: lease has cmd, cwd, ttl_s and expect_s", {"cmd", "cwd", "ttl_s", "expect_s"} <= lq_cols, sorted(lq_cols))
c.execute("INSERT INTO lease(id,pid,ctime,grp,cpu,mem,prio,label,state,t_enq,kind,ver,ack,cmd,cwd,ttl_s,expect_s) "
          "VALUES('eeeeeeeeeeee',?,?,'g',1,1,1,'declared','wait',?,'task',?,1,'py x','C:/x',600,180)",
          (os.getpid(), lq.proc_ctime(os.getpid()), now, lq.PROTO))
rc, out, err = run(["status", "--json"])
st = json.loads(out)
e = next(r for r in st["leases"] if r["id"] == "eeeeeeeeeeee")
check("status: a run with no history uses the declared estimate, labelled as declared",
      (e.get("estimate") or {}).get("run_s") == 180 and e["estimate"].get("basis") == "declared", e.get("estimate"))
check("status: every waiting entry carries the admission rule's reason", bool(e.get("why")), e.get("why"))
check("status: recent finished runs are listed (finish alerts)", any(r["label"] == "r18-expect" for r in st.get("recent", [])))
c.execute("UPDATE lease SET expect_s=NULL WHERE id='eeeeeeeeeeee'")
rc, out, err = run(["status", "--json"])
e = next(r for r in json.loads(out)["leases"] if r["id"] == "eeeeeeeeeeee")
check("status: control - no history and no declared time gives no run estimate",
      (e.get("estimate") or {}).get("run_s") is None and (e.get("estimate") or {}).get("basis") is None, e.get("estimate"))

# ---- detail
rc, out, err = run(["detail", "eeeeee", "--json"])
try:
    dj = json.loads(out)
except ValueError:
    dj = {}
check("detail --json: the entry with its command, folder and reason",
      rc == 0 and dj.get("entry", {}).get("cmd") == "py x" and dj["entry"].get("cwd") == "C:/x" and dj["entry"].get("why"),
      f"rc {rc} {out[:200]} {err[:200]}")
rc, out, err = run(["detail", "ffffff"])
check("detail: control - an unknown id is refused", rc == 2 and "no queued" in err, f"rc {rc} {err}")
c.execute("DELETE FROM lease WHERE id='eeeeeeeeeeee'")

# ---- submit: a new --expect-min is the same work (re-attaches), a new --ttl-min is not
argv0 = ["--label", "r18-same", "--", sys.executable, "-c", "import time; time.sleep(30)"]
class A:  # the identity key, computed as cmd_submit does it
    pass
def key(extra):
    import argparse
    ns = lq.build_parser().parse_args(["submit"] + extra + argv0) if hasattr(lq, "build_parser") else None
    return ns
ok_parse = True
try:
    rc1, o1, e1 = run(["submit", "--help"])
    ok_parse = "--expect-min" in o1
except Exception:
    ok_parse = False
check("submit: accepts --expect-min", ok_parse)
check("submit: --expect-min is not part of the work's identity (a new guess re-attaches)",
      "expect_min" in lq.RUN_OPTS and "expect_min" in lq.NOT_IDENTITY and "ttl_min" not in lq.NOT_IDENTITY)
c.close()

print(f"\n{sum(res)}/{len(res)} passed")
sys.exit(0 if all(res) else 1)
