param([string]$DataRoot = '', [int]$Port = 8794)
$ErrorActionPreference = 'Stop'
$AppRoot = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $AppRoot '.venv\Scripts\python.exe'
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$env:PLAYWRIGHT_BROWSERS_PATH = Join-Path $AppRoot '.browsers'
if ([string]::IsNullOrWhiteSpace($DataRoot)) { $DataRoot = Join-Path $AppRoot 'app-data' }
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
    Write-Host 'Project Python is missing. Run 01_Install.cmd first and retain its error output.'
    exit 1
}
& $Python -X utf8 (Join-Path $AppRoot 'windows\collect_windows_diagnostics.py') --data-root $DataRoot --port $Port
exit $LASTEXITCODE
