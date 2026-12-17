"""Regression checks for the all-debt round of 2026-11-30 (d-2937ab, d-a5f724, d-2d6c52, d-025507, d-eec6c2,
d-aef6f1, and the launch refusals seen at the 13:35 shutdown). One check per member of each class, with controls
where the fix must NOT act. Each was watched FAILING on the code before the round (tmp/r9-frozen/loadq.py) and
passing after; checks marked GUARD only hold a behaviour the round must not change.

Usage: python measure/r9_checks.py [path to loadq.py]   (default: src/loadq.py)
Everything runs in temporary LOADQ_HOMEs. Starts short Python and Git-bash processes and four in-process queued
runs (~12-26 s each, one allocating 300 MB), ~90 s.
"""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__))); import scratch  # d-3914e5
import contextlib
import gzip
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
import zipfile

here = os.path.dirname(os.path.abspath(__file__))
repo = os.path.dirname(here)
path = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else os.path.join(repo, "src", "loadq.py"))
for v in ("LOADQ_LEASE", "LOADQ_GROUP"):
    os.environ.pop(v, None)
tmp = scratch.mkdtemp("loadq-r9-")
os.environ["LOADQ_HOME"] = tmp
spec = importlib.util.spec_from_file_location("lq", path)
lq = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lq)
PY = sys.executable
MSYS = next((p for p in (os.path.join(os.environ.get(v, ""), "Git", "usr", "bin", "bash.exe")
                         for v in ("ProgramFiles", "ProgramW6432")) if os.path.isfile(p)), None)

fails, n = [], 0


def check(name, cond, detail=""):
    global n
    n += 1
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail else ""), flush=True)
    if not cond:
        fails.append(name)


def guard(name, fn):
    """A block whose code raises (a function the old code lacks) is a FAIL, never a crash of the suite."""
    try:
        fn()
    except Exception as e:
        check(name, False, f"raised {type(e).__name__}: {str(e)[:200]}")


def _trace_events():
    try:
        with open(os.path.join(os.environ["LOADQ_HOME"], "trace.jsonl"), encoding="utf-8") as fh:
            return [json.loads(ln) for ln in fh if ln.strip()]
    except (OSError, ValueError):
        return []


def fresh_home(tag, cfg=None):
    d = scratch.mkdtemp(f"loadq-r9{tag}-")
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


def add_trace(recs, d=None):
    with open(os.path.join(d or lq.home(), "trace.jsonl"), "a", encoding="utf-8") as fh:
        for r in recs:
            fh.write(json.dumps(r) + "\n")


def rtext(p):
    """A file's text, the file closed (a bare open().read() left it to garbage collection: ResourceWarning)."""
    with open(p, encoding="utf-8") as fh:
        return fh.read()


def gz_bytes(p):
    with gzip.open(p) as fh:
        return fh.read()


class NS:
    def __init__(self, **kv):
        self.__dict__.update(kv)


# ---------------------------------------------------------------- d-2937ab / d-a5f724: short waits poll
def t_short_wait():
    fresh_home("w")
    tid = "abcdef012345-000001"
    lq.ticket_write(tid, state="queued", t_submit=time.time())
    seen = []
    orig = lq._wait_loop
    lq._wait_loop = lambda a, end: (seen.append(a.timeout), 3)[1]
    try:
        def run(stills, timeout):
            d = fresh_home("w")
            lq.ticket_write(tid, state="queued", t_submit=time.time())
            now = time.time()
            add_trace([{"t": now - 300 + i, "ev": "waited", "ticket": tid, "rc": 3} for i in range(stills)], d)
            seen.clear()
            with contextlib.redirect_stderr(io.StringIO()):
                lq.cmd_wait(NS(ticket=tid, timeout=timeout))
            return seen[0] if seen else None, any(e.get("ev") == "lift" for e in trace_lines(d))
        got, lifted = run(3, 25.0)
        check("d-2937ab a 25 s wait after 3 'still' answers in 10 min is lifted to 100 s (traced 'lift')",
              got == 100.0 and lifted, f"timeout {got}, lift traced {lifted}")
        got, lifted = run(2, 25.0)
        check("d-2937ab control: after only 2 'still' answers the 25 s wait is kept", got == 25.0 and not lifted, f"{got}")
        got, lifted = run(5, 90.0)
        check("d-2937ab control: a 90 s wait is never shortened or lifted", got == 90.0 and not lifted, f"{got}")
    finally:
        lq._wait_loop = orig
    # the exit-3 answer itself carries the advice (d-a5f724: 232 of 375 waits came back 'still')
    fresh_home("w2")
    lq.ticket_write(tid, state="queued", t_submit=time.time())
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        rc = lq._wait_loop(NS(ticket=tid, timeout=0), time.time())
    txt = out.getvalue()
    check("d-a5f724 the 'still' answer (exit 3) advises --timeout 540 with a 600000 ms shell timeout",
          rc == 3 and "--timeout 540" in txt and "600000" in txt, txt.strip()[-160:])
    src = rtext(path)
    i = src.find("submitted - check with")
    check("d-a5f724 the submit message carries the same advice", i > 0 and "WAIT_ADVICE" in src[i:i + 400])


guard("short-wait block", t_short_wait)


def t_docs():
    # the docs a session reads say the same (they said --timeout 100; one session chose 25 itself)
    # README ships everywhere; PLAN.md only in some checkouts, so it is checked where it exists
    for rel in ("README.md", "PLAN.md"):
        p = os.path.join(repo, rel)
        if rel != "README.md" and not os.path.exists(p):
            continue
        if not os.path.exists(p):
            check(f"docs: {rel} advises --timeout 540", False, "file missing")
            continue
        txt = rtext(p)
        check(f"docs: {os.path.basename(rel)} advises --timeout 540 and no longer --timeout 100",
              "--timeout 540" in txt and "--timeout 100" not in txt)


if os.path.basename(os.path.dirname(path)) == "src":  # the docs belong to the repo copy, not a frozen one
    guard("docs block", t_docs)


# ---------------------------------------------------------------- d-2d6c52: one 'waiting' line per rule, not per round
def t_waiting():
    fresh_home("wt", {"poll_s": 0.2, "min_lane": 0})
    k = {"n": 0, "kind": "RAM"}

    def fake_rule(cands, running, cfg, pres, now, why, anow=None):
        k["n"] += 1
        for r in cands:
            why[r["id"]] = (f"RAM free {3000 + k['n']} MB - 0 promised - 1024 asked < floor 3072 MB" if k["kind"] == "RAM"
                            else f"commit headroom {9000 + k['n']} - 0 promised - 1024 asked < 4096 MB")
        return []
    orig = lq.current_rules
    lq.current_rules = lambda cfg: (fake_rule, cfg)
    try:
        t = threading.Timer(3.0, lambda: k.update(kind="commit"))
        t.start()
        with contextlib.redirect_stderr(io.StringIO()):
            rc = lq.main(["run", "--max-wait", "6", "--label", "r9-waiting", "--", PY, "-c", "pass"])
        t.join()
    finally:
        lq.current_rules = orig
    w = [e for e in trace_lines() if e.get("ev") == "waiting"]
    kinds = [e["why"].split()[0] for e in w]
    check("d-2d6c52 a waiter whose live figures move every round traces each rule once (2 rules, ~30 rounds)",
          len(w) == 2 and kinds == ["RAM", "commit"] and k["n"] >= 20, f"{len(w)} events over {k['n']} rounds, rc {rc}")


guard("waiting block", t_waiting)


