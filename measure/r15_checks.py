"""Round 15 checks (public-release debt sweep, 2026-12-13). Pure: runs inside this process in a throwaway
LOADQ_HOME and starts no other program. Each check has a control and was watched failing before its fix.
Usage: python r15_checks.py PATH_TO_loadq.py"""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__))); import scratch
import importlib.util, json, os, sys, time, types

path = os.path.abspath(sys.argv[1])
res = []


def check(name, ok, detail=""):
    res.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail else ""))


def fresh():
    d = scratch.mkdtemp(prefix="loadq-r15-")
    os.environ["LOADQ_HOME"] = d
    return d


fresh()
spec = importlib.util.spec_from_file_location("lq", path)
lq = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lq)


def A(command, label=None, mem=None):
    return types.SimpleNamespace(command=command, label=label, mem=mem)


# --- d-168aea / d-1177bb: estimates key on folder+command, never on a shared --label alone
c = lq.db()
big, small = A(["build-site", "--all"], "qa-build"), A(["tsc", "--noEmit"], "qa-build")
now = time.time()
for i in range(3):
    c.execute("INSERT INTO history(id,grp,label,cpu,prio,wait_s,run_s,rc,t_end,peak_mb,cpu_s,ckey) "
              "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (f"b{i}", "g", "qa-build", 4, 1, 0, 100, 0, now + i, 10516, 400,
                                                  lq.cmd_key(big)))
c.commit()
check("estimate: a command is sized from its own recorded peak (control)",
      lq.mem_estimate(c, lq.label_of(big), *lq.hkey(big)) == 10516)
check("estimate: a different command sharing the --label is NOT sized from it",
      lq.mem_estimate(c, lq.label_of(small), *lq.hkey(small)) is None,
      str(lq.mem_estimate(c, lq.label_of(small), *lq.hkey(small))))
check("estimate: CPU estimate is not borrowed through a shared --label either",
      lq.cpu_estimate(c, lq.label_of(small), *lq.hkey(small)) is None and
      lq.cpu_estimate(c, lq.label_of(big), *lq.hkey(big)) is not None)
check("estimate: the long-run warning is not borrowed through a shared --label",
      lq.runtime_warning(c, lq.label_of(small), 1.0, *lq.hkey(small)) is None and
      lq.runtime_warning(c, lq.label_of(big), 1.0, *lq.hkey(big)) is not None)
check("estimate: control - the old label-only lookup does borrow the other command's peak",
      lq.mem_estimate(c, "qa-build") == 10516)
auto = A(["pytest", "-q"])
c.execute("INSERT INTO history(id,grp,label,cpu,prio,wait_s,run_s,rc,t_end,peak_mb) VALUES(?,?,?,?,?,?,?,?,?,?)",
          ("old", "g", lq.label_of(auto), 1, 1, 0, 30, 0, now, 777))
c.commit()
check("estimate: pre-ckey history still sizes a command with a generated label",
      lq.mem_estimate(c, lq.label_of(auto), *lq.hkey(auto)) == 777)
c.close()

# --- d-9c1519 / d-7516b6: a request held by memory holds the line behind it only for hold_max_s
cfg = dict(lq.DEFAULTS)


def W(i, mem=1024, waited_s=60):
    t = time.time() - waited_s
    return {"id": i, "cpu": 1, "mem": mem, "prio": 1, "t_enq": t, "grp": "g" + i, "label": "L" + i}


def R(i):
    return {"id": i, "cpu": 1, "mem": 500, "grp": "r", "t_start": time.time() - 100, "kind": "task"}


why = {}
go = lq.decide([W("big", 7000, 1800), W("mid", 2500, 60)], [R("r1")], cfg, {"avail_mb": 6000, "commit_ratio": 1.0},
               time.time(), why)
check("hold: control - a medium request waits behind a memory-held big one inside the hold limit",
      go == [] and why.get("mid", "").startswith("behind big"), json.dumps(why)[:200])
why = {}
go = lq.decide([W("big", 7000, 3 * 3600), W("mid", 2500, 60)], [R("r1")], cfg, {"avail_mb": 6000, "commit_ratio": 1.0},
               time.time(), why)
check("hold: after hold_max_s the memory-held request no longer holds the medium one back, and says so",
      go == ["mid"] and "without holding the line" in why.get("big", ""), json.dumps(why)[:300])

# never-fit: a request larger than this machine's RAM minus big_floor_mb is refused at once (exit 2), no queueing
import io, contextlib
real_p = lq.pressure
lq.pressure = lambda: {"avail_mb": 8000, "commit_ratio": 1.0, "total_mb": 16000}
err = io.StringIO()
with contextlib.redirect_stderr(err):
    rc = lq.main(["run", "--mem", "15500", "--label", "nf", "--", "never-started-xyz"])
check("never-fit: a request above RAM minus big_floor_mb is refused with exit 2 and says why",
      rc == 2 and "could never start" in err.getvalue(), f"rc {rc}: {err.getvalue()[:160]}")
err = io.StringIO()
c = lq.db()
check("never-fit: ...and nothing was queued", c.execute("SELECT COUNT(*) FROM lease").fetchone()[0] == 0)
c.close()
lq.pressure = real_p

# --- d-ed2b2f: hook input with a UTF-8 byte-order mark (PowerShell 5.1 pipe) is read, not failed open
class FakeIn:
    def __init__(self, b):
        self.buffer = io.BytesIO(b)


