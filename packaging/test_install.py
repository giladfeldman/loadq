"""Install test in a throwaway profile: install.ps1 from a local release zip, a second install through the
`irm | iex` route (a script block, no file path), the Claude Code hook it wrote run for real in bash, then
uninstall, and the profile compared with its before-snapshot (PATH value and kind, registry keys, settings.json,
shortcuts, files). A planted leftover the uninstaller does not know about must show up in that diff (control).
Every step is watched for console windows. The background task is NOT registered here: Windows would start it at
once, outside this profile, on the real queue; its script is checked in measure/r19_checks.py and the real
registration at the release install.

    python packaging/test_install.py ZIP     (SHA256SUMS.txt beside the zip; prints PASS/FAIL lines, N/M at the end)

This is a temp profile, not a stranger's machine: LOCALAPPDATA, USERPROFILE, APPDATA, CLAUDE_CONFIG_DIR, the
desktop and Start menu folders and the registry root are pointed at throwaway places.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
INSTALL = os.path.join(HERE, "install.ps1")
NO_WINDOW = 0x08000000
res = []
SEEN = set()  # owners of console windows seen during any watched step


def check(name, ok, detail=""):
    res.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name + (f"  [{str(detail)[:400]}]" if detail else ""), flush=True)


# ---- console-window watch (same rule as measure/nowindow_check.py: an unknown owner counts)
u32, k32 = ctypes.windll.user32, ctypes.windll.kernel32
CONSOLE = {"cmd.exe", "conhost.exe", "openconsole.exe", "windowsterminal.exe", "python.exe", "pythonw.exe",
           "powershell.exe", "pwsh.exe", "bash.exe", "sh.exe", "mintty.exe", "loadq.exe", "loadq-gui.exe"}


def owner_exe(h) -> str:
    pid = wt.DWORD()
    u32.GetWindowThreadProcessId(h, ctypes.byref(pid))
    hp = k32.OpenProcess(0x1000, False, pid.value)
    if not hp:
        return ""
    try:
        buf, n = ctypes.create_unicode_buffer(1024), wt.DWORD(1024)
        return os.path.basename(buf.value).lower() if k32.QueryFullProcessImageNameW(hp, 0, buf, ctypes.byref(n)) else ""
    finally:
        k32.CloseHandle(hp)


def visible() -> set:
    seen = set()
    cb_t = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)

    def cb(h, _):
        if u32.IsWindowVisible(h):
            seen.add(h)
        return True
    u32.EnumWindows(cb_t(cb), 0)
    return seen


def run_watched(argv, env, timeout=600, stdin=None):
    """Run a child with no window, polling for new visible console windows until it ends."""
    before, new = visible(), set()
    p = subprocess.Popen(argv, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                         errors="replace", creationflags=NO_WINDOW, stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL)
    if stdin is not None:
        p.stdin.write(stdin)
        p.stdin.close()
    end = time.time() + timeout
    while p.poll() is None and time.time() < end:
        for h in visible() - before:
            exe = owner_exe(h)
            if exe in CONSOLE or not exe:
                new.add(exe or "?")
        time.sleep(0.15)
    if p.poll() is None:
        p.kill()
    out, err = p.communicate()
    SEEN.update(new)
    return p.returncode, out, err, new


def ps(args: list, env, script=None):
    script = script or INSTALL
    return run_watched(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", script] + args, env)


def ps_cmd(code: str, env):
    return run_watched(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", code], env)


TEST_KEY = re.compile(r"HKCU:\\Software\\loadq-setup-test-[0-9a-f]{6}")


def remove_test_key(regroot: str, env) -> None:
    """Delete one throwaway test key, only if its name is exactly a test key's (incident 2026-12-14: a computed
    registry path that lost its last part deleted 78 of the owner's keys). Argv goes straight to PowerShell, no shell."""
    if not TEST_KEY.fullmatch(regroot):
        raise RuntimeError(f"refusing to delete unexpected registry path: {regroot!r}")
    ps_cmd(f"Remove-Item -LiteralPath '{regroot}' -Recurse -Force -ErrorAction SilentlyContinue", env)


def sweep_leftover_test_keys(env) -> None:
    """Remove test keys a crashed earlier run left behind: each name is matched against the full pattern first."""
    ps_cmd("Get-ChildItem -LiteralPath 'HKCU:\\Software' | Where-Object { $_.PSChildName -cmatch "
           "'^loadq-setup-test-[0-9a-f]{6}$' } | ForEach-Object { Remove-Item -LiteralPath $_.PSPath -Recurse -Force }", env)


def reg_snapshot(env, root):
    code = (f"$r='{root}'; $o=@{{}}; if (Test-Path $r) {{ Get-ChildItem -Recurse $r | ForEach-Object {{ $k=$_; "
            "foreach ($n in $k.GetValueNames()) { $o[$k.Name + '|' + $n] = [string]$k.GetValueKind($n) + ':' + "
            "[string]$k.GetValue($n, '', 'DoNotExpandEnvironmentNames') } } }; $o | ConvertTo-Json -Compress")
    rc, out, err, _ = ps_cmd(code, env)
    return json.loads(out) if out.strip() else {}


