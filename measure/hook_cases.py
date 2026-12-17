"""Hook detection cases (debt d-461cfe, consult r2): commands that must be flagged as heavy and commands
that must not. Usage: python hook_cases.py PATH_TO_loadq.py  (exit 1 on any miss or false flag)."""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__))); import scratch  # d-3914e5
import importlib.util, os, sys

os.environ["LOADQ_HOME"] = scratch.mkdtemp("loadq-hook-")
spec = importlib.util.spec_from_file_location("lq", sys.argv[1])
lq = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lq)
heavy = [".venv/Scripts/pytest.exe -q tests", r"C:\proj\.venv\Scripts\pytest.exe -q", 'bash -lc "python -m pytest -q"',
         'cmd /c "pytest -q"', "python train.py --workers 8", "python -m unittest discover", "npm ci", "go test ./...",
         "pytest -q", 'powershell -Command "pytest -q"', "cd app && python -m pytest -q -n 4"]
light = ["pkill -f pytest", "pkill -f pytest x", "pgrep -f pytest", "kill $(pgrep -f pytest)", "killall pytest",
         "taskkill /im pytest.exe /f", "which pytest", "where pytest", "ps -W | grep pytest", "type pytest",
         "pip install pytest", "python -m pip install -U pytest", "pytest --version", "python -m pytest --help",
         'python debt.py add --title "warn when a label\'s history p90 nears the make limit" --source "consult/x.md"',
         'git commit -m "run pytest later"', "grep -n pytest file.py", "loadq.py run -- python -m pytest -q",
         "python -c \"print(1)\" > /dev/null; ls", "echo don't && ls",
         # 2026-11-18 replay: a queued command whose inner script chains steps is already under the queue
         'python loadq.py submit --label x -- bash -c "cd $PWD && python -m pytest -q"',
         '~/tools/loadq/loadq.py submit --prio batch -- bash -c "cd $PWD && .venv/Scripts/python.exe -m pytest -q"',
         'python loadq.py run -- bash -c "npm ci; npm test"',
         # a python -c script is Python, not shell: words in its strings are not commands
         "python -c \"import x; print('pytest -q'); print('npm test')\""]
# controls: the same shapes outside the queue stay heavy
heavy += ['sh -c "cd x; npm test"', 'python loadq.py submit -- bash -c "cd x && pytest -q"; pytest -q',
          'bash.exe -c "cd x && pytest -q"', '"C:/Program Files/Git/bin/bash.exe" -c "cd x && pytest -q"',
          'bash -euo pipefail -c "npm test"', 'bash -l -c "pytest -q"', 'cmd.exe /c "npm test"',
          # control for the case below: a real run after a quoted VAR= setting is still heavy
          'D="python x" pytest -q']
# 2026-11-18: a quoted VAR="a b" setting was cut at its space, so every later quote was read out of step
light += ['D="python x"; $D --title "misses quoted \'pytest\', pytest and more" --area "Hook"']
# ...but with "$(pytest)" inside the double quotes bash really runs pytest (2026-11-18: this was listed as light)
heavy += ['D="python x"; $D --title "misses quoted \'pytest\', $(pytest) and more" --area "Hook"']
# d-4bb580 (consult r3): a quoted program name, a command substitution, and PowerShell options with values
heavy += ["'pytest' -q tests", '"pytest" -q', "echo $(pytest -q)", 'echo "$(npm test)"', "out=`pytest -q`; echo $out",
          'powershell -ExecutionPolicy Bypass -Command "pytest -q"', 'pwsh -NoProfile -ExecutionPolicy Bypass -Command "npm test"']
# controls: single quotes do not run a substitution; a quoted word that is an argument is not a program
light += ["echo '$(pytest -q)'", 'grep "pytest" notes.txt', "git log --grep 'pytest'",
          'powershell -ExecutionPolicy Bypass -Command "Get-ChildItem"']
# 2026-11-27 (d-6d21b1): a VAR=$(cmd arg) setting was cut at the space inside $( ), so "arg)" became the program
# and the light-first / python -c rules no longer applied; and any quoted text naming loadq was kept whole and its
# words scanned, though only a quoted loadq PATH is meant to stay.
light += ["cd x && LOADQ_HOME=$(mktemp -d) python -c \"print('docker compose up')\"",
          "T=$(date +%s) git log --grep pytest", "A=`date +%s` git log --grep pytest",
          "python -c \"import loadq; print('pytest -q')\"",
          'python debt.py add --title "loadq hook misses pytest -q" --area Hook',
          '"C:/Program Files/x/loadq.py" run -- python -m pytest -q']
