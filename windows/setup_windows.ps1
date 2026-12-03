param([switch]$SkipBrowserDownload)
$ErrorActionPreference = 'Stop'
$AppRoot = Split-Path -Parent $PSScriptRoot
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$env:PLAYWRIGHT_BROWSERS_PATH = Join-Path $AppRoot '.browsers'
$Venv = Join-Path $AppRoot '.venv'
$Python = Join-Path $Venv 'Scripts\python.exe'
try {
    if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
        $Launcher = Get-Command py -ErrorAction SilentlyContinue
        if ($Launcher) {
            & $Launcher.Source -3 -c "import sys; assert sys.version_info >= (3,10), 'Python 3.10 or newer required'"
            if ($LASTEXITCODE -ne 0) { throw 'Install Python 3.12 with the Python launcher first.' }
            & $Launcher.Source -3 -m venv $Venv
        } else {
            $HostPython = Get-Command python -ErrorAction SilentlyContinue
            if (-not $HostPython) { throw 'Install Python 3.12 and enable Add Python to PATH first.' }
            & $HostPython.Source -c "import sys; assert sys.version_info >= (3,10), 'Python 3.10 or newer required'"
            if ($LASTEXITCODE -ne 0) { throw 'Python 3.10 or newer is required. Python 3.12 is recommended.' }
            & $HostPython.Source -m venv $Venv
        }
        if ($LASTEXITCODE -ne 0) { throw 'Creating the project-only Python environment failed.' }
    }
    & $Python -m pip install --disable-pip-version-check "tzdata==2026.3"
    if ($LASTEXITCODE -ne 0) { throw 'Installing IANA time zone data for scheduled mail failed.' }
    $ProbeArgs = @('--launch-browser')
    if (-not $SkipBrowserDownload) { $ProbeArgs += '--install-missing-browser' }
    & $Python -X utf8 (Join-Path $AppRoot 'windows\check_runtime.py') @ProbeArgs
    if ($LASTEXITCODE -ne 0) { throw 'Browser setup failed. See the runtime result above.' }
    Write-Host 'Installed in this package directory only. Existing services, databases, credentials and scheduled tasks were not changed.'
    Write-Host 'Next: run 02_Import_Collected_Data.cmd, then run 03_Start_Dashboard.cmd.'
    exit 0
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 1
}
