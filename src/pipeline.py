"""
リプレイ再生 + 録画 + Shorts 生成 + アップロードのパイプライン。

各ステージは独立した関数で、process_replay() がオーケストレーションする:
  record_replay()          リプレイを再生して録画（seekable MP4）
  make_highlight_shorts()  ハイライト検出 → Shorts 生成
  build_title()            リプレイ情報からタイトル生成
  upload_shorts()          YouTube アップロード（失敗しても継続）
"""

import datetime
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

from src.config import OUTPUT_DIR, find_ffmpeg, find_ffprobe, load_config, wot_dir
from src.launcher import (
    bring_wot_to_foreground,
    is_wot_foreground,
    kill_wot,
    launch_replay,
    send_right_arrow,
    wait_for_log_marker,
    wait_for_replay_end,
    wait_for_replay_start,
)
from src.recorder import start_recording, stop_recording
from src.detect_highlights import detect_highlights
from src.edit_video import make_shorts
from src.parse_replay import parse_replay, generate_title
from src.upload_youtube import upload_video


class SilentRecordingError(RuntimeError):
    """録画の音声が無音だった（システム的な問題なのでバッチは中断すべき）。"""


class RecordingEnvironmentError(RuntimeError):
    """録画環境の異常（WoT が前面に出せない等）。バッチは中断すべき。"""


class BlackRecordingError(RecordingEnvironmentError):
    """
    録画が真っ暗だった（OBS のシーンやキャプチャ対象が違う）。以降も同じになるのでバッチは中断する。
    2026-12-23〜25: 別用途のシーンが選ばれたままで、6本が真っ暗なまま投稿された。
    """


# 正常録音は ~130-190kbps、無音録画は ~2.3kbps
MIN_AUDIO_BITRATE = 10_000

# 真っ暗判定: 録画から等間隔に取ったフレームの平均輝度（0-255）の中央値がこれ未満なら真っ暗。
# 正常な WoT の録画は 70〜115 程度、真っ暗な録画は 0 付近
BLACK_SAMPLES = 12
BLACK_MAX_LUMA = 10.0

# mod (mod_shot_logger) のイベント出力先。次のバトルで上書きされるため
# 録画ごとに <recording>.events.json へスナップショットする
SHOT_EVENTS_PATH = wot_dir() / "shot_events.json"
# 録画中だけ置くフラグ。mod はこれがあるときだけフリーカメラを追従カメラに戻す
# （手動でリプレイを見るときのフリーカメラは妨げない）
RECORDING_FLAG_PATH = wot_dir() / "replay2video_recording.flag"


class ModNotLoadedError(RecordingEnvironmentError):
    """
    録画中に mod のイベントが1件も出なかった（mod が読み込まれていない）。
    以降の録画も同じになるのでバッチは中断する。録画は捨てて投稿に回さない。

    バッチ録画中の mod はカメラ監視で必ず camera_state を記録するため、
    正常なら shot_events.json は必ずできる（射撃・被弾が0でも）。
    """


class FreeCameraError(RuntimeError):
    """録画中にフリーカメラになり、mod が追従カメラに戻せなかった（その1本だけ捨てる）。"""


def check_camera_events(data: dict) -> None:
    """
    mod のカメラ監視イベントを確認する。復帰に失敗していれば FreeCameraError。

    free_camera → camera_restored は自動で戻せたので問題なし（件数だけ表示する）。
    """
    events = data.get("events", [])
    restored = sum(1 for e in events if e.get("type") == "camera_restored")
    if restored:
        print(f"  フリーカメラを {restored} 回検出し、追従カメラに戻しました")
    if any(e.get("type") == "camera_check_error" for e in events):
        print("  警告: mod のカメラ監視でエラーが発生しました（フリーカメラ対策が効いていない可能性）")
    if any(e.get("type") == "camera_restore_failed" for e in events):
        raise FreeCameraError("録画中にフリーカメラになり、追従カメラに戻せませんでした")


def _audio_bitrate(video_path: Path) -> int | None:
    """録画の音声ビットレートを返す。検査できない場合は None。"""
    ffprobe = find_ffprobe()
    if ffprobe is None:
        return None
    r = subprocess.run(
        [ffprobe, "-v", "error", "-show_entries", "stream=bit_rate",
         "-select_streams", "a:0", "-of", "csv=p=0", str(video_path)],
        capture_output=True, text=True,
    )
    try:
        return int(r.stdout.strip())
    except ValueError:
        return None