def t_report():
    d = fresh_home("rp")
    now = time.time()
    recs = []
    for i in range(50):
        recs.append({"t": now - 3000 + i, "ev": "waiting", "lease": "aaaaaaaaaaaa" if i < 40 else "bbbbbbbbbbbb",
                     "why": f"RAM free {2000 + i} MB - 0 promised - 1024 asked < floor 3072 MB"})
    for i in range(30):
        recs.append({"t": now - 2000 + i, "ev": "waiting", "lease": f"c{i % 3:011d}",
                     "why": f"commit {150 + i}% of limit exceeds the 1.5x memory commit ceiling",
                     "headroom_mb": 8000, "asked_mb": 1024})
    add_trace(recs, d)
    rep = lq.daily_report(now, with_canary=False)
    line = next((l for l in rep.splitlines() if "requests held by" in l), "")
    check("d-2d6c52 report: 'requests held by' counts requests (2 for RAM), not the 40+10 events",
          "x2" in line and "x50" not in line and "x40" not in line, line[:200])
    ce = lq.ceiling_evidence([dict(r) for r in recs if r["why"].startswith("commit")])
    held = next((l for l in ce if "commit ceiling" in l), "")
    check("d-2d6c52 ceiling evidence counts 3 requests, not 30 events", ": 3;" in held, held[:160])


guard("report block", t_report)


# ---------------------------------------------------------------- d-2d6c52: archive compression, every copy verified
def t_compress():
    d = fresh_home("cz")
    arch = os.path.join(d, "trace-archive")
    os.makedirs(arch)
    now = time.time()
    old = os.path.join(arch, "trace-20261101-000000-aaaaaa.jsonl")
    new = os.path.join(arch, "trace-20261130-000000-bbbbbb.jsonl")
    body = "".join(json.dumps({"t": now - 7200 + i, "ev": "probe", "i": i}) + "\n" for i in range(3000)).encode()
    for p in (old, new):
        with open(p, "wb") as fh:
            fh.write(body)
    os.utime(old, (now - 7200, now - 7200))
    before = len([e for e in lq.read_trace(now - 9000, max_bytes=None) if e.get("ev") == "probe"])
    done = lq.compress_archive(now)
    gz = old + ".gz"
    same = os.path.exists(gz) and gz_bytes(gz) == body
    check("d-2d6c52 a rotated trace file over 1 h old becomes .gz, byte-identical, original removed",
          same and not os.path.exists(old) and os.path.basename(old) in done, f"done {done}")
    check("d-2d6c52 the .gz keeps the file's own time (readers pick files by it)",
          os.path.exists(gz) and abs(os.path.getmtime(gz) - (now - 7200)) < 2)
    check("d-2d6c52 control: a file rotated under 1 h ago is left as it is", os.path.exists(new) and not os.path.exists(new + ".gz"))
    after = len([e for e in lq.read_trace(now - 9000, max_bytes=None) if e.get("ev") == "probe"])
    check("d-2d6c52 readers see the same events through the .gz", before == after == 6000, f"{before} -> {after}")
    cut = lq.read_trace(now - 9000, max_bytes=len(body) + 1000)
    check("d-2d6c52 the byte budget counts a .gz by its text size (newest file + a little of the .gz)",
          3000 < len(cut) < 3100, f"{len(cut)} events")
    # a copy that does not match is never kept, and the original stays
    bad = os.path.join(arch, "trace-20261102-000000-cccccc.jsonl")
    with open(bad, "wb") as fh:
        fh.write(body)
    os.utime(bad, (now - 7200, now - 7200))
    orig_write = gzip.GzipFile.write
    gzip.GzipFile.write = lambda self, b: orig_write(self, bytes(b)[:-1])  # drops a byte per block
    try:
        lq.compress_archive(now)
    finally:
        gzip.GzipFile.write = orig_write
    check("d-2d6c52 control: a compressed copy that differs is discarded and the original kept",
          os.path.exists(bad) and not os.path.exists(bad + ".gz") and pathlib.Path(bad).read_bytes() == body)
    # a past month's archive folder becomes one zip; the current month's stays a folder
    a = os.path.join(d, "archive")
    past = os.path.join(a, "tickets-2026-10")
    cur = os.path.join(a, "tickets-" + time.strftime("%Y-%m", time.localtime(now)))
    for f in (past, cur):
        os.makedirs(os.path.join(f, "sub", "empty"))
        with open(os.path.join(f, "t1.json"), "w") as fh:
            fh.write("{\"x\": 1}")
        with open(os.path.join(f, "sub", "t2.log"), "w") as fh:
            fh.write("log line\n" * 100)
    lq.compress_archive(now)
    zp = past + ".zip"
    ok = os.path.exists(zp) and not os.path.exists(past)
    names = zipfile.ZipFile(zp).namelist() if os.path.exists(zp) else []
    check("d-2d6c52 a past month's archive folder becomes a zip with every file and folder (empty ones too)",
          ok and "tickets-2026-10/t1.json" in names and "tickets-2026-10/sub/t2.log" in names
          and "tickets-2026-10/sub/empty/" in names and zipfile.ZipFile(zp).testzip() is None, str(names)[:200])
    check("d-2d6c52 control: the current month's folder still receives files and is not zipped",
          os.path.isdir(cur) and not os.path.exists(cur + ".zip"))
    # rolled logs in archive/ are compressed too
    rl = os.path.join(a, "hook.jsonl.20261101-000000-dddddd")
    with open(rl, "wb") as fh:
        fh.write(body)
    os.utime(rl, (now - 7200, now - 7200))
    lq.compress_archive(now)
    check("d-2d6c52 a rolled log in archive/ becomes .gz", os.path.exists(rl + ".gz") and not os.path.exists(rl))


guard("compress block", t_compress)


def t_pythonw_err():
    d = fresh_home("pe")
    ep, mark = os.path.join(d, "pythonw.err"), os.path.join(d, "pythonw.err.seen")
    with open(ep, "w") as fh:
        fh.write("old noise\n" * 600000)  # ~6 MB
    with open(mark, "w") as fh:
        fh.write(str(os.path.getsize(ep)))
    lq.doctor(fix=True, now=time.time())
    rolled = [f for f in os.listdir(os.path.join(d, "archive"))] if os.path.isdir(os.path.join(d, "archive")) else []
    check("d-2d6c52 pythonw.err over 5 MB is rolled into the archive like the other logs",
          any(f.startswith("pythonw.err") for f in rolled) and not os.path.exists(ep), str(rolled)[:120])
    with open(ep, "w") as fh:
        fh.write("Traceback (most recent call last):\nValueError: probe after roll\n")
    res = lq.doctor(fix=False, now=time.time())
    check("d-2d6c52 an error in the new, smaller pythonw.err is still reported (its read mark restarts at 0)",
          any("probe after roll" in i for i in res["issues"]), str(res["issues"])[:200])


guard("pythonw.err block", t_pythonw_err)


# ---------------------------------------------------------------- d-025507: held events survive a kill after COMMIT
def t_pending():
    fresh_home("pt")
    c = lq.db()
    orig = lq._trace_write
    lq.txn_begin(c)
    lq.trace("probe_kill", n=1)
    lq.trace("probe_kill", n=2)
    lq._trace_write = lambda rec: None  # the process "dies" between COMMIT and its trace write
    try:
        lq.txn_commit(c)
    finally:
        lq._trace_write = orig
    lost = [e for e in trace_lines() if e.get("ev") == "probe_kill"]
    rows = c.execute("SELECT COUNT(*) FROM pending_trace").fetchone()[0]
    check("d-025507 a committed transaction keeps a copy of its held events in the state file", rows == 2 and not lost,
          f"{rows} copies, {len(lost)} in trace")
    w = lq.recover_pending(c, time.time() + 120)
    got = [e for e in trace_lines() if e.get("ev") == "probe_kill"]
    check("d-025507 the self-check writes them, marked recovered, each once",
          w == 2 and len(got) == 2 and all(e.get("recovered") for e in got) and sorted(e["n"] for e in got) == [1, 2],
          f"wrote {w}, {len(got)} in trace")
    check("d-025507 ... and clears the copies; a second pass writes nothing",
          lq.recover_pending(c, time.time() + 240) == 0 and c.execute("SELECT COUNT(*) FROM pending_trace").fetchone()[0] == 0)
    # control: a normal commit writes the events once, with their id, and recovery adds nothing
    lq.txn_begin(c)
    lq.trace("probe_ok", n=3)
    lq.txn_commit(c)
    w2 = lq.recover_pending(c, time.time() + 120)
    ok = [e for e in trace_lines() if e.get("ev") == "probe_ok"]
    check("d-025507 control: a normal commit's events are written once (with an id), recovery adds none",
          len(ok) == 1 and ok[0].get("eid") and w2 == 0 and c.execute("SELECT COUNT(*) FROM pending_trace").fetchone()[0] == 0,
          f"{len(ok)} written, recovery wrote {w2}")
    # control: a rolled-back transaction leaves neither copies nor events
    lq.txn_begin(c)
    lq.trace("probe_rb", n=4)
    lq.txn_rollback(c)
    check("d-025507 control: a rolled-back transaction leaves no copy and no event",
          c.execute("SELECT COUNT(*) FROM pending_trace").fetchone()[0] == 0
          and not [e for e in trace_lines() if e.get("ev") == "probe_rb"])
    c.close()


