"""Round 16 checks (public-release debt sweep, part 2, 2026-12-13). Pure: runs inside this process in a throwaway
LOADQ_HOME and starts no other program. Each check has a control.
Usage: python r16_checks.py PATH_TO_loadq.py"""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__))); import scratch
import contextlib, importlib.util, io, os, subprocess, sys, time, zipfile

path = os.path.abspath(sys.argv[1])
res = []


def check(name, ok, detail=""):
    res.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail else ""))


def fresh():
    d = scratch.mkdtemp(prefix="loadq-r16-")
    os.environ["LOADQ_HOME"] = d
    return d


home = fresh()
spec = importlib.util.spec_from_file_location("lq", path)
lq = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lq)

# --- d-e33c03: a past-month archive folder is zipped within the per-tick byte budget, over several ticks
a = os.path.join(home, "archive", "tickets-2026-01")
os.makedirs(os.path.join(a, "sub"))
names = []
for i in range(3):
    p = os.path.join(a, "sub" if i == 2 else "", f"f{i}.bin")
    with open(p, "wb") as fh:
        fh.write(os.urandom(1 << 20))  # 1 MB that does not compress
    os.utime(p, (1000 + i, 1000 + i))
    names.append(os.path.relpath(p, os.path.dirname(a)).replace(os.sep, "/"))
now = time.time()
lq.compress_archive(now, budget=int(1.5 * (1 << 20)))
left = sum(len(fs) for _, _, fs in os.walk(a)) if os.path.isdir(a) else 0
check("archive zip: one tick stores files only up to its budget; the rest stay for the next tick",
      left == 2 and os.path.exists(a + ".zip"), f"{left} files left")
for _ in range(4):
    lq.compress_archive(now, budget=int(1.5 * (1 << 20)))
zips = [os.path.join(os.path.dirname(a), z) for z in os.listdir(os.path.dirname(a)) if z.endswith(".zip")]
stored = sorted(n for z in zips for n in zipfile.ZipFile(z).namelist() if not n.endswith("/"))
check("archive zip: over later ticks every file is stored once and the folder goes",
      stored == sorted(names) and not os.path.exists(a) and all(zipfile.ZipFile(z).testzip() is None for z in zips),
      f"{stored} folder={os.path.exists(a)}")
b = os.path.join(home, "archive", "tickets-2026-02")
os.makedirs(b)
for i in range(3):
    with open(os.path.join(b, f"g{i}.bin"), "wb") as fh:
        fh.write(os.urandom(1 << 20))
lq.zip_verified(b)
check("archive zip: control - with no limit the whole folder goes in one zip",
      not os.path.exists(b) and len(zipfile.ZipFile(b + ".zip").namelist()) == 4)

# --- d-1e27b4: a `bash -c` script split by PowerShell 5.1 is refused, never run as its first word
check("split script: PowerShell's split form is caught",
      bool(lq.split_script(["bash", "-c", "echo a", "b > out.txt"])))
check("split script: a full path and -lc are caught too",
      bool(lq.split_script([r"C:\Program Files\Git\bin\bash.exe", "-lc", "cd x", "&& make"])))
check("split script: control - one-word script, positional use, a script file, another program",
      not any(lq.split_script(v) for v in (["bash", "-c", "echo a > f"], ["bash", "-c", "echo $1", "n", "x"],
                                            ["bash", "-c", 'echo "$@"', "n", "x"], ["bash", "s.sh", "a", "b"],
                                            ["python", "-c", "x", "y"])))
for sub in ("run", "submit"):
    with contextlib.redirect_stderr(io.StringIO()) as e:
        rc = lq.main([sub, "--", "bash", "-c", "echo a", "b > out.txt"])
    c = lq.db()
    n = c.execute("SELECT COUNT(*) FROM lease").fetchone()[0]
    c.close()
    check(f"split script: `loadq {sub}` refuses it (exit 2), says why, queues nothing",
          rc == 2 and "split" in e.getvalue() and n == 0, f"rc {rc} queued {n}")

# --- d-7e1020: the MSYS scan stops at its time budget, keeping what it read
t = [0.0]


def clock():
    return t[0]


def killer(skip):  # every pass reads one entry and dies at the next, 4 s per pass
    t[0] += 4
    k = len(skip) + 1
    return f"AT {k}\n{100 + k}\tCLAUDE_PID=7\nAT {k + 1}\n"


