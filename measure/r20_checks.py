"""Round 20 checks (bug-report bundle, 2026-12-14): `loadq doctor --bundle` writes a zip that holds what a bug
report needs and none of what names the person or machine. A planted user name, home folder, computer name, email,
command, folder and label must not appear in any file of the zip; the version and the event kinds must. Runs in a
throwaway LOADQ_HOME with a made-up identity; no program is started. Usage: python r20_checks.py PATH_TO_loadq.py"""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__))); import scratch
import contextlib, importlib.util, io, json, os, sys, time, zipfile

path = os.path.abspath(sys.argv[1])
res = []


def check(name, ok, detail=""):
    res.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail else ""))


d = scratch.mkdtemp(prefix="loadq-r20-")
os.environ["LOADQ_HOME"] = d
os.environ.pop("LOADQ_LEASE", None)
spec = importlib.util.spec_from_file_location("lq", path)
lq = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lq)

USER, PC, HOMEDIR = "zqplanteduser", "ZQPC-HOST7", r"C:\Users\zqplanteduser"
env = {"USERPROFILE": HOMEDIR, "USERNAME": USER, "COMPUTERNAME": PC, "USERDOMAIN": PC}
SECRET_CMD, SECRET_LABEL, EMAIL = "secretcmd_xq91 --token abc", "secretlabel_xq92", "someone.planted@example.org"

# ---- redactor (pure)
red = lq.redactor(env)
check("redact: the home folder, both slash styles and any case", red(HOMEDIR + r"\a") == r"<HOME>\a"
      and red("c:/users/ZQPLANTEDUSER/b") == "<HOME>/b" and red(json.dumps(HOMEDIR)) == '"<HOME>"')
check("redact: user name, computer name and email", red(f"{USER} on {PC} mail {EMAIL}") == "<USER> on <PC> mail <EMAIL>")
check("redact: control - a word that only contains the user name is kept", red(USER + "s2") == USER + "s2")
check("redact: control - ordinary text passes unchanged", red("loadq 1.0.0 run rc=0") == "loadq 1.0.0 run rc=0")

# ---- plant identity everywhere loadq records it, then bundle
lq.trace("call", cwd=HOMEDIR + r"\work\secretproject", argv=[SECRET_CMD], note=f"{USER}@{PC} {EMAIL}")
lq.trace("start", label=SECRET_LABEL, cmd=SECRET_CMD, mem=500)
lq.trace("hook", log=HOMEDIR + r"\x.log", why="memory " + HOMEDIR)
# the shapes found in a real record: the run ahead named in brackets after its id, a text field no list knows
lq.trace("long_wait", why="behind 71b779fceb6e (" + SECRET_LABEL + "), held by memory", core="secretcmd_xq91 | tail")
lq.trace("doctor", issues=["run abc at 70 min, past the limit: " + SECRET_LABEL])
c = lq.db()
c.execute("INSERT INTO lease(id, pid, state, cpu, mem, prio, label, t_enq, cmd, cwd) VALUES(?,?,?,?,?,?,?,?,?,?)",
          ("L1", 1, "wait", 2, 900, 1, SECRET_LABEL, time.time() - 120, SECRET_CMD, HOMEDIR + r"\proj"))
c.commit()
c.close()
dest = os.path.join(d, "out", "report.zip")
z_path = lq.write_bundle(dest, env=env)
z = zipfile.ZipFile(z_path)
names = set(z.namelist())
body = {n: z.read(n).decode("utf-8") for n in names}
z.close()
check("bundle: the zip is written where asked", z_path == dest and os.path.exists(dest) and not os.path.exists(dest + ".tmp"))
check("bundle: it holds README, about, config, doctor, queue and the trace tail",
      names == {"README.txt", "about.json", "config.json", "doctor.txt", "queue.json", "trace-tail.jsonl"}, str(names))
for what, s in (("user name", USER), ("computer name", PC), ("home folder", "zqplanteduser"), ("email", EMAIL),
                ("command", "secretcmd_xq91"), ("label", SECRET_LABEL), ("project folder", "secretproject")):
    hits = [n for n, t in body.items() if s.lower() in t.lower()]
    check(f"bundle: no {what} in any file", not hits, str(hits))
about = json.loads(body["about.json"])
check("bundle: control - the version is there", about.get("loadq") == lq.VERSION, str(about.get("loadq")))
check("bundle: control - the trace kinds are there (call, start, hook)",
      all(f'"ev": "{k}"' in body["trace-tail.jsonl"] for k in ("call", "start", "hook")))
q = json.loads(body["queue.json"])
check("bundle: control - the queue entry is there, as numbers", len(q) == 1 and q[0]["mem_mb"] == 900 and q[0]["state"] == "wait"
      and 100 <= q[0]["waited_s"] <= 400, str(q))
check("bundle: the doctor result is there", body["doctor.txt"].strip() != "")
check("bundle: control - the run id ahead survives, its label does not",
      "behind 71b779fceb6e (<label>), held by memory" in body["trace-tail.jsonl"])
check("bundle: a text field on no list is removed (allow-list, not drop-list)",
      '"core": "<removed>"' in body["trace-tail.jsonl"])
check("scrub_labels: control - text with no label is unchanged", lq.scrub_labels("RAM free 900 < floor", {"abcd"})
      == "RAM free 900 < floor")