def files_snapshot(*roots):
    out = {}
    for r in roots:
        for dp, dns, fs in os.walk(r):
            for f in fs:
                p = os.path.join(dp, f)
                out[os.path.relpath(p, r) + "@" + os.path.basename(r)] = os.path.getsize(p)
    return out


def main_real(zip_path: str) -> int:
    zip_path = os.path.abspath(zip_path)
    t = tempfile.mkdtemp(prefix="loadq-setuptest-")
    tag = f"{random.randrange(16 ** 6):06x}"
    prof = {k: os.path.join(t, k) for k in ("local", "user", "roaming", "desktop", "startmenu")}
    for p in prof.values():
        os.makedirs(p)
    cdir = os.path.join(prof["user"], ".claude")
    os.makedirs(cdir)
    foreign = {"model": "x", "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "echo mine"}]}]}}
    with open(os.path.join(cdir, "settings.json"), "w", encoding="utf-8") as fh:
        json.dump(foreign, fh)
    regroot = f"HKCU:\\Software\\loadq-setup-test-{tag}"
    env = dict(os.environ, LOCALAPPDATA=prof["local"], USERPROFILE=prof["user"], APPDATA=prof["roaming"],
               HOME=prof["user"], CLAUDE_CONFIG_DIR=cdir, LOADQ_SETUP_REGROOT=regroot,
               LOADQ_SETUP_DESKTOP=prof["desktop"], LOADQ_SETUP_STARTMENU=prof["startmenu"],
               LOADQ_TASK_NAME=f"loadq-tick-setuptest-{tag}")
    env.pop("LOADQ_HOME", None)
    env.pop("LOADQ_LEASE", None)
    # the user's PATH as Windows keeps it: an expandable value with an unexpanded %USERPROFILE% entry
    ps_cmd(f"New-Item -Force '{regroot}\\Environment' | Out-Null; Set-ItemProperty '{regroot}\\Environment' Path "
           f"'C:\\existing;%USERPROFILE%\\tools' -Type ExpandString", env)
    real_settings = os.path.join(os.path.expanduser("~"), ".claude", "settings.json")
    real_before = open(real_settings, "rb").read() if os.path.exists(real_settings) else None
    reg0 = reg_snapshot(env, regroot)
    files0 = files_snapshot(prof["desktop"], prof["startmenu"], cdir)
    windows = set()
    root = os.path.join(prof["local"], "loadq")
    binp = os.path.join(root, "bin")
    try:
        # 1. install with every choice yes (the background task excepted, see above)
        rc, out, err, w = ps(["-Zip", zip_path, "-AddToPath", "yes", "-StartMenu", "yes", "-Desktop", "yes",
                              "-Hooks", "yes", "-Tick", "no"], env)
        windows |= w
        check("install: exit 0", rc == 0, (out + err)[-600:])
        exe = os.path.join(binp, "loadq.exe")
        v = subprocess.run([exe, "version"], capture_output=True, text=True, env=env, creationflags=NO_WINDOW)
        check("install: bin\\loadq.exe runs", v.returncode == 0 and v.stdout.startswith("loadq "), v.stdout + v.stderr)
        check("install: bin is a link to app-<version>", os.path.isdir(binp)
              and bool(os.stat(binp, follow_symlinks=False).st_file_attributes & 0x400)
              and any(n.startswith("app-") for n in os.listdir(root)))
        reg1 = reg_snapshot(env, regroot)
        pkey = next((k for k in reg1 if k.endswith("Environment|Path")), "")
        pval = reg1.get(pkey, "")
        check("PATH: bin added once, value kept expandable, %USERPROFILE% entry not expanded",
              pval.startswith("ExpandString:") and pval.lower().count(binp.lower()) == 1 and "%USERPROFILE%\\tools" in pval, pval)
        un = {k.split("|")[1]: v for k, v in reg1.items() if "\\Uninstall\\loadq|" in k}
        check("uninstall entry: name, version, uninstall command", un.get("DisplayName", "").endswith("loadq")
              and "-Uninstall" in un.get("UninstallString", "") and un.get("DisplayVersion", "").startswith("String:"), un)
        lnks = [os.path.join(prof[k], "loadq.lnk") for k in ("startmenu", "desktop")]
        check("shortcuts: Start menu and desktop", all(os.path.exists(x) for x in lnks), lnks)
        st = json.load(open(os.path.join(cdir, "settings.json"), encoding="utf-8"))
        mine = [h["command"] for ev in st.get("hooks", {}).values() for e in ev for h in e.get("hooks", []) if "# loadq-hook" in h["command"]]
        check("hooks: two loadq entries, the user's own hook kept", len(mine) == 2
              and st["hooks"]["PreToolUse"][0] == foreign["hooks"]["PreToolUse"][0] and st["model"] == "x", mine)
        check("hooks: they call the stable bin path, not a version folder",
              all("/loadq/bin/loadq.exe" in c.replace("\\", "/") and "app-" not in c for c in mine), mine[:1])
        baks = [f for f in os.listdir(cdir) if ".bak-" in f]
        check("hooks: settings.json backed up first", len(baks) == 1, baks)
        j = json.load(open(os.path.join(root, "install.json"), encoding="utf-8"))
        kinds = sorted(i["kind"] for i in j["items"])
        check("journal: every write recorded, each done", kinds == sorted(["apps", "path", "shortcut-startmenu",
              "shortcut-desktop", "hooks", "uninstall-entry"]) and all(i["state"] == "done" for i in j["items"])
              and len(next(i for i in j["items"] if i["kind"] == "apps")["dirs"]) == 1, j["items"])
        check("setup.ps1 kept for uninstall", os.path.exists(os.path.join(root, "setup.ps1")))
        import zipfile
        with zipfile.ZipFile(zip_path) as z:
            inzip = z.read("loadq/setup.ps1") if "loadq/setup.ps1" in z.namelist() else None
        check("setup.ps1 is the copy inside the checked zip", inzip is not None
              and open(os.path.join(root, "setup.ps1"), "rb").read() == inzip)

        # 2. the hook as Claude Code runs it: bash, the tool call on stdin, the real loadq.exe behind it
        pre = next(c for c in mine if "pre-tool" in c)
        bash = shutil.which("bash")
        call = json.dumps({"tool_name": "Bash", "tool_input": {"command": "python -m pytest -q"}, "cwd": t})
        rc, out, err, w = run_watched([bash, "-c", pre], env, timeout=60, stdin=call)
        windows |= w
        check("hook run: the installed hook runs loadq.exe and exits 0", rc == 0 and "No such file" not in err, f"{rc} {err[:300]}")

        # 3. a second install through the irm | iex route: a script block, no file path; nothing duplicated
        code = (f"& ([scriptblock]::Create((Get-Content -Raw '{INSTALL}'))) -Zip '{zip_path}' -AddToPath yes "
                f"-StartMenu yes -Desktop yes -Hooks yes -Tick no")
        rc, out, err, w = ps_cmd(code, env)
        windows |= w
        check("reinstall (script-block route): exit 0", rc == 0, (out + err)[-600:])
        reg2 = reg_snapshot(env, regroot)
        check("reinstall: PATH still has bin once", reg2.get(pkey, "").lower().count(binp.lower()) == 1)
        st2 = json.load(open(os.path.join(cdir, "settings.json"), encoding="utf-8"))
        n2 = sum(1 for ev in st2["hooks"].values() for e in ev for h in e["hooks"] if "# loadq-hook" in h["command"])
        check("reinstall: still two loadq hook entries", n2 == 2, n2)
        j2 = json.load(open(os.path.join(root, "install.json"), encoding="utf-8"))
        check("reinstall: the journal has the same items", sorted(i["kind"] for i in j2["items"]) == kinds)

        # 4. uninstall: back to the before-snapshot exactly (queue data may stay; it is the user's)
        rc, out, err, w = ps(["-Uninstall"], env, script=os.path.join(root, "setup.ps1"))
        windows |= w
        check("uninstall: exit 0", rc == 0, (out + err)[-600:])
        check("uninstall: registry back to the before-snapshot (PATH value and kind included)",
              reg_snapshot(env, regroot) == reg0, {k: v for k, v in reg_snapshot(env, regroot).items() if reg0.get(k) != v})
        st3 = json.load(open(os.path.join(cdir, "settings.json"), encoding="utf-8"))
        check("uninstall: settings.json back to the user's own", st3 == foreign, st3)
        files3 = files_snapshot(prof["desktop"], prof["startmenu"], cdir)
        extra = {k for k in files3 if k not in files0 and ".bak-" not in k}
        check("uninstall: no shortcut or file left in the desktop, Start menu or Claude folder", not extra, extra)
        left = sorted(os.listdir(root)) if os.path.isdir(root) else []
        check("uninstall: no program left (bin, app-*, setup.ps1, install.json)",
              not [n for n in left if n in ("bin", "setup.ps1", "install.json") or n.startswith("app-")], left)

        # 5. control: a leftover the uninstaller does not know about must show up in the same diff
        ps(["-Zip", zip_path, "-AddToPath", "yes", "-StartMenu", "yes", "-Desktop", "no", "-Hooks", "no", "-Tick", "no"], env)
        open(os.path.join(prof["startmenu"], "loadq-planted.lnk"), "w").close()
        ps(["-Uninstall"], env, script=os.path.join(root, "setup.ps1"))
        files5 = files_snapshot(prof["desktop"], prof["startmenu"], cdir)
        check("control: a planted leftover is caught by the diff",
              {k for k in files5 if k not in files0 and ".bak-" not in k} == {"loadq-planted.lnk@startmenu"})

        # 6. -RemoveData takes the data folder too
        ps(["-Zip", zip_path, "-AddToPath", "no", "-StartMenu", "no", "-Desktop", "no", "-Hooks", "no", "-Tick", "no"], env)
        ps(["-Uninstall", "-RemoveData"], env, script=os.path.join(root, "setup.ps1"))
        check("uninstall -RemoveData: the loadq folder is gone", not os.path.exists(root), os.listdir(root) if os.path.exists(root) else "")

        # 7. a wrong checksum installs nothing
        rc, out, err, w = ps(["-Zip", zip_path, "-Sha256", "0" * 64, "-Yes"], env)
        check("bad checksum: refused, nothing installed", rc != 0 and "mismatch" in (out + err) and not os.path.exists(binp),
              (out + err)[-300:])

        check("no console window opened during any step", not SEEN, SEEN)
        after = open(real_settings, "rb").read() if os.path.exists(real_settings) else None
        check("this machine's real settings.json was never touched", after == real_before)
    finally:
        remove_test_key(regroot, env)
        ps_cmd(f"Unregister-ScheduledTask -TaskName '{env['LOADQ_TASK_NAME']}' -Confirm:$false -ErrorAction SilentlyContinue", env)
        shutil.rmtree(t, ignore_errors=True)
    print(f"\n{sum(res)}/{len(res)} passed")
    return 0 if all(res) else 1


# ---------------------------------------------------------------------------------------------------- stub mode
# The installer's own bookkeeping, without a release build: a stand-in loadq.exe (C#, compiled with the csc.exe that
# ships with Windows' .NET Framework) answers `version`, fakes `setup hooks|tick [--show|--remove]` by writing and
# deleting a marker file in the folder / under the task name it was given, writes a line on stderr on every call
# (unless LOADQ_STUB_QUIET), fails the steps named in LOADQ_STUB_FAIL, and `hold N` keeps it running N seconds.
STUB_CS = r"""
using System; using System.IO; using System.Threading;
class P { static int Main(string[] a) {
  string dir = AppDomain.CurrentDomain.BaseDirectory;
  string cdir = Environment.GetEnvironmentVariable("CLAUDE_CONFIG_DIR") ?? "";
  string task = Environment.GetEnvironmentVariable("LOADQ_TASK_NAME") ?? "";
  string log = Environment.GetEnvironmentVariable("LOADQ_STUB_LOG");
  string line = string.Join(" ", a);
  if (log != null) File.AppendAllText(log, line + "|cdir=" + cdir + "|task=" + task + "\n");
  if (Environment.GetEnvironmentVariable("LOADQ_STUB_QUIET") == null) Console.Error.WriteLine("stub: a line on stderr");
  if (a.Length > 0 && a[0] == "version") { Console.WriteLine("loadq " + File.ReadAllText(Path.Combine(dir, "stub-version.txt")).Trim()); return 0; }
  if (a.Length > 1 && a[0] == "hold") { Thread.Sleep(int.Parse(a[1]) * 1000); return 0; }
  string key = string.Join("-", a).Replace("--", "");
  string fail = "," + (Environment.GetEnvironmentVariable("LOADQ_STUB_FAIL") ?? "") + ",";
  if (fail.Contains("," + key + ",")) { Console.Error.WriteLine("stub: failing " + key); return 3; }
  if (a.Length > 1 && a[0] == "setup") {
    string mark = a[1] == "hooks" ? Path.Combine(cdir, "stub-hooks.txt")
      : Path.Combine(Environment.GetEnvironmentVariable("LOCALAPPDATA"), "stub-task-" + task + ".txt");
    if (Array.IndexOf(a, "--show") >= 0) { Console.WriteLine("(the two hook entries)"); return 0; }
    if (Array.IndexOf(a, "--remove") >= 0) { if (File.Exists(mark)) File.Delete(mark); Console.WriteLine("removed " + mark); return 0; }
    File.WriteAllText(mark, dir); Console.WriteLine("wrote " + mark); return 0;
  }
  Console.WriteLine("stub: " + line); return 0;
} }
"""
ZIP_MARK = b"\r\n# (this copy came from inside the release zip)\r\n"
CSC = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Microsoft.NET", "Framework64", "v4.0.30319", "csc.exe")


def build_stub(work: str) -> str:
    cs, exe = os.path.join(work, "stub.cs"), os.path.join(work, "stub.exe")
    with open(cs, "w", encoding="utf-8") as fh:
        fh.write(STUB_CS)
    r = subprocess.run([CSC, "/nologo", "/target:exe", "/out:" + exe, cs], capture_output=True, text=True,
                       creationflags=NO_WINDOW, stdin=subprocess.DEVNULL)
    if r.returncode != 0:
        sys.exit("stub: csc failed: " + r.stdout[-800:])
    return exe


def stub_zip(work: str, stub: str, ver: str, setup=True, name=None) -> str:
    """loadq-<ver>-windows-x64.zip with loadq/{loadq.exe, loadq-gui.exe, setup.ps1, data.txt} and its SHA256SUMS.txt,
    in a folder of its own."""
    import hashlib
    import zipfile
    d = os.path.join(work, name or ("rel-" + ver))
    os.makedirs(d, exist_ok=True)
    zp = os.path.join(d, f"loadq-{ver}-windows-x64.zip")
    with zipfile.ZipFile(zp, "w") as z:
        z.write(stub, "loadq/loadq.exe")
        z.write(stub, "loadq/loadq-gui.exe")
        z.writestr("loadq/stub-version.txt", ver)
        z.writestr("loadq/data.txt", "part of the program")
        if setup:
            z.writestr("loadq/setup.ps1", open(INSTALL, "rb").read() + ZIP_MARK)
    with open(os.path.join(d, "SHA256SUMS.txt"), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(hashlib.sha256(open(zp, "rb").read()).hexdigest() + "  " + os.path.basename(zp) + "\n")
    return zp


class Profile:
    """A throwaway profile: folders, a registry root, env pointing every installer write at them."""

    def __init__(self, work: str, name: str, path_value=None, path_kind="ExpandString"):
        self.t = os.path.join(work, name)
        tag = f"{random.randrange(16 ** 6):06x}"
        self.p = {k: os.path.join(self.t, k) for k in ("local", "user", "roaming", "desktop", "startmenu")}
        for v in self.p.values():
            os.makedirs(v)
        self.cdir = os.path.join(self.p["user"], ".claude")
        os.makedirs(self.cdir)
        self.regroot = f"HKCU:\\Software\\loadq-setup-test-{tag}"
        self.env = dict(os.environ, LOCALAPPDATA=self.p["local"], USERPROFILE=self.p["user"], APPDATA=self.p["roaming"],
                        HOME=self.p["user"], CLAUDE_CONFIG_DIR=self.cdir, LOADQ_SETUP_REGROOT=self.regroot,
                        LOADQ_SETUP_DESKTOP=self.p["desktop"], LOADQ_SETUP_STARTMENU=self.p["startmenu"],
                        LOADQ_TASK_NAME=f"loadq-tick-setuptest-{tag}", LOADQ_STUB_LOG=os.path.join(self.t, "stub.log"),
                        LOADQ_STUB_QUIET="1")
        for k in ("LOADQ_HOME", "LOADQ_LEASE", "LOADQ_STUB_FAIL"):
            self.env.pop(k, None)
        code = f"New-Item -Force '{self.regroot}\\Environment' | Out-Null"
        if path_value is not None:
            code += f"; Set-ItemProperty '{self.regroot}\\Environment' Path '{path_value}' -Type {path_kind}"
        ps_cmd(code, self.env)
        self.root = os.path.join(self.p["local"], "loadq")
        self.bin = os.path.join(self.root, "bin")
        self.setup = os.path.join(self.root, "setup.ps1")

    def _env(self, env):
        e = dict(self.env)
        for k, v in env.items():  # None takes a variable away
            e.pop(k, None) if v is None else e.__setitem__(k, v)
        return e

    def install(self, zp, *extra, **env):
        args = ["-Zip", zp, "-AddToPath", "no", "-StartMenu", "no", "-Desktop", "no", "-Hooks", "no", "-Tick", "no"]
        for i in range(0, len(extra), 2):  # override a choice: ("-Hooks", "yes")
            args[args.index(extra[i]) + 1] = extra[i + 1]
        return ps(args, self._env(env))

    def uninstall(self, **env):
        return ps(["-Uninstall"], self._env(env), script=self.setup if os.path.exists(self.setup) else INSTALL)

    def journal(self):
        p = os.path.join(self.root, "install.json")
        return json.load(open(p, encoding="utf-8-sig")) if os.path.exists(p) else None

    def kinds(self):
        j = self.journal()
        return sorted(i["kind"] for i in j["items"]) if j else None

    def reg(self):
        return reg_snapshot(self.env, self.regroot)

    def path_value(self):
        return next((v for k, v in self.reg().items() if k.endswith("Environment|Path")), None)

    def log(self):
        p = self.env["LOADQ_STUB_LOG"]
        return open(p, encoding="utf-8").read().splitlines() if os.path.exists(p) else []

    def task_mark(self, task):
        return os.path.join(self.p["local"], f"stub-task-{task}.txt")

    def close(self):
        remove_test_key(self.regroot, self.env)


def out_of(r):
    return (r[1] + r[2])[-500:]


def main_stub() -> int:
    work = tempfile.mkdtemp(prefix="loadq-setupstub-")
    stub = build_stub(work)
    z1 = stub_zip(work, stub, "1.0.0")
    windows, profs = set(), []

    def prof(name, **kw):
        p = Profile(work, name, **kw)
        profs.append(p)
        return p
    try:
        # 1 (item 4). a loadq.exe that writes to stderr does not stop setup under Windows PowerShell 5.1
        a = prof("stderr", path_value="C:\\existing;%USERPROFILE%\\tools")
        r = a.install(z1, "-Hooks", "yes", "-Tick", "yes", LOADQ_STUB_QUIET=None)
        windows |= r[3]
        check("stderr: install succeeds when loadq.exe writes to stderr", r[0] == 0 and os.path.exists(os.path.join(a.cdir, "stub-hooks.txt")), out_of(r))
        r = a.uninstall(LOADQ_STUB_QUIET=None)
        check("stderr: uninstall succeeds when loadq.exe writes to stderr", r[0] == 0 and a.journal() is None, out_of(r))

        # 2 (item 1). the uninstaller kept is the one inside the checked zip; a zip without it installs nothing
        b = prof("nosetup")
        zn = stub_zip(work, stub, "1.0.0", setup=False, name="rel-nosetup")
        r = b.install(zn)
        check("setup.ps1: a zip without loadq/setup.ps1 is refused, nothing installed",
              r[0] != 0 and not os.path.exists(b.bin), out_of(r))
        r = b.install(z1)
        check("setup.ps1: kept from inside the zip", r[0] == 0 and open(b.setup, "rb").read().endswith(ZIP_MARK), out_of(r))
        b.uninstall()
        sys.path.insert(0, HERE)
        try:
            import build_release
            rel = os.path.join(work, "assets")
            os.makedirs(rel)
            fz = os.path.join(rel, "loadq-9.9.9-windows-x64.zip")
            open(fz, "wb").write(b"zip bytes")
            sums = build_release.release_assets(rel, fz, "v9.9.9", INSTALL)
            lines = open(os.path.join(rel, "SHA256SUMS.txt"), encoding="utf-8").read().splitlines()
            import hashlib
            inst = open(os.path.join(rel, "install.ps1"), "rb").read()
            ok = (len(lines) == 2 and f"{hashlib.sha256(inst).hexdigest()}  install.ps1" in lines
                  and f"{hashlib.sha256(b'zip bytes').hexdigest()}  loadq-9.9.9-windows-x64.zip" in lines
                  and b"$Tag = 'v9.9.9'" in inst and b"__LOADQ_TAG__" not in inst and sums["install.ps1"] in lines[1])
            check("build: SHA256SUMS.txt has the zip and the published install.ps1 (tag set), hashed as written", ok, lines)
        except (AttributeError, ImportError, SystemExit) as e:
            check("build: SHA256SUMS.txt has the zip and the published install.ps1 (tag set), hashed as written", False, repr(e))

        # 3 (item 2). a failed undo keeps its journal item, the journal, setup.ps1 and the program; a retry finishes
        c = prof("partial")
        c.install(z1, "-Hooks", "yes", "-Tick", "yes")
        r = c.uninstall(LOADQ_STUB_FAIL="setup-hooks-remove")
        check("uninstall, hooks removal fails: non-zero exit, says what is left", r[0] != 0 and "Still in place" in r[1], out_of(r))
        check("uninstall, hooks removal fails: journal keeps hooks (tick, done, is dropped)", c.kinds() is not None
              and "hooks" in c.kinds() and "tick" not in c.kinds(), c.kinds())
        check("uninstall, hooks removal fails: setup.ps1 and bin\\loadq.exe kept for the retry",
              os.path.exists(c.setup) and os.path.exists(os.path.join(c.bin, "loadq.exe")))
        r = c.uninstall()
        check("uninstall retry: finishes, hooks gone, journal gone", r[0] == 0 and c.journal() is None
              and not os.path.exists(os.path.join(c.cdir, "stub-hooks.txt")), out_of(r))
        # loadq.exe missing: the hooks cannot be removed, so they stay recorded
        c2 = prof("noexe")
        c2.install(z1, "-Hooks", "yes")
        app = os.path.realpath(c2.bin)
        os.rename(os.path.join(app, "loadq.exe"), os.path.join(app, "loadq.exe.off"))
        r = c2.uninstall()
        check("uninstall, loadq.exe missing: non-zero exit, hooks kept in the journal", r[0] != 0 and "hooks" in (c2.kinds() or []), out_of(r))
        if os.path.exists(os.path.join(app, "loadq.exe.off")):
            os.rename(os.path.join(app, "loadq.exe.off"), os.path.join(app, "loadq.exe"))
        r = c2.uninstall()
        check("uninstall, loadq.exe back: finishes", r[0] == 0 and c2.journal() is None
              and not os.path.exists(os.path.join(c2.cdir, "stub-hooks.txt")), out_of(r))

        # 4 (item 3). an update keeps writing to the hooks folder and task recorded at install
        d = prof("targets")
        t1 = d.env["LOADQ_TASK_NAME"]
        d.install(z1, "-Hooks", "yes", "-Tick", "yes")
        other = os.path.join(d.p["user"], "other-claude")
        os.makedirs(other)
        n0 = len(d.log())
        r = d.install(z1, "-Hooks", "yes", "-Tick", "yes", CLAUDE_CONFIG_DIR=other, LOADQ_TASK_NAME=t1 + "-new")
        new = [l for l in d.log()[n0:] if l.startswith("setup ")]
        check("update: hooks re-pointed in the recorded folder, none written to today's CLAUDE_CONFIG_DIR",
              r[0] == 0 and any(l.startswith("setup hooks|") and f"cdir={d.cdir}|" in l for l in new)
              and not os.path.exists(os.path.join(other, "stub-hooks.txt")), new)
        check("update: the recorded task re-pointed, no second task", any(l.startswith("setup tick|") and l.endswith(f"task={t1}") for l in new)
              and not os.path.exists(d.task_mark(t1 + "-new")), new)
        r = d.uninstall(CLAUDE_CONFIG_DIR=other, LOADQ_TASK_NAME=t1 + "-new")
        check("update then uninstall: hooks and task removed where they are",
              r[0] == 0 and not os.path.exists(os.path.join(d.cdir, "stub-hooks.txt")) and not os.path.exists(d.task_mark(t1)), out_of(r))

        # 5 (item 5). program folders: a running loadq never leaves bin on a half-deleted folder; only ours removed
        e = prof("apps")
        e.install(z1)
        os.makedirs(os.path.join(e.root, "app-foreign"))
        open(os.path.join(e.root, "app-foreign", "keep.txt"), "w").close()
        old_app = os.path.realpath(e.bin)
        held = subprocess.Popen([os.path.join(e.bin, "loadq.exe"), "hold", "40"], env=e.env, creationflags=NO_WINDOW,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(1)
        r = e.install(z1)  # the same version again while a runner uses it
        check("same version again while a runner holds it: succeeds", r[0] == 0, out_of(r))
        check("same version again: bin works and is whole", os.path.exists(os.path.join(e.bin, "data.txt"))
              and subprocess.run([os.path.join(e.bin, "loadq.exe"), "version"], env=e.env, capture_output=True,
                                 creationflags=NO_WINDOW).returncode == 0)
        check("same version again: the folder in use is untouched", os.path.exists(os.path.join(old_app, "data.txt"))
              and os.path.exists(os.path.join(old_app, "setup.ps1")), sorted(os.listdir(old_app)) if os.path.exists(old_app) else "gone")
        held.kill()
        held.wait()
        time.sleep(0.5)
        r = e.install(z1)
        apps = [n for n in os.listdir(e.root) if n.startswith(("app-", "trash-"))]
        check("next run: the folder no longer in use is removed, the foreign app-* folder is not",
              r[0] == 0 and not os.path.exists(old_app) and "app-foreign" in apps and len(apps) == 2, apps)
        e.uninstall()
        check("uninstall: the foreign app-* folder is left alone", os.path.exists(os.path.join(e.root, "app-foreign", "keep.txt")))
        f = prof("foreignbin")
        os.makedirs(f.root)
        tgt = os.path.join(f.t, "someone-elses")
        os.makedirs(tgt)
        open(os.path.join(tgt, "keep.txt"), "w").close()
        subprocess.run(["cmd", "/c", "mklink", "/J", f.bin, tgt], capture_output=True, creationflags=NO_WINDOW)
        r = f.install(z1)
        check("a bin link this setup did not make: refused, left as it was", r[0] != 0 and os.path.realpath(f.bin) == os.path.realpath(tgt)
              and os.path.exists(os.path.join(tgt, "keep.txt")), out_of(r))

        # 6 (item 6). PATH round-trips: value existence, kind, and every other entry's text
        g = prof("nopath")
        reg0 = g.reg()
        g.install(z1, "-AddToPath", "yes")
        added = g.path_value()
        g.uninstall()
        check("PATH absent before: added, then the value is deleted again", added is not None and g.reg() == reg0,
              {"added": added, "after": g.path_value()})
        h = prof("regsz", path_value="C:\\a;;C:\\b;", path_kind="String")
        h.install(z1, "-AddToPath", "yes")
        mid = h.path_value()
        h.uninstall()
        check("PATH REG_SZ with empty entries: kept String while installed, back byte for byte",
              mid == "String:C:\\a;;C:\\b;" + h.bin and h.path_value() == "String:C:\\a;;C:\\b;", [mid, h.path_value()])
        k = prof("later", path_value="C:\\x;;C:\\y")
        k.install(z1, "-AddToPath", "yes")
        cur = k.path_value().split(":", 1)[1]
        ps_cmd(f"Set-ItemProperty '{k.regroot}\\Environment' Path '{cur};C:\\later' -Type ExpandString", k.env)
        k.uninstall()
        check("PATH edited after install: only our entry goes, the others keep their text",
              k.path_value() == "ExpandString:C:\\x;;C:\\y;C:\\later", k.path_value())

        # 7 (item 7). what was there before is not ours: not overwritten, not removed
        m = prof("ownership")
        ukey = f"{m.regroot}\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\loadq"
        ps_cmd(f"New-Item -Force '{ukey}' | Out-Null; Set-ItemProperty '{ukey}' DisplayName 'someone else'", m.env)
        sm = os.path.join(m.t, "newmenu", "Programs")
        r = m.install(z1, "-StartMenu", "yes", LOADQ_SETUP_STARTMENU=sm)
        un = {kk.split("|")[1]: v for kk, v in m.reg().items() if "\\Uninstall\\loadq|" in kk}
        check("an existing Apps entry named loadq is not overwritten", r[0] == 0 and un == {"DisplayName": "String:someone else"}, un)
        m.uninstall(LOADQ_SETUP_STARTMENU=sm)
        un = {kk.split("|")[1]: v for kk, v in m.reg().items() if "\\Uninstall\\loadq|" in kk}
        check("... nor removed by uninstall", un == {"DisplayName": "String:someone else"}, un)
        check("shortcut folders setup created (two levels) are removed again, the one that was there stays",
              not os.path.exists(os.path.join(m.t, "newmenu")) and os.path.isdir(m.t), os.listdir(m.t))
        # control for the line above: a shortcut folder that existed before stays after uninstall
        n = prof("menuexists")
        n.install(z1, "-StartMenu", "yes")
        n.uninstall()
        check("a shortcut folder that existed before is kept", os.path.isdir(n.p["startmenu"]))

        # 8 (review 2026-12-14). program folders the journal does not record (an earlier setup, a lost `apps` item)
        # are adopted and removed once unused; folders of any other name under the loadq folder are never touched.
        def drop_apps_item(p):
            jp = os.path.join(p.root, "install.json")
            jj = json.load(open(jp, encoding="utf-8-sig"))
            jj["items"] = [i for i in jj["items"] if i.get("kind") != "apps"]
            with open(jp, "w", encoding="utf-8") as fh:
                json.dump(jj, fh)
        q = prof("legacyapps")
        q.install(z1)
        first = [i for i in q.journal()["items"] if i.get("kind") == "apps"]
        check("first install: its own program folder is recorded once (not adopted as an earlier one)",
              len(first) == 1 and len(first[0]["dirs"]) == 1, first)
        drop_apps_item(q)
        for nm in ("app-0.9.0", "trash-app-0.8.0"):
            os.makedirs(os.path.join(q.root, nm, "sub"))
            open(os.path.join(q.root, nm, "sub", "f.txt"), "w").close()
        os.makedirs(os.path.join(q.root, "keep-me"))
        os.makedirs(os.path.join(q.root, "application-notes"))
        r = q.install(z1)
        left = sorted(x for x in os.listdir(q.root) if x.startswith(("app-", "trash-")))
        check("reinstall with no `apps` record: earlier app-* and trash-app-* folders removed, only the new one left",
              r[0] == 0 and len(left) == 1 and left[0].startswith("app-1.0.0-"), [left, out_of(r)])
        check("... folders of other names are not touched (control)",
              os.path.isdir(os.path.join(q.root, "keep-me")) and os.path.isdir(os.path.join(q.root, "application-notes")))
        drop_apps_item(q)
        os.makedirs(os.path.join(q.root, "app-0.9.1"))
        r = q.uninstall()
        left = sorted(x for x in os.listdir(q.root) if x.startswith(("app-", "trash-"))) if os.path.isdir(q.root) else []
        check("uninstall with no `apps` record: no app-* folder left", r[0] == 0 and left == [], [left, out_of(r)])
        check("... and the folders of other names stay (control)", os.path.isdir(os.path.join(q.root, "keep-me")))

        # 9 (d-b33d96). a damaged journal never points the recursive delete anywhere but an app-* folder under loadq's
        # own folder: empty, '..', a path with '..' and a rooted path are each skipped, and their targets survive.
        dmg = prof("damaged")
        dmg.install(z1)
        sentinel = os.path.join(dmg.t, "sentinel")
        os.makedirs(os.path.join(sentinel, "inner"))
        open(os.path.join(sentinel, "inner", "keep.txt"), "w").close()
        jp = os.path.join(dmg.root, "install.json")
        jj = json.load(open(jp, encoding="utf-8-sig"))
        for it in jj["items"]:
            if it.get("kind") == "apps":
                it["dirs"] = it["dirs"] + ["", "..", "..\\..\\sentinel", "app-1\\..\\..\\..\\sentinel", sentinel,
                                           "app-..", "trash-app-x/../../../sentinel"]
        with open(jp, "w", encoding="utf-8") as fh:
            json.dump(jj, fh)
        r = dmg.install(z1)
        check("damaged journal: setup still finishes, says it skipped the bad names",
              r[0] == 0 and "unexpected recorded folder name" in (r[1] + r[2]), out_of(r))
        check("damaged journal: the folder those names point at is untouched, and loadq's own folder is still there",
              os.path.isfile(os.path.join(sentinel, "inner", "keep.txt")) and os.path.isdir(dmg.root)
              and os.path.isdir(dmg.t))
        r = dmg.uninstall()
        check("damaged journal: uninstall also leaves it untouched",
              os.path.isfile(os.path.join(sentinel, "inner", "keep.txt")), out_of(r))

        check("no console window opened during any step", not SEEN, SEEN)
    finally:
        for p in profs:
            p.close()
        shutil.rmtree(work, ignore_errors=True)
    print(f"\n{sum(res)}/{len(res)} passed")
    return 0 if all(res) else 1


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Install tests in a throwaway profile")
    ap.add_argument("zip", nargs="?", help="a release zip (SHA256SUMS.txt beside it): the end-to-end run with the real loadq.exe")
    ap.add_argument("--stub", action="store_true", help="the installer's bookkeeping with a stand-in loadq.exe (no release build needed)")
    ap.add_argument("--installer", default=INSTALL, help="test this install.ps1 instead (e.g. an older copy, as a control)")
    a = ap.parse_args()
    INSTALL = os.path.abspath(a.installer)
    if not a.stub and not a.zip:
        ap.error("give a release zip, or --stub")
    sweep_leftover_test_keys(dict(os.environ))
    sys.exit(main_stub() if a.stub else main_real(a.zip))
