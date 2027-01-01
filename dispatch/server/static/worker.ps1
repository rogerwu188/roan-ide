# Adds this Windows computer as a terminal. The worker runs in the WSL 2 Ubuntu of the current Windows account.
# The server fills in its address and the checksum of /install/worker.sh; there is no secret in this file.
#   powershell -NoProfile -ExecutionPolicy Bypass -Command "& ([scriptblock]::Create((irm '@SERVER@/install/worker.ps1'))) -Enroll 'CODE'"
#   ... -Uninstall    removes the worker service and the scheduled task; Ubuntu and its files stay
#   ... -Prepare      only gets the Ubuntu that is there ready (software, account) and opens it: step 2 of the manual way
#   ... -Browser     create the default browser helper and print the login commands for this account: step 3
#   ... -KeepOnline   only the scheduled task that keeps WSL running: step 5 of the manual way
#   ... -Status, -Restart, -Login codex|claude    for a terminal that is already here; no administrator needed
# The Windows program (server/windows) runs this same script without a window. It passes the enrollment code in
# ROAN_ENROLL_CODE and its own path in ROAN_APP, and shows what is written to the file named in ROAN_REPORT.
# ASCII only, and Windows PowerShell 5.1 syntax.
param([string]$Enroll = '', [string]$Lang = '', [switch]$Uninstall, [switch]$Prepare, [switch]$Browser, [switch]$KeepOnline, [switch]$Status, [switch]$Restart, [string]$Login = '', [string]$Sid = '', [switch]$Elevated)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$S = @{ Exit = 1; Rc = 0; Server = '@SERVER@'; WorkerSha = '@WORKER_SHA@'; Key = 'HKCU:\Software\RoanTerminal' }
$Texts = ConvertFrom-Json @'
@TEXTS@
'@
$Linux = @'
@WSL_SH@
'@

$App = [bool]$env:ROAN_REPORT
if ($App -and -not $Enroll) { $Enroll = [string]$env:ROAN_ENROLL_CODE }
Remove-Item env:ROAN_ENROLL_CODE -ErrorAction SilentlyContinue

# ---- text
if (-not $Lang) { $Lang = (Get-UICulture).TwoLetterISOLanguageName }
if (@('zh', 'en', 'ja', 'es', 'ko') -notcontains $Lang) { $Lang = 'en' }
function T([string]$Id) {   # NAME_app, when there is one, is how the Windows program says it
  $line = [string]$Texts.$Lang.$Id
  if ($App -and $Texts.$Lang."${Id}_app") { $line = [string]$Texts.$Lang."${Id}_app" }
  if ($args.Count) { $line -f $args } else { $line }
}
$State = [ordered]@{ Total = 8 }
function Report([hashtable]$More) {   # an .ini file in UTF-16, replaced as a whole: the program reads it at any moment
  if (-not $App) { return }
  foreach ($k in $More.Keys) { $State[$k] = ([string]$More[$k]) -replace '\s+', ' ' }
  $text = "[state]`r`n" + (($State.Keys | ForEach-Object { "$_=$($State[$_])" }) -join "`r`n") + "`r`n"
  foreach ($try in 1..20) {
    try {
      [IO.File]::WriteAllText("$env:ROAN_REPORT.new", $text, [Text.Encoding]::Unicode)
      Move-Item "$env:ROAN_REPORT.new" $env:ROAN_REPORT -Force
      return
    } catch { Start-Sleep -Milliseconds 100 }
  }
}
function Step([string]$Line, [int]$At = 0) {
  $S.Step = $Line
  Write-Host ''; Write-Host "==> $Line" -ForegroundColor Cyan
  Report @{ Step = $At; Text = $Line }
}
function Stop-With([string]$Line, [string]$Result = 'error') { $S.Known = $true; $S.Result = $Result; throw $Line }

# ---- what Windows says
function Get-MySid { [Security.Principal.WindowsIdentity]::GetCurrent().User.Value }
function Test-Admin {
  ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}