guard("pending-trace block", t_pending)


# ---------------------------------------------------------------- d-eec6c2: owner tags of MSYS programs
def t_msys():
    if not MSYS:
        check("d-eec6c2 MSYS tags (Git for Windows not installed here)", False, "NOT RUN: no Git usr\\bin\\bash.exe")
        return
    env = dict(os.environ, CLAUDE_PID="424242", CLAUDE_CODE_SESSION_ID="11111111-2222-3333-4444-555555555555")
    # a program an MSYS bash starts (here `sleep`) gets its environment from the MSYS runtime, not in its Windows
    # block; the bash prints the child's Windows pid. (A bash started by Windows itself still shows its tags, and
    # `bash -c "sleep 20"` replaces itself with sleep under a new Windows pid: neither is the case to test.)
    script = ("sleep 20 & for i in $(seq 300); do case $(cat /proc/$!/exename 2>/dev/null) in *sleep*) break;; esac; "
              "read -t 0.1 < /dev/zero 2>/dev/null || sleep 0.1; done; cat /proc/$!/winpid; wait")
    p = subprocess.Popen([MSYS, "--noprofile", "--norc", "-c", script], env=env,
                         stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                         creationflags=0x08000000)
    try:
        child = int(p.stdout.readline())
        time.sleep(0.5)
        win = lq.proc_env(child)
        tags = lq.msys_env()
        got = tags.get(child, {})
        # the premise holds only for a LIVE program (a gone pid shows no tags either: that passed on a dead pid)
        check("d-eec6c2 premise: Windows shows no tag on a program an MSYS bash started (alive)",
              bool(lq.proc_ctime(child)) and not win.get("CLAUDE_PID"), str(win)[:80])
        check("d-eec6c2 msys_env reads that program's tags through the MSYS /proc",
              got.get("CLAUDE_PID") == "424242" and got.get("CLAUDE_CODE_SESSION_ID", "").startswith("11111111"),
              f"{len(tags)} tagged, this one {got}")
        calls = {"n": 0}

        def fake_msys():
            calls["n"] += 1
            return tags
        procs = [{"pid": child, "name": "sleep.exe", "cmd": "/usr/bin/sleep 20"},
                 {"pid": os.getpid(), "name": "python.exe", "cmd": "python x.py"},
                 {"pid": 99999991, "name": "python.exe", "cmd": "python y.py"}]
        er = lq.env_reader(procs, read=lambda pid: {}, msys=fake_msys)
        check("d-eec6c2 control: an untagged Windows program does not start the MSYS read", er(99999991) == {} and calls["n"] == 0)
        check("d-eec6c2 the classifier's reader falls back to the MSYS tags for an MSYS program, read once",
              er(child).get("CLAUDE_PID") == "424242" and er(child) and calls["n"] == 1, f"{calls}")
        src = rtext(path)
        check("d-eec6c2 `loadq orphans` classifies with that reader", "classify(procs, now, a.min_age * 60, transcript_mtimes, "
              "transcript_dirs, clock_pairs(), env_reader(procs)" in src)
    finally:
        p.kill()
        p.wait()
        p.stdout.close()


guard("msys block", t_msys)


def t_msys_restart():
    # 2026-11-30: opening one process's /proc environ killed the reading bash ("cmalloc would have returned
    # NULL"); the scan stopped there and returned the 12 programs before it as if that were all. A fake reader:
    # entries 1..6, each tagged, dying when it reaches a "bad" entry unless told to skip it.
    def fake(bad, calls, n=6):
        def run(skip):
            calls.append(list(skip))
            out = []
            for pid in map(str, range(1, n + 1)):
                if pid in skip:
                    continue
                out.append("AT " + pid)
                if pid in bad:
                    return "\n".join(out) + "\n"  # the reader died here
                out.append(f"{100 + int(pid)}\tCLAUDE_PID=7")
            return "\n".join(out + ["END"]) + "\n"
        return run
    fresh_home("ms")
    calls = []
    got = lq.msys_env(run=fake({"3"}, calls))
    ev = [e for e in _trace_events() if e.get("ev") == "msys_scan"]
    check("msys: a reader that dies at one entry is restarted past it; every other program's tags are read",
          sorted(got) == [101, 102, 104, 105, 106] and calls == [[], ["3"]], f"{sorted(got)} calls {calls}")
    check("msys: the skipped entry is traced", any(e.get("skipped") == ["3"] for e in ev), str(ev)[:160])
    calls = []
    got = lq.msys_env(run=fake({"2", "5"}, calls))
    check("msys: two such entries, both skipped", sorted(got) == [101, 103, 104, 106] and len(calls) == 3,
          f"{sorted(got)} calls {calls}")
    calls = []
    # more killing entries than restarts allowed: bounded, and said to be partial (never returned as complete)
    got = lq.msys_env(run=fake({str(i) for i in range(1, 21)}, calls, n=20))
    ev = [e for e in _trace_events() if e.get("ev") == "msys_scan"]
    check("msys: restarts are bounded and an unfinished scan is traced as partial",
          len(calls) == lq.MSYS_SCAN_RESTARTS + 1 and ev and ev[-1].get("partial") is True, f"{len(calls)} calls")
    calls = []
    n_ev = len([e for e in _trace_events() if e.get("ev") == "msys_scan"])
    got = lq.msys_env(run=fake(set(), calls))
    check("msys control: a scan that ends is one run, nothing traced",
          len(got) == 6 and len(calls) == 1 and len([e for e in _trace_events() if e.get("ev") == "msys_scan"]) == n_ev,
          f"{len(calls)} calls")


guard("msys restart block", t_msys_restart)


