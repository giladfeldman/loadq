"""Regression checks for the fixes made in answer to consult round 7 (Sonnet, 2026-11-27): stops and records that
rested on missing evidence, and state changes traced without having happened. Each check was watched FAILING on the
code before those fixes (tmp/consult-r7/frozen/src/loadq.py) and passing after.

Usage: python measure/r8_checks.py [path to loadq.py]   (default: src/loadq.py)
Everything runs in a temporary LOADQ_HOME. Starts a few short Python processes (sleepers that are stopped, three
in-process queued runs of a few seconds), ~25 s.
"""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__))); import scratch  # d-3914e5
import contextlib
import ctypes
import importlib.util
import io
import json
import os
import pathlib
import re
import subprocess
import sys
import threading
import time

here = os.path.dirname(os.path.abspath(__file__))
path = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else os.path.join(here, "..", "src", "loadq.py"))
os.environ.pop("LOADQ_LEASE", None)
os.environ.pop("LOADQ_GROUP", None)
tmp = scratch.mkdtemp("loadq-r8-")
os.environ["LOADQ_HOME"] = tmp
spec = importlib.util.spec_from_file_location("lq", path)
lq = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lq)

fails, n = [], 0


def check(name, cond, detail=""):
    global n
    n += 1
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail else ""))
    if not cond:
        fails.append(name)


def guard(name, fn):
    """A check whose code raises (a function the old code lacks) is a FAIL, never a crash of the suite."""
    try:
        fn()
    except Exception as e:
        check(name, False, f"raised {type(e).__name__}: {str(e)[:160]}")


def fresh_home(tag, cfg=None):
    d = scratch.mkdtemp(f"loadq-r8{tag}-")
    os.environ["LOADQ_HOME"] = d
    if cfg:
        with open(os.path.join(d, "config.json"), "w") as fh:
            json.dump(cfg, fh)
    return d


def trace_lines(d=None):
    p = os.path.join(d or lq.home(), "trace.jsonl")
    if not os.path.exists(p):
        return []
    with open(p, encoding="utf-8") as fh:
        return [json.loads(l) for l in fh if l.strip()]


def add_lease(c, lid, pid, ctime, state="wait", t_start=None, label="probe"):
    cols = {r[1] for r in c.execute("PRAGMA table_info(lease)")}
    row = {"id": lid, "pid": pid, "ctime": ctime, "grp": "g", "parent": None, "cpu": 1, "mem": 1, "prio": 1,
           "label": label, "state": state, "t_enq": time.time() - 50, "t_start": t_start, "kind": "task",
           "ver": lq.PROTO, "ack": 1}
    row = {k: v for k, v in row.items() if k in cols}
    c.execute(f"INSERT INTO lease({','.join(row)}) VALUES({','.join('?' * len(row))})", tuple(row.values()))


class FailingK32:
    """kernel32 with OpenProcess failing for one pid, every time, with Windows error `err`."""

    def __init__(self, real, pid, err):
        self.real, self.pid, self.err = real, pid, err

    def __getattr__(self, name):
        return getattr(self.real, name)

    def OpenProcess(self, acc, inh, pid):
        if pid == self.pid:
            ctypes.set_last_error(self.err)
            return 0
        return self.real.OpenProcess(acc, inh, pid)


def quiet(fn, *a):
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        return fn(*a)