got = lq.msys_env(run=killer, budget_s=10, clock=clock)
passes = int(t[0] / 4)
check("msys budget: the scan stops restarting once its time is spent, keeping what it read",
      passes == 3 and len(got) == 3, f"{passes} passes, {len(got)} tagged")
t[0] = 0.0
got = lq.msys_env(run=killer, budget_s=1000, clock=clock)
check("msys budget: control - with time left it restarts up to its limit",
      int(t[0] / 4) == lq.MSYS_SCAN_RESTARTS + 1)

# --- d-5facef: py.exe and git.exe roots are seen; a tag past the 10th member of a tree is read
check("workers: py.exe and git.exe roots are leftover candidates", {"py.exe", "git.exe"} <= lq.WORKERS)
procs = [{"pid": 100, "ppid": 1, "name": "python.exe", "ctime": 1.0, "cmd": "python a.py", "priv": 1 << 20, "cpu": 0}]
for i in range(1, 16):
    procs.append({"pid": 100 + i, "ppid": 100 + i - 1, "name": "python.exe", "ctime": 1.0 + i, "cmd": f"python {i}.py",
                  "priv": 1 << 20, "cpu": 0})


def env(pid):
    return {"CLAUDE_PID": "4242"} if pid == 114 else {}


rows = lq.classify(procs, 10 ** 6, 60, {}, {}, None, env)
r = next((x for x in rows if x["pid"] == 100), {})
check("tags: a tag on the 15th member of a tree is read (owner told by tag)", r.get("how") == "tag", str(r)[:160])
keep = lq.TAG_MEMBERS
lq.TAG_MEMBERS = 10
try:
    rows = lq.classify(procs, 10 ** 6, 60, {}, {}, None, env)
finally:
    lq.TAG_MEMBERS = keep
r = next((x for x in rows if x["pid"] == 100), {})
check("tags: control - reading only 10 members misses it", r.get("how") != "tag", str(r.get("how")))

# --- d-e9c653: a foreground run --keep-after-session is not stopped when its session ends
owner = (99999990, 1, "")  # a session process that is not running
check("keep: a run started with --keep-after-session stays when its session process is gone",
      lq.owner_gone(owner, None, keep=True) is None)
check("keep: control - without it the run leaves", bool(lq.owner_gone(owner, None)))
src = open(path, encoding="utf-8").read()
check("keep: `run` takes --keep-after-session and stores it on its queue entry",
      'r.add_argument("--keep-after-session"' in src and '"ticket,keep,' in src)

# --- d-c306ac: Docker containers an ended session started (pure rule)
S = 1000.0
ks = [{"id": "a", "name": "mine", "created": S + 10, "wd": r"C:\work\proj\sub"},
      {"id": "b", "name": "proxy", "created": S + 10, "wd": ""},
      {"id": "c", "name": "older", "created": S - 10, "wd": r"C:\work\proj"},
      {"id": "d", "name": "elsewhere", "created": S + 10, "wd": r"C:\other"},
      {"id": "e", "name": "shared", "created": S + 10, "wd": r"C:\work\proj\shared"}]
go, left = lq.docker_leftovers(ks, S, r"C:\work\proj", [r"C:\work\proj\shared"])
check("docker: only a Compose container in the session's folder, made after it started, is stopped",
      [k["name"] for k in go] == ["mine"], str([k["name"] for k in go]))
check("docker: control - plain docker run, older, outside, and shared-folder containers are left and named",
      sorted(n for n, _ in left) == ["elsewhere", "proxy", "shared"], str(left))
seen = []
out = lq.session_docker(1, lq.FILETIME_UNIX0 + int(S * 1e7), r"C:\work\proj", "stop", running=lambda: ks,
                        stop=lambda ids: seen.append(ids) or 0, others=[])
check("docker: stop mode stops exactly those (docker stop, never rm)",
      seen == [["a", "e"]] and out.get("docker_stopped") == ["mine", "shared"], f"{seen} {out}")
seen.clear()
out = lq.session_docker(1, lq.FILETIME_UNIX0 + int(S * 1e7), r"C:\work\proj", "report", running=lambda: ks,
                        stop=lambda ids: seen.append(ids) or 0, others=[])
check("docker: control - report mode stops nothing", not seen and out.get("docker_would_stop"), str(out))
check("docker: no Docker running is no action", lq.session_docker(1, 1, "x", "stop", running=lambda: None) == {})

n = len(res)
print(f"\n{sum(res)}/{n} pass")
sys.exit(0 if all(res) else 1)