# controls: a substitution still runs, a real step after the setting is still judged, and a quoted loadq path
# that is not run/submit does not cover a later step
heavy += ["T=$(mktemp -d) pytest -q", "T=$(pytest -q) echo done", 'X="$(npm test)" echo done',
          '"C:/Program Files/x/loadq.py" status && pytest -q']
# 2026-11-27: a substitution's body was judged with its single-quoted parts removed, so a script it hands to a
# shell (`$(bash -c 'npx vitest run')`) was never seen; the body is now judged like a command of its own
heavy += ["T=$(bash -c 'npx vitest run')", "echo $(bash -c 'pytest -q')", "x `sh -c 'pytest -q'`"]
light += ["T=$(python loadq.py submit -- bash -c 'pytest -q')", "T=$(echo 'pytest -q')"]
# an escaped \$( ) or \` is text, not a substitution (2026-11-27: a debt note quoting one was flagged)
light += [r'python debt.py fix --evidence "cost \$(bash -c ' + "'pytest'" + r') here"', r"echo \$(pytest -q)",
          r'echo "run \`pytest -q\` later"']
# release QA 2026-11-27, extractor gate Q1: every form of a leading setting x a heavy run, a light-first word and a
# python -c script, after a space and after "; ". A backslash-escaped space (`X=a\ b`) cut the setting short, so "b"
# became the program and its arguments were scanned.
SETS = ["X=1", 'X="a b"', "X='a b'", "X=$(a b)", "X=`a b`", 'X="$(date) b"', r"X=a\ b", "X=${HOME}/x", "X=$HOME",
        "X=", "A=1 B='c d'"]
for s in SETS:
    for sep in (" ", "; "):
        heavy.append(s + sep + "pytest -q")
        light += [s + sep + "git log --grep pytest", s + sep + "python -c \"print('npm test')\""]
heavy += [r"cd a\ b && pytest -q"]
light += [r"cd a\ b && git log --grep pytest"]
# ...and every substitution form x a heavy body, a body that hands a script to a shell, and a light body
for o, cl in (("$(", ")"), ("`", "`")):
    for body, run in (("pytest -q", True), ("bash -c 'pytest -q'", True), ('bash -c "npm test"', True),
                      ("echo 'pytest -q'", False), ("date +%s", False)):
        for wrap in ("echo {}", 'echo "{}"', "T={} ls"):
            (heavy if run else light).append(wrap.format(o + body + cl))
# consult round 7 (Sonnet, 2026-11-27), class E: each command shape bash really runs one way and the parser read the
# other, with its control. Misses first:
heavy += ["python - <<'EOF' && pytest -q\nprint(1)\nEOF",            # the opener line's rest is commands
          "bash <<'EOF'\npytest -q\nEOF", "sh -s <<EOF\nnpm test\nEOF",  # a heredoc fed to a shell is its script
          "cat > x.txt <<EOF\nresult: $(pytest -q)\nEOF",             # an unquoted delimiter runs the body's $( )
          "git bisect run pytest -q", "git rebase -x 'pytest -q' main", "git rebase --exec pytest main",
          "git submodule foreach pytest -q",
          "git status & pytest -q", "python loadq.py submit -- x & pytest -q",  # a single & ends a step
          "echo $(pytest -q $(date +%s))", "echo $(echo $(pytest -q))",          # nested substitutions
          "cat <(pytest -q)", "diff <(npm test) x",                             # process substitution
          'eval "pytest -q"', "eval 'npm test'",
          "echo \"don't\" $(pytest -q) 'x'", "echo \"it's\" `pytest -q` 'y'",  # an apostrophe in double quotes
          r"echo \\$(pytest -q)",                                              # \\ then a real substitution
          "{ pytest -q; }", "( cd x && pytest -q )", "while pytest -q; do sleep 1; done", "time pytest -q",
          "if pytest -q; then echo ok; fi"]