# ---------------------------------------------------------------- F7: "access denied" is not "gone"
def t_denied():
    fresh_home("a")
    me, my_ct = os.getpid(), lq.proc_ctime(os.getpid())
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    dct = lq.proc_ctime(p.pid)
    p.wait()
    time.sleep(0.2)
    real = lq.k32
    try:
        lq.k32 = FailingK32(real, me, 5)  # ERROR_ACCESS_DENIED: an elevated or protected process
        check("F7 a live process that refuses to be opened (error 5) is alive, with its creation time",
              lq.proc_alive(me, my_ct) is True, str(lq.proc_alive(me, my_ct)))
        check("F7 control: ...and a wrong creation time is still a different process",
              lq.proc_alive(me, my_ct + 100) is False, str(lq.proc_alive(me, my_ct + 100)))
        c = lq.db()
        add_lease(c, "den1", me, my_ct, state="run", t_start=time.time() - 10)
        quiet(lq.reap, c)
        kept = c.execute("SELECT COUNT(*) FROM lease WHERE id='den1'").fetchone()[0]
        check("F7 reap keeps a live runner that refuses to be opened", kept == 1, f"rows {kept}")
        lq.k32 = FailingK32(real, p.pid, 5)
        check("F7 control: an exited process with error 5 is not alive", lq.proc_alive(p.pid, dct) is not True,
              str(lq.proc_alive(p.pid, dct)))
        c.close()
    finally:
        lq.k32 = real


guard("F7 access-denied block", t_denied)


# ---------------------------------------------------------------- F4: a run that cannot read its own start time
def t_own_ctime():
    fresh_home("b", {"mem_floor_mb": 0, "commit_reserve_mb": 0, "poll_s": 0.2})
    saved = {k: getattr(lq, k) for k in ("proc_ctime", "handle_ctime") if hasattr(lq, k)}
    try:
        for k in saved:
            setattr(lq, k, lambda *a, **kw: None)
        rc = quiet(lq.main, ["run", "--cpu", "1", "--", sys.executable, "-c", "pass"])
    finally:
        for k, v in saved.items():
            setattr(lq, k, v)
    c = lq.db()
    rows = c.execute("SELECT COUNT(*) FROM lease WHERE ctime IS NULL").fetchone()[0]
    hist = c.execute("SELECT COUNT(*) FROM history").fetchone()[0]
    c.close()
    check("F4 a run that cannot read its own start time refuses (exit 2) and leaves no entry",
          rc == 2 and rows == 0 and hist == 0, f"rc {rc}, entries without a start time {rows}, history {hist}")
    rc2 = quiet(lq.main, ["run", "--cpu", "1", "--", sys.executable, "-c", "pass"])
    check("F4 control: with its start time readable the same run goes through", rc2 == 0, f"rc {rc2}")


guard("F4 own start time block", t_own_ctime)


# ---------------------------------------------------------------- F5: an end, then a gone for the same entry
def t_end_then_gone():
    d = fresh_home("c")
    now = time.time()
    evs = [{"t": now - 100, "ev": "end", "lease": "L1", "rc": 0, "entry_kept": True},
           {"t": now - 90, "ev": "gone", "lease": "L1", "state": "run"},
           {"t": now - 80, "ev": "gone", "lease": "L2", "state": "run"}]
    with open(os.path.join(d, "trace.jsonl"), "w", encoding="utf-8") as fh:
        for e in evs:
            fh.write(json.dumps(e) + "\n")
    rep = lq.daily_report(now, with_canary=False)
    m = re.search(r"Left the queue when its runner ended[^:]*: (\d+) while queued, (\d+) while running", rep)
    check("F5 an entry whose run already ended (its delete failed) is not counted again when reaped",
          bool(m) and m.groups() == ("0", "1"), m.group(0) if m else "missing")


guard("F5 end-then-gone block", t_end_then_gone)


# ---------------------------------------------------------------- F6: the doctor's stop of an overdue run
def t_doctor_stop():
    d = fresh_home("d")
    old = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    young = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    try:
        time.sleep(0.5)
        c = lq.db()
        add_lease(c, "overdue", old.pid, lq.proc_ctime(old.pid), state="run", t_start=time.time() - 3 * 3600)
        add_lease(c, "young", young.pid, lq.proc_ctime(young.pid), state="run", t_start=time.time() - 60)
        c.close()
        quiet(lq.main, ["doctor", "--fix"])
        # wait for the stop, never a fixed sleep: on a loaded machine a stopped process took longer than 1 s to be
        # reaped (2026-11-30, second final pass); a control that must stay running is checked after this wait
        for _ in range(100):
            if old.poll() is not None:
                break
            time.sleep(0.1)
        ev = [e for e in trace_lines(d) if e["ev"] == "overdue_stop"]
        check("F6 the doctor's stop of an overdue run is traced (overdue_stop), with its entry",
              old.poll() is not None and len(ev) == 1 and ev[0].get("lease") == "overdue",
              f"stopped {old.poll() is not None}, events {ev}")
        # the control: a wrong stop lands within about this long; give it 1 s to show (consult round 9)
        for _ in range(10):
            if young.poll() is not None:
                break
            time.sleep(0.1)
        check("F6 control: a young run is neither stopped nor traced", young.poll() is None
              and not [e for e in ev if e.get("lease") == "young"])
    finally:
        for p in (old, young):
            if p.poll() is None:
                p.kill()
                p.wait()


