# Đăng ký Task Scheduler cho FindMy Browser Keeper
# Chạy MỘT LẦN (PowerShell, không cần admin):
#   pwsh -File taskschd_install.ps1
# Gỡ:
#   Unregister-ScheduledTask -TaskName FindMyBrowserKeeper -Confirm:$false

$keeper = Join-Path $PSScriptRoot 'keeper.py'
$pythonw = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source
if (-not $pythonw) { $pythonw = 'pythonw.exe' }

$action = New-ScheduledTaskAction -Execute $pythonw `
  -Argument "`"$keeper`" run" -WorkingDirectory $PSScriptRoot

$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME

$settings = New-ScheduledTaskSettingsSet `
  -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
  -ExecutionTimeLimit ([TimeSpan]::Zero) `
  -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 5) `
  -MultipleInstances IgnoreNew

Register-ScheduledTask -TaskName 'FindMyBrowserKeeper' `
  -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null

Write-Host "✓ Đã đăng ký task FindMyBrowserKeeper (chạy khi đăng nhập Windows)."
Write-Host "  Kiểm tra: Get-ScheduledTask FindMyBrowserKeeper"
Write-Host "  Chạy ngay: Start-ScheduledTask FindMyBrowserKeeper"