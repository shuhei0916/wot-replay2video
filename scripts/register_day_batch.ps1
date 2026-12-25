# 昼の自動バッチを登録する（毎日決まった時刻に N 本だけ録画する。1本約10分）
#   登録: powershell -ExecutionPolicy Bypass -File scripts\register_day_batch.ps1 -At 11:30 -Count 3
#   留守中: powershell -ExecutionPolicy Bypass -File scripts\register_day_batch.ps1 -At 11:30 -Count 6 -SleepAfter
#           （-SleepAfter: 終わったら PC をスリープに戻す。使用中でもスリープするので在宅中は付けない）
#   削除: powershell -ExecutionPolicy Bypass -File scripts\register_day_batch.ps1 -Remove
# 前提: サインイン オプションの「サインインを求める」が「しない」（ロック画面だと録画できない）
# 注意: 実行時刻に WoT で遊んでいると録画と衝突する。途中で止めるときは stop_batch.bat
param(
    [string]$At = '11:30',
    [int]$Count = 3,
    [string]$StartDate = '',
    [switch]$SleepAfter,
    [switch]$Remove
)
$name = 'wot-replay2video day batch'
if ($Remove) {
    Unregister-ScheduledTask -TaskName $name -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host "タスク削除: $name"
    exit 0
}
$root = Split-Path -Parent $PSScriptRoot
$batArgs = if ($SleepAfter) { "$Count sleep" } else { "$Count" }
$after = if ($SleepAfter) { '終わったらスリープ' } else { 'スリープはしない' }
$action = New-ScheduledTaskAction -Execute (Join-Path $root 'scripts\day_batch.bat') -Argument $batArgs -WorkingDirectory $root
$first = if ($StartDate) { [datetime]"$StartDate $At" } else { [datetime]$At }
if ($first -lt (Get-Date)) { $first = $first.AddDays(1) }
$trigger = New-ScheduledTaskTrigger -Daily -At $first
# WakeToRun: スリープ中なら起こして実行する（録画後は -SleepAfter のときだけスリープに戻す）。ログオン中のユーザーとして実行（WoT と OBS は画面が要る）
$settings = New-ScheduledTaskSettingsSet -WakeToRun -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Minutes ([math]::Max(60, $Count * 30)))
Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings `
    -Description "毎日 $At に $Count 本録画（$after）" -Force | Out-Null
Write-Host "タスク登録: $name（$($first.ToString('yyyy-MM-dd HH:mm')) から毎日、$Count 本、$after）"
