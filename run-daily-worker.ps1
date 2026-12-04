param(
  [string]$Python = "python",
  [int]$Days = 7
)
$ErrorActionPreference = "Stop"
$Project = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Project
& $Python -m collectors.daily_worker --days $Days
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
