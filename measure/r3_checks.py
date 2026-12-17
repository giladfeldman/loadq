"""Regression checks for bugs other sessions hit while using loadq on 2026-11-17 (debt d-03065e, d-a841dd,
d-d65a06), plus the backlog fixes after consult round 2. One check per class member, each watched failing
on the previous commit.  Usage: python r3_checks.py PATH_TO_loadq.py"""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__))); import scratch  # d-3914e5
import importlib.util, json, os, sqlite3, subprocess, sys, time, types

path = os.path.abspath(sys.argv[1])
res = []


def check(name, ok, detail=""):
    res.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail else ""))


skipped = []


def skip(name, why):
    """A check whose path the machine did not let run: neither a pass nor a fail (no-pretending rule)."""
    skipped.append(name)
    print(f"NOT RUN {name}  [{why}]")


def fresh():
    d = scratch.mkdtemp(prefix="loadq-r3-")
    return d, dict(os.environ, LOADQ_HOME=d)


def run(env, *cmd, timeout=120, **kw):
    return subprocess.run([sys.executable, path, *cmd], env=env, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout, **kw)


tmp, env = fresh()
os.environ["LOADQ_HOME"] = tmp
spec = importlib.util.spec_from_file_location("lq", path)
lq = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lq)

# --- the queue starts a program by the same name rule as the shell that typed it
r = run(env, "run", "--", "bash", "-c", "uname -s")
check("start: `bash -c` is Git bash, not the WSL launcher", r.returncode == 0 and ("MINGW" in r.stdout or "MSYS" in r.stdout),
      f"rc {r.returncode} {(r.stdout + r.stderr).strip()[:90]}")
r = run(env, "run", "--", "npm", "--version")
check("start: `npm` (a .cmd file) is found", r.returncode == 0 and r.stdout.strip()[:1].isdigit(), f"rc {r.returncode} {(r.stdout + r.stderr).strip()[:90]}")
r = run(env, "run", "--", "no-such-program-xyz", "--x")
check("start: control - a missing program is still exit 127", r.returncode == 127, f"rc {r.returncode}")
ra = getattr(lq, "resolve_argv", None)
check("start: control - an explicit path is used as given", ra is not None and ra(["C:/x/bash.exe", "-c", "y"], dict(os.environ)) == ["C:/x/bash.exe", "-c", "y"])

# --- bookkeeping never changes the command's exit code
tmp2, env2 = fresh()
c = sqlite3.connect(os.path.join(tmp2, "state.db"))
c.execute("CREATE TABLE history(id TEXT, grp TEXT, label TEXT, cpu INT, prio INT, wait_s REAL, run_s REAL, rc INT, "
          "t_end REAL, peak_mb INT, cpu_s REAL, extra INT NOT NULL)")  # an insert from this version fails
c.commit(); c.close()
r = run(env2, "run", "--", sys.executable, "-c", "print('ok')")
check("record: a failed history write does not turn a passing run into exit 1", r.returncode == 0, f"rc {r.returncode} {r.stderr.strip()[-120:]}")
r = run(env2, "run", "--", sys.executable, "-c", "import sys; sys.exit(3)")
check("record: control - a failing command keeps its own exit code", r.returncode == 3, f"rc {r.returncode}")

# --- wait prints any log on a cp1252 console
envc = dict(env, PYTHONIOENCODING="cp1252")
r = run(env, "submit", "--", sys.executable, "-c", "import sys; sys.stdout.buffer.write('arrow \\u2192 umlaut \\u00fc han \\u4e2d\\n'.encode('utf-8'))")
tid = r.stdout.split()[0] if r.stdout.split() else "none"
r = subprocess.run([sys.executable, path, "wait", tid, "--timeout", "90"], env=envc, capture_output=True, timeout=120)
check("wait: a UTF-8 log on a cp1252 console prints, no crash", r.returncode == 0 and b"Traceback" not in r.stderr,
      f"rc {r.returncode} {r.stderr[-120:]!r}")

