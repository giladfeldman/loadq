"""The release build's identity scan (build_release.scan): the build machine's user name and home folder are found
wherever they appear as a name, in UTF-8 and UTF-16, and a user name that is only part of an ordinary word is not.
Members, each with a control: a home path (UTF-8, forward slashes, UTF-16), the bare name between path separators,
the name inside a longer word (not a hit), the name followed by a digit or letter (not a hit), an empty folder.

Usage: python packaging/test_buildscan.py [path to build_release.py]   (a few seconds; writes only to a temp folder)
"""
import importlib.util
import os
import shutil
import sys
import tempfile

here = os.path.dirname(os.path.abspath(__file__))
path = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else os.path.join(here, "build_release.py"))
spec = importlib.util.spec_from_file_location("br", path)
br = importlib.util.module_from_spec(spec)
spec.loader.exec_module(br)

USER, HOME = "ann", "C:\\Users\\ann"
TERMS = []
for t in (USER, HOME, HOME.replace("\\", "/")):
    TERMS += [t.encode(), t.lower().encode(), t.encode("utf-16-le")]
res = []


def check(name, ok, detail=""):
    res.append(ok)
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail else ""))


def hits_for(blob: bytes):
    d = tempfile.mkdtemp(prefix="loadq-buildscan-")
    try:
        with open(os.path.join(d, "f.bin"), "wb") as fh:
            fh.write(blob)
        return br.scan(d, TERMS)
    finally:
        shutil.rmtree(d, ignore_errors=True)


cases = [
    ("home path in UTF-8", b"xx C:\\Users\\ann\\.cargo\\registry\\src yy", True),
    ("home path with forward slashes", b"\x00C:/Users/ann/.cargo/x\x00", True),
    ("home path in UTF-16", "pre C:\\Users\\ann\\x post".encode("utf-16-le"), True),
    ("the bare name between separators", b"/home/ann/project", True),
    ("the name in capitals", b"\\ANN\\", True),
    ("the name inside a word (annual) is not a hit", b"the annual report", False),
    ("the name inside a word, UTF-16 (planner)", "planner".encode("utf-16-le"), False),
    ("the name followed by a digit is not a hit", b"ann2 token", False),
    ("nothing at all", b"", False),
]
for name, blob, want in cases:
    got = bool(hits_for(blob))
    check(name, got == want, f"hit={got}")
print(f"\n{sum(res)}/{len(res)} passed")
sys.exit(0 if all(res) else 1)
