# Hand escalated incidents to Claude Code (headless). Run by hand or from Windows Task Scheduler:
#   powershell -ExecutionPolicy Bypass -File brain\escalations.ps1
# Requires: Claude Code CLI on PATH, .env with ENGINE_URL + ENGINE_API_KEY, MCP tokens in the environment.
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$envFile = Join-Path $root ".env"
$cfg = @{}
Get-Content $envFile | Where-Object { $_ -match '^\s*[^#].*=' } | ForEach-Object {
    $k, $v = $_ -split '=', 2
    $cfg[$k.Trim()] = $v.Trim().Trim('"')
}
$headers = @{ "X-Engine-Key" = $cfg["ENGINE_API_KEY"] }
$open = Invoke-RestMethod -Uri "$($cfg['ENGINE_URL'])/v1/incidents?status=escalated&limit=10" -Headers $headers
if (-not $open -or $open.Count -eq 0) { Write-Output "No escalated incidents."; exit 0 }

Write-Output "$($open.Count) escalated incident(s); starting Claude Code."
$prompt = @"
There are $($open.Count) escalated incidents in the scrape platform. Follow CLAUDE.md "Handling escalations":
investigate each one, fix what you can at the right layer, resolve it with a summary, and leave a short report.
Do not deploy engine or workflow changes without explaining them in the report first; policy actions via
/v1/brain/actions are fine.
"@
Set-Location $root
claude -p $prompt --permission-mode acceptEdits