guard("F6 doctor stop block", t_doctor_stop)


# ---------------------------------------------------------------- F2: no transcript at all is not "quiet"
def t_no_transcript():
    U = "0123abcd-0000-4000-8000-00000000abcd"
    T = f"tail -f C:/Users/x/AppData/Local/Temp/claude/1a4ad3/{U}/tasks/b1.output"
    P = lambda pid, ppid, name, ct, cmd="": {"pid": pid, "ppid": ppid, "name": name, "ctime": ct, "cmd": cmd,
                                              "priv": 2 ** 20}
    tbl = [P(10, 1, "explorer.exe", 0), P(20, 999, "tail.exe", 100, T)]
    own = lambda tmt: {r["pid"]: r["owner"] for r in lq.classify(tbl, 10000, 3600, tmt)}.get(20)
    got = own({})
    check("F2 a tree whose session has no transcript anywhere is 'probably gone', not alive", got == "probably gone",
          str(got))
    got2 = own({U: 10000 - 600})
    check("F2 control: a transcript written 10 min ago keeps it 'session alive'", got2 == "session alive", str(got2))


guard("F2 transcript block", t_no_transcript)


# ---------------------------------------------------------------- F8: cancel never relabels a finished run
def t_cancel_race():
    fresh_home("e")
    sl = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        time.sleep(0.3)
        tid = "tr8cancel"
        lq.ticket_write(tid, state="running", runner_pid=sl.pid, runner_ctime=lq.proc_ctime(sl.pid))
        real = lq.terminate_if

        def finished_first(pid, ctime):  # the runner writes its result an instant before the stop lands
            lq.ticket_write(tid, state="done", rc=0, run_s=1.0)
            return real(pid, ctime)
        lq.terminate_if = finished_first
        try:
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                lq.main(["cancel", tid])
        finally:
            lq.terminate_if = real
        st = lq.ticket_read(tid) or {}
        check("F8 a run that finished just before its cancel keeps its own result (rc 0, not cancelled)",
              st.get("rc") == 0 and not st.get("cancelled"), f"{st}")
        # control: a running ticket that had not finished is marked cancelled
        sl2 = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        time.sleep(0.3)
        lq.ticket_write("tr8cancel2", state="running", runner_pid=sl2.pid, runner_ctime=lq.proc_ctime(sl2.pid))
        quiet(lq.main, ["cancel", "tr8cancel2"])
        st2 = lq.ticket_read("tr8cancel2") or {}
        check("F8 control: a running ticket is cancelled (rc 130)", st2.get("rc") == 130 and st2.get("cancelled"), f"{st2}")
        if sl2.poll() is None:
            sl2.kill()
    finally:
        if sl.poll() is None:
            sl.kill()


guard("F8 cancel block", t_cancel_race)