# ---------------------------------------------------------------- d-aef6f1: when a run reaches its peak memory
def t_peak():
    fresh_home("pk", {"min_lane": 2})
    early = "import time; b = bytearray(300 << 20); b[::4096] = b'x' * len(b[::4096]); time.sleep(13)"
    late = "import time; time.sleep(12.5); b = bytearray(300 << 20); b[::4096] = b'x' * len(b[::4096]); time.sleep(2)"
    with contextlib.redirect_stderr(io.StringIO()):
        r1 = lq.main(["run", "--cpu", "1", "--label", "r9-peak-early", "--", PY, "-c", early])
        r2 = lq.main(["run", "--cpu", "1", "--label", "r9-peak-late", "--", PY, "-c", late])
    c = lq.db()
    h = {r["label"]: dict(r) for r in c.execute("SELECT * FROM history")}
    c.close()
    e, l = h.get("r9-peak-early", {}), h.get("r9-peak-late", {})
    check("d-aef6f1 a run that allocates at once records its peak within the first 10 s sample",
          r1 == 0 and e.get("peak_at_s") is not None and e["peak_at_s"] <= 10.5 and (e.get("peak_mb") or 0) >= 300,
          f"peak_at_s {e.get('peak_at_s')}, {e.get('peak_mb')} MB")
    check("d-aef6f1 a run that allocates at 12.5 s records a peak time after it (10 s resolution)",
          r2 == 0 and l.get("peak_at_s") is not None and 12 <= l["peak_at_s"] <= 21, f"peak_at_s {l.get('peak_at_s')}")
    ends = [x for x in trace_lines() if x.get("ev") == "end"]
    check("d-aef6f1 the end event carries peak_at_s", len(ends) == 2 and all("peak_at_s" in x for x in ends))
    H = [{"peak_at_s": 5, "peak_mb": 100, "run_s": 40}, {"peak_at_s": 90, "peak_mb": 2000, "run_s": 200},
         {"peak_at_s": 2, "peak_mb": 50, "run_s": 5}]
    ln = lq.peak_time_lines(H, 60)
    check("d-aef6f1 the report gives time to peak for runs of 30 s+ and how many peaked after the 60 s window",
          len(ln) == 1 and "n=2" in ln[0] and "1 peaked after the 60 s" in ln[0], str(ln)[:200])
    check("d-aef6f1 control: no timed runs, no line", lq.peak_time_lines([{"peak_at_s": None, "run_s": 100}], 60) == [])


guard("peak block", t_peak)


def t_recharge_cadence():
    # GUARD: the 10 s peak samples must not re-measure the CPU charge every 10 s (it stays every RECHARGE_S)
    fresh_home("rc", {"min_lane": 2})
    calls = {"n": 0}
    orig, orig_r = lq.machine_busy, lq.RECHARGE_S
    lq.RECHARGE_S = 20  # a multiple of the 10 s sample, as the real 30 s is

    def counting(*a, **k):
        calls["n"] += 1
        return orig(*a, **k)
    lq.machine_busy = counting
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            lq.main(["run", "--cpu", "2", "--label", "r9-recharge", "--", PY, "-c",
                     "import time; t = time.time()\nwhile time.time() - t < 26: pass"])
    finally:
        lq.machine_busy, lq.RECHARGE_S = orig, orig_r
    check("GUARD d-aef6f1 the CPU charge is re-measured every RECHARGE_S (20 s here: once in 26 s), not every 10 s sample",
          calls["n"] == 2, f"{calls['n']} machine samples (1 at start + re-measures)")


guard("recharge block", t_recharge_cadence)


# ---------------------------------------------------------------- Windows refused to start the command (13:35 shutdown)
def t_refused():
    fresh_home("rf", {"min_lane": 2})
    err = io.StringIO()
    # cmd.exe, not Python: on a loaded machine (2026-11-30) Python took over 5 s just to start, so the fake ended
    # outside the refusal window. If even cmd.exe takes that long, the window cannot be tested here: NOT RUN.
    fake = (["cmd", "/c", "exit -1073741502"] if os.name == "nt" else [PY, "-c", "import os; os._exit(-1073741502)"])
    with contextlib.redirect_stderr(err):
        rc = lq.main(["run", "--cpu", "1", "--label", "r9-refused", "--"] + fake)
    ends = [e for e in _trace_events() if e.get("ev") == "end" and e.get("rc") == rc]
    slow = bool(ends) and ends[-1].get("run_s", 0) >= 5
    if slow:
        print(f"NOT RUN refused: the fake refusal took {ends[-1].get('run_s')} s to end (machine saturated)")
    else:
        check("refused: a command Windows could not start (0xC0000142 at once) is said to have not run; its code stands",
              rc == 3221225794 and "Windows could not start the command" in err.getvalue(), f"rc {rc}: {err.getvalue()[-160:]}")
    tid = "abcdef012345-000002"
    lq.ticket_write(tid, state="done", rc=3221225794, run_s=0.1, refused=True)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        lq._wait_loop(NS(ticket=tid, timeout=5), time.time() + 5)
    check("refused: `wait` says the ticket was refused at start and should be submitted again",
          "refused by Windows" in out.getvalue(), out.getvalue().strip()[-160:])
    err2 = io.StringIO()
    with contextlib.redirect_stderr(err2):
        rc2 = lq.main(["run", "--cpu", "1", "--label", "r9-refused-late", "--"]
                      + (["cmd", "/c", "ping -n 7 127.0.0.1 >nul & exit -1073741502"] if os.name == "nt"
                         else [PY, "-c", "import os, time; time.sleep(6); os._exit(-1073741502)"]))
    check("refused control: the same code after 6 s of running is the command's own result, not a refusal",
          rc2 == 3221225794 and "could not start" not in err2.getvalue())


guard("refused block", t_refused)


# ---------------------------------------------------------------- every suite is run by the self-test
def t_suites_wired():
    """A new suite that is not in --self-test's list is never run by it (r9 was missing from it, 2026-11-30)."""
    import glob
    import re
    text = rtext(path)
    listed = set(re.findall(r'"([a-z0-9_]+\.py)"', text[text.find("def self_test"):])) |         set(re.findall(r'"(r2_checks\.py)"', text))
    suites = {os.path.basename(f) for f in glob.glob(os.path.join(repo, "measure", "*_checks.py"))} | {"hook_cases.py"}
    missing = sorted(s for s in suites if s not in listed)
    check("every measure suite (*_checks.py, hook_cases.py) is run by --self-test", bool(suites) and not missing,
          f"missing {missing} of {len(suites)}")


guard("suites wired block", t_suites_wired)


# ---------------------------------------------------------------- no source line a future Python refuses
def t_compiles_clean():
    """An invalid escape ("\\l" in a docstring) is a SyntaxWarning now and a SyntaxError in a later Python: the
    installed copy would stop starting. One slipped in on 2026-11-30."""
    import warnings
    with open(path, encoding="utf-8") as fh:
        src = fh.read()
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        try:
            compile(src, path, "exec")
            err = ""
        except (SyntaxError, SyntaxWarning) as e:
            err = f"{type(e).__name__}: {e}"
    check("the source compiles with every warning made an error (no invalid escapes)", not err, err[:160])


guard("compiles clean block", t_compiles_clean)


# ---------------------------------------------------------------- install: a check that does not finish is a refusal
def t_install_unfinished():
    # 2026-11-30, final suite pass on a memory-saturated machine: `install` exited 1 having printed and traced
    # nothing (r8's refused-candidate check saw rc 1 and an empty stdout). Each subprocess install runs - the
    # checks_pure run and the scratch `status` - can time out or fail to start; each must be a named refusal.
    import argparse
    real_run = lq.subprocess.run

    def fake(fail_on, exc):
        def run(args, *a, **k):
            joined = " ".join(map(str, args))
            if fail_on in joined:
                raise exc(args)
            if "checks_pure.py" in joined:
                return subprocess.CompletedProcess(args, 0, "32/32 pass", "")
            return subprocess.CompletedProcess(args, 0, "{}", "")
        return run

    timeout = lambda args: subprocess.TimeoutExpired(args, 1)
    nolaunch = lambda args: OSError(1455, "paging file too small")
    cases = [("checks_pure.py", timeout, "checks_pure times out"), ("status", timeout, "scratch status times out"),
             ("checks_pure.py", nolaunch, "checks_pure cannot start"), ("status", nolaunch, "scratch status cannot start"),
             ("<none>", timeout, "control - every check finishes")]
    for fail_on, exc, label in cases:
        d = fresh_home("inst")
        lq.subprocess.run = fake(fail_on, exc)
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                rc = lq.cmd_install(argparse.Namespace(rollback=False))
        except Exception as e:
            rc = f"raised {type(e).__name__}"
        finally:
            lq.subprocess.run = real_run
        app = os.path.join(d, "app", "loadq.py")
        try:
            with open(os.path.join(d, "trace.jsonl"), encoding="utf-8") as fh:
                ev = [json.loads(ln) for ln in fh if '"install"' in ln and '"ev":"install"' in ln.replace(" ", "")]
        except OSError:
            ev = []
        if fail_on == "<none>":
            check(f"install: {label} - the copy is installed", rc == 0 and os.path.exists(app), f"rc {rc}")
        else:
            check(f"install: {label} - a named, traced refusal, nothing installed",
                  rc == 1 and "refused" in out.getvalue() and not os.path.exists(app)
                  and not os.path.exists(os.path.join(d, "app", "loadq.new.py"))
                  and any(e.get("ok") is False for e in ev),
                  f"rc {rc}, {out.getvalue().strip()[-140:]!r}, {len(ev)} install events")