light += ["python - <<'EOF'\nimport os\nprint('pytest -q')\nEOF",       # control: the body is Python
          "cat > x.txt <<'EOF'\nresult: $(pytest -q)\nEOF",           # control: a quoted delimiter runs nothing
          "git log --grep 'bisect run pytest'", "git rebase main",
          "git status 2>&1 | grep pytest", "ls &>/dev/null; grep -n pytest x",  # 2>&1 and &> are not step ends
          "echo $(echo $(date +%s))", "cat <(git log --grep pytest)",
          'eval "echo pytest"', "echo \"don't\" 'pytest -q'",
          # false flags
          'python debt.py add --title "make pytest work in loadq"', 'python x.py --note "run tests via loadq"',
          "which pytest", "type pytest", "command -v pytest", "npm install -D vitest", "pnpm add -D jest",
          "uv add --dev pytest", "pipx install tox", "choco install make", "winget install make",
          "vim pytest.ini", "code vitest.config.ts", "nano noxfile.py", "cp tox.ini x.ini", "vi make.log",
          "if grep -q pytest requirements.txt; then echo y; fi", "while read l; do echo pytest; done < f",
          "git log --oneline \\\n  --grep pytest",
          "X=$(echo $(date +%s)) git log --grep pytest",
          "python debt.py add --title $'fix \\'pytest\\' flake'",
          'printf "%s\\n" pytest -k x',
          # a script handed to a shell is judged as commands of its own: its first word counts, its quotes are text
          'bash -c "git log --grep pytest"', "bash -c \"python x.py --title 'about pytest'\"",
          'eval "git log --grep pytest"']
# a quoted program path with spaces is the program (round-7 replay), and a light program named by its path is light
heavy += ['"/c/Program Files/R/R-4.4.0/bin/Rscript.exe" x.R', "cd x && E=1 '/c/Program Files/R/bin/Rscript.exe' a.R",
          'bash -c "cd x && \'/c/Program Files/R/bin/Rscript.exe\' a.R"']
light += ['"C:/Program Files/Git/bin/git.exe" log --grep pytest', "/usr/bin/git log --grep pytest",
          '"/c/Program Files/x/tool.exe" "run pytest later"']
heavy += ["make", "make -j8 all", "C:/x/pytest.exe -q", ".venv/Scripts/pytest -q", "npx jest", "tox -e py312",
          'python debt.py add --title x; "C:/Program Files/x/loadq.py" status && pytest -q',
          "git log --oneline \\\n  && pytest -q"]
# PowerShell-tool commands: PowerShell quoting (backslash is a plain character, a backtick escapes, '' and "")
ps_heavy = ['Remove-Item "C:\\tmp\\" -Recurse; pytest -q -k "x"', "1..3 | ForEach-Object {pytest -q}",
            "& 'C:\\x\\.venv\\Scripts\\pytest.exe' -q", 'Write-Output "$(pytest -q)"',
            "powershell -NoProfile -EncodedCommand cAB5AHQAZQBzAHQAIAAtAHEA",   # base64 of `pytest -q`
            "pwsh -enc cAB5AHQAZQBzAHQAIAAtAHEA", "Invoke-Expression 'pytest -q'",
            "powershell -ec cAB5AHQAZQBzAHQAIAAtAHEA", "pwsh -e cAB5AHQAZQBzAHQAIAAtAHEA",  # review 2026-12-14: -ec skipped
            "Set-Location x; npm test", "git status `\n; pytest -q"]
ps_light = ['python debt.py add --title "use `"pytest`" here"', "Write-Output 'it''s pytest'",
            "Get-Content x | Select-String pytest", 'Write-Output "C:\\tmp\\" ; git log --grep pytest',
            "powershell -NoProfile -EncodedCommand ZwBpAHQAIABzAHQAYQB0AHUAcwA=",  # base64 of `git status`
            "Get-Command pytest", "gcm pytest", "Stop-Process -Name pytest", "Get-Process pytest",
            "taskkill /im pytest.exe /f", "Write-Output \"`$(pytest -q)\"",
            "$s = @'\nrun pytest -q later\n'@; Write-Output $s", "iex 'Write-Output \"don''t pytest\"'"]
