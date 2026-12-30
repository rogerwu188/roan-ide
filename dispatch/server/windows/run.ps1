# Packed into the Windows program (setup.nsi), which runs it without a window. Fetches this site's
# /install/worker.ps1 and runs it: the installation itself is only in that script. ASCII only, PowerShell 5.1 syntax.
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$text = ''
$tries = 3
if ($env:ROAN_ACTION -eq 'install') { $tries = 20 }   # right after a restart the network may need a minute
foreach ($i in 1..$tries) {
  try { $text = [string](Invoke-RestMethod "$env:ROAN_SERVER/install/worker.ps1" -UseBasicParsing -TimeoutSec 20) } catch { Write-Host $_.Exception.Message }
  if ($text -match 'Software\\RoanTerminal') { break }   # not the sign-in page of some Wi-Fi
  $text = ''
  if ($i -lt $tries) { Start-Sleep -Seconds 3 }
}
if ($text) {
  try { [IO.File]::WriteAllText($env:ROAN_CACHE, $text) } catch { }   # only an administrator can; for uninstalling offline
} elseif (Test-Path $env:ROAN_CACHE) {
  $text = [IO.File]::ReadAllText($env:ROAN_CACHE)
} else { exit 90 }
$more = @{ Lang = $env:ROAN_LANG }
switch ($env:ROAN_ACTION) {
  'status' { $more.Status = $true }
  'restart' { $more.Restart = $true }
  'uninstall' { $more.Uninstall = $true }
  'codex' { $more.Login = 'codex' }
  'claude' { $more.Login = 'claude' }
}
& ([scriptblock]::Create($text)) @more