# ---------------------------------------------------------------- F8: a nested run whose parent ended meanwhile
def t_nested_gone():
    d = fresh_home("f", {"mem_floor_mb": 0, "commit_reserve_mb": 0, "poll_s": 0.2})
    me, my_ct = os.getpid(), lq.proc_ctime(os.getpid())
    c = lq.db()
    add_lease(c, "par1", me, my_ct, state="run", t_start=time.time() - 5)
    c.close()
    real = lq.parent_lease

    def ended_after_read(c):  # the parent's entry goes between the read and the insert
        r = real(c)
        c.execute("DELETE FROM lease WHERE id='par1'")
        return r
    os.environ["LOADQ_LEASE"] = "par1"
    lq.parent_lease = ended_after_read
    try:
        rc = quiet(lq.main, ["run", "--cpu", "1", "--", sys.executable, "-c", "pass"])
    finally:
        lq.parent_lease = real
        os.environ.pop("LOADQ_LEASE", None)
    tl = trace_lines(d)
    nested = [e for e in tl if e["ev"] == "nested"]
    gone = [e for e in tl if e["ev"] == "nested_parent_gone"]
    c = lq.db()
    orphans = c.execute("SELECT COUNT(*) FROM history WHERE id IN (SELECT id FROM lease WHERE parent='par1')").fetchone()[0]
    c.close()
    check("F8 a nested run whose parent ended after it was read is not attached to it (queued like any run)",
          rc == 0 and not nested and len(gone) == 1 and orphans == 0, f"rc {rc}, nested {len(nested)}, gone {len(gone)}")


guard("F8 nested block", t_nested_gone)


# ---------------------------------------------------------------- F8: a charge is traced only when it was made
def t_charge():
    res = {}
    real_rs = lq.RECHARGE_S
    lq.RECHARGE_S = 1  # re-measure each second (30 s in use); the first measure still needs a 5 s interval
    real_grace = getattr(lq, "CHARGE_GRACE_S", None)
    real_grace_cfg = lq.DEFAULTS.get("charge_grace_s")
    if real_grace is not None:
        lq.CHARGE_GRACE_S = 0  # the 5-minute grace before a charge may fall (2026-12-17) is not what this tests
    if real_grace_cfg is not None:
        lq.DEFAULTS["charge_grace_s"] = 0  # the runner reads the grace from the settings (charge_grace_s)
    # an idle machine for both runs: a busy one holds the charge (charge_hold) and the race would not be exercised
    real_busy = lq.machine_busy
    lq.machine_busy = lambda *a, **k: 0.0
    for tag, delete in (("g", False), ("h", True)):
        d = fresh_home(tag, {"mem_floor_mb": 0, "commit_reserve_mb": 0, "poll_s": 0.2, "cpu_tokens": 4})
        stop = threading.Event()
        deleted_at = []

        def deleter():
            while not stop.is_set():
                try:
                    c2 = lq.db()
                    r = c2.execute("SELECT id FROM lease WHERE state='run'").fetchone()
                    if r:
                        c2.execute("DELETE FROM lease WHERE id=?", (r[0],))
                        deleted_at.append(time.time())
                        c2.close()
                        return
                    c2.close()
                except Exception:
                    pass
                time.sleep(0.05)
        th = threading.Thread(target=deleter, daemon=True)
        if delete:
            th.start()
        rc = quiet(lq.main, ["run", "--cpu", "4", "--", sys.executable, "-c", "import time; time.sleep(9)"])
        stop.set()
        ch = [e for e in trace_lines(d) if e["ev"] == "charge"]
        res[delete] = (rc, ch, deleted_at, [e for e in trace_lines(d) if e["ev"] == "charge_hold"])
    lq.RECHARGE_S, lq.machine_busy = real_rs, real_busy
    if real_grace is not None:
        lq.CHARGE_GRACE_S = real_grace
    if real_grace_cfg is not None:
        lq.DEFAULTS["charge_grace_s"] = real_grace_cfg
    rc0, ch0, _, _ = res[False]
    check("F8 control: a 4-wide run using ~0 cores has its charge lowered, and that is traced", rc0 == 0 and len(ch0) >= 1,
          f"rc {rc0}, {len(ch0)} charge events")
    rc1, ch1, dat, held = res[True]
    after = [e for e in ch1 if dat and e["t"] >= dat[0]]
    check("F8 a charge on an entry already removed is not traced (no row changed)",
          bool(dat) and len(ch0) >= 1 and not held and not after,
          f"removed {bool(dat)}, held {len(held)}, charge events after removal {len(after)}")


