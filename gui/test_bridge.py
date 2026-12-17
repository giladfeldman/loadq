"""The window's command whitelist, tested without building the window: the pure functions (`safe_id`, `level_args`)
and their `#[cfg(test)] mod tests` are cut from gui/src-tauri/src/main.rs as they are, compiled with `rustc --test`
and run. No crate download, no window. A `cargo test` needs the whole Tauri tree and the network.

    python gui/test_bridge.py [MAIN_RS]     (MAIN_RS: another main.rs, e.g. an older copy as a control)

Exit 0 only when it compiles and every test passes.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
NOWIN = 0x08000000 if os.name == "nt" else 0


def block(src: str, start: str) -> str:
    """The item that begins at `start` (its doc comments included), up to its matching closing brace."""
    i = src.find(start)
    if i < 0:
        raise SystemExit(f"FAIL main.rs has no {start!r}")
    j = i
    while True:  # take the /// doc lines and #[...] attributes above it
        k = src.rfind("\n", 0, j - 1)
        line = src[k + 1:j].strip()
        if line.startswith("///") or line.startswith("#["):
            j = k + 1
        else:
            break
    depth, p = 0, src.index("{", i)
    for q in range(p, len(src)):
        if src[q] == "{":
            depth += 1
        elif src[q] == "}":
            depth -= 1
            if depth == 0:
                return src[j:q + 1]
    raise SystemExit(f"FAIL unbalanced braces after {start!r}")


def main() -> int:
    path = os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else os.path.join(HERE, "src-tauri", "src", "main.rs")
    src = open(path, encoding="utf-8").read()
    parts = [block(src, "fn safe_id("), block(src, "fn level_args("), block(src, "fn level_target_args("),
             block(src, "mod tests {")]
    rustc = shutil.which("rustc") or os.path.join(os.path.expanduser("~"), ".cargo", "bin", "rustc.exe")
    d = tempfile.mkdtemp(prefix="loadq-bridge-")
    try:
        f = os.path.join(d, "bridge.rs")
        with open(f, "w", encoding="utf-8") as fh:
            fh.write("#![allow(dead_code)]\n" + "\n\n".join(parts) + "\n")
        exe = os.path.join(d, "bridge.exe" if os.name == "nt" else "bridge")
        r = subprocess.run([rustc, "--edition", "2021", "--test", f, "-o", exe], capture_output=True, text=True,
                           creationflags=NOWIN)
        if r.returncode:
            print("FAIL compile\n" + r.stderr[-1500:])
            return 1
        r = subprocess.run([exe], capture_output=True, text=True, creationflags=NOWIN)
        print(r.stdout[-1500:])
        n = re.search(r"(\d+) passed; (\d+) failed", r.stdout)
        ok = r.returncode == 0 and n is not None and int(n.group(1)) >= 2
        print(("PASS" if ok else "FAIL") + f" bridge tests ({n.group(0) if n else 'no result line'})")
        return 0 if ok else 1
    finally:
        shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
