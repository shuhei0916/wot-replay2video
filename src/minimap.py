"""
ミニマップ表示の計画（純粋ロジック）。

視聴者が「どのマップのどこで戦っているか」を学べるよう、2種類の表示を入れる:

  (a) 初弾マップ: 最初の射撃のクリップで、元映像右下のミニマップを
      縦動画に数秒重ねる（[[plan_first_shot_overlay]]）。
  (b) 移動の早送り: クリップ間で自車が大きく移動していたら、その区間を
      早送りしてミニマップを大写しにしたつなぎを挟む（[[plan_travel_segments]]）。
      自車位置は mod v5 が 1 秒ごとに記録する positions を使う。

ffmpeg のフィルタ組み立ては edit_video 側。ここはテスト可能な判定だけを持つ。
"""

import json
import math
from dataclasses import dataclass, field
from pathlib import Path

from src.config import load_config

# 1サンプル（約1秒）でこれ以上動いていれば「移動中」とみなす（停車中の揺れ・砲塔旋回を除外）
MOVING_STEP_M = 2.0


@dataclass
class TravelSegment:
    after_clip: int      # このクリップ（selected のインデックス）の直後に挿入する
    src_start: float     # 元動画での開始秒
    src_end: float       # 元動画での終了秒
    speed: float         # 再生速度倍率
    distance_m: float    # 区間内の移動距離（メートル）
    # 陣地転換（src.reposition）のとき: 出発地点から到着までの自車位置 (t, x, z)。軌跡の描画に使う
    trail: list = field(default_factory=list)

    @property
    def out_duration(self) -> float:
        return (self.src_end - self.src_start) / self.speed


def minimap_config() -> dict | None:
    """config.yaml の shorts.minimap を返す。無効・未設定なら None。"""
    cfg = (load_config().get("shorts") or {}).get("minimap") or {}
    if not cfg.get("enabled") or not cfg.get("src"):
        return None
    return cfg


def positions_from_events(data: dict, rec_start_epoch: float) -> list[tuple[float, float, float]]:
    """mod 出力の positions（[epoch, x, z]）を動画内秒数 (t, x, z) に変換する。"""
    out = []
    for row in data.get("positions") or []:
        try:
            epoch, x, z = float(row[0]), float(row[1]), float(row[2])
        except (TypeError, ValueError, IndexError):
            continue
        t = epoch - rec_start_epoch
        if t >= 0:
            out.append((round(t, 2), x, z))
    return sorted(out)


def load_positions(recording_path: Path) -> list[tuple[float, float, float]]:
    """録画のサイドカー（.meta.json / .events.json）から自車位置列を読む。無ければ []。"""
    recording_path = Path(recording_path)
    try:
        meta = json.loads(recording_path.with_suffix(".meta.json").read_text(encoding="utf-8"))
        data = json.loads(recording_path.with_suffix(".events.json").read_text(encoding="utf-8"))
        return positions_from_events(data, float(meta["rec_start_epoch"]))
    except (OSError, ValueError, KeyError):
        return []


def _moving_window(
    positions: list[tuple[float, float, float]], t0: float, t1: float
) -> tuple[float, float, float] | None:
    """
    [t0, t1] 内で実際に動いていた範囲 (最初に動いた時刻, 最後に動いた時刻, 移動距離) を返す。
    動いていなければ None。
    """
    pts = [p for p in positions if t0 <= p[0] <= t1]
    first = last = None
    dist = 0.0
    for (ta, xa, za), (tb, xb, zb) in zip(pts, pts[1:]):
        step = math.hypot(xb - xa, zb - za)
        if step >= MOVING_STEP_M:
            dist += step
            if first is None:
                first = ta
            last = tb
    if first is None:
        return None
    return first, last, dist


def plan_travel_segments(
    clip_windows: list[tuple[float, float]],
    positions: list[tuple[float, float, float]],
    min_distance_m: float = 150.0,
    target_sec: float = 3.0,
    min_speed: float = 4.0,
    max_speed: float = 16.0,
    max_out_sec: float = 5.0,
) -> list[TravelSegment]:
    """
    クリップ間の移動区間から、早送りつなぎを挿入する計画を立てる。

    Args:
        clip_windows: 採用クリップの (元動画開始秒, 終了秒)。時系列順
        positions: 自車位置 (t, x, z)
        min_distance_m: この距離以上動いた区間だけ早送りを入れる
        target_sec: 早送りの出力尺の目標
        min_speed/max_speed: 速度倍率の範囲（遅すぎると間延び、速すぎると追えない）
        max_out_sec: 出力尺の上限。最高速でも収まらない長い移動は、
            次の戦闘直前の部分（どこへ向かったかが分かる部分）だけ使う
    """
    segments: list[TravelSegment] = []
    for i, ((_, end_a), (start_b, _)) in enumerate(zip(clip_windows, clip_windows[1:])):
        if start_b - end_a <= 0:
            continue
        mw = _moving_window(positions, end_a, start_b)
        if mw is None:
            continue
        m_start, m_end, dist = mw
        if dist < min_distance_m:
            continue
        span = m_end - m_start
        speed = min(max(span / target_sec, min_speed), max_speed)
        if span / speed > max_out_sec:
            m_start = m_end - max_out_sec * speed
            span = m_end - m_start
        segments.append(TravelSegment(
            after_clip=i, src_start=round(m_start, 2), src_end=round(m_end, 2),
            speed=round(speed, 2), distance_m=round(dist, 1),
        ))
    return segments


