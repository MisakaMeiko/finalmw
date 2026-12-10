#requires -Version 5.1
<#
  finalmw helper functions (optional).

  Usage:
    . .\操作指南\快捷命令.ps1
    mw-env                 # cd to hub + utf8
    mw-status
    mw-start               # foreground
    mw-start -Duration 20  # self-check
    mw-logs hub_server -Wait
    mw-perm list
    mw-code --user 王五 --days 30
    mw-test
    mw-backup

  Dot-source it: ". .\快捷命令.ps1" (the leading dot matters).
#>

$script:MwRoot = Split-Path -Parent $PSScriptRoot
$script:MwHub  = Join-Path $script:MwRoot 'hub'
$script:MwPy   = Join-Path $script:MwRoot 'py'

function mw-env {
    [CmdletBinding()] param()
    Set-Location $script:MwHub
    try { chcp 65001 > $null } catch { }
    $env:PYTHONIOENCODING = 'utf-8'
    try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch { }
    Write-Host "cwd = $script:MwHub"
}

function mw-start {
    [CmdletBinding()]
    param(
        [double]$Duration = 0,
        [int]$Interval = 5,
        [switch]$NoInbound,
        [switch]$WithWebapp,
        [switch]$Background
    )
    mw-env
    $a = @('-X', 'utf8', '-u', 'run_host.py', '--interval', "$Interval")
    if ($Duration -gt 0) { $a += @('--duration', "$Duration") }
    if ($NoInbound) { $a += '--no-inbound' }
    if ($WithWebapp) { $a += '--with-webapp' }

    if ($Background) {
        New-Item -ItemType Directory -Force (Join-Path $script:MwHub 'logs') | Out-Null
        Start-Process -FilePath 'python' -ArgumentList $a `
            -WorkingDirectory $script:MwHub `
            -RedirectStandardOutput (Join-Path $script:MwHub 'logs\run_host.out') `
            -RedirectStandardError  (Join-Path $script:MwHub 'logs\run_host.err') `
            -WindowStyle Hidden
        Start-Sleep -Seconds 2
        mw-status
    } else {
        & python @a
    }
}

function mw-stop {
    [CmdletBinding()] param()
    $killed = 0
    Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -match 'run_host|hub_server|bot_gateway|feishu_adapter|webapp\.py' } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue; $killed++ }
    foreach ($p in 8089, 8787, 8790) {
        Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue |
            Select-Object -ExpandProperty OwningProcess -Unique |
            ForEach-Object { Stop-Process -Id $_ -Force -ErrorAction SilentlyContinue; $killed++ }
    }
    Write-Host "stopped $killed process(es)"
}

function mw-status {
    [CmdletBinding()] param()
    Write-Host '--- listeners ---'
    Get-NetTCPConnection -State Listen -LocalPort 8089, 8787, 8790 -ErrorAction SilentlyContinue |
        Select-Object LocalAddress, LocalPort, OwningProcess | Format-Table -AutoSize
    Write-Host '--- health ---'
    foreach ($u in 'http://127.0.0.1:8089/health', 'http://127.0.0.1:8787/health', 'http://127.0.0.1:8790/health') {
        try { "{0} -> {1}" -f $u, ((Invoke-RestMethod $u -TimeoutSec 2) | ConvertTo-Json -Compress) }
        catch { "{0} -> down" -f $u }
    }
    $db = Join-Path $script:MwHub 'normalsql\normalsql.db'
    if (Test-Path $db) {
        Write-Host '--- outbox ---'
        mw-db -Sql "select state, count(*) as n from outbox group by state" -Database $db
    }
}

function mw-logs {
    [CmdletBinding()]
    param(
        [string]$Name = 'hub_server',
        [int]$Tail = 50,
        [switch]$Wait
    )
    $f = Join-Path $script:MwHub "logs\$Name.log"
    if (-not (Test-Path $f)) { Write-Host "no such log: $f"; return }
    if ($Wait) { Get-Content $f -Tail $Tail -Wait -Encoding UTF8 }
    else { Get-Content $f -Tail $Tail -Encoding UTF8 }
}

function mw-perm {
    [CmdletBinding()]
    param([Parameter(ValueFromRemainingArguments = $true)] $Rest)
    Push-Location $script:MwHub
    try { & python perm_admin.py @Rest } finally { Pop-Location }
}

function mw-code {
    [CmdletBinding()]
    param([Parameter(ValueFromRemainingArguments = $true)] $Rest)
    Push-Location $script:MwHub
    try { & python issue_bind_code.py @Rest } finally { Pop-Location }
}

function mw-test {
    [CmdletBinding()] param()
    Push-Location $script:MwHub
    try {
        & python -m unittest discover -s . -p 'test_*.py'
        & python test_host_smoke.py
        & python test_webapp_mock.py
    } finally { Pop-Location }
}

function mw-db {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)][string]$Sql,
        [string]$Database = ''
    )
    if (-not $Database) { $Database = Join-Path $script:MwHub 'normalsql\normalsql.db' }
    $env:MW_DB  = $Database
    $env:MW_SQL = $Sql
    & python -c "import os,sqlite3;c=sqlite3.connect(os.environ['MW_DB']);c.row_factory=sqlite3.Row;rows=c.execute(os.environ['MW_SQL']).fetchall();[print(dict(r)) for r in rows]"
}

function mw-backup {
    [CmdletBinding()]
    param([string]$Dir = '')
    if (-not $Dir) { $Dir = Join-Path $script:MwHub 'backup' }
    New-Item -ItemType Directory -Force $Dir | Out-Null
    $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
    $env:MW_SRC = Join-Path $script:MwHub 'normalsql\normalsql.db'
    $env:MW_DST = Join-Path $Dir "normalsql-$stamp.db"
    & python -c "import os,sqlite3;s=sqlite3.connect(os.environ['MW_SRC']);t=sqlite3.connect(os.environ['MW_DST']);s.backup(t);t.close();s.close();print(os.environ['MW_DST'])"
    foreach ($n in 'feishu.env', 'config.hub.sql.ini') {
        $src = Join-Path $script:MwHub $n
        if (Test-Path $src) { Copy-Item $src -Destination (Join-Path $Dir "$n.$stamp") -Force }
    }
    Get-ChildItem $Dir | Select-Object Name, Length, LastWriteTime | Sort-Object LastWriteTime -Descending |
        Select-Object -First 5
}

function mw-envfile {
    [CmdletBinding()] param([string]$Path = '')
    if (-not $Path) { $Path = Join-Path $script:MwHub 'feishu.env' }
    Get-Content $Path | Where-Object { $_ -match '=' -and $_ -notmatch '^#' } | ForEach-Object {
        $k, $v = $_ -split '=', 2
        Set-Item -Path ("env:" + $k.Trim()) -Value $v.Trim()
    }
    Write-Host "loaded $Path"
}

Write-Host 'finalmw helpers loaded: mw-env mw-start mw-stop mw-status mw-logs mw-perm mw-code mw-test mw-db mw-backup mw-envfile'
