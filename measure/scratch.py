"""Scratch folders for the check suites (d-3914e5): every suite made a LOADQ_HOME with tempfile.mkdtemp and
never removed it (1,795 loadq-* folders and 39 unnamed ones in %TEMP% by 2026-11-27). A folder made here is
removed when the suite exits with code 0 and kept, its path printed on stderr, when it fails or crashes, so a
failure can still be inspected, unless the caller set LOADQ_SCRATCH_DISCARD=1 because it reports the failure itself
(the install gate). Messages go to stderr: callers read a suite's last stdout line as its count.

    import scratch; d = scratch.mkdtemp("loadq-r7-")
"""
import atexit
import gc
import os
import shutil
import sqlite3
import sys
import tempfile

# A check never depends on the owner really presenting: a suite run on its own (not through the self-test, whose
# suite_env pins this too) was held by a real full-screen app and hung (r8, 2026-12-14). r12 tests presenting and
# sets its own value after this import.
os.environ["LOADQ_PRESENT_SIM"] = "off"

_dirs: list[str] = []
_state: dict = {}


def mkdtemp(prefix: str = "loadq-chk-") -> str:
    d = tempfile.mkdtemp(prefix=prefix)
    _dirs.append(d)
    return d


# A check never reads or writes the Claude Code settings of whoever runs it. loadq finds them through
# CLAUDE_CONFIG_DIR first, so a suite that only faked USERPROFILE/HOME still reached the real folder: r8's
# `doctor --fix` rewrote a runner's settings.json when it held an older loadq hook, and r20 failed on a machine with
# CLAUDE_CONFIG_DIR set (2026-12-17). Every suite starts on an empty throwaway folder; a suite that tests settings
# handling sets its own after this import.
_claude = mkdtemp("loadq-claude-")
os.environ["CLAUDE_CONFIG_DIR"] = _claude
_real_exit = sys.exit


def _exit(code=0):
    _state["code"] = code
    _real_exit(code)


sys.exit = _exit
_real_hook = sys.excepthook


def _hook(*a):
    # a crash after an earlier exit(0) that the suite caught (an argparse --help inside it) is still a crash:
    # it must keep the folders, not delete them as "passed" (consult round 7)
    _state["crashed"] = True
    _real_hook(*a)


sys.excepthook = _hook


def _end():
    # no sys.exit at all, or an uncaught exception after one, is a crash: it keeps the folders
    passed = "code" in _state and _state["code"] in (0, None) and not _state.get("crashed")
    # LOADQ_SCRATCH_DISCARD=1: the caller reports the failure itself and needs no folder (the install gate,
    # whose refused candidates fail on purpose in install_checks: each run kept 8 folders, 2026-11-27)
    if not passed and os.environ.get("LOADQ_SCRATCH_DISCARD") != "1":
        for d in _dirs:
            print(f"(scratch folder kept for inspection: {d})", file=sys.stderr)
        return
    # Windows cannot delete a database a connection still holds open; the suite is over, so close them
    for o in gc.get_objects():
        if isinstance(o, sqlite3.Connection):
            try:
                o.close()
            except Exception:
                pass
    for d in _dirs:
        shutil.rmtree(d, ignore_errors=True)
        if os.path.exists(d):
            print(f"(scratch folder not fully removed, a process still holds a file: {d})", file=sys.stderr)


atexit.register(_end)
