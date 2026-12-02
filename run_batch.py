"""
夜間バッチ実行スクリプト。

Google Drive の replays フォルダから、現行クライアントで再生可能な
リプレイを自動選択して処理する:
  1. MIN_DATE 以降のファイルに絞る（旧クライアント世代を除外）
  2. 最新リプレイと同じクライアントバージョンのものだけ残す
  3. processed.json で処理済みを除外（src.batch 側で実施）
"""

import sys
from pathlib import Path

# コンソールが CP932 でも LLM 生成タイトル等の非対応文字（— など）で
# 落ちないようにする（表示は化けてもパイプラインは止めない）
for _stream in (sys.stdout, sys.stderr):
    if _stream is not None and hasattr(_stream, "reconfigure"):
        _stream.reconfigure(errors="replace")

from src.batch import process_replays
from src.config import replays_dir
from src.parse_replay import read_replay_version

# 現行クライアント世代（v2.3.x）の最初のリプレイ日
MIN_DATE = "20260619"


def collect_replays(replay_dir: Path | None = None) -> list[Path]:
    replay_dir = replay_dir if replay_dir is not None else replays_dir()
    # 先頭8桁が日付のファイルのみ対象。ゲームが書き込み中の temp.wotreplay 等を
    # 除外する（辞書順比較だと "temp..." が MIN_DATE を超えてしまい、さらに
    # sorted() の最後尾に来てバージョン判定まで壊す）
    candidates = sorted(
        p for p in replay_dir.glob("*.wotreplay")
        if p.name[:8].isdigit() and p.name[:8] >= MIN_DATE
    )
    if not candidates:
        return []

    # 最新リプレイのバージョン = 現行クライアントで再生可能なバージョン
    target_version = read_replay_version(candidates[-1])
    if not target_version:
        print(f"警告: 最新リプレイのバージョンを取得できません: {candidates[-1].name}")
        return candidates

    matched = [p for p in candidates if read_replay_version(p) == target_version]
    skipped = len(candidates) - len(matched)
    if skipped:
        print(f"バージョン不一致でスキップ: {skipped} 本（対象バージョン: {target_version}）")
    return matched


class _Tee:
    """標準出力をコンソールとログファイルの両方に書く（リモートから進捗を確認するため）。"""

    def __init__(self, stream, log_file):
        self._stream = stream
        self._log = log_file

    def write(self, s):
        self._stream.write(s)
        self._log.write(s)
        self._log.flush()

    def flush(self):
        self._stream.flush()
        self._log.flush()

    def __getattr__(self, name):
        return getattr(self._stream, name)


def _start_logging() -> Path:
    import datetime
    from src.config import OUTPUT_DIR
    log_dir = OUTPUT_DIR / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    path = log_dir / f"batch_{datetime.datetime.now():%Y%m%d_%H%M%S}.log"
    f = open(path, "w", encoding="utf-8", errors="replace")
    sys.stdout = _Tee(sys.stdout, f)
    sys.stderr = _Tee(sys.stderr, f)
    return path


def collect_web_replays(target_version: str) -> list[Path]:
    """Web から収集済みのリプレイのうち、現行クライアントで再生できるもの。"""
    from src.collect_web import web_config, web_dir
    if not web_config()["enabled"]:
        return []
    return [
        p for p in sorted(web_dir().glob("*.wotreplay"))
        if read_replay_version(p) == target_version
    ]


def _collect_from_web() -> None:
    """録画前に Web から新着の好成績リプレイを取り込む。失敗してもバッチは続ける。"""
    from src.collect_web import collect, web_config
    if not web_config()["enabled"]:
        return
    try:
        collect()
    except Exception as e:
        print(f"警告: Web リプレイ収集に失敗しました（バッチは続行）: {e}")


def _prune_old_replays() -> None:
    """再生できない旧バージョンのリプレイをごみ箱へ送る（replays.prune.enabled の PC のみ）。"""
    from src.prune_replays import prune, prune_enabled
    if not prune_enabled():
        return
    try:
        prune()
    except Exception as e:
        print(f"警告: 旧リプレイの整理に失敗しました（バッチは続行）: {e}")


def _keep_awake(on: bool) -> None:
    """
    処理中はスリープ・画面オフをさせない（Windows の SetThreadExecutionState）。タイマーで起こされた
    PC は、操作が無いと約2分で再びスリープする（無人スリープ）ため、夜間バッチでは必須。
    画面も点けておく（WoT と OBS は画面が表示されている状態で動かす）。
    """
    try:
        import ctypes
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED, ES_DISPLAY_REQUIRED = 0x80000000, 0x00000001, 0x00000002
        flags = ES_CONTINUOUS | (ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED if on else 0)
        ctypes.windll.kernel32.SetThreadExecutionState(flags)
    except Exception as e:
        print(f"警告: スリープ抑止の切り替えに失敗しました: {e}")


def _go_to_sleep() -> None:
    """PC をスリープさせる（休止状態ではなくスリープ。タイマーで次の夜に起こせるように）。"""
    import subprocess
    print("PC をスリープします。")
    subprocess.run(["powershell", "-NoProfile", "-Command",
                    "Add-Type -AssemblyName System.Windows.Forms; "
                    "[System.Windows.Forms.Application]::SetSuspendState('Suspend', $false, $false)"],
                   check=False)


def _run(max_count: int | None = None) -> None:
    _prune_old_replays()
    _collect_from_web()
    replays = collect_replays()
    if replays:
        replays = replays + collect_web_replays(read_replay_version(replays[-1]))
    if not replays:
        print(f"対象リプレイがありません: {replays_dir()}")
        return
    process_replays(replays, max_count=max_count)


def _parse_args(argv: list[str]):
    import argparse
    ap = argparse.ArgumentParser(description="録画バッチ")
    ap.add_argument("--max", type=int, default=None, help="この本数を処理したら終える（夜間の自動バッチ用）")
    ap.add_argument("--sleep-after", action="store_true",
                    help="終わったら PC をスリープする（タスクスケジューラで起こした夜間バッチ用）")
    return ap.parse_args(argv)


if __name__ == "__main__":
    args = _parse_args(sys.argv[1:])
    print(f"ログ: {_start_logging()}")
    if args.sleep_after:
        _keep_awake(True)
    try:
        _run(args.max)
    finally:
        if args.sleep_after:
            # 昼のアップロード（12:00 のタスク）はスリープ中だと次に起きたとき＝録画中に走るので、ここで済ませる
            import subprocess
            print("アップロード待ちの Shorts を予約投稿します...")
            subprocess.run([sys.executable, "-u", "upload_backlog.py"], check=False)
            _keep_awake(False)
            _go_to_sleep()