def fit_travel_to_budget(
    segments: list[TravelSegment], clips_total_sec: float, max_total_sec: float
) -> list[TravelSegment]:
    """合計尺が上限を超えるなら、移動距離の短い早送りから落とす。"""
    kept = sorted(segments, key=lambda s: s.distance_m, reverse=True)
    while kept and clips_total_sec + sum(s.out_duration for s in kept) > max_total_sec:
        kept.pop()
    return sorted(kept, key=lambda s: s.after_clip)


def plan_first_shot_overlay(
    clip_windows: list[tuple[float, float]],
    shot_times: list[float],
    duration_sec: float = 3.0,
    lead_sec: float = 0.3,
) -> tuple[int, float, float] | None:
    """
    初弾マップを重ねるクリップと、そのクリップ内での表示区間を決める。

    最初に採用クリップ内に入っている射撃（＝動画で最初に見える射撃）の
    直後から duration_sec 表示する。クリップ末尾を超える分は切り詰める。

    Returns:
        (クリップのインデックス, クリップ内の表示開始秒, 表示終了秒)。射撃が無ければ None
    """
    for t in sorted(shot_times):
        for i, (start, end) in enumerate(clip_windows):
            if start <= t <= end:
                show_from = max(0.0, t - start + lead_sec)
                show_to = min(end - start, show_from + duration_sec)
                if show_to - show_from < 1.0:
                    # クリップ末尾ぎりぎりの射撃なら、射撃前から見せる
                    show_from = max(0.0, show_to - duration_sec)
                return i, round(show_from, 2), round(show_to, 2)
    return None


def map_area(minimap_src: dict) -> tuple[float, float]:
    """
    ミニマップの切り出し（minimap.src）の中で、地図が描かれている正方形の (左上のずれ, 一辺)。
    上端・左端にマス目の番号の帯がある。横浜PCの 507px で実測: 15px ずれて一辺 490px
    （マス目 49px × 10。2026-11-29、自車アイコンと位置の記録が一致することを確認）。
    config の minimap.src.map_area {off, size} で上書きできる。
    """
    area = minimap_src.get("map_area") or {}
    w = float(minimap_src["w"])
    return float(area.get("off", w * 15 / 507)), float(area.get("size", w * 490 / 507))


# 軌跡の見た目（2026-11-29 改: 白・太め・半透明、先端は矢印、線は滑らかに）
TRAIL_ALPHA = 0.7         # 不透明度
TRAIL_WIDTH = 10          # 線の太さ（ミニマップ大写し 1000px 上）
TRAIL_HEAD_LEN = 38       # 矢印の頭の長さ
TRAIL_HEAD_W = 36         # 矢印の頭の幅
TRAIL_START_R = 13        # 出発地点の輪の半径
TRAIL_FPS = 30


def smooth_path(pts: list[tuple[float, float, float]], iterations: int = 3) -> list[tuple[float, float, float]]:
    """(t, x, y) の折れ線を Chaikin 法でなめらかにする（両端は残す）。"""
    for _ in range(iterations):
        if len(pts) < 3:
            return pts
        out = [pts[0]]
        for a, b in zip(pts, pts[1:]):
            out.append(tuple(0.75 * p + 0.25 * q for p, q in zip(a, b)))
            out.append(tuple(0.25 * p + 0.75 * q for p, q in zip(a, b)))
        out.append(pts[-1])
        pts = out
    return pts


