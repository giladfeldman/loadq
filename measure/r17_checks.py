"""Round 17 checks (queue controls for the public release, 2026-12-13): version, bump, start-now, pause/resume,
wait estimates, per-run samples. Pure: runs inside this process in a throwaway LOADQ_HOME and starts no other
program. Each check has a control.
Usage: python r17_checks.py PATH_TO_loadq.py"""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__))); import scratch
import contextlib, importlib.util, io, json, os, sys, time

path = os.path.abspath(sys.argv[1])
res = []


def check(name, ok, detail=""):
    res.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail else ""))


d = scratch.mkdtemp(prefix="loadq-r17-")
os.environ["LOADQ_HOME"] = d
spec = importlib.util.spec_from_file_location("lq", path)
lq = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lq)


def run(argv):
    with contextlib.redirect_stdout(io.StringIO()) as o, contextlib.redirect_stderr(io.StringIO()) as e:
        rc = lq.main(argv)
    return rc, o.getvalue() + e.getvalue()


rc, out = run(["version"])
check("version: prints the release version", rc == 0 and out.strip() == f"loadq {lq.VERSION}", out)

now = time.time()
c = lq.db()


def add(i, state="wait", prio=1, mem=500, t_enq=None, ticket=None, label=None, t_start=None, ckey=None):
    c.execute("INSERT INTO lease(id,pid,ctime,grp,cpu,mem,prio,label,state,t_enq,t_start,kind,ver,ack,ticket,ckey) "
              "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?)",
              (i, 1, 1, "g", 1, mem, prio, label or f"job #{i[:8]}", state, t_enq or now, t_start, "task", lq.PROTO,
               ticket, ckey))


add("aaaaaaaaaaaa", ticket="tk-a")
add("bbbbbbbbbbbb", state="run", t_start=now - 100)
add("cccccccccccc", prio=2, label="batch job #cafe1234")

# find_lease: ticket, id prefix, label hash; unknown and ambiguous refused
check("find: by ticket, id prefix and #label hash",
      lq.find_lease(c, "tk-a")[0]["id"] == "aaaaaaaaaaaa" and lq.find_lease(c, "aaaaaa")[0]["id"] == "aaaaaaaaaaaa"
      and lq.find_lease(c, "#cafe1234")[0]["id"] == "cccccccccccc")
check("find: control - an unknown id is refused with a reason", lq.find_lease(c, "ffffff")[0] is None
      and "no queued" in lq.find_lease(c, "ffffff")[1])

# bump
rc, out = run(["bump", "cccccc"])
p = c.execute("SELECT prio FROM lease WHERE id='cccccccccccc'").fetchone()[0]
check("bump: raises a waiting entry one level", rc == 0 and p == 1, f"rc {rc} prio {p} {out}")
rc, out = run(["bump", "cccccc", "--prio", "interactive"])
p = c.execute("SELECT prio FROM lease WHERE id='cccccccccccc'").fetchone()[0]
check("bump: --prio sets the level", rc == 0 and p == 0)
rc, out = run(["bump", "bbbbbb"])
check("bump: control - a running entry is refused (priority only orders the line)", rc == 2 and "running" in out, out)

# start-now: marks force, warns with memory headroom; the admission round then starts it whatever the rule says
def _broken():
    raise RuntimeError("r17 gauge")


lq.pressure = _broken
rc, out = run(["start-now", "cccccc"])
f = c.execute("SELECT force FROM lease WHERE id='cccccccccccc'").fetchone()[0]
check("start-now: memory unreadable -> refused (exit 1), the entry is not marked", rc == 1 and not f
      and "not started" in out, f"rc {rc} force {f} {out[:160]}")
lq.pressure = lambda: {"avail_mb": 3000, "total_mb": 16000}
rc, out = run(["start-now", "aaaaaa"])
f = c.execute("SELECT force FROM lease WHERE id='aaaaaaaaaaaa'").fetchone()[0]
check("start-now: marks the entry and says how much RAM would stay free (warns under the floor)",
      rc == 0 and f == 1 and "2500 MB" in out and "WARNING" in out, out[:200])
cands = [dict(r) for r in c.execute("SELECT * FROM lease WHERE state='wait'")]
why = {}
go = lq.apply_controls([], cands, why, None)
check("start-now: the admission round starts it though the rule admitted nothing",
      go == ["aaaaaaaaaaaa"] and why["aaaaaaaaaaaa"] == "admitted: start-now")
check("start-now: control - an unmarked entry the rule did not admit stays waiting", "cccccccccccc" not in go)

