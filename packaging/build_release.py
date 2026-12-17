"""Build the Windows release zip: loadq.exe (PyInstaller, one folder, no Python needed), loadq-gui.exe and setup.ps1
(the installer the install keeps for uninstall, so the zip's checksum covers it) side by side, then the release's own
install.ps1 (its tag set) and SHA256SUMS.txt with a line for each of the two published files. The built loadq.exe is run before the zip is written (version, status --json, a refusal
of the source-only self-test), and every file is scanned for the build machine's user name and home folder.

    python packaging/build_release.py [--out tmp/release] [--gui PATH | --no-gui] [--tag vX.Y.Z]

Run it on a quiet machine or through loadq itself (`loadq submit --cpu 2 --mem 1500 -- python packaging/...`).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def version() -> str:
    src = open(os.path.join(ROOT, "src", "loadq.py"), encoding="utf-8").read()
    m = re.search(r'^VERSION = "([^"]+)"', src, re.M)
    if not m:
        sys.exit("build: no VERSION in src/loadq.py")
    return m.group(1)


def sha256(p: str) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for b in iter(lambda: fh.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


TAG_MARK = "'__LOADQ_TAG__'"


def release_assets(out: str, zp: str, tag: str, installer: str) -> dict:
    """Write the published install.ps1 (the installer with this release's tag set, so it fetches this release) and
    SHA256SUMS.txt, whose digests are of the exact bytes written here. Returns {file name: sha256}."""
    src = open(installer, "rb").read()
    mark = TAG_MARK.encode("ascii")
    if src.count(mark) != 1:
        sys.exit(f"build: {installer} should hold {TAG_MARK} once, holds it {src.count(mark)} times")
    if not re.fullmatch(r"v?[0-9A-Za-z.+-]+", tag):
        sys.exit(f"build: {tag!r} is not a release tag")
    inst = os.path.join(out, "install.ps1")
    with open(inst + ".tmp", "wb") as fh:
        fh.write(src.replace(mark, f"'{tag}'".encode("ascii")))
    os.replace(inst + ".tmp", inst)
    sums = {os.path.basename(zp): sha256(zp), "install.ps1": sha256(inst)}
    tmp = os.path.join(out, "SHA256SUMS.txt.tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        for n, d in sums.items():
            fh.write(f"{d}  {n}\n")
    os.replace(tmp, os.path.join(out, "SHA256SUMS.txt"))
    return sums


def run(argv: list, **kw) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                          creationflags=NO_WINDOW, stdin=subprocess.DEVNULL, **kw)


def leak_terms() -> list[bytes]:
    """The build machine's identity, as bytes in the encodings a binary may hold them in."""
    terms = set()
    home = os.path.expanduser("~")
    user = os.environ.get("USERNAME") or os.path.basename(home)
    for t in (user, home, home.replace("\\", "/")):
        if t and len(t) >= 3:
            terms.add(t)
    out = []
    for t in terms:
        out += [t.encode("utf-8"), t.lower().encode("utf-8"), t.encode("utf-16-le")]
    return out


def leak_patterns(terms: list[bytes]) -> list:
    """Each term as a whole word (no letter or digit on either side): a short user name is also part of ordinary
    words (a user "ann" inside "annual"; a real build hit such a word inside python314.dll, 2026-12-14), and those are not the machine's identity."""
    out = []
    for t in terms:
        if b"\x00" in t:  # UTF-16: the neighbours are two-byte characters
            out.append(re.compile(rb"(?<![A-Za-z0-9]\x00)" + re.escape(t) + rb"(?![A-Za-z0-9]\x00)", re.I))
        else:
            out.append(re.compile(rb"(?<![A-Za-z0-9])" + re.escape(t) + rb"(?![A-Za-z0-9])", re.I))
    return out


def scan(folder: str, terms: list[bytes] | None = None) -> list[str]:
    pats = leak_patterns(terms if terms is not None else leak_terms())
    hits = []
    for dp, _, fs in os.walk(folder):
        for f in fs:
            p = os.path.join(dp, f)
            data = open(p, "rb").read()
            for pat in pats:
                m = pat.search(data)
                if m:
                    hits.append(f"{os.path.relpath(p, folder)}: {m.group(0)[:40]!r}")
                    break
    return hits


def build_gui(src_tauri: str) -> str:
    """cargo build --release with this machine's home folder rewritten to `~` in every path the compiler stores
    (Rust keeps library source paths for panic messages: C:/Users/<name>/.cargo/registry/..., 2026-12-14), from a
    copy of gui/ in a folder outside the home folder: Tauri also stores the project folder as plain text, which the
    rewriting does not reach (measured 2026-12-14). The compiled parts go to tmp/gui-target."""
    home = os.path.expanduser("~")
    public = os.environ.get("PUBLIC")  # C:\Users\Public on Windows: writable, names no one
    if not public or not os.path.isdir(public) or os.path.normcase(public).startswith(os.path.normcase(home)):
        sys.exit("build: no neutral folder (%PUBLIC%) to build the window in")
    neutral = os.path.join(public, "loadq-build")
    gui = os.path.dirname(os.path.abspath(src_tauri))

    def wipe():  # only this exact folder, by its literal name under %PUBLIC%
        if os.path.basename(neutral) == "loadq-build" and os.path.dirname(neutral) == public and os.path.isdir(neutral):
            shutil.rmtree(neutral)
    wipe()
    shutil.copytree(gui, os.path.join(neutral, "gui"), ignore=shutil.ignore_patterns("target", "node_modules", "__pycache__"))
    env = dict(os.environ)
    flags = env.get("RUSTFLAGS", "")
    for h in {home, home.replace("\\", "/")}:
        flags += f" --remap-path-prefix={h}=~"
    env["RUSTFLAGS"] = flags.strip()
    # its own target folder: a window started from gui/src-tauri/target keeps its exe locked (2026-12-14)
    tdir = os.path.join(ROOT, "tmp", "gui-target")
    env["CARGO_TARGET_DIR"] = tdir
    env.setdefault("CARGO_BUILD_JOBS", os.environ.get("LOADQ_WIDTH", "4"))
    try:
        r = run(["cargo", "build", "--release"], cwd=os.path.join(neutral, "gui", os.path.basename(src_tauri)),
                env=env, timeout=3600)
    finally:
        wipe()
    if r.returncode != 0:
        print(r.stdout[-3000:], r.stderr[-3000:])
        sys.exit("build: cargo build of the window failed")
    return os.path.join(tdir, "release", "loadq-gui.exe")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.join(ROOT, "tmp", "release"))
    ap.add_argument("--gui", default=os.path.join(ROOT, "gui", "src-tauri", "target", "release", "loadq-gui.exe"))
    ap.add_argument("--no-gui", action="store_true", help="CLI only (a test build; never a release)")
    ap.add_argument("--build-gui", action="store_true", help="build the window first (cargo, home folder paths removed)")
    ap.add_argument("--tag", default="", help="the release tag the published install.ps1 fetches (default v<VERSION>)")
    a = ap.parse_args()
    ver = version()
    out = os.path.abspath(a.out)
    work = os.path.join(out, "work")
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work)
    if a.build_gui and not a.no_gui:
        a.gui = build_gui(os.path.join(ROOT, "gui", "src-tauri"))
    if not a.no_gui and not os.path.isfile(a.gui):
        sys.exit(f"build: no window build at {a.gui} (build gui/ first, or --no-gui for a test build)")

    # 1. loadq.exe. Run from a copy in work/: PyInstaller records the script's folder, so the build happens on a
    #    neutral path. --console: hooks and scripts read its output; every caller that must not show a window
    #    starts it with CREATE_NO_WINDOW or under `conhost --headless`.
    src = os.path.join(work, "loadq.py")
    shutil.copy2(os.path.join(ROOT, "src", "loadq.py"), src)
    r = run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onedir", "--console", "--name", "loadq",
             "--distpath", os.path.join(work, "dist"), "--workpath", os.path.join(work, "build"),
             "--specpath", work, src], cwd=work, timeout=1800)
    if r.returncode != 0:
        print(r.stdout[-3000:], r.stderr[-3000:])
        sys.exit("build: PyInstaller failed")
    dist = os.path.join(work, "dist", "loadq")
    exe = os.path.join(dist, "loadq.exe")

    # 2. the built exe works on its own
    env = dict(os.environ, LOADQ_HOME=os.path.join(work, "home"))
    env.pop("LOADQ_LEASE", None)
    v = run([exe, "version"], env=env, timeout=120)
    st = run([exe, "status", "--json"], env=env, timeout=120)
    stt = run([exe, "--self-test"], env=env, timeout=120)
    problems = []
    if v.returncode != 0 or ver not in v.stdout:
        problems.append(f"`loadq.exe version` gave rc {v.returncode}: {(v.stdout + v.stderr)[:300]}")
    try:
        json.loads(st.stdout)
    except ValueError:
        problems.append(f"`loadq.exe status --json` is not JSON (rc {st.returncode}): {(st.stdout + st.stderr)[:300]}")
    if stt.returncode != 2:
        problems.append(f"`loadq.exe --self-test` should refuse with 2, gave {stt.returncode}")
    if problems:
        sys.exit("build: the built loadq.exe failed:\n  " + "\n  ".join(problems))

    # 3. stage: loadq/ holds loadq.exe, its _internal/ folder, the window, the licence
    stage = os.path.join(work, "stage", "loadq")
    shutil.copytree(dist, stage)
    if not a.no_gui:
        shutil.copy2(a.gui, os.path.join(stage, "loadq-gui.exe"))
    shutil.copy2(os.path.join(ROOT, "LICENSE"), os.path.join(stage, "LICENSE.txt"))
    # the uninstaller/updater the install keeps: from inside the checked zip, never a separate download
    shutil.copy2(os.path.join(ROOT, "packaging", "install.ps1"), os.path.join(stage, "setup.ps1"))
    hits = scan(stage)
    if hits:
        sys.exit("build: the build machine's name or home folder is inside the build:\n  " + "\n  ".join(hits[:20]))

    # 4. zip + checksum
    name = f"loadq-{ver}-windows-x64" + ("-cli-test" if a.no_gui else "")
    zp = os.path.join(out, name + ".zip")
    with zipfile.ZipFile(zp + ".tmp", "w", zipfile.ZIP_DEFLATED) as z:
        for dp, _, fs in os.walk(stage):
            for f in fs:
                p = os.path.join(dp, f)
                z.write(p, os.path.relpath(p, os.path.dirname(stage)))
    os.replace(zp + ".tmp", zp)
    tag = a.tag or f"v{ver}"
    sums = release_assets(out, zp, tag, os.path.join(ROOT, "packaging", "install.ps1"))
    digest = sums[os.path.basename(zp)]
    print(f"built {zp}\n  {os.path.getsize(zp) / 1e6:.1f} MB, sha256 {digest}\n  checks: version, status --json, "
          f"self-test refusal, no build-machine name in {sum(len(fs) for _, _, fs in os.walk(stage))} files\n"
          f"  install.ps1 (fetches {tag}) sha256 {sums['install.ps1']}; both in SHA256SUMS.txt")
    return 0


if __name__ == "__main__":
    sys.exit(main())