guard("install unfinished block", t_install_unfinished)


# ---------------------------------------------------------------- consult round 9 (Sonnet, 2026-12-01)
def t_r9_msys_timeout():
    # F1: a reader that HANGS at an entry (killed by the 30 s timeout) was a dead end: the partial output was
    # dropped and the scan not restarted. It must be handled like a reader that dies there.
    def fake(calls, partial):
        def run(skip):
            calls.append(list(skip))
            if not skip:
                raise subprocess.TimeoutExpired(["bash"], 30, output=partial)
            out = []
            for pid in map(str, range(1, 7)):
                if pid in skip:
                    continue
                out += ["AT " + pid, f"{100 + int(pid)}\tCLAUDE_PID=7"]
            return "\n".join(out + ["END"]) + "\n"
        return run
    for kind, partial in (("text", "AT 1\n101\tCLAUDE_PID=7\nAT 2\n"), ("bytes", b"AT 1\n101\tCLAUDE_PID=7\nAT 2\n")):
        fresh_home("mt")
        calls = []
        got = lq.msys_env(run=fake(calls, partial))
        ev = [e for e in _trace_events() if e.get("ev") == "msys_scan"]
        check(f"r9 F1 msys: a reader that hangs at an entry ({kind} partial output) is restarted past it, "
              "tags before and after kept",
              sorted(got) == [101, 103, 104, 105, 106] and calls == [[], ["2"]], f"{sorted(got)} calls {calls}")
        check(f"r9 F1 msys: the hang is traced ({kind})",
              bool(ev) and ev[-1].get("hung") == 1 and ev[-1].get("skipped") == ["2"], str(ev)[-160:])
    # a hang with no output at all: nothing to skip past, so the scan ends - and says it is partial
    fresh_home("me")
    calls = []

    def hang_empty(skip):
        calls.append(list(skip))
        raise subprocess.TimeoutExpired(["bash"], 30, output=None)
    got = lq.msys_env(run=hang_empty)
    ev = [e for e in _trace_events() if e.get("ev") == "msys_scan"]
    check("r9 F1 msys: a hang before any output returns nothing and is traced as partial, never as complete",
          got == {} and len(calls) == 1 and bool(ev) and ev[-1].get("partial") is True, str(ev)[-160:])


guard("r9 msys timeout block", t_r9_msys_timeout)


def t_r9_msys_bound():
    # F5: the last allowed pass added a skip it never re-scanned past; the trace named one entry too many
    def run(skip):
        out = []
        for pid in map(str, range(1, 21)):
            if pid in skip:
                continue
            return "\n".join(out + ["AT " + pid]) + "\n"  # every entry kills the reader
        return "END\n"
    fresh_home("mb")
    lq.msys_env(run=run)
    ev = [e for e in _trace_events() if e.get("ev") == "msys_scan"]
    sk = (ev[-1].get("skipped") or []) if ev else []
    check("r9 F5 msys: the trace lists only entries a later pass really skipped (at most MSYS_SCAN_RESTARTS)",
          bool(ev) and len(sk) == lq.MSYS_SCAN_RESTARTS, f"{len(sk)} skipped, bound {lq.MSYS_SCAN_RESTARTS}")


guard("r9 msys bound block", t_r9_msys_bound)


def t_r9_msys_utf8():
    # F4: a tag with a character the locale codec (cp1252 here) does not define raised UnicodeDecodeError out of
    # msys_env, which no caller caught
    if not MSYS:
        check("r9 F4 msys utf-8 (Git for Windows not installed here)", False, "NOT RUN: no Git usr\\bin\\bash.exe")
        return
    env = dict(os.environ, CLAUDE_PID="424243", CLAUDE_CODE_SESSION_ID="ÁÁ-r9-utf8")
    script = ("sleep 20 & for i in $(seq 300); do case $(cat /proc/$!/exename 2>/dev/null) in *sleep*) break;; esac; "
              "read -t 0.1 < /dev/zero 2>/dev/null || sleep 0.1; done; cat /proc/$!/winpid; wait")
    p = subprocess.Popen([MSYS, "--noprofile", "--norc", "-c", script], env=env,
                         stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                         creationflags=0x08000000)
    try:
        child = int(p.stdout.readline())
        fresh_home("mu")
        try:
            tags, err = lq.msys_env(), None
        except Exception as e:
            tags, err = {}, f"{type(e).__name__}: {str(e)[:120]}"
        got = tags.get(child, {})
        check("r9 F4 msys: a tag holding a non-ASCII character is read, no exception",
              err is None and got.get("CLAUDE_PID") == "424243" and "r9-utf8" in got.get("CLAUDE_CODE_SESSION_ID", ""),
              err or f"{len(tags)} tagged, this one {got}")
    finally:
        p.kill()
        p.wait()
        p.stdout.close()


guard("r9 msys utf-8 block", t_r9_msys_utf8)


def t_r9_pending():
    # F6: a trace write that fails (disk full, file held) must leave its copy for the self-check; every id was
    # released whether or not its line was written, so the next transaction deleted the only copy
    fresh_home("pf")
    c = lq.db()
    orig = lq._trace_write
    lq.txn_begin(c)
    lq.trace("probe_fail", n=1)
    lq._trace_write = lambda rec: False
    try:
        lq.txn_commit(c)
    finally:
        lq._trace_write = orig
    lq.txn_begin(c)  # the process lives on: its next transaction clears only copies that were written
    lq.trace("probe_next", n=2)
    lq.txn_commit(c)
    left = c.execute("SELECT rec FROM pending_trace").fetchall()
    check("r9 F6 a failed trace write keeps its copy past the next transaction",
          any('"probe_fail"' in r[0] for r in left), f"{len(left)} copies left")
    lq.recover_pending(c, time.time() + 120)
    got = [e for e in trace_lines() if e.get("ev") == "probe_fail"]
    check("r9 F6 ... and the self-check then writes it, once", len(got) == 1 and got[0].get("recovered"), f"{len(got)}")
    # control: a write that succeeds is released (cleared by the next transaction), never written twice
    lq.txn_begin(c)
    lq.trace("probe_after", n=3)
    lq.txn_commit(c)
    check("r9 F6 control: written events' copies are cleared by the next transaction",
          not [r for r in c.execute("SELECT rec FROM pending_trace").fetchall() if '"probe_next"' in r[0]])
    c.close()

    # F7: the self-check recovers a transaction's events while its process is stalled just after COMMIT; when the
    # process resumes it must not write them a second time
    fresh_home("ps")
    real = lq.db()

    class Stall:
        def __init__(self, c):
            self.c = c

        def execute(self, sql, *a):
            r = self.c.execute(sql, *a)
            if sql.strip().upper() == "COMMIT":
                lq.recover_pending(self.c, time.time() + 120)  # the self-check runs during the stall
            return r

        def executemany(self, *a):
            return self.c.executemany(*a)

    lq.txn_begin(real)
    lq.trace("probe_stall", n=1)
    lq.trace("probe_stall", n=2)
    lq.txn_commit(Stall(real))
    got = [e for e in trace_lines() if e.get("ev") == "probe_stall"]
    eids = [e.get("eid") for e in got]
    check("r9 F7 events the self-check recovered during a stall are not written again by the stalled process",
          len(got) == 2 and len(set(eids)) == 2, f"{len(got)} lines, {len(set(eids))} ids")
    # control: without a stall, each event once (not lost by the new check)
    lq.txn_begin(real)
    lq.trace("probe_nostall", n=3)
    lq.txn_commit(real)
    check("r9 F7 control: without a stall the event is written once",
          len([e for e in trace_lines() if e.get("ev") == "probe_nostall"]) == 1)
    real.close()