function Get-DesktopSid {
  # The account signed in to this desktop. WSL is installed per account, so an elevated window of another one is no use.
  try {
    $id = (Get-Process -Id $PID).SessionId
    $shell = Get-CimInstance Win32_Process -Filter "Name='explorer.exe' AND SessionId=$id" | Select-Object -First 1
    if ($shell) { return (Invoke-CimMethod -InputObject $shell -MethodName GetOwnerSid).Sid }
  } catch { }
  return ''
}
function Get-Machine {
  $cpu = Get-CimInstance Win32_Processor | Select-Object -First 1
  @{ Build = [Environment]::OSVersion.Version.Build
     Virtual = [bool](Get-CimInstance Win32_ComputerSystem).HypervisorPresent -or [bool]$cpu.VirtualizationFirmwareEnabled }
}
function Get-Distros {
  Get-ChildItem 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Lxss' -ErrorAction SilentlyContinue | ForEach-Object {
    $p = Get-ItemProperty $_.PSPath
    if ($p.DistributionName) { [pscustomobject]@{ Name = $p.DistributionName; Path = [string]$p.BasePath; Version = $p.Version; Uid = $p.DefaultUid } }
  }
}
function Get-Saved { (Get-ItemProperty $S.Key -ErrorAction SilentlyContinue).Distro }
function Set-Saved([string]$Name) { New-Item $S.Key -Force | Out-Null; Set-ItemProperty $S.Key -Name Distro -Value $Name }
function Remove-Saved { Remove-Item $S.Key -Recurse -Force -ErrorAction SilentlyContinue }

function Get-Command-Line([string]$More) {
  # The same line the page gives out. No dollar, percent, backtick or double quote inside the quotes.
  "-NoProfile -ExecutionPolicy Bypass -Command `"& ([scriptblock]::Create((irm '$($S.Server)/install/worker.ps1')))$More`""
}
function Start-Elevated([string]$Line) { Start-Process "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe" -Verb RunAs -ArgumentList $Line }

# ---- wsl.exe
function Wsl {   # output as text; the exit code is in $S.Rc
  $ErrorActionPreference = 'Continue'
  $out = $null | & wsl.exe @args 2>&1 | ForEach-Object { "$_" }
  $S.Rc = $LASTEXITCODE
  (($out -join "`n") -replace "`0", '')
}
function Get-Received {   # megabytes that came in over the busiest network connection
  $most = 0
  try { foreach ($n in [Net.NetworkInformation.NetworkInterface]::GetAllNetworkInterfaces()) { $most = [Math]::Max($most, $n.GetIPStatistics().BytesReceived) } } catch { }
  [Math]::Floor($most / 1MB)
}
function Show-Received([int]$Megabytes) {   # after the name of the step, in the Windows program
  if ($Megabytes -gt 0) { Report @{ Text = "$($S.Step) ($Megabytes MB)" } }
}
function Wsl-Show {   # Start-Process, not &: with the real console wsl.exe draws its own progress bar
  $p = Start-Process wsl.exe -ArgumentList ($args -join ' ') -NoNewWindow -PassThru
  $null = $p.Handle                       # without this Windows PowerShell loses the exit code
  $from = Get-Received
  while (-not $p.WaitForExit(3000)) { if ($App) { Show-Received ((Get-Received) - $from) } }
  $S.Rc = $p.ExitCode
}
function Invoke-Linux([string]$Distro, [string]$Action, [switch]$Quiet) {
  # The script and the code go through stdin: no quoting between two shells, and no code on a command line.
  $ErrorActionPreference = 'Continue'
  $OutputEncoding = [Text.Encoding]::ASCII
  $d = Get-Distros | Where-Object { $_.Name -eq $Distro } | Select-Object -First 1
  $drive = 'C'
  if ($d.Path -match '^(\\\\\?\\)?([A-Za-z]):') { $drive = $Matches[2] }
  $head = "SERVER='$($S.Server)'`nWORKER_SHA='$($S.WorkerSha)'`nCODE='$Enroll'`nWINROOT='$env:SystemRoot'`nDEFAULT_UID='$($d.Uid)'`nDRIVE='$drive'`n"
  # The last line is a comment: PowerShell ends its input with CR LF. The first one is empty: with the console on
  # UTF-8 (chcp 65001), Windows PowerShell puts a byte order mark in front, and it must not touch a setting.
  $text = ("`n" + $head + $Linux + "`nmain $Action </dev/null; exit `$?`n#") -replace "`r", ''
  if ($Quiet) {
    $out = $text | & wsl.exe -d $Distro -u root --cd / -e bash -s | ForEach-Object { "$_" }
    $S.Rc = $LASTEXITCODE
    return $out
  }
  $text | & wsl.exe -d $Distro -u root --cd / -e bash -s | ForEach-Object {
    if ("$_" -match '^    (\d+) MB  \d+:\d\d$') { Show-Received $Matches[1] }
    "$_"
  } | Out-Host
  $S.Rc = $LASTEXITCODE
}

