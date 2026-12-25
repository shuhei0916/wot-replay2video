"""
OBS Studio の WebSocket API を使って WoT 画面を録画する。

セットアップ:
  1. OBS Studio をインストール（https://obsproject.com/）
  2. OBS を起動 → ツール → obs-websocket 設定
       「WebSocket サーバーを有効にする」にチェック
       サーバーポート: 4455
       パスワードを設定し、config.yaml の obs.password に記載する
  3. OBS 側でシーン・映像ソース・音声を設定する
     （映像: 画面キャプチャ、音声: デスクトップ音声）
  4. pip install obsws-python
"""

import shutil
import time
from pathlib import Path

try:
    import obsws_python as obs
except ImportError:
    obs = None  # type: ignore

from src.config import load_config

_obs_cfg = load_config().get("obs", {})

OBS_HOST = _obs_cfg.get("host", "localhost")
OBS_PORT = _obs_cfg.get("port", 4455)
OBS_PASSWORD = _obs_cfg.get("password", "")


def connect(timeout: int = 10, required: bool = True) -> "obs.ReqClient | None":
    """
    OBS WebSocket に接続する。

    Args:
        timeout: 接続タイムアウト秒
        required: True なら失敗時に RuntimeError、False なら None を返す
    """
    if obs is None:
        raise ImportError(
            "obsws-python が必要です: pip install obsws-python"
        )
    try:
        return obs.ReqClient(
            host=OBS_HOST, port=OBS_PORT, password=OBS_PASSWORD, timeout=timeout
        )
    except Exception as e:
        if not required:
            return None
        raise RuntimeError(
            f"OBS に接続できません: {e}\n"
            "OBS Studio が起動中か確認してください。\n"
            "ツール → obs-websocket 設定 → 「WebSocket サーバーを有効にする」"
        ) from e


def _get_client() -> "obs.ReqClient":
    return connect()


# リプレイ録画中にミュートするマイク入力ソース名
_MIC_SOURCE = _obs_cfg.get("mic_source", "マイク")


# 録画に使うシーン名。録画のたびにこのシーンへ切り替える。未設定なら OBS で今選ばれているシーン。
# 背景: 2026-12-22 に別の用途で作ったシーン（他ゲームのウィンドウキャプチャ）が選ばれたままになり、
# 12/23〜12/25 の録画6本が真っ暗になった
OBS_SCENE = _obs_cfg.get("scene") or None
# キャプチャ対象のウィンドウに含まれるべき文字列（window_capture / game_capture の window 設定）
WOT_WINDOW_KEY = "WorldOfTanks.exe"
_CAPTURE_KINDS = ("monitor_capture", "window_capture", "game_capture")


def select_scene(client) -> str:
    """
    録画用のシーン（obs.scene）に切り替え、そのシーン名を返す。
    obs.scene が未設定なら今のシーンのまま。指定のシーンが無ければ RuntimeError。
    """
    if OBS_SCENE:
        names = [s["sceneName"] for s in client.get_scene_list().scenes]
        if OBS_SCENE not in names:
            raise RuntimeError(f"OBS にシーン「{OBS_SCENE}」がありません（あるシーン: {', '.join(names)}）")
        if client.get_current_program_scene().current_program_scene_name != OBS_SCENE:
            client.set_current_program_scene(OBS_SCENE)
            print(f"OBS のシーンを「{OBS_SCENE}」に切り替えました")
        return OBS_SCENE
    return client.get_current_program_scene().current_program_scene_name


def scene_capture_problems(client, scene: str) -> list[str]:
    """
    シーンに WoT を映す有効なキャプチャソースがあるか検査する（空なら正常）。
    ウィンドウ指定のあるキャプチャは、対象が WoT のウィンドウであることも確かめる。
    """
    items = client.get_scene_item_list(scene).scene_items
    for it in items:
        if not it.get("sceneItemEnabled") or it.get("inputKind") not in _CAPTURE_KINDS:
            continue
        window = client.get_input_settings(it["sourceName"]).input_settings.get("window")
        if window is None or WOT_WINDOW_KEY in window:
            return []
    found = ", ".join(f"{it['sourceName']}({it.get('inputKind')})" for it in items) or "なし"
    return [f"シーン「{scene}」に WoT を映す有効なキャプチャソースがありません（ソース: {found}）"]


def start_recording() -> "obs.ReqClient":
    """
    OBS の録画を開始する。マイク入力はリプレイ録画に不要なためミュートする。
    録画の前に録画用のシーンへ切り替え、WoT が映るシーンか検査する（だめなら RuntimeError）。

    Returns:
        OBS クライアント（stop_recording() に渡す）
    """
    client = _get_client()
    scene = select_scene(client)
    problems = scene_capture_problems(client, scene)
    if problems:
        client.disconnect()
        raise RuntimeError(problems[0])
    try:
        client.set_input_mute(_MIC_SOURCE, True)
        print(f"マイクをミュート: {_MIC_SOURCE}")
    except Exception:
        pass  # マイクソースが存在しない場合は無視
    client.start_record()
    print("OBS 録画開始")
    return client


def stop_recording(
    client: "obs.ReqClient",
    output_path: Path | None = None,
) -> Path:
    """
    OBS の録画を停止し、録画ファイルのパスを返す。

    Args:
        client: start_recording() が返したクライアント
        output_path: ファイルの移動先パス（None なら OBS のデフォルト保存先）

    Returns:
        録画ファイルのパス
    """
    resp = client.stop_record()
    try:
        client.set_input_mute(_MIC_SOURCE, False)
    except Exception:
        pass
    client.disconnect()

    # OBS が返すパスは Windows パス（例: C:\Users\...\recording.mp4）
    recorded = Path(resp.output_path)
    print(f"OBS 録画停止: {recorded}")

    # OBS のファイナライズ（moov atom 書き込み）完了を待つ。
    # 書き込み途中で移動すると再生不能な MP4 になることがある
    last_size = -1
    for _ in range(30):
        try:
            size = recorded.stat().st_size
        except OSError:
            size = -1
        if size > 0 and size == last_size:
            break
        last_size = size
        time.sleep(1)

    if output_path is not None and recorded != output_path:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        # OBS が MP4 を書き終えるまで待つ（最大 15 秒リトライ）
        for attempt in range(15):
            try:
                shutil.move(str(recorded), str(output_path))
                return output_path
            except PermissionError:
                time.sleep(1)
        raise PermissionError(f"録画ファイルを移動できません（OBS がファイルを保持中）: {recorded}")

    return recorded