real_in = sys.stdin
try:
    sys.stdin = FakeIn(b"\xef\xbb\xbf" + json.dumps({"session_id": "x"}).encode())
    ev = lq.read_stdin_json()
    check("stdin: JSON after a byte-order mark is read", ev == {"session_id": "x"})
    sys.stdin = FakeIn(json.dumps({"a": 1}).encode())
    check("stdin: control - plain JSON is read", lq.read_stdin_json() == {"a": 1})
    sys.stdin = FakeIn(b"\xef\xbb\xbf{")
    try:
        lq.read_stdin_json()
        bad = False
    except ValueError:
        bad = True
    check("stdin: control - broken JSON still raises (the hook then fails open on purpose)", bad)
finally:
    sys.stdin = real_in


# --- d-328c81: 'database is locked' past the busy timeout is retried, not raised at once
class FakeConn:
    def __init__(self, fails, msg="database is locked"):
        self.fails, self.msg, self.calls = fails, msg, 0

    def execute(self, q):
        self.calls += 1
        if self.calls <= self.fails:
            raise lq.sqlite3.OperationalError(self.msg)


fc = FakeConn(2)
lq.txn_begin(fc)
lq._held["on"] = False
lq._held["events"], lq._held["after"] = [], []
check("lock: BEGIN is retried after 'database is locked' and then succeeds", fc.calls == 3)
try:
    lq.txn_begin(FakeConn(1, "no such table: x"))
    other = False
except lq.sqlite3.OperationalError:
    other = True
lq._held["on"] = False
check("lock: control - any other database error is raised at once", other)

# --- d-4fbe45: cancel/wait accept the lease id or the '#hash' that `status` shows
c = lq.db()
c.execute("INSERT INTO lease(id,pid,ctime,grp,cpu,mem,prio,label,state,t_enq,ticket) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
          ("abc123def456", 1, 1, "g", 1, 100, 1, "proj: bash -c long #3a273d3b", "wait", time.time(), "k1-t1"))
c.commit()
c.close()
check("ids: the lease id status shows resolves to its ticket", lq.ticket_from_lease("abc123def456") == "k1-t1")
check("ids: the '#hash' at the end of the label resolves to its ticket", lq.ticket_from_lease("#3a273d3b") == "k1-t1")
check("ids: control - an unknown id resolves to nothing", lq.ticket_from_lease("ffffff99") is None)

# --- d-22bd81: recurring self-check issues count only sightings after the latest install
H = [{"t": 100, "issues": ["the source changed 3 h ago and is not installed: x"]}] * 4 + \
    [{"t": 300, "issues": ["polling loop: y"]}] * 3
rk = lq.recurring_kinds(H, 200)
check("report: sightings before the install are not counted", not any("source" in k for k in rk), str(rk))
check("report: control - sightings after the install are counted", sum(rk.values()) == 3, str(rk))
check("report: control - with no install time every sighting counts", sum(lq.recurring_kinds(H, 0).values()) == 7)

# --- d-343c93 / d-0951a5: a command whose own exit code is 3 must not read as "still queued" to a wait loop
os.makedirs(lq.tickets_dir(), exist_ok=True)
for tid, rc in (("r15own3-aaaaaa", 3), ("r15own5-bbbbbb", 5), ("r15own0-cccccc", 0)):
    lq.ticket_write(tid, state="done", rc=rc, run_s=1, wait_s=0)
out = {}
for tid in ("r15own3-aaaaaa", "r15own5-bbbbbb", "r15own0-cccccc"):
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as e:
        out[tid] = (lq.main(["wait", "--timeout", "1", tid]), e.getvalue())
check("wait: a finished command that exited 3 returns 1 (not 'still running') and says why",
      out["r15own3-aaaaaa"][0] == 1 and "own exit code was 3" in out["r15own3-aaaaaa"][1], str(out["r15own3-aaaaaa"]))
check("wait: control - any other exit code is returned unchanged",
      out["r15own5-bbbbbb"][0] == 5 and out["r15own0-cccccc"][0] == 0)

# --- d-ecd8d0: no process is ever started with DETACHED_PROCESS (it overrides CREATE_NO_WINDOW; with a venv python
# the launcher then opens a visible Terminal window). A static guard: the window check itself opens a window for its
# control, which the owner's no-visible-windows directive (2026-12-04) keeps out of the automatic self-test.
import re as _re


def detached_uses(text: str) -> list[str]:
    bad = []
    for ln in text.splitlines():
        code = ln.split("#", 1)[0]
        if _re.search(r"creationflags|flags\s*=|CreateProcess", code) and \
                _re.search(r"0x0*8\b|0x00000008|DETACHED_PROCESS|\b8\s*\|", code):
            bad.append(ln.strip()[:120])
    return bad


src_text = open(path, encoding="utf-8").read()
check("windows: no process start in the source uses DETACHED_PROCESS", not detached_uses(src_text),
      str(detached_uses(src_text)[:3]))
check("windows: control - the guard does catch a DETACHED_PROCESS start",
      bool(detached_uses("    p = subprocess.Popen(cmd, creationflags=0x00000008 | 0x08000000)")))

n = len(res)
print(f"\n{sum(res)}/{n} pass")
sys.exit(0 if all(res) else 1)
