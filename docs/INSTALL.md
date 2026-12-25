# Installing loadq

Windows 10 (1903) or later, x64. Everything installs for your user only; no admin rights are needed.

## One line

In Windows PowerShell:

```powershell
irm https://github.com/giladfeldman/loadq/releases/latest/download/install.ps1 | iex
```

The installer downloads the release zip and `SHA256SUMS.txt`, checks the zip's SHA-256 against that file, and
installs nothing on a mismatch. It then asks before each change:

| Change | Where | Undone by the uninstaller |
|---|---|---|
| the program | `%LOCALAPPDATA%\loadq\app-<version>`, reached through `%LOCALAPPDATA%\loadq\bin` | yes |
| PATH | your user PATH gets `%LOCALAPPDATA%\loadq\bin` | yes |
| shortcuts | Start menu and (if you say yes) desktop: the queue window | yes |
| Claude Code hooks | two entries in `~/.claude/settings.json` (or `CLAUDE_CONFIG_DIR`); a backup is written first | yes |
| background task | `loadq-tick`, every 15 minutes, runs without a window | yes |
| uninstall entry | Settings > Apps > loadq | yes |

Every change is recorded in `%LOCALAPPDATA%\loadq\install.json`.

## Checking the installer first

Download it, compare its SHA-256 with the line for `install.ps1` in `SHA256SUMS.txt` of the [latest release](https://github.com/giladfeldman/loadq/releases/latest), then run it:

```powershell
$f = "$env:TEMP\loadq-install.ps1"
Invoke-WebRequest -UseBasicParsing https://github.com/giladfeldman/loadq/releases/latest/download/install.ps1 -OutFile $f
(Get-FileHash $f -Algorithm SHA256).Hash
```

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "$env:TEMP\loadq-install.ps1"
```

## From a downloaded zip (no download by the installer)

Download `loadq-<version>-windows-x64.zip`, `SHA256SUMS.txt` and `install.ps1` from the
[releases page](https://github.com/giladfeldman/loadq/releases) into one folder, then:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -Zip .\loadq-1.0.0-windows-x64.zip
```

## Without questions

`-Yes` accepts every default. Each change can also be set on its own: `-AddToPath`, `-StartMenu`, `-Desktop`,
`-Hooks`, `-Tick`, each `ask`, `yes` or `no`. For example, the program and PATH only:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -Yes -Desktop no -Hooks no -Tick no
```

The hooks and the task can be added later: `loadq setup hooks`, `loadq setup tick` (`--show` prints what
would be written; `--remove` takes it out).

## Updating

Run the one line again. The new version goes into its own `app-<version>` folder and `bin` is switched to it;
your queue history and settings stay.

## Uninstalling

The zip carries its own copy of the installer as `loadq\setup.ps1`; the install keeps it at
`%LOCALAPPDATA%\loadq\setup.ps1` for uninstalling, so removal never needs a second download.

```powershell
& "$env:LOCALAPPDATA\loadq\setup.ps1" -Uninstall
```

Add `-RemoveData` to delete the queue history and settings as well.

## From source

Python 3.9 or later, no other packages:

```powershell
git clone https://github.com/giladfeldman/loadq
python loadq\src\loadq.py status
```

To make the hooks call your checkout, set `launcher` in `%LOCALAPPDATA%\loadq\config.json` to the full path of
`src\loadq.py`, then run `python src\loadq.py setup hooks`.