# ---- 1. this computer
function Assert-Account {
  $me = Get-MySid
  if (-not (Test-Admin)) {
    if ($Elevated -or $App) { Stop-With (T 'admin_denied') }
    Write-Host (T 'admin_ask')
    $more = " -Lang $Lang -Sid $me -Elevated"
    if ($Enroll) { $more += " -Enroll '$Enroll'" }
    if ($Uninstall) { $more += ' -Uninstall' }
    if ($KeepOnline) { $more += ' -KeepOnline' }
    try { Start-Elevated (Get-Command-Line $more) } catch { Stop-With (T 'admin_denied') }
    return $false
  }
  Assert-SameAccount
  return $true
}
function Assert-SameAccount {
  $want = $Sid
  if (-not $want) { $want = Get-DesktopSid }
  if ($want -and $want -ne (Get-MySid)) { Stop-With (T 'admin_other') }
}
function Assert-Machine {
  $m = Get-Machine
  if ($m.Build -lt 19041) { Stop-With (T 'build_old') }
  if (-not $m.Virtual) { Stop-With (T 'virtual_off') }
}
function Assert-Code {   # say so now, not after a long installation; looking does not use the code up
  if (-not $Enroll) { return }
  try {
    Invoke-WebRequest "$($S.Server)/install/worker.tar.gz" -Headers @{ Authorization = "Bearer $Enroll" } -UseBasicParsing -TimeoutSec 60 | Out-Null
  } catch { if ([int]$_.Exception.Response.StatusCode -eq 401) { Stop-With (T 'no_code') 'code' } }
}

