# 夜間の自動バッチを登録する（出かけている間、決まった時刻だけ PC を起こして録画・アップロードし、スリープに戻す）
#   登録:   powershell -ExecutionPolicy Bypass -File scripts\register_night_batch.ps1 -At 02:00 -Count 4
#   テスト: powershell -ExecutionPolicy Bypass -File scripts\register_night_batch.ps1 -TestInMinutes 5 -Count 1
#   削除:   powershell -ExecutionPolicy Bypass -File scripts\register_night_batch.ps1 -Remove
# 前提: 設定 → アカウント → サインイン オプション →「サインインを求める」を「しない」（ロック画面だと録画できない）
#       出かける前に PC を「スリープ」にする（シャットダウンだと起こせない）
param(
    [string]$At = '02:00',
    [int]$Count = 4,
    [int]$TestInMinutes = 0,
    [switch]$Remove
)
$name = 'wot-replay2video night batch'
if ($Remove) {
    Unregister-ScheduledTask -TaskName $name -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host "タスク削除: $name"
    exit 0
}
$root = Split-Path -Parent $PSScriptRoot
$action = New-ScheduledTaskAction -Execute (Join-Path $root 'scripts\night_batch.bat') -Argument "$Count" -WorkingDirectory $root
if ($TestInMinutes -gt 0) {
    $trigger = New-ScheduledTaskTrigger -Once -At ((Get-Date).AddMinutes($TestInMinutes))
} else {
    $trigger = New-ScheduledTaskTrigger -Daily -At $At
}
# WakeToRun: スリープ中なら起こして実行する。ログオン中のユーザーとして実行（WoT と OBS は画面が要る）
$settings = New-ScheduledTaskSettingsSet -WakeToRun -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Hours 3)
Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings `
    -Description "スリープ中の PC を起こして $Count 本録画 → アップロード → スリープ" -Force | Out-Null
$when = if ($TestInMinutes -gt 0) { "$TestInMinutes 分後に1回" } else { "毎日 $At" }
Write-Host "タスク登録: $name（$when、$Count 本）"
