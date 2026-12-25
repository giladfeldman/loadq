# loadq

One queue for heavy work on a Windows machine, shared by every Claude Code session (and anything else you run).
Test suites, builds and dev servers wait their turn for memory and CPU instead of all starting at once and
freezing the machine.

Windows 10 (1903) or later, x64. Per user, no admin rights. AGPL-3.0-only.

## Install

Open a Windows PowerShell window (Start menu, type PowerShell) and paste this line there. Do not paste it into
the Win+R Run box: never run a downloaded script from there, for any program (security tools rightly treat that
as a scam pattern).

```powershell
irm https://github.com/giladfeldman/loadq/releases/latest/download/install.ps1 | iex
```

The installer's SHA-256 is in `SHA256SUMS.txt` of the [latest release](https://github.com/giladfeldman/loadq/releases/latest).
To check it before running anything, or to install without piping a script into PowerShell, see
[INSTALL.md](docs/INSTALL.md). The installer checks the program's own SHA-256 against the release's `SHA256SUMS.txt`.

It asks before each change: adding loadq to your PATH, Start menu and desktop shortcuts, the two Claude Code
hooks, and a 15-minute background task. Every change is recorded and undone by the uninstaller.

## Quick start

```powershell
loadq status                                         # memory, CPU budget, what runs and what waits
loadq run --cpu 2 -- python -m pytest -q             # wait for room, then run it here
loadq submit --prio batch -- python -m pytest -q     # queue it and return a ticket at once
loadq wait TICKET --timeout 540                      # the result, or exit 3 while it is still queued or running
```

The queue window (Start menu > loadq) shows the same live: what runs, what waits and why, each run's
command, folder, process tree and output, and lets you raise, start now, lower or cancel several at once. Click a
column header to sort; the search box (Ctrl+F) matches name, session, command, folder, ticket and state. The
Priorities tab lists every project and session with work in the queue (or a priority set) and raises, lowers or
resets a whole project or session in one click; right-click one to start all its waiting runs, move them to the
front or back, set its priority (higher, for 2 hours, normal, lower, remove), show its runs in the Queue tab, copy
its folder or cancel its waiting runs. Drag a column edge to resize it, right-click the headings to hide or show columns, and
`A-` / `A+` (or Ctrl and + / - / 0) change the text size; all three are remembered. The CPU token limit box sets
the token limit.

## How it works

- **A budget, not a lock.** Each run asks for CPU tokens (default 1; `--cpu N`) and an expected memory size
  (`--mem MB`, learned from past runs of the same command). A run starts when the machine keeps at least the
  memory floor free (3 GB by default; `loadq set-floor GB`) and the CPU budget allows it (`loadq set-tokens N`).
  A running run is charged what it really uses (plus 25%, in quarter tokens), so an idle run does not hold a whole
  token; booked tokens stay under twice the limit, and nothing new starts while the whole machine is over 85% busy.
- **One large request does not hold up the line.** The first request that cannot start gets a reserved start time;
  later runs start only if they end before it or fit beside it (EASY backfilling), and after 90 minutes only runs
  that end before it pass.
- **Priorities and fairness.** `interactive`, `normal`, `batch`; a waiting run is raised one level every 10
  minutes, and a run that has waited an hour gets the next big slot. A whole project or session can rank one step
  higher or lower (`loadq bump --project` / `--session`, or the window's Priorities tab), including runs queued
  there later by new sessions.
- **Your cancel sticks.** When you cancel a session's run from the window or a terminal, a session's new run of
  the same command in that folder is refused for 24 hours (you can still run it yourself) unless the session passes `--after-cancel` after asking you.
- **Everything is contained.** A run is a Windows Job Object: when it ends, is cancelled, or passes its time
  limit (60 minutes by default, `--ttl-min`), its whole process tree ends with it. Servers a test needs run with
  `run --service`, which reserves memory only and expires.
- **Claude Code integration** (optional hooks): before Claude runs a heavy command, loadq checks whether there
  is room. If not, Claude is told to queue it with `loadq submit` and to collect the result with `loadq wait`,
  so its session is not blocked while it waits. When a session ends, its queued runs and leftover programs are
  cleared. Light commands are filtered by the shell and never start loadq.
- **It tells sessions what happened to their work.** When a session's queued run is started early or cancelled
  from the window or another session, or a submitted run has waited an hour or two, loadq leaves that session a
  note. The session reads it with its next shell command (through the hook) or in `loadq wait`'s output.
- **Presenting mode.** While the laptop projects (or `loadq present on`), heavy queued runs wait.
- **It explains itself.** `loadq detail ID` says why a run waits; `loadq analyze` lists what slows the queue
  (idle runs holding memory, over-booked memory, sessions blocked on a wait, pile-ups) and what would help;
  `loadq trace` shows every decision.

All commands and flags: [COMMANDS.md](docs/COMMANDS.md).

## Estimates

`status` and the window show an estimated start time for each waiting run. It comes from past runs of the same
command in the same folder (labelled "history"); for work loadq has never seen, `run --expect-min N` gives a
declared estimate (labelled "declared"). With neither, no estimate is shown rather than a guess.

## Settings

`%LOCALAPPDATA%\loadq\config.json`, all optional. The ones most people change:

| Setting | Default | What it does |
|---|---|---|
| `mem_floor_mb` | 3072 | memory kept free; `loadq set-floor GB` changes it |
| `cpu_tokens` | 10 | the CPU budget shared by all runs |
| `max_ttl_min` | 60 | longest a run may take before it is stopped |
| `default_mem_mb` | 1024 | memory assumed for a run with no history and no `--mem` |
| `present_auto` | true | presenting mode switches on by itself while projecting |
| `session_end_docker` | report | compose containers a session started: `stop`, `report` or `off` (loadq infers which containers a session started from their folder and start time, so it only reports unless you choose `stop`) |
| `projects_root` | (none) | the folder holding your projects; sessions there are named by sub-folder |
| `launcher` | (none) | a `loadq.py` to name in Claude's advice instead of the installed `loadq.exe` |
| `issue_logger` | (none) | a command (as a list) that receives recurring self-check issues |

The rest (aging, quick lane, big slot, hog watch) are described in [COMMANDS.md](docs/COMMANDS.md#settings).
Data stays in `%LOCALAPPDATA%\loadq`: the queue state, a record of decisions (`trace.jsonl`, rotated) and daily
reports. Nothing is sent anywhere.

## Reporting a problem

`loadq doctor` runs the self-check. `loadq doctor --bundle` writes a zip for a bug report: the version,
Windows version and machine size, your settings (folders and programs only as "set"), the self-check result,
the queue as numbers, and the last 500 events with commands, folders and labels removed and session names
replaced by id1, id2, ...; your home folder, user name, computer name, email addresses and any other path are
replaced with placeholders. Open it and check it before attaching it to an
[issue](https://github.com/giladfeldman/loadq/issues).

## Uninstall

```powershell
& "$env:LOCALAPPDATA\loadq\setup.ps1" -Uninstall
```

Or Settings > Apps > loadq. It removes exactly what the installer added (PATH entry, shortcuts, hooks, task)
and keeps your queue history; add `-RemoveData` to delete that too.

## Known issues

- The program is not code-signed yet, so Windows SmartScreen or antivirus may warn on first start.
- Windows only.
- Estimates need a few past runs of the same command before they appear.

## Licence and citation

AGPL-3.0-only ([LICENSE](LICENSE)). If you use loadq in research, please cite it ([CITATION.cff](CITATION.cff)).