def _frame_luma(video_path: Path, t: float) -> float | None:
    """t 秒のフレームの平均輝度（0-255）。取れなければ None。"""
    ffmpeg = find_ffmpeg()
    if ffmpeg is None:
        return None
    r = subprocess.run(
        [ffmpeg, "-v", "error", "-ss", f"{t:.2f}", "-i", str(video_path), "-frames:v", "1",
         "-vf", "scale=64:36", "-pix_fmt", "gray", "-f", "rawvideo", "-"],
        capture_output=True, timeout=60,
    )
    if r.returncode != 0 or not r.stdout:
        return None
    return sum(r.stdout) / len(r.stdout)


def recording_brightness(video_path: Path, samples: int = BLACK_SAMPLES) -> float | None:
    """録画から等間隔に取ったフレームの平均輝度の中央値。検査できなければ None。"""
    duration = _video_duration(video_path)
    if not duration:
        return None
    lumas = [
        v for k in range(samples)
        if (v := _frame_luma(video_path, duration * (k + 0.5) / samples)) is not None
    ]
    if not lumas:
        return None
    lumas.sort()
    return lumas[len(lumas) // 2]


def check_not_black(video_path: Path) -> None:
    """録画が真っ暗なら BlackRecordingError（録画は消さない。原因を見られるように残す）。"""
    luma = recording_brightness(video_path)
    if luma is None:
        print("警告: 録画の明るさを検査できませんでした")
        return
    if luma < BLACK_MAX_LUMA:
        raise BlackRecordingError(
            f"録画が真っ暗です (輝度 {luma:.1f} < {BLACK_MAX_LUMA}): {video_path}\n"
            "OBS のシーン（config の obs.scene）とキャプチャ対象のウィンドウを確認してください"
        )


def _remux_faststart(src: Path) -> Path:
    """mp4 を上書きリムックスして moov アトムを先頭に移動する（seekable 化）。"""
    ffmpeg = find_ffmpeg()
    if ffmpeg is None:
        print("警告: ffmpeg が見つかりません。シーク不可のまま出力します。")
        return src

    tmp = src.with_suffix(".tmp.mp4")
    # OBS のファイナライズ完了直後は moov atom がまだ無いことがあるためリトライ
    for attempt in range(3):
        r = subprocess.run(
            [ffmpeg, "-i", str(src), "-c", "copy", "-movflags", "+faststart", str(tmp), "-y"],
            capture_output=True,
        )
        if r.returncode == 0:
            tmp.replace(src)
            return src
        if attempt < 2:
            print(f"リムックス失敗（{attempt + 1}/3）。5秒後にリトライします...")
            time.sleep(5)
    tmp.unlink(missing_ok=True)
    raise RuntimeError(
        f"リムックスに失敗しました: {src}\n{r.stderr.decode(errors='replace')[-500:]}"
    )


def death_epoch_from_events(data: dict) -> float | None:
    """mod イベントデータから最初の death イベントの epoch を返す。無ければ None。"""
    for e in data.get("events", []):
        if e.get("type") == "death":
            try:
                return float(e["epoch"])
            except (KeyError, TypeError, ValueError):
                return None
    return None


def _make_death_early_stop(grace_sec: float):
    """
    死亡後 grace_sec 経過で録画を打ち切るための early_stop コールバックを作る。
    mod の shot_events.json を毎回読み直す（death は1回しか記録されない）。
    """
    notified = [False]

    def check() -> bool:
        try:
            data = json.loads(SHOT_EVENTS_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        death = death_epoch_from_events(data)
        if death is None:
            return False
        if not notified[0]:
            notified[0] = True
            print(f"  自車撃破を検出。{grace_sec:.0f} 秒後に録画を打ち切ります")
        return time.time() >= death + grace_sec

    return check


def _skip_intro(launched_at: float, cfg: dict) -> None:
    """
    開幕カウントダウンを右矢印キー（+10秒シーク）で飛ばす。

    ロード完了（BattleLoadingSpace → ReplayBattleSpace 遷移、arena period 2 =
    カウントダウン開始）を python.log で待ってからキーを送る。
    失敗してもリプレイは普通に流れるだけなので、全て警告止まりで続行する。
    """
    if not wait_for_log_marker("ReplayBattleSpace", launched_at, timeout=90):
        print("  警告: ロード完了を検出できず開幕スキップを見送ります")
        return
    time.sleep(float(cfg.get("delay_sec", 5)))
    if not is_wot_foreground():
        print("  警告: WoT が前面にないため開幕スキップを見送ります")
        return
    presses = int(cfg.get("presses", 2))
    send_right_arrow(presses, float(cfg.get("interval_sec", 1.2)))
    print(f"  開幕スキップ: 右矢印 ×{presses}（+{presses * 10} 秒シーク）")


def record_replay(replay_path: Path) -> Path:
    """
    リプレイを再生しながら OBS で録画して、動画ファイルパスを返す。

    録画の解像度・フレームレート・音声は OBS 側で設定する。

    Args:
        replay_path: .wotreplay ファイルの Windows パス

    Returns:
        録画された動画ファイルのパス（seekable MP4）
    """
    replay_path = Path(replay_path).resolve()

    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = OUTPUT_DIR / f"{replay_path.stem}_{ts}.mp4"
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    # 前バトルの mod イベント残骸をクリア（存在＝今回のセッションの出力と保証する）
    try:
        SHOT_EVENTS_PATH.unlink()
    except OSError:
        pass

    print(f"[1/5] WoT 起動中: {replay_path.name}")
    wot_proc, launched_at = launch_replay(replay_path)

    try:
        RECORDING_FLAG_PATH.touch()
        print("[2/5] リプレイ開始を待機中...")
        battle_log_offset = wait_for_replay_start(launched_at, timeout=300)
        if not battle_log_offset:
            raise TimeoutError("リプレイ開始の検出がタイムアウトしました")

        # OBS が monitor_capture の場合は WoT が前面にいないと別の画面が
        # 録画される（2026-07-03 の事故）。window_capture なら前面は不要
        # だが、確実な描画のため前面化は試みる（失敗しても続行）
        capture_mode = load_config().get("obs", {}).get("capture", "monitor")
        fg_ok = bring_wot_to_foreground()
        if not fg_ok and capture_mode != "window":
            raise RecordingEnvironmentError(
                "WoT ウィンドウを前面に出せません。録画すると別の画面が映るため中断します"
            )

        print(f"[3/5] 録画開始 → {out_path.name}")
        try:
            rec_client = start_recording()
        except RuntimeError as e:
            # シーンに WoT のキャプチャが無い等。以降の録画も同じになるのでバッチを止める
            raise RecordingEnvironmentError(str(e)) from e
        rec_start_epoch = time.time()

        if capture_mode != "window" and not is_wot_foreground():
            raise RecordingEnvironmentError(
                "録画開始時に WoT が前面にありません。中断します"
            )

        rec_cfg = load_config().get("recording", {})

        intro_cfg = rec_cfg.get("intro_skip", {})
        if intro_cfg.get("enabled"):
            _skip_intro(launched_at, intro_cfg)

        death_cfg = rec_cfg.get("death_cutoff", {})
        early_stop = (
            _make_death_early_stop(float(death_cfg.get("grace_sec", 20)))
            if death_cfg.get("enabled") else None
        )

        # 15分フル戦闘 + カウントダウン残りで 900 秒をわずかに超えることがある
        print("[4/5] リプレイ終了を待機中...")
        if not wait_for_replay_end(battle_log_offset, timeout=960, early_stop=early_stop):
            print("警告: リプレイ終了の検出がタイムアウトしました（強制終了）")

        print("[5/5] 録画停止・WoT 終了...")
        stop_recording(rec_client, out_path)
    finally:
        kill_wot()
        RECORDING_FLAG_PATH.unlink(missing_ok=True)

    print("リムックス中（seekable 化）...")
    _remux_faststart(out_path)

    # 無音録画ガード: 無音ならシステム的な問題（ミュート等）なので即座に検出する
    bitrate = _audio_bitrate(out_path)
    if bitrate is not None and bitrate < MIN_AUDIO_BITRATE:
        raise SilentRecordingError(
            f"録画が無音です (audio bitrate={bitrate} bps): {out_path}\n"
            "Windows ミキサーの WoT 個別ミュート・OBS の音声設定を確認してください"
        )

    # 真っ暗録画ガード: シーンやキャプチャ対象の取り違え（2026-12-23〜25 の事故）
    check_not_black(out_path)

    # サイドカー保存: 録画開始 epoch と mod イベントのスナップショット。
    # これがあれば後からでも mod ベースのハイライト検出を再実行できる
    out_path.with_suffix(".meta.json").write_text(
        json.dumps({"rec_start_epoch": rec_start_epoch, "replay": replay_path.name}),
        encoding="utf-8",
    )
    if SHOT_EVENTS_PATH.exists():
        shutil.copy(str(SHOT_EVENTS_PATH), str(out_path.with_suffix(".events.json")))
        print(f"mod イベントを保存: {out_path.with_suffix('.events.json').name}")
    else:
        print("mod イベントなし（mod 未配置または未発火。CV 検出にフォールバックします）")

    return out_path


def _detect_events(recording_path: Path):
    """
    ハイライトイベント検出。優先順位: mod > 音声+輝度融合 > 輝度のみ。

    mod イベント（サイドカー .meta.json / .events.json）は推測を含まない
    正確な射撃記録なので、存在すれば最優先で使い、音声ピークでスコア付けする。
    """
    audio = []
    try:
        from src.detect_audio_events import detect_audio_events, fuse_events
        audio = detect_audio_events(recording_path, skip_initial_sec=40.0)
    except Exception as e:
        print(f"警告: 音声解析に失敗: {e}")
        fuse_events = None

    from src.detect_mod_events import load_mod_events, score_with_audio
    dynamic_pacing = (
        load_config().get("shorts", {}).get("dynamic_clip_length", {}).get("enabled", True)
    )
    mod_events = load_mod_events(recording_path, dynamic_pacing=dynamic_pacing)
    if mod_events:
        print(f"  mod イベント {len(mod_events)} 件を使用（音声ピーク {len(audio)} 件でスコア付け）")
        return score_with_audio(mod_events, audio)

    flash = detect_highlights(recording_path)
    if audio and fuse_events is not None:
        print(f"  音声ピーク {len(audio)} 件 / 輝度フラッシュ {len(flash)} 件を融合")
        return fuse_events(flash, audio)
    return flash


def _video_duration(path: Path) -> float | None:
    ffprobe = find_ffprobe()
    if ffprobe is None:
        return None
    try:
        r = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=30,
        )
        return float(r.stdout.strip())
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def _load_heat_curve(recording_path: Path, replay_path: Path | None):
    """
    見どころ曲線（src.heat）を作る。shorts.heat.enabled が false、mod v7 の記録が無い、
    動画の長さが取れない場合は None（従来の場面単位の選択になる）。
    """
    if not (load_config().get("shorts", {}).get("heat", {}) or {}).get("enabled", True):
        return None
    duration = _video_duration(recording_path)
    if duration is None:
        return None
    tank_id = None
    if replay_path is not None:
        try:
            tank_id = parse_replay(replay_path).player_stats.type_comp_descr
        except Exception:
            pass
    from src.heat import load_heat
    return load_heat(recording_path, tank_id, duration)


def _load_hp_timeline(recording_path: Path, replay_path: Path | None):
    """
    描き直す HP バー用の HP の推移（src.hp_bar）。shorts.hp_overlay.mode が "crop" なら
    None（HUD の切り出しを使う）。最大 HP は戦闘結果の maxHealth（v8 の記録にもある）。
    """
    if (load_config().get("shorts", {}).get("hp_overlay") or {}).get("mode", "render") != "render":
        return None
    max_hp = None
    if replay_path is not None:
        try:
            max_hp = parse_replay(replay_path).player_stats.max_health or None
        except Exception:
            pass
    from src.hp_bar import load_hp_timeline
    return load_hp_timeline(recording_path, max_hp)


def _load_totals(recording_path: Path):
    """累計表示（src.totals）の推移。shorts.totals.enabled が false なら None。"""
    if not (load_config().get("shorts", {}).get("totals") or {}).get("enabled", True):
        return None
    from src.totals import load_totals
    return load_totals(recording_path)


def _map_id(replay_path: Path | None) -> str | None:
    """リプレイのマップの内部名（例 "11_murovanka"。陣地転換の軌跡を描くのに使う）。"""
    if replay_path is None:
        return None
    try:
        return parse_replay(replay_path).map_id or None
    except Exception:
        return None


def make_highlight_shorts(recording_path: Path, replay_path: Path | None = None) -> Path | None:
    """
    録画からハイライトを検出して Shorts 動画を生成する。
    replay_path があれば、車両の平均的な成績で見どころ曲線の熱を揃えるのに使う。

    Returns:
        Shorts 動画のパス。ハイライトが見つからない場合は None。
    """
    print("ハイライト検出中...")
    events = _detect_events(recording_path)
    print(f"  {len(events)} 件のショットイベントを検出")

    if not events:
        return None

    shorts_path = recording_path.with_name(recording_path.stem + "_shorts.mp4")
    print(f"Shorts 生成中 → {shorts_path.name}")
    from src.minimap import load_positions
    make_shorts(recording_path, events, shorts_path, positions=load_positions(recording_path),
                heat=_load_heat_curve(recording_path, replay_path),
                hp_timeline=_load_hp_timeline(recording_path, replay_path),
                map_id=_map_id(replay_path),
                totals=_load_totals(recording_path))
    return shorts_path


def build_titles(replay_path: Path) -> dict[str, str]:
    """
    リプレイのメタデータから多言語タイトルを生成する。

    テンプレート（既定）は en + ja。en を YouTube の既定タイトルにし、ja は
    localizations として日本語 UI の視聴者に出す（2026-11-13 方針、海外視聴者想定）。
    youtube.llm_title が有効なら claude -p で ja+en+ru を一括生成し、
    失敗時はテンプレート、解析失敗時はファイル名ベース（ja のみ）。
    """
    try:
        info = parse_replay(replay_path)
    except Exception:
        return {"ja": f"【WoT】{replay_path.stem} #Shorts #WorldOfTanks"}

    if load_config().get("youtube", {}).get("llm_title", False):
        from src.llm_title import generate_titles_llm
        titles = generate_titles_llm(info)
        if titles:
            return titles
        print("警告: LLM タイトル生成に失敗。テンプレートにフォールバックします")

    from src.parse_replay import TITLE_LANGS
    return {lang: generate_title(info, lang=lang) for lang in TITLE_LANGS}


def build_description(replay_path: Path) -> str | None:
    """
    概要欄。タイトルの車両名が略称のときは正式名を1行目に入れる（正式名でも検索で見つかるように。
    2026-12-19〜）。Web 由来はプレイヤー名も入れる。どちらも無ければ None。
    """
    from src.collect_web import build_description as web_description, origin_for
    from src.parse_replay import _vehicle_display_name, vehicle_full_name

    lines: list[str] = []
    info = None
    try:
        info = parse_replay(replay_path)
        full = vehicle_full_name(info.player_vehicle)
        if full != _vehicle_display_name(info.player_vehicle):
            lines.append(full)
    except Exception:
        pass
    origin = origin_for(replay_path.name)
    if origin is not None:
        try:
            lines.append(web_description(info if info is not None else parse_replay(replay_path)))
        except Exception:
            lines.append(f"Player: {origin.get('player', '')} ({origin.get('region', '')})")
    return "\n".join(lines) or None


def upload_shorts(
    video_path: Path,
    title: str,
    localizations: dict[str, str] | None = None,
    description: str | None = None,
) -> None:
    """Shorts を YouTube にアップロードする。失敗してもパイプラインは継続する。"""
    try:
        from src.schedule import allocate_publish_at, commit_publish_at

        yt = load_config().get("youtube", {})
        if not yt.get("enabled", True):
            print("YouTube アップロードは無効化されています (youtube.enabled: false)")
            return
        publish_at = allocate_publish_at()
        video_id = upload_video(
            video_path=video_path,
            title=title,
            privacy=yt.get("privacy", "private"),
            category_id=yt.get("category_id", "20"),
            extra_tags=yt.get("default_tags", []),
            localizations=localizations,
            publish_at=publish_at,
            description=description,
        )
        if video_id and publish_at:
            commit_publish_at(publish_at)
    except Exception as e:
        print(f"警告: YouTube アップロードに失敗しました（動画は保持）: {e}")


def _delete_raw_if_longform_disabled(recording: Path, shorts_stem: str) -> None:
    """
    ロング動画パイプラインが無効（既定）なら、Shortsアップロードが実際に成功した
    ことを確認したうえで生録画を削除する。有効な場合は、ロング動画アップロード側が
    アップロード後に削除する想定のため、ここでは削除しない
    （[[longform-pipeline-verified]] 参照。再開時は youtube.longform.enabled を
    true に戻すだけで、生録画削除は再びロング動画側に委ねられる）。
    """
    if load_config().get("youtube", {}).get("longform", {}).get("enabled", True):
        return
    from src.upload_youtube import VIDEO_ID_LOG, get_video_id
    if get_video_id(shorts_stem, VIDEO_ID_LOG) is None:
        return  # Shorts アップロードが未確認（失敗/クォータ切れ等）なら残す
    recording.unlink(missing_ok=True)


def _print_combat_check(replay_path: Path, events_path: Path) -> None:
    """mod の集計（射撃・命中・与ダメ・撃破）を戦闘結果と並べて表示する。失敗しても続行。"""
    try:
        from src.detect_mod_events import combat_summary
        m = combat_summary(json.loads(events_path.read_text(encoding="utf-8")))
        s = parse_replay(replay_path).player_stats
        print(f"  mod の記録: 射撃 {m['shots']}（結果 {s.shots}）/ 命中 {m['hits']}"
              f"（結果 {s.direct_hits}、うち非貫通 {m['no_damage_hits']}）/ 与ダメ {m['damage']}"
              f"（結果 {s.damage_dealt}）/ 撃破 {m['kills']}（結果 {s.kills}）"
              f" / 弾いた被弾 {m['blocked_hits']} / ブラインド撃破 {m['blind_kills']}")
        print(f"  戦果: 防いだダメ {m['blocked_damage']}（結果 {s.damage_blocked}）/ 偵察アシスト "
              f"{m['assist_radio']}（結果 {s.damage_assisted_radio}）/ 履帯アシスト {m['assist_track']} / "
              f"発見 {m['spotted']}（結果 {s.spotted}）/ 自車のモジュール被害 {m['module_damage']}")
    except Exception as e:
        print(f"  mod の記録と戦闘結果の照合をスキップ: {e}")


def process_replay(replay_path: Path) -> Path:
    """
    1本のリプレイを録画 → Shorts 生成 → アップロードまで処理する。

    ロング動画パイプラインが無効なら、用済みになった生録画は自動削除する
    （ハイライトが無ければ即削除、Shorts生成時はアップロード成功を確認してから削除）。

    Returns:
        Shorts 動画のパス（ハイライトなしの場合は録画ファイルのパス）
    """
    replay_path = Path(replay_path)
    recording = record_replay(replay_path)

    events_path = recording.with_suffix(".events.json")
    if not events_path.exists() and load_config().get("recording", {}).get("require_mod", True):
        # 未処理扱いのまま（processed.json に載らない）なので mod を直せば次のバッチで録り直す
        recording.unlink(missing_ok=True)
        recording.with_suffix(".meta.json").unlink(missing_ok=True)
        raise ModNotLoadedError(
            "録画中に mod のイベントが記録されませんでした（mod が読み込まれていない）。"
            "録画は破棄しました。python mods/deploy_mod.py で配置を確認してください"
        )
    if events_path.exists():
        _print_combat_check(replay_path, events_path)
        try:
            check_camera_events(json.loads(events_path.read_text(encoding="utf-8")))
        except FreeCameraError:
            # 未処理扱いのまま（processed.json に載らない）なので次のバッチで録り直す
            recording.unlink(missing_ok=True)
            raise

    shorts_path = make_highlight_shorts(recording, replay_path)
    if shorts_path is None:
        print(f"ハイライトが見つかりませんでした。録画のみ保存: {recording}")
        recording.unlink(missing_ok=True)
        return recording

    titles = build_titles(replay_path)
    title = titles.get("en") or titles["ja"]  # 既定タイトルは英語
    shorts_path.with_suffix(".txt").write_text(title, encoding="utf-8")
    # 多言語タイトルはサイドカーに保存（バックログからのアップロードでも使う）
    shorts_path.with_suffix(".titles.json").write_text(
        json.dumps(titles, ensure_ascii=False), encoding="utf-8",
    )
    print(f"タイトル: {title}")
    # Web 由来はプレイヤー名を概要欄に載せる（サイドカーはバックログ投稿でも使う）
    description = build_description(replay_path)
    if description:
        shorts_path.with_suffix(".desc.txt").write_text(description, encoding="utf-8")

    upload_shorts(shorts_path, title, localizations=titles, description=description)
    print(f"完了: {shorts_path}")
    _delete_raw_if_longform_disabled(recording, shorts_path.stem)
    return shorts_path


if __name__ == "__main__":
    if len(sys.argv) < 2:
        project_root = Path(__file__).parent.parent
        replays = sorted((project_root / "replays").glob("*.wotreplay"))
        if not replays:
            print("使い方: python -m src.pipeline <replay.wotreplay>")
            sys.exit(1)
        replay = replays[0]
    else:
        replay = Path(sys.argv[1])

    out = process_replay(replay)
    print(f"\n動画ファイル: {out}")
