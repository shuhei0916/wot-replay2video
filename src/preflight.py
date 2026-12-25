"""
録画前プリフライトチェック。

バッチ録画の前に以下を検査し、一晩分の録画を無駄にする事故を防ぐ:
  1. ディスク空き容量
  1b. mod の配置（未配置・古ければ自動配置）
  2. OBS が起動しているか（起動していなければ自動起動）
  3. デスクトップ音声ソースの設定（ミュート・音量・録画トラック割り当て）
  4. 録画用シーン（obs.scene）に切り替え、WoT を映すキャプチャソースがあるか
  5. テスト録画: 実際に音を鳴らして数秒録画し、音声が記録されるか検証

背景: 2026-06/21〜07/02 の録画が Windows ミキサーの WoT 個別ミュートで
全て無音になり、一週間分の録画が無駄になった。2026-07-27 には output/
のフル録画肥大化でディスクが満杯になり、バッチ後半が連鎖的に失敗した。
"""

import shutil
import subprocess
import sys
import time
from pathlib import Path

from src.config import OUTPUT_DIR, find_ffmpeg, find_ffprobe, load_config, wot_client_version, wot_dir
from src.recorder import connect as obs_connect
from src.recorder import scene_capture_problems, select_scene

_obs_cfg = load_config().get("obs", {})
_preflight_cfg = load_config().get("preflight", {})

OBS_EXE = Path(_obs_cfg.get(
    "exe", r"C:\Program Files\obs-studio\bin\64bit\obs64.exe"
))
TEST_WAV = r"C:\Windows\Media\Alarm01.wav"

# 2026-07-27: output/ にフル録画(未編集)が523GB溜まってC:ドライブを満杯にし、
# 53本目でリムックス失敗、以降47本連続でリプレイ開始検出タイムアウトという
# 連鎖障害が起きた。同じ事故を録画開始前に検知するための下限値。
MIN_FREE_GB = _preflight_cfg.get("min_free_gb", 50)

# 無音判定: 正常録音は ~130-190kbps、無音は ~2.3kbps
MIN_AUDIO_BITRATE = 10_000
MIN_TEST_MAX_VOLUME_DB = -40.0


def check_disk_space() -> list[str]:
    """output/ があるドライブの空き容量を検査する（不足していれば問題を返す）。"""
    free_gb = shutil.disk_usage(OUTPUT_DIR).free / 1e9
    if free_gb < MIN_FREE_GB:
        return [
            f"ディスク空き容量が不足しています ({free_gb:.1f} GB < {MIN_FREE_GB} GB)。"
            "output/ 内の未編集フル録画を削除するか退避してください"
        ]
    return []


def ensure_obs_running():
    """
    OBS に接続できなければ起動し、WebSocket 接続できるまで待つ。

    Returns:
        接続済みの ReqClient

    Raises:
        RuntimeError: 起動・接続に失敗した場合
    """
    client = obs_connect(timeout=3, required=False)
    if client is not None:
        return client

    if not OBS_EXE.exists():
        raise RuntimeError(f"OBS が見つかりません: {OBS_EXE}")

    print(f"OBS を起動します: {OBS_EXE}")
    # OBS は作業ディレクトリが bin/64bit でないと起動に失敗する
    subprocess.Popen(
        [str(OBS_EXE), "--disable-shutdown-check", "--minimize-to-tray"],
        cwd=str(OBS_EXE.parent),
    )

    deadline = time.time() + 120
    while time.time() < deadline:
        time.sleep(3)
        client = obs_connect(timeout=3, required=False)
        if client is not None:
            print("OBS WebSocket に接続しました")
            if wait_until_ready(client, deadline):
                return client
            raise RuntimeError("OBS を起動しましたが、準備が整いません（NotReady のまま）")
    raise RuntimeError("OBS を起動しましたが WebSocket に接続できません")