def trim_under_head(pts: list[tuple[float, float]], head_len: float) -> list[tuple[float, float]]:
    """
    線を矢印の頭の手前で止める: 末尾から道のりで head_len 以内の点だけを落とす。

    以前は先端の向きの前方にある点を軌跡全体から落としていたため、長く走り回った軌跡では
    途中の点がごっそり消え、残った点を結ぶ直線がマップを横切った（2026-12-09、Vz. 64 Blesk）。
    """
    import math
    acc = 0.0
    k = len(pts) - 1
    while k > 0:
        acc += math.hypot(pts[k][0] - pts[k - 1][0], pts[k][1] - pts[k - 1][1])
        if acc >= head_len:
            break
        k -= 1
    return list(pts[:k])


def render_trail_frames(trail: list[tuple[float, float, float]], bounds: tuple[float, float, float, float],
                        minimap_src: dict, map_width: int, src_start: float, speed: float,
                        out_duration: float, out_dir: Path, fps: int = TRAIL_FPS) -> str | None:
    """
    陣地転換の軌跡を、ミニマップ大写し（map_width 幅）と同じ大きさの透過 PNG の連番に描く。
    出発地点の輪 + 走った跡の線が伸びていき、先端は進む向きの矢印。白・半透明。
    早送りより前（出発から src_start まで）の部分は最初から見えている。
    Returns: ffmpeg の入力に使う連番のパターン（無ければ None）。
    """
    import cv2
    import numpy as np

    if len(trail) < 2:
        return None
    off, size = map_area(minimap_src)
    x0, z0, x1, z1 = bounds
    k = map_width / float(minimap_src["w"])
    map_h = round(minimap_src["h"] * k)

    def px(x, z):
        return (off + (x - x0) / (x1 - x0) * size) * k, (off + (z1 - z) / (z1 - z0) * size) * k

    path = smooth_path([(t, *px(x, z)) for t, x, z in trail])
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    n = max(1, int(round(out_duration * fps)))
    sh = 4   # サブピクセル精度（cv2 の shift）
    for f in range(n):
        now = src_start + f / fps * speed
        shown = [p for p in path if p[0] <= now]
        if len(shown) < len(path):   # 先端は次の点との間を補間
            nxt = path[len(shown)]
            prv = shown[-1] if shown else path[0]
            r = (now - prv[0]) / (nxt[0] - prv[0]) if nxt[0] > prv[0] else 0.0
            shown = shown + [(now, prv[1] + (nxt[1] - prv[1]) * r, prv[2] + (nxt[2] - prv[2]) * r)]
        mask = np.zeros((map_h, map_width), np.uint8)
        sx, sy = path[0][1], path[0][2]
        cv2.circle(mask, (int(sx * 16), int(sy * 16)), TRAIL_START_R * 16, 255, 4, cv2.LINE_AA, sh)
        pts = [(x, y) for _, x, y in shown]
        tip = pts[-1]
        # 向き: 先端から一定距離手前の点 → 先端
        back, acc = pts[0], 0.0
        for a, b in zip(reversed(pts[:-1]), reversed(pts[1:])):
            acc += float(np.hypot(b[0] - a[0], b[1] - a[1]))
            back = a
            if acc >= TRAIL_HEAD_LEN:
                break
        dx, dy = tip[0] - back[0], tip[1] - back[1]
        norm = float(np.hypot(dx, dy))
        if norm > 1.0:
            ux, uy = dx / norm, dy / norm
            base = (tip[0] - ux * TRAIL_HEAD_LEN, tip[1] - uy * TRAIL_HEAD_LEN)
            # 線は矢印の根元まで（頭の下に線が透けないように）
            line = trim_under_head(pts, TRAIL_HEAD_LEN) + [base]
            if len(line) >= 2:
                cv2.polylines(mask, [np.array([(int(x * 16), int(y * 16)) for x, y in line], np.int32)],
                              False, 255, TRAIL_WIDTH, cv2.LINE_AA, sh)
            head = np.array([(tip[0], tip[1]),
                             (base[0] - uy * TRAIL_HEAD_W / 2, base[1] + ux * TRAIL_HEAD_W / 2),
                             (base[0] + uy * TRAIL_HEAD_W / 2, base[1] - ux * TRAIL_HEAD_W / 2)])
            cv2.fillPoly(mask, [np.round(head * 16).astype(np.int32)], 255, cv2.LINE_AA, sh)
        elif len(pts) >= 2:
            cv2.polylines(mask, [np.array([(int(x * 16), int(y * 16)) for x, y in pts], np.int32)],
                          False, 255, TRAIL_WIDTH, cv2.LINE_AA, sh)
        img = np.zeros((map_h, map_width, 4), np.uint8)
        img[..., :3] = 255
        img[..., 3] = (mask.astype(np.float32) * TRAIL_ALPHA).astype(np.uint8)
        cv2.imwrite(str(out_dir / f"{f:04d}.png"), img)
    return str(out_dir / "%04d.png")
