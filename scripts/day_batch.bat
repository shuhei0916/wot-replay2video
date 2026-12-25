@echo off
rem 昼の自動バッチ（タスクスケジューラが実行する。scripts\register_day_batch.ps1 で登録）
rem 決まった本数を録画して終わる（できた Shorts はその都度予約投稿される）
rem 引数: 本数 [sleep]  sleep を付けると、終わったあとアップロード待ちを上げて PC をスリープする（留守中用）
chcp 65001 >nul
title wot-replay2video day batch
set PYTHONUTF8=1
cd /d "%~dp0.."
if exist output\STOP_BATCH del output\STOP_BATCH
set N=%1
if "%N%"=="" set N=3
set SLEEP_OPT=
if /i "%2"=="sleep" set SLEEP_OPT=--sleep-after
".venv\Scripts\python.exe" -u run_batch.py --max %N% %SLEEP_OPT%