# --- the 60-minute rule applies to runs started by an older loadq version too (d-87ccbc)
cdb = lq.db()
cdb.execute("DELETE FROM lease")
oldrun = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(120)"])
newrun = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(120)"]); time.sleep(0.5)
for lid_, p_, ts in (("oldver-overdue", oldrun, time.time() - 3 * 3600), ("oldver-young", newrun, time.time() - 60)):
    cdb.execute("INSERT INTO lease(id,pid,ctime,grp,parent,cpu,mem,prio,label,state,t_enq,t_start,kind,ver) VALUES"
                "(?,?,?,'z',NULL,1,1,1,?,'run',?,?,'task',1)", (lid_, p_.pid, lq.proc_ctime(p_.pid), lid_, ts, ts))
d = lq.doctor(fix=True)
# wait for the stop, never a fixed sleep: on a loaded machine a stopped process took longer than 1 s to be
# reaped (2026-11-30, second final pass); a control that must stay running is checked after this wait
for _ in range(100):
    if oldrun.poll() is not None:
        break
    time.sleep(0.1)
check("doctor: an older-version run 3 h old is stopped", oldrun.poll() is not None, "; ".join(d["issues"])[:150])
# the control: a wrong stop lands within about this long; give it 1 s to show (consult round 9)
for _ in range(10):
    if newrun.poll() is not None:
        break
    time.sleep(0.1)
check("doctor: control - an older-version run 1 min old is left alone", newrun.poll() is None)
oldrun.kill(); newrun.kill()

# --- orphans: "ended" needs positive proof, not 2 h of quiet (d-af408e, consult r2 Sol #12)
U = "0123abcd-0000-4000-8000-00000000abcd"
T = f"tail -f C:/Users/x/AppData/Local/Temp/claude/1a4ad3/{U}/tasks/b1.output"
P = lambda pid, ppid, name, ct, cmd="": {"pid": pid, "ppid": ppid, "name": name, "ctime": ct, "cmd": cmd, "priv": 2**20}
job = P(20, 999, "python.exe", 100, T)
quiet = {U: 10000 - 3 * 3600}
live = P(5, 1, "claude.exe", 50, f"C:/x/claude-code/claude.exe --output-format stream-json --resume={U}")
other = P(6, 1, "claude.exe", 50, "C:/x/claude-code/claude.exe --resume=99999999-0000-4000-8000-000000000000")
noid = P(7, 1, "claude.exe", 50, "C:/x/claude-code/claude.exe")
own = lambda tbl: {r["pid"]: r["owner"] for r in lq.classify(tbl, 10000, 3600, quiet)}.get(20)
check("orphans: a job in a session quiet for 3 h whose process still runs is alive", own([live, job]) == "session alive", own([live, job]))
check("orphans: control - quiet 3 h and no running session has its id -> ended", own([other, job]) == "session gone", own([other, job]))
check("orphans: a running session without an id could own it -> not 'session gone'", own([other, noid, job]) != "session gone", own([other, noid, job]))

# --- short runs: a command that ran close to the limit is warned about at admission (d-c1d455)
tmp3, env3 = fresh()
os.environ["LOADQ_HOME"] = tmp3
h = lq.db()
# history keyed on folder+command, as loadq writes it since d-168aea (an explicit --label alone no longer matches):
# each label its own command, so each has its own key
cmds = {lbl: [sys.executable, "-c", f"pass  # {lbl}"] for lbl in ("slow-suite", "near-suite", "quick")}
ck = {lbl: lq.cmd_key(types.SimpleNamespace(command=c_)) for lbl, c_ in cmds.items()}
for i, (lbl, run_s, rc) in enumerate([("slow-suite", 3600, 124), ("slow-suite", 1500, 0), ("near-suite", 2900, 0), ("quick", 30, 0)]):
    h.execute("INSERT INTO history(id,grp,label,cpu,prio,wait_s,run_s,rc,t_end,ckey) VALUES(?,?,?,?,?,?,?,?,?,?)",
              (f"h{i}", "g", lbl, 1, 1, 0, run_s, rc, time.time() - 100 + i, ck[lbl]))
