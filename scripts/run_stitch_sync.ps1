$ErrorActionPreference = "Stop"
$RepoRoot = "p:\Projects\Localie"
$Python   = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$Script   = Join-Path $RepoRoot "scripts\stitch_sync.py"
$LogFile  = Join-Path $RepoRoot "scripts\stitch_sync.log"

# Keep log file under ~100 KB
if ((Test-Path $LogFile) -and ((Get-Item $LogFile).Length -gt 102400)) {
    Get-Content $LogFile -Tail 100 | Set-Content $LogFile -Encoding UTF8
}

$ts = (Get-Date).ToString("yyyy-MM-dd HH:mm:ss")
"[$ts] Starting Stitch telemetry sync..." | Add-Content $LogFile -Encoding UTF8

Set-Location $RepoRoot
& $Python $Script 2>&1 | ForEach-Object { $_.ToString() } | Add-Content $LogFile -Encoding UTF8
$code = $LASTEXITCODE

$tsEnd = (Get-Date).ToString("yyyy-MM-dd HH:mm:ss")
"[$tsEnd] Finished with exit code $code`r`n" | Add-Content $LogFile -Encoding UTF8
exit $code