# pause / resume
rc, out = run(["pause", "--hours", "1"])
ps = lq.pause_state(time.time())
check("pause: the queue reports paused, with its end", rc == 0 and ps and "until" in ps, str(ps))
why = {}
go = lq.apply_controls(["cccccccccccc"], cands, why, ps)
check("pause: nothing the rule admitted starts; a start-now entry still does",
      go == ["aaaaaaaaaaaa"] and "paused" in why["cccccccccccc"], f"{go} {why}")
check("pause: an expired pause is no pause", lq.pause_state(time.time() + 7200) is None)
rc, out = run(["resume"])
check("resume: ends the pause", rc == 0 and lq.pause_state(time.time()) is None)
check("pause: control - not paused, the rule's choice stands",
      lq.apply_controls(["cccccccccccc"], [x for x in cands if x["id"] == "cccccccccccc"], {}, None) == ["cccccccccccc"])

# wait estimates (pure)
rows = [{"id": "r1", "state": "run", "t_start": now - 60, "kind": "task"},
        {"id": "r2", "state": "run", "t_start": now - 10, "kind": "task"},
        {"id": "w1", "state": "wait", "prio": 1, "t_enq": now - 50},
        {"id": "w2", "state": "wait", "prio": 1, "t_enq": now - 40},
        {"id": "w3", "state": "wait", "prio": 0, "t_enq": now - 5}]
est = {"r1": 100, "r2": 300, "w1": 50, "w2": 50, "w3": 20}
e = lq.wait_estimates(rows, lambda r: est.get(r["id"]), now)
check("estimates: the line takes places as running work ends (priority first, then arrival)",
      e["w3"]["start_in_s"] == 40 and e["w1"]["start_in_s"] == 60 and e["w2"]["start_in_s"] == 110,
      json.dumps(e))
e = lq.wait_estimates(rows, lambda r: None if r["id"] == "r1" else est.get(r["id"]), now)
check("estimates: a place whose run time is unknown is skipped; the line goes through the known one",
      (e["w3"]["start_in_s"], e["w1"]["start_in_s"], e["w2"]["start_in_s"]) == (290, 310, 360), json.dumps(e))
e = lq.wait_estimates(rows, lambda r: None if r["id"] in ("r1", "r2") else est.get(r["id"]), now)
check("estimates: control - with every running time unknown, starts are unknown, never zero",
      all(v["start_in_s"] is None for v in e.values()), json.dumps(e))

# run_estimate from history, keyed on folder+command first
for i, rs in enumerate((100, 200, 300)):
    c.execute("INSERT INTO history(id,grp,label,cpu,prio,wait_s,run_s,rc,t_end,ckey) VALUES(?,?,?,?,?,?,?,?,?,?)",
              (f"h{i}", "g", "L", 1, 1, 0, rs, 0, now + i, "k1"))
c.execute("INSERT INTO history(id,grp,label,cpu,prio,wait_s,run_s,rc,t_end,ckey) VALUES('h9','g','L',1,1,0,9999,0,?,'k2')",
          (now + 9,))
check("estimates: run time is the median of this exact command's last runs", lq.run_estimate(c, "k1", "L") == 200)
check("estimates: control - without a key, the label's runs (all of them) count",
      lq.run_estimate(c, None, "L") == 300 and lq.run_estimate(c, None, None) is None)

# status --json carries version, pause and estimates
rc, out = run(["status", "--json", "--fast"]) if "--fast" in open(path, encoding="utf-8").read() else run(["status", "--json"])
js = json.loads(out[out.index("{"):]) if "{" in out else {}
check("status --json: version, paused and each entry's estimate",
      js.get("version") == lq.VERSION and "paused" in js and all("estimate" in r for r in js.get("leases", [])),
      out[:160])

# samples
lq.record_sample(c, "bbbbbbbbbbbb", now - 8 * 86400, 1.5, 100)
lq.record_sample(c, "bbbbbbbbbbbb", now, 0.7, 120)
n0 = c.execute("SELECT COUNT(*) FROM samples").fetchone()[0]
pruned = lq.prune_samples(c, now)
n1 = c.execute("SELECT COUNT(*) FROM samples").fetchone()[0]
check("samples: points are stored and those past 7 days pruned", n0 == 2 and pruned == 1 and n1 == 1)
src = open(path, encoding="utf-8").read()
check("samples: the runner records one per CPU re-measure", "record_sample(c, lid, time.time(), rate, pk)" in src)
c.close()

n = len(res)
print(f"\n{sum(res)}/{n} pass")
sys.exit(0 if all(res) else 1)
