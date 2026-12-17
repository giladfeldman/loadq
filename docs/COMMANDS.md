# loadq commands

`loadq <command> --help` prints the same, with every option.

## Running work

| Command | What it does |
|---|---|
| `loadq run [options] -- COMMAND` | wait for room, then run COMMAND here, contained in a Job Object |
| `loadq submit [options] -- COMMAND` | queue COMMAND and return a ticket at once; the same work submitted again returns the same ticket (`--new` runs it again) |
| `loadq wait TICKET --timeout 540` | the command's own exit code and output tail when done; exit 3 while still queued or running |
| `loadq cancel TICKET` | stop a ticket, queued or running; a cancel you make from a terminal or the window (outside a Claude Code session) sticks: a Claude Code session's new run of the same command in that folder is refused for 24 h (you can still run it yourself). Only background tickets can be cancelled this way; a foreground `loadq run` is stopped in its own session and leaves no such record |

Options of `run` and `submit`:

| Option | Meaning |
|---|---|
| `--cpu N` | CPU tokens (default: the command's own `-n` / `--workers` / `-j`, else 1) |
| `--mem MB` | memory this run expects to use (default: learned from past runs, else `default_mem_mb`) |
| `--mem-cap-mb MB` | stop the tree if it grows past this (default: 3x its measured peak, 4-12 GB) |
| `--prio interactive\|normal\|batch` | priority (default normal) |
| `--group NAME` | runs in one group share a place in line |
| `--label TEXT` | a name shown in `status` and the window |
| `--max-wait MIN` | give up after waiting this long (exit 75) |
| `--hard-cap` | enforce the CPU width with a Job Object rate cap |
| `--service` | a long-lived server a test needs: memory only, no CPU tokens, expires |
| `--quick` | a small run known to take under a minute: may use the quick lane |
| `--ttl-min MIN` | stop the whole tree after this many minutes (default 60) |
| `--expect-min MIN` | your estimate of the run time, used for start estimates until loadq has history |
| `--keep-after-session` | keep running when the Claude Code session that started it ends |
| `--after-cancel` | run it although the user cancelled this command here in the last 24 h (only once the user agreed); this also lifts the block |

Exit codes: 75 gave up waiting (`--max-wait`) · 124 reached its time limit · 127 command not found · 130 its
session ended. `wait`: the command's own code when done (a command's own exit 3 is returned as 1, with a
note), 3 still queued or running, 4 runner lost, 2 no such ticket.

## Seeing and steering the queue