# ---- 2. WSL and Ubuntu
function Enable-Feature([string]$Name) {   # $true: Windows has to restart first
  $state = [string](Get-WindowsOptionalFeature -Online -FeatureName $Name).State
  if ($state -eq 'Enabled') { return $false }
  if ($state -eq 'EnablePending') { return $true }
  $r = Enable-WindowsOptionalFeature -Online -FeatureName $Name -All -NoRestart -WarningAction SilentlyContinue
  if ($r.RestartNeeded) { return $true }
  return ([string](Get-WindowsOptionalFeature -Online -FeatureName $Name).State -ne 'Enabled')
}
function Get-WslVersion {
  try { $out = Wsl --version } catch { return $null }   # no wsl.exe at all
  if ($S.Rc -eq 0 -and $out -match '(\d+\.\d+\.\d+)') { return [version]$Matches[1] }
  return $null
}
function Test-WslReady { $v = Get-WslVersion; return ($v -and $v -ge [version]'0.67.6') }
function Install-Wsl {   # $true: Windows has to restart first
  $restart = Enable-Feature 'VirtualMachinePlatform'
  $ready = Test-WslReady
  if (-not $ready) { if (Enable-Feature 'Microsoft-Windows-Subsystem-Linux') { $restart = $true } }
  if ($restart) { return $true }
  if ($ready) { return $false }
  foreach ($line in @('--install --no-distribution', '--update --web-download', '--update')) {
    $words = $line.Split(' ')
    try { Wsl-Show @words } catch { continue }
    if ($S.Rc -eq 3010) { return $true }
    if (Test-WslReady) { return $false }
  }
  Stop-With (T 'wsl_failed')
}
function Test-Ubuntu($D) {   # WSL 2, Ubuntu 22.04 or later
  if ($D.Version -ne 2 -or $D.Name -notmatch '^[A-Za-z0-9._-]+$') { return $false }
  $info = Wsl -d $D.Name -u root --cd / -e cat /etc/os-release
  return ($S.Rc -eq 0 -and $info -match '(?m)^ID="?ubuntu"?\s*$' -and $info -match '(?m)^VERSION_ID="?(\d+)' -and [int]$Matches[1] -ge 22)
}
function Get-Ubuntu {
  $all = @(Get-Distros)
  $saved = Get-Saved
  $order = @($all | Where-Object { $saved -and $_.Name -eq $saved }) + @($all | Where-Object { $_.Name -like 'Ubuntu*' -and $_.Name -ne $saved })
  foreach ($d in $order) { if (Test-Ubuntu $d) { return $d.Name } }
  return ''
}
function Install-Ubuntu {
  $name = 'Ubuntu'                        # the current one; next to an old one of that name, one with a number
  $find = { Get-Distros | Where-Object { $_.Name -eq $name } | Select-Object -First 1 }
  if (& $find) { $name = 'Ubuntu-24.04' }
  if (& $find) { Stop-With (T 'ubuntu_old' $name) }   # there is one already and it does not fit: it is not ours to change
  foreach ($more in @(@(), @('--web-download'))) {
    Wsl-Show --install -d $name --no-launch @more
    if ($S.Rc -eq 3010) { return '' }
    if (-not (& $find)) {   # the Store package is there, but its first start has not registered it
      $exe = Join-Path "$env:LOCALAPPDATA" "Microsoft\WindowsApps\$(if ($name -eq 'Ubuntu') { 'ubuntu' } else { 'ubuntu2404' }).exe"
      if (Test-Path $exe) { & $exe install --root | Out-Host }
    }
    if (& $find) { break }
  }
  $d = & $find
  if (-not $d) { Stop-With (T 'ubuntu_failed') }
  if ($d.Version -ne 2) { Wsl-Show --set-version $name 2 }
  if (-not (Test-Ubuntu (& $find))) { Stop-With (T 'ubuntu_failed') }
  return $name
}

# ---- 3. systemd
function Enable-Systemd([string]$Distro) {
  $out = @(Invoke-Linux $Distro 'systemd' -Quiet)
  if ($S.Rc -ne 0) { Stop-With (T 'linux_14') }
  if ($out -contains 'restart') { Wsl --terminate $Distro | Out-Null }
  Invoke-Linux $Distro 'boot'
  if ($S.Rc -ne 0) { Stop-With (T 'linux_14') }
}

# ---- 6. staying online
function Get-TaskName { 'Roan Terminal ' + (Get-MySid).Split('-')[-1] }   # one per Windows account
function Get-TaskXml([string]$Distro, [string]$User) {
  # WSL stops when its last window closes, systemd services or not, so one process stays open in it.
  # ExecutionTimeLimit PT0S is "no limit" (the default ends a task after 72 hours). The five-minute trigger brings it
  # back after any exit; IgnoreNew makes it a no-op while it runs. conhost --headless: no black window.
  $user = [Security.SecurityElement]::Escape($User)
  @"
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <Triggers>
    <LogonTrigger><Enabled>true</Enabled><UserId>$user</UserId></LogonTrigger>
    <TimeTrigger><Repetition><Interval>PT5M</Interval><StopAtDurationEnd>false</StopAtDurationEnd></Repetition><StartBoundary>2024-01-01T00:00:00</StartBoundary><Enabled>true</Enabled></TimeTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author"><UserId>$user</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings><StopOnIdleEnd>false</StopOnIdleEnd><RestartOnIdle>false</RestartOnIdle></IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <RestartOnFailure><Interval>PT1M</Interval><Count>999</Count></RestartOnFailure>
  </Settings>
  <Actions Context="Author">
    <Exec><Command>%SystemRoot%\System32\conhost.exe</Command><Arguments>--headless %SystemRoot%\System32\wsl.exe -d $Distro -u root --cd / -e sleep infinity</Arguments></Exec>
  </Actions>
</Task>
"@
}
function Register-KeepAlive([string]$Distro) {
  try {
    Register-ScheduledTask -TaskName (Get-TaskName) -Xml (Get-TaskXml $Distro (Get-MySid)) -Force | Out-Null
    Start-ScheduledTask -TaskName (Get-TaskName)
  } catch { Stop-With (T 'task_failed' $_.Exception.Message) }
}
function Unregister-KeepAlive {
  $name = Get-TaskName
  if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
    Stop-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $name -Confirm:$false
  }
}

