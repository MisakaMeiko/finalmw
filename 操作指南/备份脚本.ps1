<#
  finalmw backup: online SQLite backup + copy secrets/config.

  Usage:
    powershell -NoProfile -ExecutionPolicy Bypass -File .\备份脚本.ps1
    powershell -NoProfile -ExecutionPolicy Bypass -File .\备份脚本.ps1 -Keep 14

  Output: hub\backup\<yyyyMMdd>\normalsql.db + feishu.env + config.hub.sql.ini
#>
param(
    [int]$Keep = 14,
    [string]$HubDir = ''
)

$ErrorActionPreference = 'Stop'

if (-not $HubDir) {
    $HubDir = Join-Path (Split-Path -Parent $PSScriptRoot) 'hub'
}
if (-not (Test-Path (Join-Path $HubDir 'normalsql\normalsql.db'))) {
    throw "database not found under $HubDir\normalsql"
}

$day = Get-Date -Format 'yyyyMMdd'
$out = Join-Path $HubDir (Join-Path 'backup' $day)
New-Item -ItemType Directory -Force $out | Out-Null

$env:MW_SRC = Join-Path $HubDir 'normalsql\normalsql.db'
$env:MW_DST = Join-Path $out 'normalsql.db'

& python -c "import os,sqlite3;s=sqlite3.connect(os.environ['MW_SRC']);t=sqlite3.connect(os.environ['MW_DST']);s.backup(t);t.close();s.close();print('db ok ->',os.environ['MW_DST'])"

foreach ($n in 'feishu.env', 'config.hub.sql.ini') {
    $src = Join-Path $HubDir $n
    if (Test-Path $src) { Copy-Item $src -Destination (Join-Path $out $n) -Force }
}

$files = Get-ChildItem $out
"backup done: $out ($($files.Count) files, $([math]::Round(($files | Measure-Object Length -Sum).Sum / 1MB, 2)) MB)"

# prune old dated folders
if ($Keep -gt 0) {
    $root = Join-Path $HubDir 'backup'
    Get-ChildItem $root -Directory |
        Where-Object { $_.Name -match '^\d{8}$' } |
        Sort-Object Name -Descending |
        Select-Object -Skip $Keep |
        ForEach-Object {
            Remove-Item $_.FullName -Recurse -Force
            "pruned $($_.Name)"
        }
}
