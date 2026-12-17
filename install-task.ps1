[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidatePattern('^([01]\d|2[0-3]):[0-5]\d$')]
    [string]$At,
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'
$project = Split-Path -Parent $PSCommandPath
$python = Join-Path $project '.venv\Scripts\pythonw.exe'
$entry = Join-Path $project 'run.py'

if (-not (Test-Path $python)) {
    throw 'Virtual environment not found. Run install.bat first.'
}

$arguments = '"{0}" --wait --send --scheduled' -f $entry
if ($DryRun) {
    $arguments = '"{0}" --wait --dry-run --scheduled' -f $entry
}

$mainAction = New-ScheduledTaskAction -Execute $python -Argument $arguments -WorkingDirectory $project
$start = [datetime]::ParseExact($At, 'HH:mm', [System.Globalization.CultureInfo]::InvariantCulture)
$cutoff = $start.Date.AddHours(23).AddMinutes(59)
if ($start -ge $cutoff) {
    throw 'The scheduled start time must be before 23:59.'
}
$dailyTrigger = New-ScheduledTaskTrigger -Daily -At $start
$repeatInterval = New-TimeSpan -Minutes 15
$repeatDuration = $cutoff - $start
if ($repeatDuration -gt $repeatInterval) {
    $repeat = New-ScheduledTaskTrigger -Once -At $start -RepetitionInterval $repeatInterval -RepetitionDuration $repeatDuration
    $dailyTrigger.Repetition = $repeat.Repetition
}
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$logonTrigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$mainSettings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 15) -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 0

Register-ScheduledTask -TaskName 'DouyinFireLocal' -Action $mainAction -Trigger @($dailyTrigger, $logonTrigger) -Principal $principal -Settings $mainSettings -Force | Out-Null
$existingHealthTask = Get-ScheduledTask -TaskName 'DouyinFireLocal-HealthCheck' -ErrorAction SilentlyContinue
if ($existingHealthTask) {
    $existingHealthTask | Disable-ScheduledTask | Out-Null
}
Write-Host "Registered DouyinFireLocal to start at $At and check for missed sends until 23:59 for the interactive signed-in user."
if ($DryRun) {
    Write-Host 'The main task runs dry-run mode. Re-register without -DryRun only after validating screenshots.'
} else {
    Write-Host 'Live sends still require config.json to set dry_run to false.'
}
Write-Host 'Automatic health checks are disabled. Sending still reports failures through notifications and logs.'