function Get-ResumeName { 'Roan Terminal Setup ' + (Get-MySid).Split('-')[-1] }
function Register-Resume {   # the program goes on by itself after the restart: at sign-in, with its rights, no question
  if (-not $env:ROAN_APP) { return }
  $user = [Security.SecurityElement]::Escape((Get-MySid))
  $exe = [Security.SecurityElement]::Escape($env:ROAN_APP)
  $xml = @"
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <Triggers><LogonTrigger><Enabled>true</Enabled><UserId>$user</UserId><Delay>PT5S</Delay></LogonTrigger></Triggers>
  <Principals><Principal id="Author"><UserId>$user</UserId><LogonType>InteractiveToken</LogonType><RunLevel>HighestAvailable</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>5</Priority>
  </Settings>
  <Actions Context="Author"><Exec><Command>"$exe"</Command><Arguments>/resume</Arguments></Exec></Actions>
</Task>
"@
  try { Register-ScheduledTask -TaskName (Get-ResumeName) -Xml $xml -Force | Out-Null } catch { Write-Host $_.Exception.Message }
}
function Unregister-Resume {
  if (-not $App) { return }
  if (Get-ScheduledTask -TaskName (Get-ResumeName) -ErrorAction SilentlyContinue) { Unregister-ScheduledTask -TaskName (Get-ResumeName) -Confirm:$false }
}
function Ask-Restart {
  Register-Resume
  Write-Host (T 'restart') -ForegroundColor Yellow
  Report @{ Result = 'restart' }
  $S.Exit = 3010
}

