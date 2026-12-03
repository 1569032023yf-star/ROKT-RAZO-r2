param([string]$DataRoot = '')
$ErrorActionPreference = 'Stop'
$AppRoot = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $AppRoot '.venv\Scripts\python.exe'
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
if ([string]::IsNullOrWhiteSpace($DataRoot)) { $DataRoot = Join-Path $AppRoot 'app-data' }
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) { Write-Host 'Run 01_Install.cmd first.'; exit 1 }
& $Python -X utf8 (Join-Path $AppRoot 'windows\seed_snapshot.py') --data-root $DataRoot --snapshot (Join-Path $AppRoot 'sample-data\collected-merchants-20261201.json')
exit $LASTEXITCODE
