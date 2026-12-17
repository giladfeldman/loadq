# Contributing

Bug reports, measurements and pull requests are welcome.

## Reporting a bug

Please attach the output of `loadq doctor --bundle` (a zip; open it and check it first, see the README) and say
what you ran, what you expected and what happened.

## Working on the code

The whole queue is one file, `src/loadq.py`, standard library only (Python 3.9 or later). The queue window is a
Tauri 2 app in `gui/` (Rust + plain HTML/JS); it reads `loadq status --json` and calls the same commands.

Run the checks before a pull request:

```powershell
python src\loadq.py --self-test
```

It runs every suite in `measure/` (each prints `N/N passed`) and needs about 4 GB of free memory. A single
suite: `python measure\r21_checks.py`.

Rules the code keeps:

- **No visible windows.** Every child process starts with `CREATE_NO_WINDOW`; the background task runs under
  `conhost.exe --headless`. `measure/nowindow_check.py` checks a launcher.
- **A check is watched failing once.** A new check must fail on the code before your change (or on a deliberately
  broken copy), then pass after it.
- **Fix the class.** When you fix a bug, name the mechanism in one sentence and check every other place it can
  reach, with one check each.
- **Nothing leaves the machine.** loadq sends no data anywhere.

Building the release zip (needs PyInstaller, and Rust + the Tauri CLI for the window):

```powershell
python packaging\build_release.py --build-gui
python packaging\test_install.py tmp\release\loadq-<version>-windows-x64.zip
python packaging\test_buildscan.py
```

`--build-gui` builds the window with your home folder removed from the paths the compiler stores; the build then
refuses to write the zip if your user name or home folder is still inside any file.

By contributing you agree that your contribution is licensed under AGPL-3.0-only.