guard("F8 charge block", t_charge)


def t_misses():
    # 2026-11-27 live self-test: hook_cases failed 2 of 266, and the detail was empty because the filter knew only
    # FAIL / MISS / FLAG while hook_cases also marks SLOW and LONG.
    out = "\n".join(["PASS a", "ok   b", "FAIL c", "MISS d", "FLAG e", "SLOW f", "LONG g", "NOT RUN h", "", "30/32 pass",
                     "lower-case line", "(note)"])
    got = lq.suite_misses(out)
    check("selftest: every non-pass mark of a suite is shown (FAIL MISS FLAG SLOW LONG NOT RUN)",
          got == ["FAIL c", "MISS d", "FLAG e", "SLOW f", "LONG g", "NOT RUN h"], str(got))
    check("selftest: control - passes, the count line and plain text are not shown",
          lq.suite_misses("PASS a\nok   b\n32/32 pass\nplain\n") == [], str(lq.suite_misses("PASS a\nok   b\n32/32 pass\nplain\n")))


guard("selftest suite_misses block", t_misses)


def t_install_floor():
    # install accepted a candidate when measure/checks_pure.py passed >= 20, a floor far below its 32 checks: a
    # suite that lost 12 checks would still let a new copy in. A scratch copy of the source with a stand-in suite.
    import shutil
    res = {}
    for count in (25, 32):
        d = scratch.mkdtemp("loadq-r8-floor-")
        os.makedirs(os.path.join(d, "src")); os.makedirs(os.path.join(d, "measure"))
        shutil.copy(path, os.path.join(d, "src", "loadq.py"))
        with open(os.path.join(d, "measure", "checks_pure.py"), "w", encoding="utf-8") as fh:
            fh.write(f"print('PASS stand-in')\nprint()\nprint('{count}/{count} pass')\n")
        home = scratch.mkdtemp("loadq-r8-floor-home-")
        r = subprocess.run([sys.executable, os.path.join(d, "src", "loadq.py"), "install"],
                           env=dict(os.environ, LOADQ_HOME=home, LOADQ_DEV=""), capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=300, stdin=subprocess.DEVNULL,
                           creationflags=0x08000000 if os.name == "nt" else 0)
        res[count] = (r.returncode, os.path.exists(os.path.join(home, "app", "loadq.py")),
                      (r.stdout + r.stderr).strip()[-140:])
    check("install: refuses a new copy when checks_pure shrank below its 32 checks (25/25)",
          res[25][0] != 0 and not res[25][1], str(res[25]))
    check("install: control - the full 32/32 is accepted", res[32][0] == 0 and res[32][1], str(res[32]))


guard("install floor block", t_install_floor)


