# Start the Claude bridge in the background (hidden window), logging to data\claude_bridge.log.
#   powershell -ExecutionPolicy Bypass -File scripts\start_claude_bridge.ps1
# Stop it:  Get-NetTCPConnection -LocalPort 8787 -State Listen | % { Stop-Process -Id $_.OwningProcess }
$root = Split-Path -Parent $PSScriptRoot
$port = 8787
if (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue) {
    Write-Output "Claude bridge already running on port $port."
    exit 0
}
New-Item -ItemType Directory -Force (Join-Path $root "data") | Out-Null
$log = Join-Path $root "data\claude_bridge.log"
$python = (Get-Command python).Source
Start-Process -FilePath $python -ArgumentList "-u", "`"$root\scripts\claude_bridge.py`"" `
    -WorkingDirectory $root -WindowStyle Hidden `
    -RedirectStandardOutput $log -RedirectStandardError "$log.err"
foreach ($i in 1..15) {  # python can take a few seconds to start after a reboot
    if (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue) { break }
    Start-Sleep -Seconds 1
}
if (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue) {
    Write-Output "Claude bridge started on http://127.0.0.1:$port (log: $log)"
} else {
    Write-Output "Claude bridge did not start; see $log.err"
    exit 1
}