# ---- consult round 14: the other routes out of the bundle (class: personal data leaving the machine)
# a non-ASCII name (JSON escaped it as \u00e9, which the redactor never matched), settings naming folders and
# programs on any drive, a group a user chose, a long label cut to 60 in an issue, a 3-letter label, error text
# with paths (other drive, 8.3 short form, UNC), a submitted ticket's command
U2, H2 = "Jos\u00e9Q\u05d2\u05dc", "C:\\Users\\Jos\u00e9Q\u05d2\u05dc"
env2 = {"USERPROFILE": H2, "USERNAME": U2, "COMPUTERNAME": PC, "USERDOMAIN": PC}
LONG = "nightly-replication-ManyLabs-clientACME-" + "x" * 50
with open(os.path.join(d, "config.json"), "w", encoding="utf-8") as fh:
    json.dump({"projects_root": "D:\\Clients\\AcmeCorp", "launcher": "E:\\tools\\acmelauncher.py",
               "issue_logger": ["python", "F:\\acmebin\\log.py"], "mem_floor_mb": 2500}, fh)
lq.trace("start", label=LONG, grp="acme-hr-team", ses="acme-hr-team", mem=10)
lq.trace("doctor", issues=["run 0123456789ab at 70 min, past the limit: " + LONG[:60]],
         err="OSError: [Errno 13] D:\\Clients\\AcmeCorp\\data.csv and C:\\Users\\ABCDEF~1\\x.txt and "
             "\\\\acmefs\\share\\y and " + H2 + "\\z")
lq.trace("start", label="HR1", mem=10)
lq.trace("doctor", issues=["run 0123456789ab: HR1 is overdue"])
lq.ticket_write("acmetick000-aaaaaa", cmd=["python", "acme_secret_pipeline.py"], label="acme-ticket")
lq.trace("x", why="ran acme_secret_pipeline.py")
z2 = zipfile.ZipFile(lq.write_bundle(os.path.join(d, "out", "report2.zip"), env=env2))
body2 = {n: z2.read(n).decode("utf-8") for n in z2.namelist()}
z2.close()
os.remove(os.path.join(d, "config.json"))
for what, s in (("non-ASCII user name", "jos\u00e9q"), ("non-ASCII user name, escaped", "\\u00e9"),
                ("folder in a setting", "acmecorp"), ("program in a setting", "acmelauncher"),
                ("issue logger in a setting", "acmebin"), ("a chosen group", "acme-hr-team"),
                ("long label cut to 60", "manylabs-clientacme"), ("3-letter label", "hr1"),
                ("8.3 short home path", "abcdef~1"), ("UNC share", "acmefs"),
                ("ticket command", "acme_secret_pipeline")):
    hits = [n for n, t in body2.items() if n != "README.txt" and s.lower() in t.lower()]
    check(f"bundle r14: no {what} in any file", not hits, str(hits))
cfg2 = json.loads(body2["config.json"])
check("bundle r14: control - a number setting is kept as it is", cfg2.get("mem_floor_mb") == 2500, str(cfg2.get("mem_floor_mb")))
check("bundle r14: control - a folder setting shows only that it is set", cfg2.get("projects_root") == "<set>")
check("bundle r14: control - the group becomes a bundle-local id", '"grp": "id' in body2["trace-tail.jsonl"])
check("bundle r14: control - the issue text around the label survives", "past the limit: <label>" in body2["trace-tail.jsonl"]
      and "<label> is overdue" in body2["trace-tail.jsonl"], body2["trace-tail.jsonl"][-600:])

# ---- doctor's hook check knows the hook `setup hooks` writes (a public install has no loadq/loadq.py path)
fake_home = os.path.join(d, "fakehome")
os.makedirs(os.path.join(fake_home, ".claude"))
sp = os.path.join(fake_home, ".claude", "settings.json")


def hook_issue(settings):
    with open(sp, "w", encoding="utf-8") as fh:
        json.dump(settings, fh)
    old = {k: os.environ.get(k) for k in ("USERPROFILE", "HOME", "CLAUDE_CONFIG_DIR")}
    os.environ["USERPROFILE"] = os.environ["HOME"] = fake_home
    os.environ["CLAUDE_CONFIG_DIR"] = os.path.join(fake_home, ".claude")  # loadq reads this before the home folder
    try:
        return [i for i in lq.doctor(fix=False)["issues"] if "hook missing" in i]
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


check("doctor: the hook `loadq setup hooks` writes counts as installed",
      hook_issue(lq.apply_hooks({}, [r"C:\Program Files\loadq\loadq.exe"])[0]) == [])
check("doctor: control - no hook at all is reported", len(hook_issue({})) == 1)
check("doctor: control - a hand-written loadq/loadq.py hook still counts",
      hook_issue({"hooks": {"PreToolUse": [{"hooks": [{"command": "python x/loadq/loadq.py hook pre-tool"}]}]}}) == [])

# ---- the CLI path
cwd0 = os.getcwd()
os.chdir(d)
try:
    with contextlib.redirect_stdout(io.StringIO()) as o:
        rc = lq.main(["doctor", "--bundle"])
finally:
    os.chdir(cwd0)
made = [f for f in os.listdir(d) if f.startswith("loadq-report-") and f.endswith(".zip")]
check("doctor --bundle: with no path, a dated zip in the current folder", rc == 0 and len(made) == 1, o.getvalue())
check("doctor --bundle: says nothing was sent", "nothing was sent" in o.getvalue())
with contextlib.redirect_stdout(io.StringIO()):
    rc2 = lq.main(["doctor"])
check("doctor: control - without --bundle no zip is written", rc2 in (0, 1)
      and len([f for f in os.listdir(d) if f.startswith("loadq-report-")]) == 1)

print(f"\n{sum(res)}/{len(res)} passed")
sys.exit(0 if all(res) else 1)