# 2026-11-30 accuracy corpus (d-fb7fce): loadq's path held in a variable set in the same command was read as not
# queued - all 12 wrong flags in 5,000 real commands. Each shape seen there, and the controls beside them.
light += ['L="$HOME/tools/loadq/loadq.py"; python "$L" submit --prio batch -- bash -c "cd x && pytest -q"',
          'Q="$HOME/tools/loadq/loadq.py"; T=$(python "$Q" submit --mem 400 -- bash -c \'Rscript r.R; pytest -q\' | tail -1)',
          'L="python $HOME/tools/loadq/loadq.py"; $L submit -- bash -c "npm test"',
          "L='C:/Users/x/loadq.py'; python ${L} run -- npm test"]
heavy += ['L="$HOME/tools/loadq/loadq.py"; python "$L" status; pytest -q',   # queue path set, run outside it
          'L="$HOME/tools/runner.py"; python "$L" submit -- bash -c "pytest -q"',     # a variable that is not loadq
          'python "$L" submit -- bash -c "pytest -q"']                                     # never set in this command
ps_light += ['$L = "$env:USERPROFILE\\tools\\loadq\\loadq.py"; python $L submit -- powershell -Command \'pytest -q\'']
# the held-out corpus (15,000 older commands): a quoted loadq variable before an unquoted command; a for-list;
# --version / -h followed by a redirection; a step split inside a $( ) body, both ways (a run hidden behind
# `X=$(a | b)`, and `R=$(ls x | tail -1)` read as a step of its own)
light += ['LQ="$HOME/tools/loadq/loadq.py"; T=$(python "$LQ" submit -- npm ci --no-audit | head -1)',
          'for b in vitest eslint tsc; do test -e node_modules/.bin/$b && echo "$b ok"; done',
          "Rscript --version 2>&1 | head -1", "(Rscript --version 2>&1 | head -1); ls",
          "python tools/diag/release_value_diff.py -h 2>&1 | head -40",
          'R=$(ls -d "/c/Program Files/R/R-"*/bin/Rscript.exe 2>/dev/null | tail -1); echo "$R"',
          'which Rscript 2>/dev/null || ls "/c/Program Files/R/" 2>/dev/null; '
          'R=$(ls -d "/c/Program Files/R/R-"*/bin/Rscript.exe 2>/dev/null | tail -1); echo "$R"']
heavy += [r"""BASE_URL=http://localhost:3000 SHA=$(git rev-parse HEAD) TOKEN=$(grep -m1 '^TOKEN=' f/.env.local | cut -d'=' -f2- | tr -d '\r' | sed -E 's/^[\x22\x27]|[\x22\x27]$//g') python lp.py run-local --check probes "local build" -- npx playwright test --config t/p.config.ts --reporter=list 2>&1 | tail -20""",
          'LQ="$HOME/tools/runner.py"; T=$(python "$LQ" submit -- npm ci | head -1)',   # not loadq
          'for b in a b; do pytest -q; done', "R=$(pytest -q | tail -1)", "Rscript --version 2>&1; Rscript analysis.R",
          r"curl -w 'a' u; X=$(tr -d '\r' | sed 's/a//') npx playwright test",
          "X=$(date) pytest -q",
          # a quoted program path starts a step after a line break or a keyword too (held-out corpus: an R script
          # run on the line after a heredoc was missed)
          'echo hi\n"/c/Program Files/R/R-4.4.0/bin/Rscript.exe" a.R',
          'cat > a.R <<EOF\nx\nEOF\n"/c/Program Files/R/R-4.4.0/bin/Rscript.exe" "$S/a.R" 2>&1 | grep md5',
          'for f in a b; do "/c/Program Files/R/bin/Rscript.exe" $f; done',
          'if true; then "/c/Program Files/R/bin/Rscript.exe" a.R; fi']
# controls: a light program by quoted path on a new line, and a quoted path that is an argument
light += ['echo hi\n"/c/Program Files/Git/bin/git.exe" status',
          'echo start\necho "/c/Program Files/R/bin/Rscript.exe"',
          'ls -la "/c/Program Files/R/bin/Rscript.exe"']
ps_heavy += ['$L = "C:\\tools\\runner.py"; python $L submit -- powershell -Command \'pytest -q\'']
bad = 0
# one line per case: a heredoc's closing word (EOF) on a line of its own read as a result mark to the self-test
one = lambda c: c.replace("\r", "\\r").replace("\n", "\\n")
for c in heavy:
    ok = bool(lq.is_heavy(c)); bad += not ok
    print(("ok   " if ok else "MISS ") + "heavy: " + one(c))