guard("r9 pending block", t_r9_pending)


def t_r9_log_debt():
    # F8: the daily report's debt write: a hung or refusing debt.py broke the whole report, and the line said
    # "logged" either way
    def to(*a, **k):
        raise subprocess.TimeoutExpired(a[0], 120)

    def rc(code):
        return lambda *a, **k: subprocess.CompletedProcess(a[0], code, "", "refused: duplicate" if code else "")
    check("r9 F8 report debt: a timeout is a 'NOT logged' line, not a crash",
          lq.log_debt("debt.py", "kindA", run=to).startswith("NOT logged"))
    check("r9 F8 report debt: debt.py refusing (exit 1) is a 'NOT logged' line naming the reason",
          lq.log_debt("debt.py", "kindA", run=rc(1)).startswith("NOT logged") and "refused" in lq.log_debt("debt.py", "kindA", run=rc(1)))
    check("r9 F8 report debt control: exit 0 says logged", lq.log_debt("debt.py", "kindA", run=rc(0)) == "logged as debt: kindA")
    src = rtext(path)
    check("r9 F8 the daily report writes debt through log_debt", 'lines.append("  - " + log_debt(dbt, k))' in src)


guard("r9 log_debt block", t_r9_log_debt)


def t_r9_selftest_wrap():
    # F8: a self-test step that hangs (subprocess.TimeoutExpired) or cannot start (OSError) printed a traceback;
    # it must be a named FAILED line and exit 1
    orig_st, orig_pr = lq.self_test, lq.pressure
    try:
        lq.pressure = lambda *a, **k: {"avail_mb": 10 ** 6, "commit_ratio": 0.1, "headroom_mb": 10 ** 6}
        for exc in (subprocess.TimeoutExpired(["status"], 120), OSError("cannot start")):
            def boom(e=exc):
                raise e
            lq.self_test = boom
            buf = io.StringIO()
            try:
                with contextlib.redirect_stdout(buf):
                    rc = lq.main(["--self-test"])
                err = None
            except Exception as e:
                rc, err = None, f"raised {type(e).__name__}"
            check(f"r9 F8 self-test: a step that {'hangs' if isinstance(exc, subprocess.TimeoutExpired) else 'cannot start'}"
                  " is exit 1 with a FAILED line", rc == 1 and "FAILED" in buf.getvalue(), err or buf.getvalue()[-120:])
    finally:
        lq.self_test, lq.pressure = orig_st, orig_pr


guard("r9 self-test wrapper block", t_r9_selftest_wrap)


def t_r9_closes():
    # Every database connection and file loadq opens is closed explicitly: cmd_run, status, history, reap,
    # cancel, submit's warning and the daily report left theirs to garbage collection (ResourceWarning in
    # every suite run, 2026-12-01). One check per command that can run here, plus a source gate for the rest.
    import gc
    import warnings
    fresh_home("cl")
    lq.db().close()
    cases = [("status", lambda: lq.main(["status"])), ("status --json", lambda: lq.main(["status", "--json"])),
             ("history", lambda: lq.main(["history"])), ("reap", lambda: lq.main(["reap"])),
             ("daily report", lambda: lq.daily_report(time.time(), with_canary=False)),
             ("doctor (pythonw.err mark)", lambda: (open(os.path.join(lq.home(), "pythonw.err"), "w").close(),
                                                     lq.doctor(fix=False, now=time.time())))]
    with open(os.path.join(lq.home(), "pythonw.err.seen"), "w") as fh:
        fh.write("0")
    for name, fn in cases:
        gc.collect()
        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")
            with contextlib.redirect_stdout(io.StringIO()):
                fn()
            gc.collect()
        rw = [str(x.message)[:80] for x in w if issubclass(x.category, ResourceWarning)]
        check(f"r9 closes: `{name}` leaves no connection or file open", not rw, "; ".join(rw)[:200])
    import ast
    src = rtext(path)
    bad = []
    for fn in ast.walk(ast.parse(src)):
        if not isinstance(fn, ast.FunctionDef):
            continue
        for n in ast.walk(fn):
            if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "db" and fn.name != "db":
                names = [e.id for a in ast.walk(fn) if isinstance(a, ast.Assign) and n in ast.walk(a.value)
                         for tg in a.targets for e in ast.walk(tg) if isinstance(e, ast.Name)]
                # closed in a `finally` of the same function: a close only in an error branch is not a close
                # (doctor closed its connection only when the file was unreadable)
                fin = [ast.get_source_segment(src, f) for tr in ast.walk(fn) if isinstance(tr, ast.Try)
                       for f in tr.finalbody]
                if not any(f"{x}.close()" in s for x in names if x != "cfg" for s in fin):
                    bad.append(f"{fn.name}:{n.lineno}")
    check("r9 closes: every db() in loadq.py is closed in a finally of its function (source gate)", not bad,
          ", ".join(bad))
    leaks = re.findall(r"(?:json\.load\(open\(|\bint\(open\(|open\([^)]*\)\.read\(\))", src)
    check("r9 closes: no bare open(...).read() / json.load(open(...)) left in loadq.py", not leaks, str(leaks[:3]))


guard("r9 closes block", t_r9_closes)


# ---------------------------------------------------------------- d-eb817f: a slow tick names the self-check part
def t_r9_selfcheck_parts():
    # Scheduled ticks ran 4-25 min with 7-10 s of CPU (2026-12-02/03) and the trace said only "self-check":
    # which part waited could not be told. Each part's wall seconds are now in the result, the doctor event and
    # the tick's steps. A part made slow on purpose (1.2 s) must be the one named; the others stay small.
    fresh_home("sp")
    lq.db().close()
    real = lq.install_issues
    lq.install_issues = lambda now: (time.sleep(1.2), [])[1]
    try:
        res = lq.doctor(fix=True, now=time.time())
        secs = res.get("secs") or {}
        want = {"1 state file", "2 overdue runs", "3 stall", "4 hook", "5 sampling", "6 unattended errors",
                "7 polling loops", "7b tick duration", "8 installed copy", "9 lost tickets", "10 housekeeping"}
        check("d-eb817f self-check returns wall seconds for each of its 11 parts", set(secs) == want,
              str(sorted(set(secs) ^ want)))
        # The delay must land in its own part. Other parts are not required to stay fast: on a starved machine any
        # part can stall (consult round 10; seen 2026-12-03: an empty part took 5.5 s in a saturated suite run).
        check("d-eb817f the part made slow (installed copy, 1.2 s) is timed in that part",
              secs.get("8 installed copy", 0) >= 1.1, str(secs))
        ev = [e for e in trace_lines() if e.get("ev") == "doctor"][-1:]
        check("d-eb817f the doctor trace event carries the part times", bool(ev) and ev[0].get("secs") == secs,
              str(ev[0].get("secs") if ev else None))
        # the tick: skip its daily report (already written today) so only orphans, self-check and gauges run
        rp = os.path.join(lq.home(), "reports", time.strftime("%Y-%m-%d") + ".md")
        os.makedirs(os.path.dirname(rp), exist_ok=True)
        open(rp, "w").close()
        with contextlib.redirect_stdout(io.StringIO()):
            lq.cmd_tick(None)
        tk = [e for e in trace_lines() if e.get("ev") == "tick"][-1:]
        parts = (tk[0].get("steps") or {}).get("self-check parts") if tk else None
        check("d-eb817f the tick's steps name the slow self-check part", bool(parts) and
              (parts.get("8 installed copy") or 0) >= 1.1, str(tk[0].get("steps") if tk else None))
    finally:
        lq.install_issues = real