def t_refused_leaves_nothing():
    # 2026-11-28: each refused install candidate left the 8 scratch folders of its failing checks_pure run
    # (install_checks refuses one per run on purpose): 16-24 a testing hour in %TEMP%. A private TEMP keeps the
    # count free of other sessions' runs.
    import shutil
    d = scratch.mkdtemp("loadq-r8-refuse-")
    os.makedirs(os.path.join(d, "src")); os.makedirs(os.path.join(d, "measure"))
    src = pathlib.Path(path).read_bytes()
    old = b'lane = cfg.get("min_lane", 2)'
    assert src.count(old) == 1
    pathlib.Path(d, "src", "loadq.py").write_bytes(src.replace(old, b"lane = 0"))
    for f in ("checks_pure.py", "scratch.py"):
        shutil.copy(os.path.join(here, f), os.path.join(d, "measure", f))
    res = {}
    for how in ("install", "direct"):
        t = os.path.join(d, "temp-" + how)
        os.makedirs(t)
        env = dict(os.environ, LOADQ_HOME=scratch.mkdtemp("loadq-r8-refuse-home-"), LOADQ_DEV="", TEMP=t, TMP=t)
        env.pop("LOADQ_SCRATCH_DISCARD", None)
        cmd = ([os.path.join(d, "src", "loadq.py"), "install"] if how == "install"
               else [os.path.join(d, "measure", "checks_pure.py"), os.path.join(d, "src", "loadq.py")])
        r = subprocess.run([sys.executable] + cmd, env=env, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=300, stdin=subprocess.DEVNULL,
                           creationflags=0x08000000 if os.name == "nt" else 0)
        res[how] = (r.returncode, len([x for x in os.listdir(t) if x.startswith("loadq-pure-")]),
                    r.stdout + (" [stderr] " + r.stderr.strip()[-300:] if r.stderr.strip() else ""))
    check("install: a refused candidate leaves no scratch folders of its checks_pure run",
          # refused BY checks_pure: a refusal before it ran (a compile error) would leave 0 folders as well
          res["install"][0] != 0 and res["install"][1] == 0 and "measure/checks_pure.py:" in res["install"][2],
          f"rc {res['install'][0]}, folders {res['install'][1]}, {res['install'][2].strip()[-400:]!r}")
    check("install: control - the same failing checks_pure run on its own keeps its folders for inspection",
          res["direct"][0] != 0 and res["direct"][1] > 0, f"rc {res['direct'][0]}, folders {res['direct'][1]}")


guard("refused candidate block", t_refused_leaves_nothing)


def t_suite_env():
    # consult round 8 (Sonnet, 2026-11-28): the self-test ran its suites in its own environment, so a
    # LOADQ_SCRATCH_DISCARD=1 exported in the shell removed a failing suite's scratch folders without a word.
    import re
    saved = os.environ.get("LOADQ_SCRATCH_DISCARD")
    os.environ["LOADQ_SCRATCH_DISCARD"] = "1"
    try:
        env = lq.suite_env()
    finally:
        if saved is None:
            os.environ.pop("LOADQ_SCRATCH_DISCARD", None)
        else:
            os.environ["LOADQ_SCRATCH_DISCARD"] = saved
    check("selftest: a LOADQ_SCRATCH_DISCARD in the shell does not reach the suites it runs",
          not any(k.upper() == "LOADQ_SCRATCH_DISCARD" for k in env), str(sorted(k for k in env if "SCRATCH" in k.upper())))
    # suite_env pins LOADQ_PRESENT_SIM=off on purpose (a check never depends on a real presentation); every other
    # variable reaches the suite unchanged
    rest = {k: v for k, v in env.items() if k != "LOADQ_PRESENT_SIM"}
    mine = {k: v for k, v in os.environ.items() if k not in ("LOADQ_PRESENT_SIM", "LOADQ_SCRATCH_DISCARD")}
    check("selftest: control - the rest of the environment reaches them", rest == mine,
          f"{len(rest)} of {len(mine)}")
    check("selftest: the suites never see a real presentation (LOADQ_PRESENT_SIM=off)",
          env.get("LOADQ_PRESENT_SIM") == "off", repr(env.get("LOADQ_PRESENT_SIM")))
    # every measure/ suite run in the self-test passes that environment (r2, the suites loop, the loaded-machine part)
    src = pathlib.Path(path).read_text(encoding="utf-8")
    pat = (r'subprocess\.run\(\[sys\.executable, (?:r2|f|os\.path\.join\(repo_dir\(\), "measure", "checks_pure\.py"\)),'
           r'[^\n]*(?:\n[^\n]*){0,2}')
    calls = [m.group(0) for m in re.finditer(pat, src)]
    bare = [c.splitlines()[0].strip()[:70] for c in calls if "env=suite_env()" not in c]
    check("selftest: each measure/ suite it runs gets that environment (3 calls)", len(calls) == 3 and not bare,
          f"{len(calls)} calls, without it: {bare}")


guard("selftest suite_env block", t_suite_env)

os.environ["LOADQ_HOME"] = tmp
print(f"\n{n - len(fails)}/{n} pass")
sys.exit(1 if fails else 0)
