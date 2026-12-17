"""How well the hook reads shell commands (d-fb7fce): precision and recall of is_heavy() against a real bash parser.

The hook decides "heavy" from the command text with regular expressions (chaining, quoting, heredocs, command
substitutions). This measures only that reading: the ground truth applies the SAME per-command rule (HEAVY, not a
light first word, not an install/--version, not already under loadq) to each simple command that bashlex finds,
with quoted literal words masked (they are data) and `bash -c '...'` scripts parsed as commands. So a
disagreement is a reading error of the hook (or of bashlex: each listed one is to be read by hand), never a
question of which tools count as heavy.

    python measure/hook_accuracy.py corpus [--days 7] [--max 5000]   # Bash commands from session transcripts
    python measure/hook_accuracy.py measure src/loadq.py              # needs bashlex (pip install bashlex)

The corpus holds real commands, so it lives in %LOCALAPPDATA%\\loadq\\hook-corpus.jsonl, never in the repo.
Exit 0 measured, 2 NOT RUN (bashlex missing or empty corpus): an empty input is never reported as a pass.
"""
from __future__ import annotations

import glob
import importlib.util
import json
import os
import sys
import time

HOME = os.environ.get("LOADQ_HOME") or os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "loadq")
CORPUS = os.path.join(HOME, "hook-corpus.jsonl")
SHELLS = {"bash", "sh", "zsh", "dash", "bash.exe", "sh.exe"}


def build_corpus(days: float, cap: int) -> int:
    since = time.time() - days * 86400
    files = [f for f in glob.glob(os.path.expanduser("~/.claude/projects/*/*.jsonl")) if os.path.getmtime(f) >= since]
    seen, out = set(), []
    for f in sorted(files, key=os.path.getmtime, reverse=True):
        with open(f, encoding="utf-8", errors="replace") as fh:
            for ln in fh:
                if '"name":"Bash"' not in ln:
                    continue
                try:
                    rec = json.loads(ln)
                except ValueError:
                    continue
                for part in (rec.get("message") or {}).get("content") or []:
                    if isinstance(part, dict) and part.get("type") == "tool_use" and part.get("name") == "Bash":
                        cmd = (part.get("input") or {}).get("command")
                        if isinstance(cmd, str) and cmd.strip() and cmd not in seen:
                            seen.add(cmd)
                            out.append(cmd)
        if len(out) >= cap:
            break
    os.makedirs(HOME, exist_ok=True)
    tmp = CORPUS + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        for c in out[:cap]:
            fh.write(json.dumps({"cmd": c}) + "\n")
    os.replace(tmp, CORPUS)
    print(f"corpus: {min(len(out), cap)} distinct Bash commands from {len(files)} transcripts of the last {days:g} days -> {CORPUS}")
    return 0 if out else 2


def load(path: str):
    spec = importlib.util.spec_from_file_location("lq", path)
    lq = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(lq)
    return lq


def loadq_vars(bashlex, text: str) -> set[str]:
    """Shell variables the command sets to loadq's path (`L=".../loadq.py"; python "$L" submit ...`), read from
    bashlex's own assignment nodes, so the truth does not depend on the hook's regular expressions."""
    names: set[str] = set()

    class A(bashlex.ast.nodevisitor):
        def visitassignment(self, n, parts):
            name, _, val = n.word.partition("=")
            if val.strip("'\"").rstrip("/\\").lower().endswith(("loadq.py", "/loadq", "\\loadq")):
                names.add(name)
            return True

    for tree in bashlex.parse(text):
        A().visit(tree)
    return names


