# Security

Please report a vulnerability privately through GitHub's
[private vulnerability reporting](https://github.com/giladfeldman/loadq/security/advisories/new), not in a
public issue. You can expect a first answer within a week.

What loadq can do on your machine, so you can judge a report's reach:

- It runs only the commands you (or a Claude Code session) give it, as your user, with no elevation.
- It stops process trees it started; `loadq orphans --kill` and session-end clean-up stop leftover trees of
  ended Claude Code sessions, and `start-now`/`cancel` act only on queue entries.
- The installer changes only your user's PATH, shortcuts, the Claude Code `settings.json` (after a backup) and
  one scheduled task, and records each change.
- It makes no network connections. The installer downloads only from this repository's releases.

Only the latest release gets fixes.
