"""loadq entry point: runs the INSTALLED copy of loadq, never the source being edited (debt d-046f87).

Every caller (sessions, the hook in ~/.claude/settings.json, the scheduled task loadq-tick) runs this file.
It hands over, in the same process, to %LOCALAPPDATA%\\loadq\\app\\loadq.py (or %LOADQ_HOME%\\app), which only
`python src/loadq.py install` replaces, after the new source compiles and passes its checks.
The source lives in src/loadq.py. Edit it there; this file stays small so an edit never breaks the queue.
Without an installed copy, or with LOADQ_DEV=1, it runs src/loadq.py directly.
"""
import os
import runpy
import sys

_home = os.environ.get("LOADQ_HOME") or os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "loadq")
_app = os.path.join(_home, "app", "loadq.py")
if os.environ.get("LOADQ_DEV") or not os.path.exists(_app):
    _app = os.path.join(os.path.dirname(os.path.abspath(__file__)), "src", "loadq.py")
if __name__ != "__main__":
    # Loaded as a module (a check script given this path): its patches would land here, not in the code that
    # runs, and pass falsely. Fail loudly instead.
    raise ImportError(f"loadq.py is only the launcher; load the source instead: {os.path.join(os.path.dirname(os.path.abspath(__file__)), 'src', 'loadq.py')}")
sys.argv[0] = _app
runpy.run_path(_app, run_name="__main__")
