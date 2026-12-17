# Privacy

loadq sends nothing anywhere. There is no telemetry, no update check and no account.

What it keeps, all in `%LOCALAPPDATA%\loadq` on your machine:

- the queue state and run history (commands, folders, labels, times, peak memory), used for estimates;
- `trace.jsonl`, a record of queue decisions, rotated by size;
- daily reports;
- `notices`, short notes for Claude Code sessions about their queued work, one small file per note, deleted once read, when the session ends, or after a day unread.

`loadq doctor --bundle` writes a zip only when you ask for it, to a place you choose, for you to attach to a bug
report yourself. Commands, folders and labels are removed from it; settings that name a folder or a program
show only that they are set; session and group names become id1, id2, ...; your home folder, user name,
computer name, email addresses and any other path are replaced with placeholders. Open it and check it before
you share it.

Uninstalling with `-RemoveData` deletes all of it.
