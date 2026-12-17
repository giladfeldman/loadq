"""d-16bce1: a queued (detached) run must not open a visible terminal window.

Counts new visible top-level windows while a queued `cmd.exe /c ping` runs. Control: the same command
started by a detached process WITHOUT CREATE_NO_WINDOW (the old behaviour) must open one, so a zero
on the real check is a real zero, not a broken window count. The control briefly shows one window.
Isolated queue (LOADQ_HOME in a temp folder), so it neither waits on nor disturbs the real queue.
"""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__))); import scratch  # d-3914e5
import ctypes
import ctypes.wintypes as wt
import os
import subprocess
import sys
import time

here = os.path.dirname(os.path.abspath(__file__))
# the file under test is the argument (release QA 2026-11-27: the argument was ignored and the launcher, i.e. the
# INSTALLED copy, was always the one checked); with no argument the launcher is checked, as before
LQ = os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else os.path.join(os.path.dirname(here), "loadq.py")
env = dict(os.environ, LOADQ_HOME=scratch.mkdtemp(prefix="loadq-nowin-"))
env.pop("LOADQ_LEASE", None)
u32 = ctypes.windll.user32


# Only a window owned by a console or shell program counts (release QA 2026-11-27: a VPN dashboard that opened
# during the run failed the check). Other new windows are listed as "ignored", never dropped silently.
CONSOLE_EXES = {"cmd.exe", "conhost.exe", "openconsole.exe", "windowsterminal.exe", "python.exe", "pythonw.exe",
                "py.exe", "powershell.exe", "pwsh.exe", "bash.exe", "sh.exe", "mintty.exe", "ping.exe"}
k32 = ctypes.windll.kernel32


def owner_exe(h) -> str:
    pid = wt.DWORD()
    u32.GetWindowThreadProcessId(h, ctypes.byref(pid))
    hp = k32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not hp:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        n = wt.DWORD(1024)
        return os.path.basename(buf.value).lower() if k32.QueryFullProcessImageNameW(hp, 0, buf, ctypes.byref(n)) else ""
    finally:
        k32.CloseHandle(hp)


def visible_windows() -> set:
    seen = set()
    cb_t = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)

    def cb(h, _):
        if u32.IsWindowVisible(h):
            n = u32.GetWindowTextLengthW(h)
            buf = ctypes.create_unicode_buffer(n + 1)
            u32.GetWindowTextW(h, buf, n + 1)
            seen.add((h, buf.value))
        return True
    u32.EnumWindows(cb_t(cb), 0)
    return seen


def watch(proc, cap: float, before: set) -> set:
    """New console-program windows while `proc` runs (title + owner), at most `cap` s; foreign ones are printed,
    not counted. Watched until the process ends, never for a fixed time: on a saturated machine (2026-11-30, second
    final pass) the control's detached python started after a 7 s watch had ended and its window was missed, and a
    queued run that started late would have passed "no window" without being watched at all."""
    new, ignored = set(), set()
    end = time.time() + cap
    while time.time() < end and proc.poll() is None:
        for h, t in visible_windows() - before:
            exe = owner_exe(h)
            # an owner we cannot read counts: an unknown is never assumed harmless
            (new if (exe in CONSOLE_EXES or not exe) else ignored).add((t, exe))
        before = before | {(h, t) for h, t in visible_windows()}
        time.sleep(0.2)
    if ignored:
        print("  ignored (not a console program): " + str(sorted(ignored)))
    return new


fails = 0
def check(name, ok, detail=""):
    global fails
    fails += not ok
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail else ""))


CMD = ["cmd.exe", "/c", "ping -n 5 127.0.0.1 >nul"]
# seconds the control waits before starting its child; 0 normally. A value past the old 7 s watch reproduces the
# slow start of a saturated machine (the self-check of this script's own timing).
CONTROL_DELAY = float(os.environ.get("NOWIN_CONTROL_DELAY", "0"))

before = visible_windows()
r = subprocess.run([sys.executable, LQ, "submit", "--group", "nowin", "--", *CMD], env=env,
                   capture_output=True, text=True, timeout=60)
tid = r.stdout.split()[0] if r.stdout.split() else ""
w = subprocess.Popen([sys.executable, LQ, "wait", "--timeout", "120", tid], env=env, stdout=subprocess.PIPE,
                     stderr=subprocess.PIPE, text=True, creationflags=0x08000000)
new = watch(w, 150, before)  # until the run has finished, so the whole run was watched
w_out = w.communicate(timeout=30)[0] if w.poll() is not None else (w.kill() or "")
check("queued run finished", w.returncode == 0, f"rc {w.returncode} {w_out[-120:]!r}")
check("queued run opened no visible window", not new, f"new: {sorted(new)}")

# control: detached parent, child started without CREATE_NO_WINDOW
before = visible_windows()
body = f"import subprocess;subprocess.Popen({CMD!r}).wait()"
ctl = subprocess.Popen([sys.executable, "-c", f"import time;time.sleep({CONTROL_DELAY});" + body],
                       creationflags=0x00000008, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL)  # DETACHED_PROCESS
new = watch(ctl, 120, before)  # until the control's child has run and ended
# the control must see a window of a KNOWN console program: an unreadable owner could be any app's window (consult
# round 7), so it counts against the real check but never proves the control
known = {(t, e) for t, e in new if e in CONSOLE_EXES}
check("control: old behaviour (no flag) does open a console-program window", bool(known),
      f"known: {sorted(known)}, unreadable owner: {sorted(x for x in new if x not in known)}")

print("ALL PASS" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
