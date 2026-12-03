param([string]$DataRoot = '', [int]$Port = 8794, [switch]$NoBrowser, [switch]$PauseMapQueue, [string]$RecoverSavedMapRun = '')
$ErrorActionPreference = 'Stop'
$AppRoot = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $AppRoot '.venv\Scripts\python.exe'
if ([string]::IsNullOrWhiteSpace($DataRoot)) { $DataRoot = Join-Path $AppRoot 'app-data' }
$DataRoot = [System.IO.Path]::GetFullPath($DataRoot)
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$env:PLAYWRIGHT_BROWSERS_PATH = Join-Path $AppRoot '.browsers'
try {
    if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) { throw 'Run 01_Install.cmd first.' }
    if ($Port -lt 1024 -or $Port -gt 65535 -or $Port -in @(8791,8793)) { throw 'Use an unused port other than the existing 8791 / 8793 services.' }
    $Listener = $null
    try {
        $Listener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, $Port)
        $Listener.Start()
    } catch { throw "Port $Port is already occupied or unavailable. Existing processes will not be stopped. Use -Port 8795 if free." }
    finally { if ($Listener) { $Listener.Stop() } }
    $Arguments = @('-X','utf8',(Join-Path $AppRoot 'preview.py'),'--merchant-mode','--data-root',$DataRoot,'--port',[string]$Port)
    if (-not $NoBrowser) { $Arguments += '--open-browser' }
    if ($PauseMapQueue) { $Arguments += '--pause-map-queue' }
    if ($RecoverSavedMapRun) { $Arguments += @('--recover-saved-map-run',$RecoverSavedMapRun) }
    & $Python @Arguments
    exit $LASTEXITCODE
} catch {
    Write-Error $_.Exception.Message
    exit 1
}
