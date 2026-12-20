param([string]$InstallDirectory = (Join-Path $env:LOCALAPPDATA 'Programs\QuotaStarter'), [switch]$NoBrowser)
$ErrorActionPreference = 'Stop'
$source = [IO.Path]::GetFullPath($PSScriptRoot)
$destination = [IO.Path]::GetFullPath($InstallDirectory)
if ($source -eq $destination) { throw 'Run Install.ps1 from the extracted release folder, not the installed folder.' }
$python = (Get-Command python -ErrorAction Stop).Source
& $python -c 'import sys; assert sys.version_info >= (3,11), "Python 3.11+ required"'
if ($LASTEXITCODE -ne 0) { throw 'Python 3.11+ is required.' }
if (-not (Get-Command codex -ErrorAction SilentlyContinue)) { throw 'Install official Codex CLI first: npm install -g @openai/codex' }
$oldTask = Get-ScheduledTask -TaskName 'QuotaStarter-WorkCodex' -ErrorAction SilentlyContinue
$installedVersionFile = Join-Path $destination 'version.py'
$sameVersion = (Test-Path -LiteralPath $installedVersionFile) -and
    ((Get-FileHash -LiteralPath $installedVersionFile).Hash -eq
     (Get-FileHash -LiteralPath (Join-Path $source 'version.py')).Hash)
$preserveDisabled = $sameVersion -and $oldTask -and (-not $oldTask.Settings.Enabled)
$files = @(& $python -X utf8 (Join-Path $source 'release_manifest.py') --install)
if ($LASTEXITCODE -ne 0 -or $files.Count -eq 0) { throw 'Could not validate release installation files.' }
$previousManifest = Join-Path $destination 'release_manifest.json'
$retired = @()
if (Test-Path -LiteralPath $previousManifest -PathType Leaf) {
    # Limit cleanup to top-level program modules owned by the previous release.
    $previous = Get-Content -LiteralPath $previousManifest -Raw -Encoding UTF8 | ConvertFrom-Json
    $retired = @($previous.install | Where-Object {
        $_ -is [string] -and $_ -match '^[a-z0-9_-]+\.(py|js)$' -and $_ -notin $files
    })
}
if (Test-Path -LiteralPath (Join-Path $destination 'Stop.ps1')) { & (Join-Path $destination 'Stop.ps1') }
New-Item -ItemType Directory -Force -Path $destination | Out-Null
foreach ($file in $retired) {
    $obsolete = Join-Path $destination $file
    if (Test-Path -LiteralPath $obsolete -PathType Leaf) { Remove-Item -LiteralPath $obsolete }
    $cache = Join-Path $destination '__pycache__'
    if ($file -like '*.py' -and (Test-Path -LiteralPath $cache -PathType Container) -and
        -not ((Get-Item -LiteralPath $cache).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        $stem = [IO.Path]::GetFileNameWithoutExtension($file)
        Get-ChildItem -LiteralPath $cache -File -Filter "$stem.*.pyc" | Remove-Item
    }
}
foreach ($file in $files) {
    $targetFile = Join-Path $destination $file
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $targetFile) | Out-Null
    Copy-Item -LiteralPath (Join-Path $source $file) -Destination $targetFile -Force
}
# Reproducible ZIPs reuse timestamps. Equal-sized modules can otherwise load stale
# bytecode from an earlier release, so rebuild only the allowlisted Python files.
$pythonSources = @($files | Where-Object { $_ -like '*.py' } | ForEach-Object { Join-Path $destination $_ })
& $python -m compileall -q -f @pythonSources
if ($LASTEXITCODE -ne 0) { throw 'Could not refresh installed Python bytecode.' }

# If installing from a locally tested source, preserve its deduplication ledger.
# Release archives never contain data. Existing installation data is never overwritten.
$fromDb = Join-Path $source 'data\quota.sqlite3'
$toDb = Join-Path $destination 'data\quota.sqlite3'
if ((Test-Path -LiteralPath $fromDb) -and -not (Test-Path -LiteralPath $toDb)) {
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $toDb) | Out-Null
    & $python -c 'import sqlite3,sys; a=sqlite3.connect(sys.argv[1]); b=sqlite3.connect(sys.argv[2]); a.backup(b); b.close(); a.close()' $fromDb $toDb
    if ($LASTEXITCODE -ne 0) { throw 'Could not migrate local deduplication ledger.' }
}
& $python -c 'import sys; sys.path.insert(0, sys.argv[1]); from storage import Store; from version import VERSION; Store(sys.argv[2]).apply_install_defaults(VERSION)' $destination $toDb
if ($LASTEXITCODE -ne 0) { throw 'Could not apply installation settings.' }
& (Join-Path $destination 'Install-Autostart.ps1') -Disabled:$preserveDisabled -NoStart
$programs = [Environment]::GetFolderPath('Programs')
$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut((Join-Path $programs 'Quota Starter.lnk'))
$shortcut.TargetPath = Join-Path $destination 'Start.cmd'
$shortcut.WorkingDirectory = $destination
$shortcut.Description = 'Work / Codex quota dashboard'
$shortcut.WindowStyle = 7
$shortcut.Save()
$desktop = [Environment]::GetFolderPath('Desktop')
$desktopShortcut = $shell.CreateShortcut((Join-Path $desktop 'Quota Starter.lnk'))
$desktopShortcut.TargetPath = Join-Path $destination 'Start.cmd'
$desktopShortcut.WorkingDirectory = $destination
$desktopShortcut.Description = 'Work / Codex quota dashboard'
$desktopShortcut.WindowStyle = 7
$desktopShortcut.Save()
& (Join-Path $destination 'Start.ps1') -NoBrowser:$NoBrowser
Write-Output "Installed: $destination"