h.close()
w = {lbl: run(env3, "run", "--label", lbl, "--", *cmds[lbl]).stderr for lbl in ("slow-suite", "near-suite", "quick")}
check("short runs: a command stopped at the limit last time is warned about before it starts", "warning" in w["slow-suite"], w["slow-suite"][:120])
check("short runs: a command whose last run took 48 of 60 min is warned about", "warning" in w["near-suite"], w["near-suite"][:120])
check("short runs: control - a 30-second command gets no warning", "warning" not in w["quick"], w["quick"][:120])

# --- CPU: charged what the command really used, never more than declared (owner approved 2026-11-17)
tmp4, env4 = fresh()
os.environ["LOADQ_HOME"] = tmp4
h = lq.db()
hist = [("wide", 5, 2.0), ("young", 2, 2.0), ("busy", 5, 9.5)]  # label, runs, cores used per run
probe = ("import os,sqlite3;c=sqlite3.connect(os.path.join(os.environ['LOADQ_HOME'],'state.db'));"
         "print(os.environ['LOADQ_WIDTH'], c.execute('SELECT cpu FROM lease WHERE id=?',(os.environ['LOADQ_LEASE'],)).fetchone()[0])")
pcmd = {lbl: [sys.executable, "-c", probe + f"  # {lbl}"] for lbl, _, _ in hist}  # own command, own key (d-168aea)
for lbl, n_, cores in hist:
    for i in range(n_):
        h.execute("INSERT INTO history(id,grp,label,cpu,prio,wait_s,run_s,rc,t_end,peak_mb,cpu_s,ckey) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                  (f"{lbl}{i}", "g", lbl, 8, 1, 0, 100, 0, time.time() - 100 + i, 100, 100 * cores,
                   lq.cmd_key(types.SimpleNamespace(command=pcmd[lbl]))))
h.close()
got = {}
for lbl, _, _ in hist:
    out = run(env4, "run", "--cpu", "8", "--label", lbl, "--", *pcmd[lbl]).stdout.split()
    got[lbl] = out[-2:] if len(out) >= 2 else out
check("cpu: a command that used 2 cores of 8 is charged 3 tokens and still runs 8 wide", got["wide"] == ["8", "3"], str(got["wide"]))
check("cpu: control - with only 2 runs of history it is charged as declared", got["young"] == ["8", "8"], str(got["young"]))
check("cpu: control - never charged more than declared", got["busy"] == ["8", "8"], str(got["busy"]))

