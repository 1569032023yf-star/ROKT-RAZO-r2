param([switch]$Check)
$ErrorActionPreference = 'Stop'
if (-not $Check -and -not [Console]::IsInputRedirected) {
    $Host.UI.RawUI.WindowTitle = 'ROKT r2 Mail Setup'
}
$AppRoot = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $AppRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
    throw 'The r2 Python runtime was not found.'
}
Push-Location -LiteralPath $AppRoot
try {
    $MailArgs = @('-B', '-X', 'utf8', '-m', 'inventory_source.mail_account')
    if ($Check) { $MailArgs += '--check' }
    & $Python @MailArgs
    $MailExit = $LASTEXITCODE
    if (-not $Check -and -not [Console]::IsInputRedirected) {
        Write-Host 'Press Enter to close this window.'
        [void][Console]::ReadLine()
    }
    exit $MailExit
} finally {
    Pop-Location
}