def wait_until_ready(client, deadline: float, interval: float = 2.0) -> bool:
    """
    起動直後の OBS は WebSocket につながっても、シーンを読み込み終えるまで
    要求に code 207（NotReady）を返す。読み込みが終わるまで待つ。
    （2026-12-17: 自動起動した昼バッチが、起動直後の 207 でプリフライトに落ちた）
    """
    while True:
        try:
            client.send("GetSpecialInputs", {})
            return True
        except Exception as e:
            if "207" not in str(e) or time.time() >= deadline:
                return "207" not in str(e)
        time.sleep(interval)


def check_audio_settings(client) -> list[str]:
    """デスクトップ音声の設定を検査し、問題のリストを返す（空なら正常）。"""
    problems = []
    try:
        sp = client.send("GetSpecialInputs", {})
        desktop = getattr(sp, "desktop1", None)
    except Exception as e:
        return [f"特殊入力を取得できません: {e}"]

    if not desktop:
        return ["デスクトップ音声ソースが設定されていません"]

    try:
        if client.get_input_mute(desktop).input_muted:
            problems.append(f"「{desktop}」がミュートされています")
        vol = client.get_input_volume(desktop)
        if vol.input_volume_mul < 0.5:
            problems.append(
                f"「{desktop}」の音量が低すぎます ({vol.input_volume_db:.1f} dB)"
            )
        tracks = client.send(
            "GetInputAudioTracks", {"inputName": desktop}
        ).input_audio_tracks
        if not tracks.get("1", False):
            problems.append(f"「{desktop}」が録画トラック1に割り当てられていません")
    except Exception as e:
        problems.append(f"「{desktop}」の設定を検査できません: {e}")

    return problems


def check_video_source(client) -> list[str]:
    """
    録画用のシーン（obs.scene）に切り替え、WoT を映す有効なキャプチャソースがあるか検査する。
    2026-12-22〜25: 別用途のシーンが選ばれたままで録画が真っ暗になった。
    """
    try:
        scene = select_scene(client)
        return scene_capture_problems(client, scene)
    except Exception as e:
        return [f"録画用シーンを検査できません: {e}"]


def _audio_stats(video_path: str) -> tuple[int | None, float | None]:
    """録画ファイルの音声ビットレートと最大音量(dB)を返す。"""
    bitrate = None
    max_vol = None

    ffprobe = find_ffprobe()
    if ffprobe:
        r = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "stream=bit_rate",
             "-select_streams", "a:0", "-of", "csv=p=0", video_path],
            capture_output=True, text=True,
        )
        try:
            bitrate = int(r.stdout.strip())
        except ValueError:
            pass

    ffmpeg = find_ffmpeg()
    if ffmpeg:
        r = subprocess.run(
            [ffmpeg, "-i", video_path, "-af", "volumedetect", "-f", "null", "-"],
            capture_output=True, text=True, errors="replace",
        )
        for line in r.stderr.splitlines():
            if "max_volume" in line:
                try:
                    max_vol = float(line.split(":")[1].strip().split(" ")[0])
                except (IndexError, ValueError):
                    pass

    return bitrate, max_vol


def test_recording(client) -> list[str]:
    """
    テスト音を鳴らしながら数秒録画し、音声が実際に記録されるか検証する。
    録画したテストファイルは削除する。
    """
    import winsound

    client.start_record()
    time.sleep(1)
    try:
        winsound.PlaySound(TEST_WAV, winsound.SND_FILENAME | winsound.SND_ASYNC)
        time.sleep(5)
    finally:
        winsound.PlaySound(None, winsound.SND_PURGE)
        resp = client.stop_record()

    test_file = Path(resp.output_path)
    time.sleep(3)  # OBS の書き終わり待ち

    bitrate, max_vol = _audio_stats(str(test_file))

    try:
        test_file.unlink()
    except OSError:
        pass

    problems = []
    if bitrate is None and max_vol is None:
        problems.append("テスト録画の音声を解析できません（ffmpeg/ffprobe 未検出？）")
    if bitrate is not None and bitrate < MIN_AUDIO_BITRATE:
        problems.append(
            f"テスト録画が無音です (audio bitrate={bitrate} bps)。"
            "Windows ミキサーのアプリ個別ミュート等を確認してください"
        )
    if max_vol is not None and max_vol < MIN_TEST_MAX_VOLUME_DB:
        problems.append(
            f"テスト録画の音量が異常に低いです (max {max_vol:.1f} dB)"
        )
    return problems