for c in light:
    ok = not lq.is_heavy(c); bad += not ok
    print(("ok   " if ok else "FLAG ") + "light: " + one(c) + ("" if ok else "  -> " + one(str(lq.is_heavy(c))[:80])))
_ps = lambda c: lq.is_heavy(c, True) if "ps" in lq.is_heavy.__code__.co_varnames else lq.is_heavy(c)
for c in ps_heavy:
    ok = bool(_ps(c)); bad += not ok
    print(("ok   " if ok else "MISS ") + "PowerShell heavy: " + one(c))
for c in ps_light:
    ok = not _ps(c); bad += not ok
    print(("ok   " if ok else "FLAG ") + "PowerShell light: " + one(c) + ("" if ok else "  -> " + one(str(_ps(c))[:80])))
heavy += ps_heavy
light += ps_light
# Worst-case shapes must grow linearly (consult round 7: a heredoc over blank-line runs and many escaped quotes were
# quadratic; the old copy took 53 s and 7.4 s of CPU at the full sizes below). Each shape is timed at half and at
# full size (CPU time, best of 2): doubling must cost under 3x (linear ~2, quadratic ~4; measured 1.8-2.3), and the
# full size must stay under 3 s. A fixed 1 s wall-clock limit failed 2 of these on a loaded machine in the live
# self-test (2026-11-27), and CPU time itself varies ~2x with the processor's clock, so the limit is on the growth.
import time as _t
_two = "ps" in lq.is_heavy.__code__.co_varnames


def _cpu(c):
    best = 9e9
    for _ in range(2):
        t0 = _t.process_time(); lq.is_heavy(c); lq.is_heavy(c, True) if _two else 0
        best = min(best, _t.process_time() - t0)
    return best


