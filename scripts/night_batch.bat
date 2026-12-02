@echo off
rem 夜間の自動バッチ（タスクスケジューラがスリープ中の PC を起こして実行する。scripts\register_night_batch.ps1 で登録）
rem 決まった本数を録画 → アップロード → PC をスリープに戻す
chcp 65001 >nul
set PYTHONUTF8=1
cd /d "%~dp0.."
if exist output\STOP_BATCH del output\STOP_BATCH
set N=%1
if "%N%"=="" set N=4
".venv\Scripts\python.exe" -u run_batch.py --max %N% --sleep-after