MODS_DIR = Path(__file__).parent.parent / "mods"
# mods/ のソース → res_mods/<version>/scripts/client/ に置かれる .pyc（deploy_mod.py と同じ対応）
MOD_FILES = {"game_bootstrap.py": "game.pyc", "mod_shot_logger.py": "mod_shot_logger.pyc"}


def mod_required() -> bool:
    """mod が無いとき録画を止めるか（recording.require_mod、既定 true）。"""
    return bool(load_config().get("recording", {}).get("require_mod", True))


def mod_deploy_reason(dest_dir: Path, mods_dir: Path = MODS_DIR) -> str | None:
    """
    mod の配置し直しが必要なら理由を返す（不要なら None）。
    - .pyc が無い（クライアント更新で res_mods のバージョンフォルダが変わった等）
    - ソースの方が新しい（mod を更新したのに配置し忘れた）
    """
    for src, out in MOD_FILES.items():
        pyc = dest_dir / out
        if not pyc.exists():
            return f"{out} が未配置"
        if (mods_dir / src).stat().st_mtime > pyc.stat().st_mtime:
            return f"{src} が配置済みの {out} より新しい"
    return None


def ensure_mod_deployed() -> list[str]:
    """
    mod (mod_shot_logger) が現行クライアントの res_mods に最新の状態で置かれているか
    確認し、必要なら deploy_mod.py で自動配置する。直せなければ問題を返す。

    2026-11-24: クライアントが 2.4.2.0 に更新されたのに mod が未配置のまま 8 本録画され、
    撃破後打ち切り・フリーカメラ復帰・mod ベースのハイライト検出がすべて無効だった
    （当時は警告 1 行のみで気づけなかった）。
    """
    try:
        version = wot_client_version()
    except (OSError, RuntimeError) as e:
        return [f"クライアントバージョンを確認できません（mod の配置を検査できない）: {e}"]
    dest_dir = wot_dir() / "res_mods" / version / "scripts" / "client"
    reason = mod_deploy_reason(dest_dir)
    if reason is None:
        print(f"mod 配置 OK（v{version}）")
        return []

    print(f"mod を配置します（v{version}、{reason}）...")
    r = subprocess.run(
        [sys.executable, str(MODS_DIR / "deploy_mod.py")],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    print((r.stdout or "").rstrip())
    reason = mod_deploy_reason(dest_dir)
    if r.returncode == 0 and reason is None:
        print("[OK] mod を自動配置しました")
        return []
    return [f"mod の自動配置に失敗しました（{reason or 'deploy_mod.py が異常終了'}）。"
            f"手動で python mods/deploy_mod.py を実行してください\n{(r.stderr or '').strip()}"]


def run_preflight() -> bool:
    """
    プリフライトチェックを実行し、録画可能な状態なら True を返す。
    問題があれば内容を表示して False を返す。
    """
    print("=== 録画プリフライトチェック ===")
    disk_problems = check_disk_space()
    if disk_problems:
        for p in disk_problems:
            print(f"[NG] {p}")
        return False

    mod_problems = ensure_mod_deployed()
    if mod_problems:
        if mod_required():
            for p in mod_problems:
                print(f"[NG] {p}")
            return False
        for p in mod_problems:
            print(f"[warn] {p}（recording.require_mod=false のため続行。CV 検出になります）")
    try:
        client = ensure_obs_running()
    except RuntimeError as e:
        print(f"[NG] {e}")
        return False

    problems = []
    problems += check_audio_settings(client)
    problems += check_video_source(client)

    if not problems:
        print("設定検査 OK。テスト録画を実行します...")
        problems += test_recording(client)

    client.disconnect()

    if problems:
        for p in problems:
            print(f"[NG] {p}")
        return False

    print("[OK] プリフライトチェック合格")
    return True


if __name__ == "__main__":
    import sys
    sys.exit(0 if run_preflight() else 1)
