# Changelog

## 1.0.0 (2026-12-14)

First public release.

- Review fixes (2026-12-17): the window loads even when its saved column settings are damaged; a 0.0 time counts as a time in wait estimates and the advice list; the booked-burst limit counts a charge that rose above its booking; a large request held only because the machine is busy takes no reservation. r29 33, test_window 46.
- One large request no longer holds back everything else (2026-12-17, using the standard
  scheduling answer, EASY backfilling): the first request that cannot start gets a reserved start time, within
  the running runs' time limits; a later run starts now only if it ends before then or fits beside it. After
  90 minutes of waiting only runs that end before its start time pass, so it is never starved.
- CPU tokens count what runs really use: a run's charge follows its measured CPU plus 25%, in quarter tokens (an
  idle 1-token run no longer holds a whole token). Two limits keep the laptop responsive when idle runs wake
  together: booked tokens at most twice the limit, and no new starts while the machine's CPU is over 85% busy.
  `loadq set-tokens N` and a box in the window set the limit (at most the logical processors).
- The window: right-click a project or session in the Priorities tab to start all its waiting runs, move them to
  the front or back, set its priority (also for 2 hours), show only its runs in the Queue tab, copy its folder or
  cancel its waiting runs; the queue table fits the window, columns resize and hide; text size A-/A+.

- One queue for heavy work shared by every Claude Code session: CPU tokens, a memory floor, priorities with
  aging, a big slot for long waits, a quick lane for short runs.
- `run`, `submit`/`wait`/`cancel`, `--service` for servers a test needs; every run in a Job Object with a time
  limit and a memory cap.
- A cancel you make from a terminal or the window sticks: a session's new run of the same command in that folder is
  refused for 24 h (you can still run it yourself) unless the session passes `--after-cancel` (after you agreed; it lifts the block), and the session's note
  says so. A live copy of the same work still re-attaches; clean-up at session end never counts as your cancel.
- The window's Priorities tab: every project and session with work in the queue or a priority set, with its
  setting, waiting and running counts, and Higher / Normal / Lower / Remove buttons (`status --json` carries it as
  `priorities`; `bump --project NAME --clear` also removes a setting whose folder is gone).
- The window shows awake time beside clock time for a run (the time limit counts awake time), and marks a
  project or session priority "not applied" on entries an older loadq copy queued.
- Steering: `bump` (one entry, or a whole project or session with `--project` / `--session`: every run queued there now or later, by any session, ranks one step higher), `start-now`, `pause`/`resume`, `set-floor`, `present`.
- Explaining: `status` with estimated starts (from history, or `--expect-min`), `detail`, `analyze`,
  `history`, `trace`.
- Machine health: `hogs`, `orphans`, `who`, `doctor` (`--fix`, `--bundle`).
- Claude Code hooks (`setup hooks`) and a windowless background task (`setup tick`).
- The queue window: live table with a project / session priority column and a task priority column (own and ranked), right-click raise of a whole project or session, multi-select actions, sorting by any column, search, grouping by
  session/folder/status, detail pane with process tree and output, Analyze, tray icon with finish alerts, one
  instance only.
- Notes to sessions: a session is told when its queued work is started early, cancelled by someone else, or
  waits long; delivered on its next shell command (hook) or by `loadq wait`.
- Careful with what is yours: `setup hooks` changes only loadq's own commands in `settings.json` (your hooks,
  formatting and edits made meanwhile stay); a scheduled task of the same name that is not loadq's is never
  replaced or removed; closing a session only reports leftover Docker containers unless you set
  `session_end_docker` to `stop`.
- One-line installer with SHA-256 checks, PATH, shortcuts, an uninstaller that reverses every change.
- Hardening from the release review: a note is delivered once even when two readers meet; `doctor` finds loadq hooks written by an older version (`doctor --fix` rewrites them); `--hours` must be above 0; the hook's filter catches every spelling of PowerShell's `-EncodedCommand` (`-e`, `-ec`, `-en...`) and no longer starts loadq for `-Encoding`; `status --json` gives each waiting entry its place in line (`queue_pos`); `detail` applies project and session priorities; setup removes program folders an earlier setup did not record.