guard("r9 self-check parts block", t_r9_selfcheck_parts)


def t_r9_tick_priority():
    # A live tick read memory priority 2 and I/O priority 1 (Task Scheduler priority 7), and under heavy paging
    # took 4-25 min for 7-10 s of CPU (d-eb817f). A tick started that low must raise both to normal (5 and 2) and
    # record it; its CPU priority class is left as it was (below normal: it must not compete with the work).
    # Control (consult round 10): a tick started at normal changes nothing and records no error. The child reads its
    # own priorities after the tick with a separate query, not through the function under test.
    if os.name != "nt":
        check("d-eb817f tick priority: NOT RUN (not Windows)", True)
        return
    child = r"""
import ctypes, importlib.util, sys
from ctypes import wintypes
me = wintypes.HANDLE(-1)
nt = ctypes.WinDLL("ntdll"); k = ctypes.WinDLL("kernel32")
class MPI(ctypes.Structure):
    _fields_ = [("MemoryPriority", wintypes.ULONG)]
io0, mem0 = int(sys.argv[2]), int(sys.argv[3])
v = wintypes.ULONG(io0)
nt.NtSetInformationProcess(me, 33, ctypes.byref(v), 4)
k.SetProcessInformation(me, 0, ctypes.byref(MPI(mem0)), 4)
k.SetPriorityClass(me, 0x4000)                                                        # below normal, as the task
spec = importlib.util.spec_from_file_location("lq", sys.argv[1]); lq = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lq)
lq.cmd_tick(None)
q = wintypes.ULONG(); nt.NtQueryInformationProcess(me, 33, ctypes.byref(q), 4, None)
m = MPI(); k.GetProcessInformation(me, 0, ctypes.byref(m), 4)
print("CPU", hex(k.GetPriorityClass(me)), "NOW", q.value, m.MemoryPriority)
"""
    out = {}
    for tag, io0, mem0 in (("low", 1, 2), ("normal", 2, 5)):
        d = fresh_home("pr" + tag)
        rp = os.path.join(d, "reports", time.strftime("%Y-%m-%d") + ".md")
        os.makedirs(os.path.dirname(rp), exist_ok=True)
        open(rp, "w").close()  # today's report exists: the tick skips it
        r = subprocess.run([PY, "-c", child, path, str(io0), str(mem0)], env=dict(os.environ, LOADQ_HOME=d),
                           capture_output=True, text=True, timeout=240, creationflags=0x08000000)
        tk = [e for e in trace_lines(d) if e.get("ev") == "tick"][-1:]
        out[tag] = (r, tk[0].get("prio") if tk else None)
    r, pr = out["low"]
    check("d-eb817f a tick started at memory priority 2 / I/O priority 1 records that it was started that low",
          bool(pr) and pr.get("was") == {"io": 1, "mem": 2}, f"rc {r.returncode} prio {pr} {r.stderr.strip()[-200:]}")
    check("d-eb817f ...and raises both to normal (I/O 2, memory 5) before its work",
          bool(pr) and pr.get("io") == 2 and pr.get("mem") == 5, str(pr))
    check("d-eb817f ...a separate query after the tick reads I/O 2 and memory 5", "NOW 2 5" in r.stdout, r.stdout.strip()[-80:])
    check("d-eb817f ...and leaves its CPU priority below normal (0x4000)", "CPU 0x4000" in r.stdout, r.stdout.strip()[-80:])
    r, pr = out["normal"]
    check("d-eb817f control: a tick started at normal priority records it and changes nothing, with no error",
          bool(pr) and pr.get("was") == {"io": 2, "mem": 5} and pr.get("io") == 2 and pr.get("mem") == 5
          and not any(k.endswith("err") for k in pr) and "NOW 2 5" in r.stdout, f"{pr} {r.stdout.strip()[-60:]}")


guard("r9 tick priority block", t_r9_tick_priority)


def t_r9_ticket_scan():
    # The self-check opened every ticket file on every tick to find the few still queued/running: ~2,460 files (a
    # week of runs), and that part alone took up to 357 s of a scheduled tick under paging (d-eb817f, measured
    # 2026-12-03 with the per-part times). A finished ticket, unchanged since it was read, is not opened again; a
    # rewritten one is, so a ticket that becomes 'running' and loses its runner is still marked lost.
    fresh_home("ts")
    lq.db().close()
    td = lq.tickets_dir()
    for i in range(300):
        with open(os.path.join(td, f"aaaa{i:08d}-000000.json"), "w", encoding="utf-8") as fh:
            json.dump({"state": "done", "rc": 0, "t_update": time.time() - 3600}, fh)
    live = "bbbb00000000-111111"
    with open(os.path.join(td, live + ".json"), "w", encoding="utf-8") as fh:
        json.dump({"state": "queued", "runner_pid": os.getpid(), "runner_ctime": lq.proc_ctime(os.getpid()),
                   "t_update": time.time() - 3600}, fh)
    real, opened = lq._read_json, []

    def counting(p, *a, **k):
        if os.path.dirname(os.path.abspath(p)) == os.path.abspath(td):
            opened.append(os.path.basename(p))
        return real(p, *a, **k)
    lq._read_json = counting
    try:
        lq.doctor(fix=True, now=time.time())
        first = len(opened)
        del opened[:]
        lq.doctor(fix=True, now=time.time())
        check("d-eb817f self-check: the first look reads all 301 ticket files", first >= 301, str(first))
        check("d-eb817f self-check: the next look opens only the one still queued, not the 300 finished",
              opened == [live + ".json"], f"{len(opened)} opened: {opened[:3]}")
        ev = [e for e in trace_lines() if e.get("ev") == "doctor"][-1:]
        check("d-eb817f the doctor trace counts ticket files seen and opened",
              bool(ev) and ev[0].get("ticket_scan") == {"files": 301, "opened": 1}, str(ev[0].get("ticket_scan") if ev else None))
        # a finished ticket rewritten as running, its runner gone: read again (changed) and marked lost
        tgt = "aaaa00000007-000000"
        with open(os.path.join(td, tgt + ".json"), "w", encoding="utf-8") as fh:
            json.dump({"state": "running", "runner_pid": 999999, "runner_ctime": 1, "t_update": time.time() - 3600,
                       "note": "rewritten"}, fh)
        lq.doctor(fix=True, now=time.time())
        st = lq.ticket_read(tgt) or {}
        check("d-eb817f self-check: a remembered ticket that is rewritten is read again (marked lost: runner gone)",
              st.get("state") == "lost", str(st)[:80])
        check("d-eb817f control: the queued ticket whose runner lives stays queued",
              (lq.ticket_read(live) or {}).get("state") == "queued")
        # a damaged memory file costs one full read, never a missed ticket
        with open(os.path.join(lq.home(), "lostscan.json"), "w") as fh:
            fh.write("{not json")
        del opened[:]
        lq.doctor(fix=True, now=time.time())
        check("d-eb817f a damaged lostscan.json means every ticket is read again (none skipped)",
              len(opened) >= 301, str(len(opened)))
        # consult round 10: each half of the signature on its own, a ticket that is not a ticket, and a gone name
        def rewrite(tid, st, keep_mtime=False):
            fp = os.path.join(td, tid + ".json")
            old_t = os.stat(fp).st_mtime_ns
            with open(fp, "w", encoding="utf-8") as fh:
                json.dump(st, fh)
            if keep_mtime:
                os.utime(fp, ns=(old_t, old_t))
            return os.path.getsize(fp)
        dead = {"runner_pid": 999999, "runner_ctime": 1, "t_update": time.time() - 3600}
        a1, a2 = "aaaa00000011-000000", "aaaa00000012-000000"
        rewrite(a1, {"state": "done", "rc": 0, "pad": "z" * 300})  # room to rewrite it as running at the same size
        lq.doctor(fix=True, now=time.time())  # remember everything again
        size0 = os.path.getsize(os.path.join(td, a1 + ".json"))
        pad = {"state": "running", **dead}
        pad["x"] = "y" * max(0, size0 - len(json.dumps({**pad, "x": ""})))
        same = rewrite(a1, pad) == size0
        time.sleep(0.05)
        rewrite(a2, {"state": "running", **dead, "note": "longer than before"}, keep_mtime=True)
        with open(os.path.join(td, "cccc00000000-000000.json"), "w") as fh:
            fh.write("[1]")
        res = lq.doctor(fix=True, now=time.time())
        s1, s2 = (lq.ticket_read(a1) or {}).get("state"), (lq.ticket_read(a2) or {}).get("state")
        check("d-eb817f a same-size rewrite (new time only) is read again: marked lost", same and s1 == "lost",
              f"same size {same}, state {s1}")
        check("d-eb817f a rewrite that keeps the old time (new size only) is read again: marked lost", s2 == "lost", str(s2))
        check("d-eb817f a ticket file holding [1] does not stop the self-check and is counted as bad",
              (res.get("ticket_scan") or {}).get("bad") == 1 and "10 housekeeping" in (res.get("secs") or {}),
              str(res.get("ticket_scan")))
        os.remove(os.path.join(td, "aaaa00000099-000000.json"))
        lq.doctor(fix=True, now=time.time())
        with open(os.path.join(lq.home(), "lostscan.json"), encoding="utf-8") as fh:
            mem = json.load(fh)
        check("d-eb817f a ticket file that is gone is dropped from lostscan.json; the bad one is remembered",
              "aaaa00000099-000000.json" not in mem and "cccc00000000-000000.json" in mem and len(mem) == 300,
              str(len(mem)))
    finally:
        lq._read_json = real