# ---- 7. the result, line by line
function Show-Line([bool]$Good, [string]$Line) {
  if ($Good) { Write-Host "  [OK] $Line" -ForegroundColor Green } else { Write-Host "  [!]  $Line" -ForegroundColor Yellow }
}
function Read-Linux([string]$Distro, [string]$Action) {   # its key=value lines
  $r = @{}
  foreach ($line in @(Invoke-Linux $Distro $Action -Quiet)) { $k, $v = "$line".Trim() -split '=', 2; if ($k) { $r[$k] = $v } }
  return $r
}
function Show-LoginCommand([string]$Distro, [string]$Account, [string]$Command) {
  Write-Host "       wsl -d $Distro -u $Account -- bash -lc `"BROWSER=/usr/local/bin/winopen $Command`""
}
function Show-Result([string]$Distro) {
  Step (T 'step_result') 8
  $r = Read-Linux $Distro 'status'
  $online = $r['worker'] -eq 'online'
  Report @{ Result = 'done'; Online = $r['worker']; Codex = $r['codex']; Claude = $r['claude'] }
  if ($online) { Show-Line $true (T 'online') } else { Show-Line $false (T 'offline') }
  foreach ($tool in @(@('codex', 'Codex', 'codex login'), @('claude', 'Claude', 'claude auth login'))) {
    if ($r[$tool[0]] -eq 'yes') { Show-Line $true (T 'signed_in' $tool[1]); continue }
    Show-Line $false (T 'signed_out' $tool[1])
    Show-LoginCommand $Distro $r['user'] $tool[2]
  }
  Write-Host ''
  Write-Host (T 'sleep')
  Write-Host (T 'memory')
  Write-Host ''
  Write-Host (T 'uninstall_how')
  Write-Host ('  powershell ' + (Get-Command-Line " -Uninstall -Lang $Lang"))
  return $online
}

# ---- a terminal that is already here
function Get-Installed {
  $distro = Get-Saved
  if (-not $distro -or -not (Get-Distros | Where-Object { $_.Name -eq $distro })) { Stop-With (T 'not_installed') 'none' }
  return $distro
}
function Invoke-Restart {
  $distro = Get-Installed
  Step (T 'step_restart') 7
  Invoke-Linux $distro 'boot'
  if ($S.Rc -eq 0) { Invoke-Linux $distro 'restart' }
  if ($S.Rc -ne 0) { Stop-With (T 'linux_14') }
  try { Start-ScheduledTask -TaskName (Get-TaskName) } catch { }   # a no-op while it runs
  if (Show-Result $distro) { $S.Exit = 0 }
}
function Invoke-Login {
  $distro = Get-Installed
  $r = Read-Linux $distro 'login'
  if ($S.Rc -ne 0 -or -not $r['user']) { Stop-With (T 'linux_14') }
  Write-Host (T "login_$Login") -ForegroundColor Cyan
  Write-Host ''
  $tool = 'claude auth login'
  if ($Login -eq 'codex') { $tool = 'codex login --device-auth'; Start-Process 'https://auth.openai.com/codex/device' }
  # Start-Process, not &: the sign-in needs the real console, and Main's output goes to a pipe.
  $line = "-d $distro -u $($r['user']) -e bash -c `"cd; export PATH=~/.local/bin:/usr/local/bin:/usr/bin:/bin BROWSER=/usr/local/bin/winopen; exec $tool`""
  if ((Start-Process wsl.exe -ArgumentList $line -NoNewWindow -Wait -PassThru).ExitCode -ne 0) { Stop-With (T 'login_failed') }
  $S.Exit = 0
}

# ---- the manual way: Ubuntu is there, and the page explains each step
function Get-Ready {
  if (-not (Test-WslReady)) { try { Wsl-Show --update } catch { } }
  $distro = ''
  if (Test-WslReady) { $distro = Get-Ubuntu }
  if (-not $distro) { Stop-With (T 'no_ubuntu') }
  Set-Saved $distro
  return $distro
}
function Install-Tools([string]$Distro) {
  Step (T 'step_systemd') 4
  Enable-Systemd $Distro
  Step (T 'step_tools') 5
  Invoke-Linux $Distro 'setup'
  if ($S.Rc -ne 0) { Stop-With (T "linux_$(if (10, 11, 12 -contains $S.Rc) { $S.Rc } else { 14 })") }
}
function Invoke-Prepare {
  Assert-SameAccount
  $distro = Get-Ready
  Install-Tools $distro
  $r = Read-Linux $distro 'login'
  if ($S.Rc -ne 0 -or -not $r['user']) { Stop-With (T 'linux_14') }
  Write-Host ''
  Write-Host (T 'prepared') -ForegroundColor Green
  Write-Host ''
  # "su -" and not "-u": a login of its own, with the services of the account and without the Windows PATH
  Start-Process wsl.exe -ArgumentList "-d $distro -u root --cd / -e su - $($r['user'])" -NoNewWindow -Wait | Out-Null
  $S.Exit = 0
}
function Invoke-Browser {
  $distro = Get-Installed
  $r = Read-Linux $distro 'login'
  if ($S.Rc -ne 0 -or $r['user'] -notmatch '^[a-z0-9_][a-z0-9_.-]*$' -or $distro -notmatch '^[a-z0-9_][a-z0-9_.-]*$') {
    Stop-With (T 'browser_failed')
  }
  Write-Host (T 'browser_ready') -ForegroundColor Green
  Show-LoginCommand $distro $r['user'] 'codex login'
  Show-LoginCommand $distro $r['user'] 'claude auth login'
  $S.Exit = 0
}
function Invoke-KeepOnline {
  Assert-SameAccount
  $distro = Get-Ready
  Step (T 'step_task') 7
  Invoke-Linux $distro 'boot'
  if ($S.Rc -ne 0) { Stop-With (T 'linux_14') }
  # An ordinary account may create its own task. Only a task left by an administrator (or a policy) refuses.
  try { Register-KeepAlive $distro } catch {
    if (Test-Admin) { throw }
    $S.Known = $false
    if (-not (Assert-Account)) { $S.Exit = 0; return }
  }
  if (Show-Result $distro) { $S.Exit = 0 }
}

