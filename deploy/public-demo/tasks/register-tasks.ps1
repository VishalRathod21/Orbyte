<#
.SYNOPSIS
  Define the two scheduled tasks of the Orbyte public-demo workstation. PREVIEW BY DEFAULT.

.DESCRIPTION
  Orbyte backup     daily at 02:00 : orbyte-demo.ps1 backup  (verified dump, 30-day prune, and the
                                     encrypted off-machine copy when offsite.env exists)
  Orbyte ops check  every 15 min   : orbyte-demo.ps1 check   (read-only; exit 0 / 1 / 2)

  Both run as the CURRENT user, only while that user is logged on (no stored password), with no
  elevated rights, and write to <ORBYTE_HOME>\logs\. A task's "Last Run Result" in Task Scheduler
  is the command's exit code, so a critical finding (2) is visible there; nothing is e-mailed.

  Without -Apply this script only prints what it would register and changes nothing.
  Remove them again with:  Unregister-ScheduledTask -TaskName 'Orbyte backup','Orbyte ops check'

.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File register-tasks.ps1 -OrbyteHome C:\ProgramData\Orbyte
  powershell -NoProfile -ExecutionPolicy Bypass -File register-tasks.ps1 -OrbyteHome C:\ProgramData\Orbyte -Apply
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$OrbyteHome,
    [string]$Project = 'orbyte',
    [switch]$Apply
)
$ErrorActionPreference = 'Stop'
$script = (Resolve-Path (Join-Path $PSScriptRoot '..\orbyte-demo.ps1')).Path
$logs = Join-Path $OrbyteHome 'logs'
$tasks = @(
    @{ Name = 'Orbyte backup'; Command = 'backup'; Log = 'backup.log'; Trigger = 'daily 02:00' },
    @{ Name = 'Orbyte ops check'; Command = 'check'; Log = 'ops-check.log'; Trigger = 'every 15 minutes' }
)
foreach ($t in $tasks) {
    $log = Join-Path $logs $t.Log
    # One line per run with the exit code; the command's own output is appended too. Single
    # quotes only inside: the whole string is passed in double quotes to powershell -Command.
    $inner = "& '$script' $($t.Command) -OrbyteHome '$OrbyteHome' -Project '$Project' *>> '$log'; " +
             "`$c = `$LASTEXITCODE; Add-Content -LiteralPath '$log' -Value ('[' + (Get-Date -Format o) + '] exit ' + `$c); exit `$c"
    $arguments = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -Command `"$inner`""
    Write-Output "Task      : $($t.Name)"
    Write-Output "  Trigger : $($t.Trigger)"
    Write-Output "  Runs    : powershell.exe $arguments"
    Write-Output "  Log     : $log"
    if (-not $Apply) { continue }
    New-Item -ItemType Directory -Force -Path $logs | Out-Null
    $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $arguments
    if ($t.Command -eq 'backup') {
        $trigger = New-ScheduledTaskTrigger -Daily -At '02:00'
    } else {
        $trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).Date -RepetitionInterval (New-TimeSpan -Minutes 15)
    }
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 1)
    $principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
    Register-ScheduledTask -TaskName $t.Name -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null
    Write-Output "  registered"
}
if (-not $Apply) { Write-Output 'PREVIEW ONLY: nothing was registered. Add -Apply to register these tasks.' }