def t_r10_housekeeping():
    # consult round 10 on d-eb817f: archive_old (rewritten on os.scandir) had no check; .tmp files of killed writers
    # piled up in tickets/ (28, never archived); a ticket write whose replace fails must not leave its .tmp.
    d = fresh_home("hk")
    lq.db().close()
    td = lq.tickets_dir()
    old_t = time.time() - 8 * 86400
    names = {"o.json": old_t, "o.log": old_t, "o.json.123.tmp": old_t, "n.json": time.time(), "o.txt": old_t}
    for f, t in names.items():
        with open(os.path.join(td, f), "w") as fh:
            fh.write("{}")
        os.utime(os.path.join(td, f), (t, t))
    os.makedirs(os.path.join(td, "sub.json"))
    os.utime(os.path.join(td, "sub.json"), (old_t, old_t))
    n = lq.archive_old(td, r"\.(json|log|tmp)$", 7, time.time())
    left = sorted(os.listdir(td))
    check("r10 archive_old moves the 8-day-old .json, .log and .tmp files (3), keeps the new one, the .txt and a folder",
          n == 3 and left == ["n.json", "o.txt", "sub.json"], f"{n} {left}")
    arch = [f for r_, _d, fs in os.walk(os.path.join(d, "archive")) for f in fs]
    check("r10 ...moved, not deleted: all 3 are in archive/", sorted(arch) == ["o.json", "o.json.123.tmp", "o.log"], str(arch))
    real = lq.replace_retry
    lq.replace_retry = lambda a, b, *k, **kw: (_ for _ in ()).throw(PermissionError("held"))
    try:
        try:
            lq.ticket_write("dddd00000000-000000", state="queued")
        except PermissionError:
            pass
    finally:
        lq.replace_retry = real
    check("r10 a ticket write whose replace fails leaves no .tmp behind",
          not [f for f in os.listdir(td) if f.endswith(".tmp")], str(os.listdir(td)))
    c = lq.db()
    idx = {r[1] for r in c.execute("PRAGMA index_list(history)")}
    c.close()
    check("r10 the history table has its label and end-time indexes", {"h_label", "h_end"} <= idx, str(idx))


guard("r10 housekeeping block", t_r10_housekeeping)


def t_r10_polite_and_tail():
    # Bulk archive compression runs at low I/O and memory priority, and the tick's priority comes back after it.
    if os.name == "nt":
        fresh_home("pl")
        lq.db().close()
        seen = {}
        real = lq.compress_archive
        before = lq.own_io_mem_priority(io=2, mem=5)
        lq.compress_archive = lambda now, *a, **k: (seen.update(lq.own_io_mem_priority()), [])[1]
        try:
            lq.doctor(fix=True, now=time.time())
        finally:
            lq.compress_archive = real
        after = lq.own_io_mem_priority()
        check("r10 archive compression runs at I/O priority 1 and memory priority 2",
              seen.get("io") == 1 and seen.get("mem") == 2, str(seen))
        check("r10 ...and the priority is back to I/O 2 / memory 5 after it", (after.get("io"), after.get("mem")) == (2, 5)
              and (before.get("io"), before.get("mem")) == (2, 5), f"{before} {after}")
    # `wait` on a finished ticket shows the end of its log without reading the whole log
    fresh_home("tl")
    lq.db().close()
    tid = "eeee00000000-000000"
    lq.ticket_write(tid, state="done", rc=0, run_s=1, wait_s=0)
    with open(os.path.join(lq.tickets_dir(), tid + ".log"), "w", encoding="utf-8") as fh:
        fh.write("FIRSTLINE\n" + ("x" * 99 + "\n") * 20000 + "LASTLINE\n")
    got = []
    real_open = open

    class Counted:
        def __init__(self, fh):
            self.fh = fh
        def __enter__(self):
            return self
        def __exit__(self, *a):
            self.fh.close()
        def read(self, *a):
            b = self.fh.read(*a)
            got.append(len(b))
            return b
        def __getattr__(self, k):
            return getattr(self.fh, k)

    def counting_open(p, *a, **k):
        fh = real_open(p, *a, **k)
        return Counted(fh) if str(p).endswith(tid + ".log") else fh
    lq.open = counting_open
    try:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = lq.main(["wait", "--timeout", "5", tid])
    finally:
        del lq.open
    o = buf.getvalue()
    check("r10 wait on a finished ticket prints the end of its log", rc == 0 and "LASTLINE" in o and "FIRSTLINE" not in o,
          f"rc {rc} {o[-120:]!r}")
    check("r10 ...reading at most ~24 KB of a 2 MB log, not all of it", bool(got) and sum(got) <= 24000, str(got))


guard("r10 polite priority and wait tail block", t_r10_polite_and_tail)


guard("r9 ticket scan block", t_r9_ticket_scan)


# ---------------------------------------------------------------- d-fb7fce: the accuracy measure never passes on nothing
def t_accuracy_harness():
    ha = os.path.join(repo, "measure", "hook_accuracy.py")
    if not os.path.exists(ha):
        check("d-fb7fce hook_accuracy.py exists", False)
        return
    d = fresh_home("ha")
    r = subprocess.run([PY, ha, "measure", path], env=dict(os.environ, LOADQ_HOME=d), capture_output=True, text=True,
                       timeout=60, creationflags=0x08000000 if os.name == "nt" else 0)
    check("d-fb7fce hook accuracy with no corpus (or no bashlex) is NOT RUN, exit 2, never a pass",
          r.returncode == 2 and "NOT RUN" in r.stdout, r.stdout.strip()[:160])


if os.path.basename(os.path.dirname(path)) == "src":
    guard("accuracy harness block", t_accuracy_harness)

os.environ["LOADQ_HOME"] = tmp
print(f"\n{n - len(fails)}/{n} pass")
sys.exit(1 if fails else 0)