for name, mk, k in (("heredoc over 30,000 blank lines, no end", lambda k: "cat <<EOF\n" + "\n" * k, 30000),
                    ("heredoc over 30,000 indented blank lines", lambda k: "cat <<EOF\n" + " \n" * k + "EOF", 30000),
                    ("5,000 escaped quotes", lambda k: "echo " + '\\"a\\" ' * k, 5000),
                    ("5,000 PowerShell doubled quotes", lambda k: "Write-Output " + "'a''b' " * k, 5000),
                    ("10,000 nested ( )", lambda k: "echo $(" * k + ")" * k, 10000)):
    full = _cpu(mk(k))
    half = _cpu(mk(k // 2)) if full < 3.0 else 0.0  # a full size over the cap already fails; skip the second timing
    growth = full / max(half, 0.1)  # CPU time ticks in ~16 ms steps on Windows: tiny timings are not compared
    ok = full < 3.0 and growth < 3.0; bad += not ok; light.append(mk(k))
    print(("ok   " if ok else "SLOW ") + f"time: {name}: {full:.3f} s CPU, x{growth:.2f} from half size")
# 2026-11-27 (peer session, owner-approved): the advice echoed the whole command back, ~430 tokens a flag and
# 2,396 flags in 14 days. The reason must stay under a cap and must not repeat the command, however long it is.
import contextlib, io, json
REASON_CAP = 480
SID = "f9d29073-4ec3-4a6b-b6ce-1401c7fef688"


def _reason(tool, command):
    sys.stdin = io.StringIO(json.dumps({"tool_name": tool, "session_id": SID, "tool_input": {"command": command}}))
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        lq.main(["hook", "pre-tool"])
    sys.stdin = sys.__stdin__
    out = buf.getvalue().strip()
    return json.loads(out)["hookSpecificOutput"]["additionalContext"] if out else ""


# every word of the command is distinctive, the first ones included (consult round 7: only the last was tested)
big = "cd /c/uniqdir_q7 && python -m pytest -q " + " ".join(f"tests/test_mod_{i}.py" for i in range(160))
extra = []
me_fwd = os.path.abspath(lq.__file__).replace("\\", "/")  # with no launcher set, the advice names this file


def _need(name, r, need):
    ok = all(s in r for s in need)
    extra.append(ok)
    print(("ok   " if ok else "MISS ") + name + " keeps " + ", ".join(s for s in need if s in r)
          + ("" if ok else "  -> missing " + str([s for s in need if s not in r])))


for tool in ("Bash", "PowerShell"):
    r = _reason(tool, big)
    # each mention of the launcher path is counted as 60 characters: its length depends on where loadq is installed
    _lc = lq.advice_cmd(tool == "PowerShell")
    ok = (0 < len(r) - r.count(_lc) * (len(_lc) - 60) <= REASON_CAP and _lc in r and not any(w in r for w in ("uniqdir_q7", "test_mod_0.py", "test_mod_159"))
          and "pytest" not in r)
    extra.append(ok)
    print(("ok   " if ok else "LONG ") + f"{tool} advice for a {len(big)}-char command: {len(r)} chars "
          f"(cap {REASON_CAP}), none of its words")
    # control: the short advice still carries the queue command, the group, the wait/exit-3 rule, and how to quote
    # the command inside the wrapper for that shell (bash: ' as '\''; Windows PowerShell 5.1: " as \")
    if tool == "PowerShell":
        need = ['python "' + me_fwd.replace("/", "\\") + '"', "each ' doubled", 'each " as \\"']
    else:
        need = ['python "' + me_fwd + '"', "each ' as '\\''"]
    _need(f"{tool} advice", r, need + [f"submit --prio batch --group {SID}", "wait TICKET --timeout 540", "600000 ms", "exit 3",
                                       "60 min"])
# the launcher setting reaches the PowerShell advice too, and the time limit is the configured one (consult round 7)
with open(os.path.join(os.environ["LOADQ_HOME"], "config.json"), "w", encoding="utf-8") as fh:
    json.dump({"max_ttl_min": 45, "launcher": "D:/Elsewhere/loadq/loadq.py"}, fh)
r = _reason("PowerShell", "pytest -q")
_need("PowerShell advice with a launcher setting and max_ttl_min 45", r,
      [r'python "D:\Elsewhere\loadq\loadq.py"', "45 min"])
ok = "60 min" not in r and me_fwd.replace("/", "\\") not in r
extra.append(ok)
print(("ok   " if ok else "FAIL ") + "control: ...and neither the default path nor 60 min")
os.remove(os.path.join(os.environ["LOADQ_HOME"], "config.json"))
# a parser error fails open: the command runs, nothing is printed (consult round 7)
_orig = lq.is_heavy
lq.is_heavy = lambda *a, **k: 1 / 0
try:
    r = _reason("Bash", "pytest -q")
    ok = r == ""
except ZeroDivisionError:
    ok = False
lq.is_heavy = _orig
extra.append(ok)
print(("ok   " if ok else "FAIL ") + "hook: a parser error lets the command run (no advice, no crash)")
# ---- dev servers (d-19794a; owner 2026-11-30: "Hook advises --service"): a server start gets the --service advice,
# never a block, and never the heavy-command advice. Each case is one shape a session really starts a server with.
_srv = getattr(lq, "is_server", lambda c, ps=False: None)
servers = ["npm run start:prod", "pnpm run start:debug", "npm run dev:web", "npm run dev", "npm run dev:all", "pnpm dev", "yarn dev", "npm start", "bun run dev", "next dev",
           "npx next dev -p 3001", "npx vite", "vite --port 5173", "pnpm exec vite", "npx vite preview",
           "uvicorn app:app --reload", "python -m uvicorn app.main:app --port 8000", "python -m http.server 8000",
           "cd web && npm run dev", "nohup npm run dev > dev.log 2>&1 &", "PORT=3001 npm run dev", "flask run",
           "streamlit run app.py", "python manage.py runserver", "npx wrangler dev", "npx serve dist",
           'bash -c "cd web && pnpm dev"', "gunicorn app:app -w 2", "uv run uvicorn api:app",
           "timeout 30 npm run dev",
           # vite by its file (held-out corpus, 2026-11-19: missed)
           "cd apps/web && node --max-http-header-size=32768 ../../node_modules/vite/bin/vite.js --host 127.0.0.1 --port 3000 --strictPort > C:/t/v.log 2>&1",
           "node_modules/.bin/vite --port 3000"]
ps_servers = ["Set-Location web; npm run dev", "npx next dev"]
# controls: a word that only looks like one, a build, a path or file named vite, text, an install, a server
# already under the queue, and asking for help
not_servers = ["npm run devtools", "npm run build", "npx vite build", "next build", "rm -rf node_modules/vite",
               "cd vite", "cat vite.config.ts", 'grep "npm run dev" README.md', "echo npm run dev", "npm install vite",
               "pip install uvicorn gunicorn", "pip show uvicorn fastapi", 'git commit -m "npm run dev fix"',
               "python loadq.py run --service -- npm run dev",
               'L="$HOME/tools/loadq/loadq.py"; python "$L" run --service -- uvicorn app:app',
               "npm run dev --help", "kill $(lsof -ti:3000)", "curl http://localhost:3000",
               "for s in dev start; do echo $s; done", "code vite.config.ts", "npm run start-only-docs:build",
               "node node_modules/vite/bin/vite.js build", "node scripts/vite-check.js",
               # consult round 9: task suffixes and process tools
               "npm run dev:build", "npm run dev:test", "pnpm run start:typecheck", "npm run serve:lint",
               "pkill -f uvicorn x", "pkill -f npm run dev", "which uvicorn", "taskkill /im node.exe /f"]
for c in servers:
    ok = bool(_srv(c)) and not lq.is_heavy(c)
    extra.append(ok)
    print(("ok   " if ok else "MISS ") + "server: " + one(c))
for c in ps_servers:
    ok = bool(_srv(c, True)) and not lq.is_heavy(c, True)
    extra.append(ok)
    print(("ok   " if ok else "MISS ") + "PowerShell server: " + one(c))
for c in not_servers:
    ok = not _srv(c)
    extra.append(ok)
    print(("ok   " if ok else "FLAG ") + "not a server: " + one(c) + ("" if ok else "  -> " + one(str(_srv(c))[:80])))


def _hook_out(tool, command, enforce=False):
    sys.stdin = io.StringIO(json.dumps({"tool_name": tool, "session_id": SID, "tool_input": {"command": command}}))
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        lq.main(["hook", "pre-tool"] + (["--enforce"] if enforce else []))
    sys.stdin = sys.__stdin__
    out = buf.getvalue().strip()
    return json.loads(out)["hookSpecificOutput"] if out else {}


for tool, cmd in (("Bash", "npm run dev"), ("PowerShell", "npm run dev")):
    for enforce in (False, True):
        o = _hook_out(tool, cmd, enforce)
        r = o.get("additionalContext", "")
        ok = (o.get("permissionDecision") is None and 0 < len(r) <= REASON_CAP and "submit" not in r
              and "wait TICKET" not in r)
        extra.append(ok)
        print(("ok   " if ok else "FAIL ") + f"server advice ({tool}, enforce={enforce}): advice only, never a "
              f"block, not the heavy advice, {len(r)} chars (cap {REASON_CAP})" + ("" if ok else f"  -> {o}"))
        _need(f"server advice ({tool}, enforce={enforce})", r, [f"run --service --label NAME --group {SID}",
                                                                 "60 min", "Stop it when done"])
# control: a heavy step beside the server still gets the heavy advice, and --enforce still blocks it
o = _hook_out("Bash", "npm run build && npm run dev", True)
ok = o.get("permissionDecision") == "deny" and "submit --prio batch" in o.get("permissionDecisionReason", "")
extra.append(ok)
print(("ok   " if ok else "FAIL ") + "control: a heavy step beside a server gets the heavy advice and the block")
# a heavy step that is itself a server (consult round 9): --enforce still blocks it, but the way out is the service
# form - submit + wait would wait for a server that never ends
for cmd in ("uvicorn app:app --workers 4", "hypercorn app:app --workers 4", "python -m uvicorn app:app --workers=4",
            "npm run dev -- --workers 4"):
    for enforce in (True, False):
        o = _hook_out("Bash", cmd, enforce)
        r = o.get("permissionDecisionReason", "") + o.get("additionalContext", "")
        ok = (("run --service" in r and "wait TICKET" not in r and "Advice only" not in r)
              and (o.get("permissionDecision") == "deny") == enforce)
        extra.append(ok)
        print(("ok   " if ok else "FAIL ") + f"heavy server `{cmd}` (enforce={enforce}): "
              f"{'blocked' if enforce else 'advised'}, pointed at run --service, never at submit + wait"
              + ("" if ok else f"  -> {o}"))
# control: a heavy step BESIDE a server is not a heavy server - it keeps the heavy advice and the block
o = _hook_out("Bash", "pytest -n 4 && uvicorn app:app", True)
ok = o.get("permissionDecision") == "deny" and "submit --prio batch" in o.get("permissionDecisionReason", "")
extra.append(ok)
print(("ok   " if ok else "FAIL ") + "control: `pytest -n 4 && uvicorn app:app` keeps the heavy advice and the block")
# the service limit shown is the configured one, never above max_ttl_min
with open(os.path.join(os.environ["LOADQ_HOME"], "config.json"), "w", encoding="utf-8") as fh:
    json.dump({"service_ttl_min": 30}, fh)
r = _hook_out("Bash", "npm run dev").get("additionalContext", "")
os.remove(os.path.join(os.environ["LOADQ_HOME"], "config.json"))
ok = "30 min" in r and "60 min" not in r
extra.append(ok)
print(("ok   " if ok else "FAIL ") + "server advice: the configured service_ttl_min (30) is the one shown")
# consult round 14: an installed loadq is loadq.exe; the hook's own advice names it by full path, and a retry that
# follows the advice must not be flagged again (the wrapper patterns knew loadq and loadq.py only)
for cmd, ps in (('"C:/Program Files/lq x/bin/loadq.exe" run --service --label web -- npm run dev', False),
                ('"C:/Users/u/AppData/Local/loadq/bin/loadq.exe" submit --prio batch -- pytest -q', False),
                ('& "C:\\Users\\u\\AppData\\Local\\loadq\\bin\\loadq.exe" submit --prio batch -- pytest -q', True),
                ('L="C:/x/loadq.exe"; "$L" submit -- pytest -q', False),
                ('loadq.exe run -- cargo build', False)):
    o = _hook_out("PowerShell" if ps else "Bash", cmd, True)
    ok = o.get("permissionDecision") != "deny" and not o.get("additionalContext")
    extra.append(ok)
    print(("ok   " if ok else "FAIL ") + f"loadq.exe wrapper passes: `{cmd}`" + ("" if ok else f"  -> {str(o)[:160]}"))
o = _hook_out("Bash", '"C:/x/notloadq.exe" run -- pytest -q', True)
ok = o.get("permissionDecision") == "deny"
extra.append(ok)
print(("ok   " if ok else "FAIL ") + "control: another program named like it (notloadq.exe) is still blocked")
# The installed hook's shell filter runs first: a command it does not match never reaches the parser above, so
# every command the parser flags must also pass the filter (consult round 14: `go test`, `python -m unittest`
# and `--jobs N` were parser-heavy but filtered out). The bash `case` globs, read as fnmatch patterns, against
# the hook's JSON input; measure/r23_checks.py runs the real bash line on a few of them.
import fnmatch as _fn
def _glob(p):
    """A bash case pattern (as hook_entries writes it) as an fnmatch pattern: \\x is a literal x, "..." quotes."""
    p, out, i, q = p.replace("\\\\", "\\"), "", 0, False
    while i < len(p):
        ch = p[i]
        if ch == "\\" and i + 1 < len(p):
            nx = p[i + 1]
            out += "[" + nx + "]" if nx in "*?[" else nx
            i += 2
            continue
        if ch == '"':
            q = not q
            i += 1
            continue
        out += ("[" + ch + "]" if (q and ch in "*?[") else ch)
        i += 1
    return out


_pats = [_glob(p) for p in lq.HEAVY_PATTERNS.split("|")]
_srv = servers + ps_servers
for cmd in sorted(set(heavy + _srv)):
    if not lq.is_heavy(cmd) and not lq.is_heavy_server(cmd):
        continue
    js = json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd}})
    ok = any(_fn.fnmatchcase(js, p) for p in _pats)
    extra.append(ok)
    if not ok:
        print(f"FAIL shell filter skips `{cmd}`, which the parser flags as heavy")
print(f"ok   shell filter vs parser: {sum(1 for c in set(heavy + _srv) if lq.is_heavy(c) or lq.is_heavy_server(c))} "
      "flagged commands checked")
bad += extra.count(False)
print(f"\n{len(heavy) + len(light) + len(extra) - bad}/{len(heavy) + len(light) + len(extra)} pass")
sys.exit(1 if bad else 0)