def simple_commands(bashlex, text: str, depth: int = 0, lvars: set | None = None) -> list[tuple[str, bool]]:
    """Each simple command bash would run in `text`: (its words with quoted literals masked as "Q", queued). A
    `<shell> -c SCRIPT` anywhere in a command's words is parsed as commands of its own (a wrapper such as
    `local-pass.py run-local -- bash -c "npx playwright test"` still runs it); inside a loadq run/submit those
    commands are queued. Command substitutions are visited as commands too."""
    out: list[tuple[str, bool]] = []
    if depth > 4:
        return out
    lvars = (lvars or set()) | loadq_vars(bashlex, text)

    def is_loadq(word: str) -> bool:
        w = word.strip("'\"")
        return (w.lower().rstrip("/\\").endswith(("loadq.py", "loadq"))
                or any(w in (f"${v}", "${" + v + "}") for v in lvars))

    class V(bashlex.ast.nodevisitor):
        def visitcommand(self, n, parts):
            words = [p for p in parts if p.kind == "word"]
            shown = []
            for k, w in enumerate(words):
                raw = text[w.pos[0]:w.pos[1]]
                subst = [q for q in getattr(w, "parts", []) if q.kind in ("commandsubstitution", "processsubstitution")]
                # the first word is the program run, quoted or not ("/c/Program Files/R/.../Rscript.exe" -e ...)
                shown.append("Q" if k and raw[:1] in ("'", '"') and not subst else w.word)
            ws = [w.word for w in words]
            queued = any(is_loadq(a) and b in ("run", "submit") for a, b in zip(ws, ws[1:]))
            if shown:
                out.append((" ".join(shown), queued))
            for i, w in enumerate(ws[:-2]):
                if os.path.basename(w).lower() in SHELLS and ws[i + 1] == "-c":
                    out.extend((s, q or queued) for s, q in simple_commands(bashlex, ws[i + 2], depth + 1, lvars))
                    break
            return True

    for tree in bashlex.parse(text):
        V().visit(tree)
    return out


def measure(src: str) -> int:
    try:
        import bashlex  # noqa: F401
    except ImportError:
        print("hook accuracy: NOT RUN - bashlex is not installed (pip install bashlex)")
        return 2
    if not os.path.exists(CORPUS):
        print(f"hook accuracy: NOT RUN - no corpus at {CORPUS} (run: hook_accuracy.py corpus)")
        return 2
    lq = load(src)

    def heavy_simple(s: str, queued: bool) -> bool:
        return bool(not queued and lq.HEAVY.search(s) and not lq.LIGHT_FIRST.match(s) and not lq.NOT_A_RUN.search(s))
    with open(CORPUS, encoding="utf-8") as fh:
        cmds = [json.loads(ln)["cmd"] for ln in fh if ln.strip()]
    tp = fp = fn = tn = unparsed = unparsed_flagged = 0
    wrong = []
    for c in cmds:
        try:
            steps = simple_commands(bashlex, c)
        except Exception:  # bashlex does not cover all of bash ([[ ]], some heredocs): counted, not guessed
            unparsed += 1
            unparsed_flagged += lq.is_heavy(c) is not None
            continue
        truth = any(heavy_simple(s, q) for s, q in steps)
        flagged = lq.is_heavy(c) is not None
        if truth and flagged:
            tp += 1
        elif flagged:
            fp += 1
            wrong.append({"kind": "FP", "cmd": c[:6000], "steps": [s for s, _ in steps[:8]]})
        elif truth:
            fn += 1
            wrong.append({"kind": "FN", "cmd": c[:6000], "steps": [s for s, _ in steps[:8]]})
        else:
            tn += 1
    n = tp + fp + fn + tn
    if not n:
        print("hook accuracy: NOT RUN - nothing parsed")
        return 2
    prec = tp / (tp + fp) if tp + fp else None
    rec = tp / (tp + fn) if tp + fn else None
    print(f"hook accuracy on {len(cmds)} commands ({unparsed} bashlex could not parse, left out; the hook flags "
          f"{unparsed_flagged} of them, not judged): "
          f"TP {tp} FP {fp} FN {fn} TN {tn}; precision {prec if prec is None else round(prec, 3)}, "
          f"recall {rec if rec is None else round(rec, 3)}")
    dp = os.path.join(HOME, "hook-accuracy-disagreements.jsonl")
    with open(dp, "w", encoding="utf-8") as fh:
        for w in wrong:
            fh.write(json.dumps(w) + "\n")
    print(f"disagreements ({len(wrong)}), each to be read by hand: {dp}")
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "corpus":
        days = float(sys.argv[sys.argv.index("--days") + 1]) if "--days" in sys.argv else 7
        cap = int(sys.argv[sys.argv.index("--max") + 1]) if "--max" in sys.argv else 5000
        sys.exit(build_corpus(days, cap))
    if len(sys.argv) > 2 and sys.argv[1] == "measure":
        sys.exit(measure(sys.argv[2]))
    print(__doc__)
    sys.exit(2)
