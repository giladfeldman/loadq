# loadq installer for Windows: per user, no admin, nothing outside your user profile.
# SPDX-License-Identifier: AGPL-3.0-only
#
#   Install:    irm https://github.com/giladfeldman/loadq/releases/latest/download/install.ps1 | iex
#   No prompts: & ([scriptblock]::Create((irm https://github.com/giladfeldman/loadq/releases/latest/download/install.ps1))) -Yes
#   Uninstall:  & "$env:LOCALAPPDATA\loadq\setup.ps1" -Uninstall
#
# What it does, each step asked first (or answered by -Yes / the -AddToPath ... switches):
#   1. downloads loadq-<version>-windows-x64.zip and SHA256SUMS.txt from ONE GitHub release, checks the SHA-256,
#      unpacks to a new %LOCALAPPDATA%\loadq\app-<version>-<id> folder, checks it starts, and only then points
#      %LOCALAPPDATA%\loadq\bin at it. setup.ps1 (this script, kept for uninstall) comes from inside the checked zip.
#   2. adds %LOCALAPPDATA%\loadq\bin to your user PATH
#   3. Start menu and desktop shortcuts for the queue window
#   4. the two Claude Code hooks (shown before they are written; a backup of settings.json is kept)
#   5. the 15-minute background task (no window)
# Every change is journaled in %LOCALAPPDATA%\loadq\install.json (with what was there before); -Uninstall reverses
# exactly those changes, keeps the journal for anything it could not undo, and keeps your queue history unless you
# add -RemoveData.
# This file is ASCII only: Windows PowerShell 5.1 reads a file without a byte-order mark as the ANSI code page.
param(
    [switch]$Uninstall,
    [switch]$Yes,
    [ValidateSet('ask', 'yes', 'no')][string]$AddToPath = 'ask',
    [ValidateSet('ask', 'yes', 'no')][string]$StartMenu = 'ask',
    [ValidateSet('ask', 'yes', 'no')][string]$Desktop = 'ask',
    [ValidateSet('ask', 'yes', 'no')][string]$Hooks = 'ask',
    [ValidateSet('ask', 'yes', 'no')][string]$Tick = 'ask',
    [switch]$RemoveData,
    [string]$Zip = '',
    [string]$Sha256 = ''
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'   # Windows PowerShell 5.1 downloads many times slower while drawing progress
$Repo = 'giladfeldman/loadq'
$Tag = '__LOADQ_TAG__'   # build_release.py sets the release's tag in the copy attached to a release
$Schema = 1

# Test overrides (a throwaway profile): every write this script makes can be pointed elsewhere.
$RegRoot = if ($env:LOADQ_SETUP_REGROOT) { $env:LOADQ_SETUP_REGROOT } else { 'HKCU:' }
$EnvKey = "$RegRoot\Environment"
$UninstKey = "$RegRoot\Software\Microsoft\Windows\CurrentVersion\Uninstall\loadq"
$Root = Join-Path $env:LOCALAPPDATA 'loadq'
$Bin = Join-Path $Root 'bin'
$Journal = Join-Path $Root 'install.json'

function Say([string]$m) { Write-Host $m }
function Fail([string]$m) { Write-Host "loadq setup: $m" -ForegroundColor Red; throw "loadq setup: $m" }

function Ask([string]$choice, [string]$question, [bool]$recommended) {
    if ($choice -eq 'yes') { return $true }
    if ($choice -eq 'no') { return $false }
    if ($Yes) { return $recommended }
    $hint = if ($recommended) { '[Y/n]' } else { '[y/N]' }
    $a = Read-Host "$question $hint"
    if ([string]::IsNullOrWhiteSpace($a)) { return $recommended }
    return $a.Trim().ToLower().StartsWith('y')
}

function Read-Journal {
    if (Test-Path $Journal) {
        $j = Get-Content -Raw $Journal | ConvertFrom-Json
        if ($j.schema -gt $Schema) { Fail "install.json is from a newer setup (schema $($j.schema)); use that version's setup.ps1" }
        return $j
    }
    return [pscustomobject]@{ schema = $Schema; version = ''; items = @() }
}

function Write-Journal($j) {
    $tmp = "$Journal.tmp"
    [IO.File]::WriteAllText($tmp, ($j | ConvertTo-Json -Depth 6), (New-Object Text.UTF8Encoding($false)))
    Move-Item -Force $tmp $Journal
}

function Get-Item0($j, [string]$kind) { @($j.items | Where-Object { $_.kind -eq $kind }) | Select-Object -First 1 }

function Set-Item0($j, [string]$kind, [hashtable]$fields) {
    $keep = @($j.items | Where-Object { $_.kind -ne $kind })
    $j.items = $keep + @([pscustomobject]$fields)
    Write-Journal $j
}

function Remove-Item0($j, [string]$kind) {
    $j.items = @($j.items | Where-Object { $_.kind -ne $kind })
    Write-Journal $j
}

# ---------------------------------------------------------------- PATH (the value's text and kind round-trip)
function Get-PathState {
    # exists: is there a Path value; kind: String or ExpandString; raw: its text, %VARS% unexpanded
    if (-not (Test-Path $EnvKey)) { return @{ key = $false; exists = $false; kind = ''; raw = '' } }
    $k = Get-Item $EnvKey
    if (-not ($k.GetValueNames() -contains 'Path')) { return @{ key = $true; exists = $false; kind = ''; raw = '' } }
    return @{ key = $true; exists = $true; kind = [string]$k.GetValueKind('Path');
              raw = [string]$k.GetValue('Path', '', 'DoNotExpandEnvironmentNames') }
}

function Send-EnvChanged {
    if ($env:LOADQ_SETUP_REGROOT) { return }
    # tell running programs (Explorer, new terminals) that PATH changed
    $sig = '[DllImport("user32.dll", CharSet=CharSet.Auto)] public static extern IntPtr SendMessageTimeout(IntPtr h, uint m, UIntPtr w, string l, uint f, uint t, out UIntPtr r);'
    $t = Add-Type -MemberDefinition $sig -Name LoadqEnv -Namespace LoadqSetup -PassThru
    $r = [UIntPtr]::Zero
    [void]$t::SendMessageTimeout([IntPtr]0xffff, 0x1A, [UIntPtr]::Zero, 'Environment', 2, 3000, [ref]$r)
}

function Set-RawPath([string]$value, [string]$kind) {
    if (-not (Test-Path $EnvKey)) { New-Item -Path $EnvKey -Force | Out-Null }
    if ($kind -ne 'String') { $kind = 'ExpandString' }
    Set-ItemProperty -Path $EnvKey -Name Path -Value $value -Type $kind
    Send-EnvChanged
}

function Test-InPath([string]$raw, [string]$dir) {
    $want = $dir.TrimEnd('\').ToLower()
    foreach ($p in ($raw -split ';')) {
        if ($p.Trim().TrimEnd('\').ToLower() -eq $want) { return $true }
    }
    return $false
}

# The text with our one entry taken out and every other entry (empty ones too) left exactly as it is.
function Remove-PathEntry([string]$raw, $it) {
    $added = if ($it.added) { [string]$it.added } else { ';' + $it.value }
    if ($raw.Length -ge $added.Length -and $raw.EndsWith($added, [StringComparison]::OrdinalIgnoreCase)) {
        return $raw.Substring(0, $raw.Length - $added.Length)
    }
    $parts = [Collections.ArrayList]@($raw -split ';')
    $want = ([string]$it.value).TrimEnd('\').ToLower()
    for ($i = 0; $i -lt $parts.Count; $i++) {
        if (([string]$parts[$i]).Trim().TrimEnd('\').ToLower() -eq $want) { $parts.RemoveAt($i); return ($parts -join ';') }
    }
    return $raw
}

function Get-ShortcutDir([string]$which) {
    if ($which -eq 'desktop') {
        if ($env:LOADQ_SETUP_DESKTOP) { return $env:LOADQ_SETUP_DESKTOP }
        return [Environment]::GetFolderPath('Desktop')   # follows OneDrive redirection
    }
    if ($env:LOADQ_SETUP_STARTMENU) { return $env:LOADQ_SETUP_STARTMENU }
    return [Environment]::GetFolderPath('Programs')
}

function New-Shortcut([string]$lnk, [string]$target) {
    $sh = New-Object -ComObject WScript.Shell
    $s = $sh.CreateShortcut($lnk)
    $s.TargetPath = $target
    $s.WorkingDirectory = Split-Path $target
    $s.Description = 'loadq queue window'
    $s.Save()
}

# ---------------------------------------------------------------- running loadq.exe
# Windows PowerShell 5.1 turns each stderr line of a native program under `2>&1` into an ErrorRecord, and with
# $ErrorActionPreference = 'Stop' the first one ends this script. Here errors only continue; the exit code decides.
# $envs: variables set for this one call (and put back after), e.g. the hooks folder recorded at install.
function Invoke-Native([string]$exe, [string[]]$argv, [hashtable]$envs = @{}) {
    $ErrorActionPreference = 'Continue'
    if (-not (Test-Path -LiteralPath $exe)) { return @{ rc = -1; out = ''; err = "$exe is missing"; text = "$exe is missing" } }
    $saved = @{}
    foreach ($k in $envs.Keys) { $saved[$k] = [Environment]::GetEnvironmentVariable($k); [Environment]::SetEnvironmentVariable($k, [string]$envs[$k]) }
    try {
        $all = @(& $exe @argv 2>&1)
        $rc = $LASTEXITCODE
    } catch {
        $all = @("$_"); $rc = -1
    } finally {
        foreach ($k in $saved.Keys) { [Environment]::SetEnvironmentVariable($k, $saved[$k]) }
    }
    $so = @($all | Where-Object { $_ -isnot [Management.Automation.ErrorRecord] } | ForEach-Object { "$_" })
    $se = @($all | Where-Object { $_ -is [Management.Automation.ErrorRecord] } | ForEach-Object { "$_" })
    return @{ rc = $rc; out = ($so | Out-String).Trim(); err = ($se | Out-String).Trim();
              text = ((@($so) + @($se)) | Out-String).Trim() }
}

function Invoke-Loadq([string[]]$argv, [hashtable]$envs = @{}) { Invoke-Native (Join-Path $Bin 'loadq.exe') $argv $envs }

function Stop-Window {
    Get-Process -Name 'loadq-gui' -ErrorAction SilentlyContinue | Where-Object {
        $_.Path -and $_.Path.ToLower().StartsWith($Root.ToLower())
    } | ForEach-Object { Say "Closing the open queue window (pid $($_.Id))."; Stop-Process -Id $_.Id -Force }
}

# ---------------------------------------------------------------- program folders ("generations") and the bin link
# Each install unpacks into a NEW app-<version>-<id> folder, recorded in the journal's `apps` item before bin points
# at it. Only recorded folders are ever removed, never the one bin points at, and never one a running loadq uses
# (a recursive delete would stop at the locked exe after removing the rest).
function Test-InUse([string]$dir) {
    # A program started through bin reports bin\loadq.exe as its path, not this folder, so ask the files: a running
    # program's .exe cannot be opened for writing. (A folder rename is no test: Windows lets a running .exe's folder
    # be renamed, and a delete then stops half way.)
    foreach ($f in @(Get-ChildItem -LiteralPath $dir -Filter '*.exe' -File -ErrorAction SilentlyContinue)) {
        try { $h = [IO.File]::Open($f.FullName, 'Open', 'ReadWrite', 'None'); $h.Close() }
        catch { return $true }
    }
    return $false
}

function Get-BinTarget {
    # $null: no bin; 'not-a-link': something else is there; else the folder the link points at
    if (-not (Test-Path -LiteralPath $Bin)) { return $null }
    $it = Get-Item -LiteralPath $Bin -Force
    if (-not ($it.Attributes -band [IO.FileAttributes]::ReparsePoint)) { return 'not-a-link' }
    $t = @($it.Target) | Select-Object -First 1
    if (-not $t) { return 'unknown-link' }
    return [string]$t
}

function Get-AppDirs($j) {
    $a = Get-Item0 $j 'apps'
    if (-not $a) { return @() }
    return @($a.dirs | Where-Object { $_ })
}

function Test-OwnBin {
    # bin is ours when it is missing, or a link into one of this setup's program folders (checked BEFORE a change)
    $old = Get-BinTarget
    if (-not $old) { return $true }
    if ($old -eq 'not-a-link' -or $old -eq 'unknown-link') { return $false }
    return ((Split-Path $old).TrimEnd('\') -eq $Root.TrimEnd('\')) -and ((Split-Path $old -Leaf) -like 'app-*')
}

function Set-BinLink([string]$appDir) {
    $old = Get-BinTarget
    if ($old) { [IO.Directory]::Delete($Bin) }   # removes the link only, never what it points at
    try { New-Item -ItemType Junction -Path $Bin -Target $appDir -ErrorAction Stop | Out-Null }
    catch {
        if ($old -and (Test-Path -LiteralPath $old)) { New-Item -ItemType Junction -Path $Bin -Target $old | Out-Null }
        Fail "could not point $Bin at ${appDir}: $_"
    }
}

# A journal with no `apps` item (an earlier setup that did not record its folders, or a lost item) would leave every
# app-* folder behind for good (review 2026-12-14). Such folders are adopted into the record once, by the same name
# rule Remove-OldApps applies, and only directly under $Root; anything else there is never touched.
function Add-UnrecordedApps($j) {
    if (Get-Item0 $j 'apps') { return }
    if (-not (Test-Path -LiteralPath $Root)) { return }
    $found = @(Get-ChildItem -LiteralPath $Root -Directory -Force -ErrorAction SilentlyContinue |
        Where-Object { -not ($_.Attributes -band [IO.FileAttributes]::ReparsePoint) } |
        ForEach-Object { $_.Name } |
        Where-Object { $_ -match '^(trash-)?app-[A-Za-z0-9._-]+$' -and $_ -notmatch '\.\.' })
    if ($found.Count -eq 0) { return }
    $bt = Get-BinTarget
    $cur = if ($bt -and $bt -ne 'not-a-link' -and $bt -ne 'unknown-link' -and $found -contains (Split-Path $bt -Leaf)) { Split-Path $bt -Leaf } else { '' }
    Say "  (found $($found.Count) earlier program folder(s) not in the record: $($found -join ', '); they are removed once unused)"
    Set-Item0 $j 'apps' @{ kind = 'apps'; dirs = @($found); current = $cur; state = 'done' }
}

# Remove recorded program folders other than $keep; the ones still in use stay recorded for the next run. A folder
# not in use is renamed to trash-* first, so a delete that stops half way never leaves a half folder under an
# app-* name; a trash-* folder stays recorded until it is gone.
function Remove-OldApps($j, [string]$keep) {
    $left = @()
    foreach ($n in (Get-AppDirs $j)) {
        if ($n -eq $keep) { $left += $n; continue }
        # Only a plain app-*/trash-app-* folder name is ever deleted: an empty, '..' or rooted name from a damaged
        # journal would otherwise point the recursive delete at loadq's own folder or above it.
        if ([string]$n -notmatch '^(trash-)?app-[A-Za-z0-9._-]+$' -or [string]$n -match '\.\.') { Say "  (skipped an unexpected recorded folder name: '$n')"; continue }
        $p = Join-Path $Root $n
        if (-not (Test-Path -LiteralPath $p)) { continue }
        $gone = $n
        if ($n -notlike 'trash-*') {
            if (Test-InUse $p) { Say "  (left ${p}: a running loadq uses it; the next setup run removes it)"; $left += $n; continue }
            $gone = 'trash-' + $n
            try { Rename-Item -LiteralPath $p -NewName $gone -ErrorAction Stop }
            catch { Say "  (left ${p}: it is in use; the next setup run removes it)"; $left += $n; continue }
        }
        try { Remove-Item -Recurse -Force -LiteralPath (Join-Path $Root $gone) -ErrorAction Stop }
        catch { Say "  (could not finish removing $(Join-Path $Root $gone): $($_.Exception.Message); the next setup run tries again)"; $left += $gone }
    }
    $a = Get-Item0 $j 'apps'
    if ($a) {
        if ($left.Count -gt 0) { Set-Item0 $j 'apps' @{ kind = 'apps'; dirs = @($left); current = $a.current; state = 'done' } }
        else { Remove-Item0 $j 'apps' }
    }
    return @($left)
}

function Get-Sha([string]$p) { (Get-FileHash -Algorithm SHA256 -LiteralPath $p).Hash.ToLower() }

# ---------------------------------------------------------------- checks every run makes
if ($env:OS -ne 'Windows_NT') { Fail 'loadq runs on Windows only' }
if ($ExecutionContext.SessionState.LanguageMode -ne 'FullLanguage') {
    Fail "PowerShell is in $($ExecutionContext.SessionState.LanguageMode) mode here (set by your organisation); setup needs FullLanguage. Ask your IT team, or use the manual install in INSTALL.md."
}
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

$mutex = New-Object Threading.Mutex($false, 'Local\loadq-setup')
if (-not $mutex.WaitOne(0)) { Fail 'another loadq setup is running; wait for it to finish' }
try {
    New-Item -ItemType Directory -Force -Path $Root | Out-Null
    $j = Read-Journal

    # ------------------------------------------------------------ uninstall
    if ($Uninstall) {
        Say 'Removing loadq (your queue history is kept unless you added -RemoveData).'
        $exe = Join-Path $Bin 'loadq.exe'
        $left = @()   # what could not be undone; its journal item stays
        $it = Get-Item0 $j 'tick'
        if ($it) {
            $task = if ($it.task) { [string]$it.task } else { 'loadq-tick' }
            if (Test-Path -LiteralPath $exe) {
                $r = Invoke-Loadq @('setup', 'tick', '--remove') @{ LOADQ_TASK_NAME = $task }
                $ok = $r.rc -eq 0
                Say "  background task: $($r.text)"
            } else {
                Unregister-ScheduledTask -TaskName $task -Confirm:$false -ErrorAction SilentlyContinue
                $ok = -not (Get-ScheduledTask -TaskName $task -ErrorAction SilentlyContinue)
            }
            if ($ok) { Remove-Item0 $j 'tick' } else { $left += "the background task '$task' (Task Scheduler)" }
        }
        $it = Get-Item0 $j 'hooks'
        if ($it) {
            $dir = [string]$it.dir   # the folder they were written to, not today's default
            if (Test-Path -LiteralPath $exe) {
                $r = Invoke-Loadq @('setup', 'hooks', '--remove') @{ CLAUDE_CONFIG_DIR = $dir }
                Say "  Claude Code hooks: $($r.text)"
                if ($r.rc -eq 0) { Remove-Item0 $j 'hooks' } else { $left += "the Claude Code hooks in $dir\settings.json" }
            } else {
                $left += "the Claude Code hooks in $dir\settings.json (loadq.exe is missing: remove the entries tagged `"# loadq-hook`" by hand, or reinstall and uninstall again)"
            }
        }
        foreach ($k in @('shortcut-startmenu', 'shortcut-desktop')) {
            $it = Get-Item0 $j $k
            if (-not $it) { continue }
            try {
                if (Test-Path -LiteralPath $it.path) { Remove-Item -Force -LiteralPath $it.path -ErrorAction Stop }
                if ($it.createdDir) {
                    # the folders setup made for it (up to the topmost one it created), each only when empty
                    $d = Split-Path $it.path
                    while ($d) {
                        if ((Test-Path -LiteralPath $d) -and -not (Get-ChildItem -Force -LiteralPath $d)) { Remove-Item -Force -LiteralPath $d -ErrorAction Stop }
                        if ($d.TrimEnd('\') -eq ([string]$it.createdDir).TrimEnd('\')) { break }
                        $d = Split-Path $d
                    }
                }
                Say "  removed shortcut $($it.path)"
                Remove-Item0 $j $k
            } catch { $left += "the shortcut $($it.path) ($($_.Exception.Message))" }
        }
        $it = Get-Item0 $j 'path'
        if ($it) {
            if ($it.created) {
                $ps = Get-PathState
                if ($ps.exists) {
                    $new = Remove-PathEntry $ps.raw $it
                    if ($new -ne $ps.raw) {
                        if ($new -eq '' -and $it.prior -eq 'absent') {
                            Remove-ItemProperty -Path $EnvKey -Name Path   # there was no Path before; there is none now
                            Send-EnvChanged
                        } else {
                            $kind = if ($it.prior -eq 'String' -or $it.prior -eq 'ExpandString') { [string]$it.prior } else { $ps.kind }
                            Set-RawPath $new $kind
                        }
                        Say "  removed $($it.value) from your PATH"
                    }
                }
                if ($it.keyCreated -and (Test-Path $EnvKey)) {
                    $k = Get-Item $EnvKey
                    if ($k.ValueCount -eq 0 -and $k.SubKeyCount -eq 0) { Remove-Item -Force $EnvKey }
                }
            }
            Remove-Item0 $j 'path'
        }
        $it = Get-Item0 $j 'uninstall-entry'
        if ($it) {
            if ($it.created -and (Test-Path $UninstKey)) { Remove-Item -Recurse -Force $UninstKey }
            Remove-Item0 $j 'uninstall-entry'
        }

        if ($left.Count -gt 0) {
            # the program and the journal stay, so a later -Uninstall can finish (the hooks call bin\loadq.exe)
            Say ''
            Say 'loadq is only partly removed. Still in place:'
            foreach ($l in $left) { Say "  - $l" }
            Say "The program, $Journal and setup.ps1 are kept; fix the above and run:  & `"$(Join-Path $Root 'setup.ps1')`" -Uninstall"
            Fail 'uninstall did not finish (see above)'
        }
        Stop-Window
        $bt = Get-BinTarget
        if ($bt -and (Test-OwnBin)) { [IO.Directory]::Delete($Bin) }
        elseif ($bt) { Say "  $Bin is not a link this setup made; left alone" }
        Add-UnrecordedApps $j
        $stay = @(Remove-OldApps $j '')
        if ($stay.Count -gt 0) {
            Say "loadq is removed; $($stay.Count) program folder(s) in use by a running loadq stay until it ends. Run setup.ps1 -Uninstall again then: $Root"
            return
        }
        Remove-Item -Force -ErrorAction SilentlyContinue (Join-Path $Root 'setup.ps1'), $Journal
        if ($RemoveData) {
            Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $Root
            Say "  removed $Root with your queue history"
        }
        Say 'loadq is removed.'
        return
    }

    # ------------------------------------------------------------ 1. get the release and check it
    $stage = Join-Path $Root ('staging\' + [IO.Path]::GetRandomFileName())
    New-Item -ItemType Directory -Force -Path $stage | Out-Null
    try {
        if ($Zip) {
            $zipPath = (Resolve-Path -LiteralPath $Zip).Path
            if (-not $Sha256) {
                $sums = Join-Path (Split-Path $zipPath) 'SHA256SUMS.txt'
                if (-not (Test-Path $sums)) { Fail "no -Sha256 given and no SHA256SUMS.txt beside $zipPath" }
                $line = Get-Content $sums | Where-Object { $_ -match ('\s' + [regex]::Escape((Split-Path $zipPath -Leaf)) + '$') } | Select-Object -First 1
                if (-not $line) { Fail "SHA256SUMS.txt has no line for $(Split-Path $zipPath -Leaf)" }
                $Sha256 = ($line -split '\s+')[0]
            }
        } else {
            $tag = $Tag
            if ($tag -like '__*') {
                Say 'Asking GitHub for the latest release...'
                $rel = Invoke-RestMethod -UseBasicParsing "https://api.github.com/repos/$Repo/releases/latest" -Headers @{ 'User-Agent' = 'loadq-setup' }
                $tag = $rel.tag_name
            }
            $ver = $tag.TrimStart('v')
            $asset = "loadq-$ver-windows-x64.zip"
            $base = "https://github.com/$Repo/releases/download/$tag"
            Say "Downloading loadq $ver ..."
            $zipPath = Join-Path $stage $asset
            Invoke-WebRequest -UseBasicParsing "$base/$asset" -OutFile $zipPath
            Invoke-WebRequest -UseBasicParsing "$base/SHA256SUMS.txt" -OutFile (Join-Path $stage 'SHA256SUMS.txt')
            $sums = Get-Content (Join-Path $stage 'SHA256SUMS.txt')
            $line = $sums | Where-Object { $_ -match ('\s' + [regex]::Escape($asset) + '$') } | Select-Object -First 1
            if (-not $line) { Fail "SHA256SUMS.txt of $tag has no line for $asset" }
            $Sha256 = ($line -split '\s+')[0]
        }
        $got = Get-Sha $zipPath
        if ($got -ne $Sha256.ToLower()) {
            Fail "checksum mismatch, nothing was installed.`n  expected $($Sha256.ToLower())`n  got      $got"
        }
        Say "Checksum OK ($got)."

        # unpack and check it in staging; nothing in use is touched yet
        $unz = Join-Path $stage 'unz'
        # .NET's extractor: Expand-Archive takes ~25 s for even a tiny zip in Windows PowerShell 5.1 (measured)
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        [IO.Compression.ZipFile]::ExtractToDirectory($zipPath, $unz)
        $src = Join-Path $unz 'loadq'
        if (-not (Test-Path (Join-Path $src 'loadq.exe'))) { Fail 'the zip has no loadq\loadq.exe' }
        # the uninstaller/updater kept as setup.ps1 comes from inside the checked zip, never from a second download
        if (-not (Test-Path (Join-Path $src 'setup.ps1'))) { Fail 'the zip has no loadq\setup.ps1; nothing was installed' }
        $v = Invoke-Native (Join-Path $src 'loadq.exe') @('version')
        $ver = ($v.out -split "`r?`n" | Where-Object { $_ -match '^loadq\s+\S' } | Select-Object -First 1) -replace '^loadq\s+', ''
        if ($v.rc -ne 0 -or -not $ver) {
            Fail "the downloaded loadq.exe does not start (rc $($v.rc)): $($v.text). If your antivirus quarantined it, allow it and run setup again."
        }
        $ver = $ver.Trim()

        if (-not (Test-OwnBin)) { Fail "$Bin exists and is not a link this setup made (it points at $(Get-BinTarget)); move it away first. Nothing was installed." }

        # earlier unrecorded folders are adopted BEFORE this install's own folder exists, so it is never one of them
        Add-UnrecordedApps $j
        # a new folder for this install, recorded before bin points at it; the folder bin points at now is kept
        $appName = "app-$ver-" + ([IO.Path]::GetRandomFileName() -replace '\.', '').Substring(0, 6)
        $app = Join-Path $Root $appName
        Move-Item -LiteralPath $src $app
        $chk = Invoke-Native (Join-Path $app 'loadq.exe') @('version')
        if ($chk.rc -ne 0) {
            Remove-Item -Recurse -Force -ErrorAction SilentlyContinue -LiteralPath $app
            Fail "loadq.exe did not start from $app (rc $($chk.rc)): $($chk.text)"
        }
        $prevApp = Get-Item0 $j 'apps'
        $cur = if ($prevApp) { $prevApp.current } else { '' }
        Set-Item0 $j 'apps' @{ kind = 'apps'; dirs = @(@(Get-AppDirs $j) + $appName); current = $cur; state = 'switching' }
        $prev = $j.version
        Stop-Window
        Set-BinLink $app
        $j.version = $ver
        Set-Item0 $j 'apps' @{ kind = 'apps'; dirs = @(Get-AppDirs $j); current = $appName; state = 'done' }
        Copy-Item -Force (Join-Path $app 'setup.ps1') (Join-Path $Root 'setup.ps1')
        $chk = Invoke-Loadq @('version')
        if ($chk.rc -ne 0) {
            Fail "loadq.exe did not start from $Bin (rc $($chk.rc)): $($chk.text)"
        }
        [void](Remove-OldApps $j $appName)
        if ($prev -and $prev -ne $ver) { Say "Updated loadq $prev -> $ver in $app" } else { Say "Installed loadq $ver in $app" }
    } finally {
        Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $stage
    }

    # ------------------------------------------------------------ 2. PATH
    $ps = Get-PathState
    $inPath = Test-InPath $ps.raw $Bin
    $it = Get-Item0 $j 'path'
    if (-not $inPath) {
        if (Ask $AddToPath "Add $Bin to your PATH, so 'loadq' works in any new terminal?" $true) {
            # what was there before, so uninstall can put back exactly that (a value we created is deleted again)
            $prior = if ($it -and $it.prior) { [string]$it.prior } elseif ($ps.exists) { $ps.kind } else { 'absent' }
            $keyCreated = if ($it -and $null -ne $it.keyCreated) { [bool]$it.keyCreated } else { -not $ps.key }
            $added = if ($ps.raw -eq '' -or $ps.raw.EndsWith(';')) { $Bin } else { ';' + $Bin }
            $f = @{ kind = 'path'; value = $Bin; created = $true; added = $added; prior = $prior; keyCreated = $keyCreated; state = 'intent' }
            Set-Item0 $j 'path' $f
            Set-RawPath ($ps.raw + $added) $(if ($ps.exists) { $ps.kind } else { 'ExpandString' })
            $f.state = 'done'
            Set-Item0 $j 'path' $f
            Say '  added to PATH (open a new terminal to use it)'
        }
    } elseif (-not $it) {
        Set-Item0 $j 'path' @{ kind = 'path'; value = $Bin; created = $false; state = 'done' }   # found, not ours
    }

    # ------------------------------------------------------------ 3. shortcuts
    $gui = Join-Path $Bin 'loadq-gui.exe'
    if (Test-Path $gui) {
        foreach ($w in @(@{ k = 'shortcut-startmenu'; c = $StartMenu; q = 'Add loadq to the Start menu?'; r = $true; d = 'startmenu' },
                         @{ k = 'shortcut-desktop'; c = $Desktop; q = 'Put a loadq shortcut on your desktop?'; r = $false; d = 'desktop' })) {
            $mine = Get-Item0 $j $w.k
            if ($mine) { New-Shortcut $mine.path $gui; continue }   # ours already: refresh it where it was made
            $lnk = Join-Path (Get-ShortcutDir $w.d) 'loadq.lnk'
            if (Test-Path $lnk) { Say "  $lnk exists and is not ours; left alone"; continue }
            if (Ask $w.c $w.q $w.r) {
                $top = ''; $x = Split-Path $lnk   # the topmost folder this step creates, if any
                while ($x -and -not (Test-Path -LiteralPath $x)) { $top = $x; $x = Split-Path $x }
                $f = @{ kind = $w.k; path = $lnk; created = $true; createdDir = $top; state = 'intent' }
                Set-Item0 $j $w.k $f
                New-Item -ItemType Directory -Force -Path (Split-Path $lnk) | Out-Null
                New-Shortcut $lnk $gui
                $f.state = 'done'
                Set-Item0 $j $w.k $f
                Say "  shortcut: $lnk"
            }
        }
    }

    # ------------------------------------------------------------ 4. Claude Code hooks
    # An update re-points the hooks in the folder recorded at install, not in whatever CLAUDE_CONFIG_DIR is today:
    # uninstall removes them from the recorded folder, so the two must stay the same.
    $cdir = if ($env:CLAUDE_CONFIG_DIR) { $env:CLAUDE_CONFIG_DIR } else { Join-Path $env:USERPROFILE '.claude' }
    $have = Get-Item0 $j 'hooks'
    if ($have) {
        $hdir = [string]$have.dir
        if (Test-Path -LiteralPath $hdir) {
            $r = Invoke-Loadq @('setup', 'hooks') @{ CLAUDE_CONFIG_DIR = $hdir }   # replaces, never duplicates
            if ($r.rc -ne 0) { Say "  Claude Code hooks in $hdir were not refreshed (rc $($r.rc)): $($r.text)" }
        } else { Say "  Claude Code hooks: $hdir is gone; nothing to refresh" }
        if ($hdir.TrimEnd('\') -ne $cdir.TrimEnd('\')) {
            Say "  Claude Code hooks stay in $hdir, where they were installed (CLAUDE_CONFIG_DIR is now $cdir)."
            Say '  To move them: run setup.ps1 -Uninstall, then setup again.'
        }
    } elseif (Test-Path $cdir) {
        Say ''
        Say 'Claude Code hooks: loadq can check each Bash/PowerShell command Claude Code runs. Only heavy ones'
        Say '(test suites, builds, dev servers) start loadq; it then waits for memory or CPU, or tells Claude to'
        Say 'queue the command. Everything else is filtered by the shell and never starts loadq. These entries'
        Say "would be added to $cdir\settings.json (a backup is kept next to it):"
        Say (Invoke-Loadq @('setup', 'hooks', '--show') @{ CLAUDE_CONFIG_DIR = $cdir }).out
        if (Ask $Hooks 'Add these Claude Code hooks?' $true) {
            Set-Item0 $j 'hooks' @{ kind = 'hooks'; dir = $cdir; created = $true; state = 'intent' }
            $r = Invoke-Loadq @('setup', 'hooks') @{ CLAUDE_CONFIG_DIR = $cdir }
            if ($r.rc -ne 0) { Remove-Item0 $j 'hooks'; Fail "hooks not added: $($r.text)" }
            Set-Item0 $j 'hooks' @{ kind = 'hooks'; dir = $cdir; created = $true; state = 'done' }
            Say "  $($r.out)"
        }
    }

    # ------------------------------------------------------------ 5. background task
    $build = [Environment]::OSVersion.Version.Build
    $task = if ($env:LOADQ_TASK_NAME) { $env:LOADQ_TASK_NAME } else { 'loadq-tick' }
    $have = Get-Item0 $j 'tick'
    if ($build -lt 18362) {
        Say "  background task skipped: it needs Windows 10 1903 or later to run without a window (this is build $build)"
    } elseif ($have) {
        $htask = if ($have.task) { [string]$have.task } else { 'loadq-tick' }
        $r = Invoke-Loadq @('setup', 'tick') @{ LOADQ_TASK_NAME = $htask }   # re-point the recorded task at this version
        if ($r.rc -ne 0) { Say "  background task '$htask' was not refreshed (rc $($r.rc)): $($r.text)" }
        if ($htask -ne $task) { Say "  the background task keeps its installed name '$htask' (LOADQ_TASK_NAME is now '$task')." }
    } elseif (Ask $Tick 'Register the 15-minute background task (watches for runaway processes, no window)?' $true) {
        Set-Item0 $j 'tick' @{ kind = 'tick'; task = $task; created = $true; state = 'intent' }
        $r = Invoke-Loadq @('setup', 'tick') @{ LOADQ_TASK_NAME = $task }
        if ($r.rc -ne 0) { Remove-Item0 $j 'tick'; Fail "background task not registered: $($r.text)" }
        Set-Item0 $j 'tick' @{ kind = 'tick'; task = $task; created = $true; state = 'done' }
        Say "  $($r.out)"
    }

    # ------------------------------------------------------------ uninstall entry (Settings > Apps)
    $setup = Join-Path $Root 'setup.ps1'
    $cmd = "powershell.exe -NoProfile -ExecutionPolicy Bypass -File `"$setup`" -Uninstall"
    $ue = Get-Item0 $j 'uninstall-entry'
    if (-not $ue -and (Test-Path $UninstKey)) {
        Say "  an Apps entry named loadq exists and is not from this setup; left alone (remove loadq with: & `"$setup`" -Uninstall)"
    } else {
        if (-not $ue) {
            Set-Item0 $j 'uninstall-entry' @{ kind = 'uninstall-entry'; key = $UninstKey; created = $true; state = 'intent' }
            New-Item -Path $UninstKey -Force | Out-Null
        }
        $kb = [int]((Get-ChildItem -Recurse -File -LiteralPath (Join-Path $Root (Get-Item0 $j 'apps').current) | Measure-Object Length -Sum).Sum / 1KB)
        $vals = @{ DisplayName = 'loadq'; DisplayVersion = $j.version; Publisher = 'loadq contributors';
                   UninstallString = $cmd; QuietUninstallString = "$cmd -Yes"; InstallLocation = $Root;
                   DisplayIcon = (Join-Path $Bin 'loadq-gui.exe') }
        foreach ($k in $vals.Keys) { Set-ItemProperty -Path $UninstKey -Name $k -Value $vals[$k] }
        Set-ItemProperty -Path $UninstKey -Name NoModify -Value 1 -Type DWord
        Set-ItemProperty -Path $UninstKey -Name NoRepair -Value 1 -Type DWord
        Set-ItemProperty -Path $UninstKey -Name EstimatedSize -Value $kb -Type DWord
        Set-Item0 $j 'uninstall-entry' @{ kind = 'uninstall-entry'; key = $UninstKey; created = $true; state = 'done' }
    }

    Say ''
    Say "Done. loadq $($j.version) is in $Root."
    Say "  Try:  loadq status     (in a new terminal)      Window: Start menu > loadq, or $gui"
    Say "  Remove later:  & `"$setup`" -Uninstall"
} finally {
    $mutex.ReleaseMutex()
    $mutex.Dispose()
}