# --- CPU, live: a running command's charge follows what it really uses (re-measured every 30 s)
def live_charge(body, label):
    d, e = fresh()
    with open(os.path.join(d, "config.json"), "w", encoding="utf-8") as fh:
        json.dump({"charge_grace_s": 20}, fh)  # the 5-minute grace before a charge may fall, shortened to fit the test
    p = subprocess.Popen([sys.executable, path, "run", "--cpu", "8", "--label", label, "--", sys.executable, "-c", body], env=e,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    seen = []
    t0 = time.time()
    while time.time() - t0 < 85 and p.poll() is None:
        time.sleep(5)
        try:
            cc = sqlite3.connect(os.path.join(d, "state.db"), timeout=5)
            r = cc.execute("SELECT cpu FROM lease WHERE label=?", (label,)).fetchone(); cc.close()
            if r: seen.append((round(time.time() - t0), r[0]))
        except sqlite3.Error:
            pass
    p.wait(timeout=120)
    holds = []
    try:
        with open(os.path.join(d, "trace.jsonl"), encoding="utf-8") as fh:
            holds = [json.loads(l) for l in fh if '"charge_hold"' in l]
    except OSError:
        pass
    return seen, p.returncode, holds


def saturated_hold(seen, holds, t_from=30):
    """True when every sample after t_from kept the declared charge and the runner traced a saturation hold
    (machine busy >= SATURATED) for it: the drop was withheld by design (d-4b3065), so it was not tested."""
    late = [cp for t, cp in seen if t >= t_from]
    return bool(late) and all(cp == 8 for cp in late) and bool(holds) and all(
        (h.get("busy") or 0) >= getattr(lq, "SATURATED", 0.75) for h in holds)


idle, rc_i, hold_i = live_charge("import time; time.sleep(75)", "idle8")
spin = ("import subprocess,sys,time; ps=[subprocess.Popen([sys.executable,'-c','import time\\nt=time.time()\\nwhile time.time()-t<75: pass']) "
        "for _ in range(2)]; [q.wait() for q in ps]")
busy, rc_b, hold_b = live_charge(spin, "busy2")
late_i = [cp for t, cp in idle if t >= 70]
late_b = [cp for t, cp in busy if t >= 70]
if saturated_hold(idle, hold_i):
    skip("cpu live: an 8-wide run that sits idle is charged at most 1 token after its grace (quarter tokens)",
         f"machine saturated: {len(hold_i)} charge drops held, busy {[h.get('busy') for h in hold_i][:4]}")
else:
    check("cpu live: an 8-wide run that sits idle is charged at most 1 token after its grace (quarter tokens)",
          late_i and late_i[-1] <= 1 and rc_i == 0, str(idle))
check("cpu live: control - it is charged its declared 8 during its first 30 s", any(t < 30 and cp == 8 for t, cp in idle), str(idle))
if saturated_hold(busy, hold_b):
    skip("cpu live: control - a run using 2 cores is charged 2-4, not 1",
         f"machine saturated: {len(hold_b)} charge drops held, busy {[h.get('busy') for h in hold_b][:4]}")
else:
    check("cpu live: control - a run using 2 cores is charged 2-4, not 1", late_b and 2 <= late_b[-1] <= 4 and rc_b == 0, str(busy))

# --- the self-test waits when the machine is loaded (d-127696); self_test itself is replaced, never run here
if hasattr(lq, "SELFTEST_MIN_FREE_MB"):
    real_p, real_st = lq.pressure, lq.self_test
    lq.self_test = lambda: 0
    lq.pressure = lambda: {"avail_mb": 1500, "commit_ratio": 1.9}
    check("self-test: refused on a machine with 1.5 GB free", lq.main(["--self-test"]) == 3)
    check("self-test: control - --force runs it anyway", lq.main(["--self-test", "--force"]) == 0)
    # Since 2026-11-19 the queue guards commit headroom (4096 MB kept) instead of the 1.5x ratio, so the gate
    # does too: its sample runs need the reserve plus 1 GB. (This check said "1.5x ceiling" until 2026-11-27.)
    lq.pressure = lambda: {"avail_mb": 9000, "commit_ratio": 1.2, "headroom_mb": 3000}
    check("self-test: refused with commit headroom under the queue's reserve + 1 GB (its sample runs could not start)",
          lq.main(["--self-test"]) == 3)
    lq.pressure = lambda: {"avail_mb": 9000, "commit_ratio": 1.9, "headroom_mb": 20000}
    check("self-test: control - the retired 1.5x ratio no longer refuses it (1.9x with 20 GB headroom runs)",
          lq.main(["--self-test"]) == 0)
    lq.pressure = lambda: {"avail_mb": 12000, "commit_ratio": 1.0, "headroom_mb": 30000}
    check("self-test: control - runs on a machine with 12 GB free", lq.main(["--self-test"]) == 0)
    lq.pressure, lq.self_test = real_p, real_st
else:
    check("self-test: refused on a machine with 1.5 GB free", False, "no load gate")

# --- standby: time limits count awake time, not wall time (2026-11-18: a run stopped at "60 min" had slept 38)
tmp5, env5 = fresh()
os.environ["LOADQ_HOME"] = tmp5
cdb = lq.db()
aw = lq.awake() if hasattr(lq, "awake") else time.monotonic()
slept = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(120)"])
ran = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(120)"]); time.sleep(0.5)
ok_insert, err = True, ""
for lid_, p_, a0 in (("slept", slept, aw - 60), ("ran", ran, aw - 3 * 3600)):
    try:
        cdb.execute("INSERT INTO lease(id,pid,ctime,grp,parent,cpu,mem,prio,label,state,t_enq,t_start,kind,ver,a_start) VALUES"
                    "(?,?,?,'z',NULL,1,1,1,?,'run',?,?,'task',?,?)",
                    (lid_, p_.pid, lq.proc_ctime(p_.pid), lid_, time.time() - 3 * 3600, time.time() - 3 * 3600, lq.PROTO, a0))
    except sqlite3.Error as e:
        ok_insert, err = False, str(e)
d = lq.doctor(fix=True)
# wait for the stop, never a fixed sleep: on a loaded machine a stopped process took longer than 1 s to be
# reaped (2026-11-30, second final pass); a control that must stay running is checked after this wait
for _ in range(100):
    if ran.poll() is not None:
        break
    time.sleep(0.1)
# the control: a wrong stop lands within about this long; give it 1 s to show (consult round 9)
for _ in range(10):
    if slept.poll() is not None:
        break
    time.sleep(0.1)
check("standby: a run started 3 h ago that was awake 1 min of it is left alone", ok_insert and slept.poll() is None,
      "; ".join(d["issues"])[:150] if ok_insert else err)
check("standby: control - a run awake 3 h is stopped", ok_insert and ran.poll() is not None)
slept.kill(); ran.kill()
cdb.execute("DELETE FROM lease")
with open(os.path.join(tmp5, "watch_state.json"), "w", encoding="utf-8") as fh:
    json.dump({"t": time.time() - 3 * 3600, "a": aw - 120, "cpu": {}}, fh)
iss = " ".join(lq.doctor(fix=False)["issues"])
check("standby: no 'sampling stopped' alarm when the 3 h gap was spent asleep", "hog-watch" not in iss, iss[:150])
with open(os.path.join(tmp5, "watch_state.json"), "w", encoding="utf-8") as fh:
    json.dump({"t": time.time() - 3 * 3600, "a": aw - 3 * 3600, "cpu": {}}, fh)
iss = " ".join(lq.doctor(fix=False)["issues"])
check("standby: control - a 3 h awake gap is still reported", "hog-watch" in iss, iss[:150])
# the runner's own limit: a wall clock that races ahead (as across standby) must not stop a short run
real_time = lq.time
t_go = time.monotonic()


class FastWall:
    def __getattr__(self, n):
        return getattr(real_time, n)

    def time(self):
        return real_time.time() + 200 * (real_time.monotonic() - t_go)


lq.time = FastWall()
try:
    # 35 s: the runner looks at its clock every 30 s, so the run must outlast one look
    rc_w = lq.main(["run", "--ttl-min", "1", "--", sys.executable, "-c", "import time; time.sleep(35)"])
finally:
    lq.time = real_time
check("standby: a 35-second run whose wall clock jumps 2 h is not stopped at its 1-minute limit", rc_w == 0, f"rc {rc_w}")
rc_c = lq.main(["run", "--ttl-min", "0.05", "--", sys.executable, "-c", "import time; time.sleep(20)"])
check("standby: control - a run really past its limit is still stopped (exit 124)", rc_c == 124, f"rc {rc_c}")

# (consult r3 checks: measure/checks_pure.py - they need no programs started)

n = len(res)
print(f"\n{sum(res)}/{n} pass" + (f"; {len(skipped)} NOT RUN (machine saturated)" if skipped else ""))
sys.exit(0 if all(res) else 1)