| Command | What it does |
|---|---|
| `loadq status [--json] [--fast]` | budget, memory, what runs and waits, estimated starts; `--fast` skips the CPU sample and session names |
| `loadq detail ID [--json]` | one entry: why it waits, command, folder, run-time estimate, process tree, output tail |
| `loadq analyze [--json]` | what slows the queue now and what would help |
| `loadq bump ID [--prio LEVEL]` | raise a waiting entry one priority level, or to LEVEL |
| `loadq bump --project [FOLDER] [--prio LEVEL] [--hours H]` | a whole project (default: the project of this folder; a name under `projects_root` works): every run queued in it, now or later, by any session, ranks one step higher (`batch`: lower); `--clear` removes it |
| `loadq bump --session [ID]` | the same for one session (default: this one); a session setting wins over its project's |
| `loadq bump ID --project` / `--session` | the project or session of that entry (what the window's right-click menu uses) |
| `loadq bump --list` | the project and session priorities in force |
| `loadq start-now ID` | start a waiting entry at once, past the rules (warns when memory would drop under the floor) |
| `loadq pause [--hours H]` | hold every new start (running work goes on) until `loadq resume`, or for H hours |
| `loadq resume` | end a pause |
| `loadq set-floor GB` | how much memory the queue keeps free |
| `loadq set-tokens N` | how many CPU tokens queued runs may use, 1 to the number of logical processors (also the window's CPU token limit box) |
| `loadq history [--n N] [--json]` | wait, run time and peak memory of recent runs |
| `loadq width` | how many parallel workers a run may use now (also in `LOADQ_WIDTH` inside a run) |
| `loadq present on\|off\|status [--hours H]` | presenting mode: heavy queued runs wait while you present |

## Machine health

| Command | What it does |
|---|---|
| `loadq hogs [--hours H] [--all]` | process trees using CPU or memory for an hour or more |
| `loadq orphans [--min-age MIN] [--kill] [--log] [--quiet]` | leftover process trees of ended sessions (report; `--kill` stops them) |
| `loadq who [--seconds S] [--top N]` | which session or program starts the machine's short-lived programs |
| `loadq reap` | clear queue entries whose process has ended |
| `loadq doctor [--fix] [--bundle [ZIP]]` | self-check; `--fix` applies the safe fixes (and rewrites loadq's own hooks when an older loadq wrote them; a backup of settings.json comes first); `--bundle` writes a bug-report zip |
| `loadq report [--no-canary]` | write today's measured report to `%LOCALAPPDATA%\loadq\reports` |
| `loadq trace [--ticket T] [--session S] [--lease L] [--ev EVENTS] [--since MIN] [--last N] [--json] [--spin]` | every queue decision, wait call and stop; `--spin` finds polling loops around `wait` |

## Wiring

| Command | What it does |
|---|---|
| `loadq setup hooks [--show] [--remove]` | add (or remove) the two Claude Code hooks in `settings.json`; `--show` prints them and writes nothing |
| `loadq setup tick [--show] [--remove]` | register (or remove) the 15-minute background task, run without a window |
| `loadq hook pre-tool [--enforce] [--enforce-servers]` | what the PreToolUse hook runs; `--enforce-servers` blocks a dev server started outside `run --service` |
| `loadq session-end` | what the SessionEnd hook runs: clears the ended session's queued runs and leftovers |
| `loadq tick` | what the background task runs |
| `loadq install [--rollback]` | for a source checkout: make this copy the one every caller runs, after its checks pass |
| `loadq version` | the version |
| `loadq --self-test` | for a source checkout: run every check suite |

## Settings

`%LOCALAPPDATA%\loadq\config.json`. Defaults:

| Setting | Default | Meaning |
|---|---|---|
| `cpu_tokens` | logical processors - 4 (at least 2) | CPU budget shared by all runs (`loadq set-tokens N`, at most the logical processors); a running run counts its measured use plus 25%, in quarter tokens |
| `burst_factor` | 2.0 | runs' booked tokens may reach this many times `cpu_tokens` (idle runs can wake and take theirs back) |
| `busy_stop` | 0.85 | no new runs start while the whole machine's CPU is busier than this |
| `charge_grace_s` | 300 | seconds after a run starts before its live CPU charge may fall below what it booked |
| `reserve_strict_s` | 5400 | after this long waiting, the reserved run lets only runs that end before its start time pass |
| `mem_floor_mb` | 3072 | memory kept free |
| `commit_reserve_mb` | 4096 | committed-memory headroom kept free |
| `default_mem_mb` | 1024 | memory assumed for a run with no history and no `--mem` |
| `lane_mem_mb` | 2048 | runs at most this size may use the small-task lane |
| `min_lane` | 2 | small-task places kept open |
| `aging_s` | 600 | every this many seconds of waiting lifts a run one priority step |
| `big_after_s` | 3600 | a run waiting this long gets the next big slot |
| `big_ease_s`, `big_floor_mb`, `big_drain_s` | 3600, 1024, 3600 | how the big slot is made room for |
| `hold_max_s` | 7200 | longest a run that no ending run can make room for keeps medium runs back |
| `notice_wait_min`, `notice_long_wait_min` | 60, 120 | when a long wait is reported |
| `max_ttl_min`, `task_ttl_min`, `service_ttl_min` | 60 | time limits |
| `task_mem_cap_mb`, `mem_cap_floor_mb` | 12288, 4096 | memory cap bounds |
| `quick_mem_mb`, `quick_ttl_min`, `quick_floor_mb`, `quick_slots` | 512, 5, 1024, 1 | the quick lane |
| `present_auto`, `present_extended` | true, false | presenting detection; `extended` also counts an extended display |
| `present_mem_mb`, `present_cpu`, `present_tokens`, `present_default_h` | 512, 1, 2, 4 | limits while presenting |
| `hog_min`, `hog_cores`, `hog_mb`, `hog_gap_min` | 60, 0.5, 1024, 35 | what `hogs` reports |
| `long_run_s`, `recent_start_s`, `ack_s`, `poll_s` | 1800, 60, 30, 1.0 | internal timings |
| `session_end_docker` | report | compose containers a session started: `stop`, `report` or `off` (loadq infers which containers a session started from their folder and start time, so it only reports unless you choose `stop`) |
| `projects_root` | (none) | folder holding your projects (also `LOADQ_PROJECTS_ROOT`) |
| `launcher` | (none) | a `loadq.py` to name in Claude's advice instead of the installed program |
| `issue_logger` | (none) | a command as a list, e.g. `["python", "C:/tools/issues.py"]`, given `add --title ...` for each recurring self-check issue |

Environment: `LOADQ_HOME` (data folder), `LOADQ_WIDTH` (set inside a run), `CLAUDE_CONFIG_DIR` (where Claude
Code's `settings.json` is), `LOADQ_TASK_NAME` (the background task's name).