# ---- 8. uninstall
function Invoke-Uninstall {
  Step (T 'step_uninstall') 4
  $distro = Get-Saved
  if ($distro -and (Get-Distros | Where-Object { $_.Name -eq $distro })) {
    Invoke-Linux $distro 'boot'
    if ($S.Rc -eq 0) { Invoke-Linux $distro 'uninstall' }
    if ($S.Rc -ne 0) { Stop-With (T 'uninstall_failed') }
  }
  Unregister-KeepAlive
  Unregister-Resume
  Remove-Saved
  Report @{ Result = 'uninstalled'; Text = (T 'uninstalled') }
  Write-Host (T 'uninstalled') -ForegroundColor Green
}

function Invoke-Install {
  Step (T 'step_check') 1
  Assert-Machine
  Assert-Code
  Step (T 'step_wsl') 2
  if (Install-Wsl) { Ask-Restart; return }
  $distro = Get-Ubuntu
  if (-not $distro) {
    Step (T 'step_ubuntu') 3
    $distro = Install-Ubuntu
    if (-not $distro) { Ask-Restart; return }
  }
  Unregister-Resume
  Set-Saved $distro
  Install-Tools $distro
  Step (T 'step_connect') 6
  Invoke-Linux $distro 'connect'
  if (15, 17 -contains $S.Rc) { Stop-With (T 'no_code') 'code' }
  if ($S.Rc -ne 0) { Stop-With (T 'linux_13') }
  Report @{ Connected = 1 }
  Step (T 'step_task') 7
  Register-KeepAlive $distro
  if (Show-Result $distro) { $S.Exit = 0 }
}

function Main {
  $encoding = [Console]::OutputEncoding
  $typing = [Console]::InputEncoding
  $env:WSL_UTF8 = '1'
  $wait = [bool]$Elevated -and -not $App
  try {
    try { [Console]::OutputEncoding = New-Object Text.UTF8Encoding $false; [Console]::InputEncoding = [Text.Encoding]::ASCII } catch { }
    if ($Enroll -and $Enroll -notmatch '^[A-Za-z0-9_-]+$') { Stop-With (T 'no_code') 'code' }
    if ($Status) { if (Show-Result (Get-Installed)) { $S.Exit = 0 }; return }
    if ($Restart) { Invoke-Restart; return }
    if (@('codex', 'claude') -contains $Login) { $wait = $true; Invoke-Login; $wait = $false; return }
    if ($Prepare) { Invoke-Prepare; return }
    if ($Browser) { Invoke-Browser; return }
    if ($KeepOnline) { Invoke-KeepOnline; return }
    if (-not (Assert-Account)) { $S.Exit = 0; return }
    if ($Uninstall) { Invoke-Uninstall; $S.Exit = 0 } else { Invoke-Install }
  } catch {
    $line = $_.Exception.Message
    if (-not $S.Known) { $line = T 'failed' $line; $S.Result = 'error' }
    Report @{ Result = $S.Result; Text = $line }
    Write-Host ''
    Write-Host $line -ForegroundColor Red
    $S.Exit = 1
  } finally {
    try { [Console]::OutputEncoding = $encoding; [Console]::InputEncoding = $typing } catch { }
    if ($wait) { Write-Host ''; Read-Host (T 'close') | Out-Null }
  }
}

Main | Out-Null
exit $S.Exit
