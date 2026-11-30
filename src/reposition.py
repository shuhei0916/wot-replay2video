"""
意味のある移動（陣地転換）の判定（2026-11-29）。

以前の早送りは「採用したクリップの間で、走った道のりが150m以上」だった。これでは前後に
揺れているだけ（顔出し・豚飯）でも早送りになり、ポジショニングの勉強にならなかった。

判定:
  1. 止まった場所（stop）: 正味の速さ（5秒間の直線距離 ÷ 5秒）が STILL_SPEED_MPS 未満の
     時間が STOP_MIN_SEC 秒以上続いた区間。顔出し・豚飯のような前後の揺れは正味では
     ほとんど動かないので止まっている扱い。中心が STOP_RADIUS_M 以内の隣り合う区間は1つにする。
     走りながら撃つ車両（軽戦車など）のため、成果（命中・アシスト等）を出した瞬間の位置も
     拠点として足す。
  2. 移動（move）: 止まった場所 A → 次の止まった場所 B。距離は道のりではなく A と B の
     中心の間の直線距離（出て行って戻っただけの移動は短くなる）。MIN_NET_M 以上が候補。
  3. 意味: 移動の前後で「自分の貢献の熱」（与ダメ・命中・撃破・アシスト。被弾は入れない）
     を比べる。移動前 = A にいた最後の BEFORE_SEC 秒の最大、移動後 = B に着いてから
     AFTER_SEC 秒の、自車が B の近くにいる間の最大。移動後がしきい値以上で、移動前より
     MIN_GAIN 以上上がったものを、意味のある陣地転換とする。
  後退（被弾して下がる）は熱が下がるので入らない（todo: 別の扱い）。
初期位置は初弾マップ（minimap.plan_first_shot_overlay）で見せるので、ここでは扱わない
（最初の止まった場所 = 出撃地点からの移動は meaningful にしない）。
"""

import math
from dataclasses import dataclass, field

STOP_RADIUS_M = 25.0
STOP_MIN_SEC = 8.0
MIN_NET_M = 150.0
STILL_SPEED_MPS = 3.0   # 正味の速さ（5秒間の直線距離 ÷ 5秒）がこれ未満なら止まっている
SHORT_STOP_SEC = 3.0    # これ以上 STOP_MIN_SEC 未満の短い停止は、そこで自分の貢献（命中・アシスト等）が
                        # あったときだけ止まった場所にする（軽戦車は撃つ間だけ数秒止まる。貢献の無い
                        # 短い停止は通過点として無視し、移動をつなげる）
SPEED_SPAN_SEC = 5.0
BEFORE_SEC = 20.0
AFTER_SEC = 30.0
NEAR_B_M = 50.0          # 移動後の熱を数えるとき、自車が B の中心からこの距離以内にいること
MIN_AFTER_HEAT = 0.1     # 移動後の熱の下限（heat.MIN_SCORE と同じ値: 見どころになる撃ち合い）
MIN_GAIN = 0.05          # 移動前からの上がり幅の下限

CONTRIB_KINDS = ("hit", "damage", "kill", "blind_kill", "assist")


@dataclass
class Stop:
    start: float   # 録画内の秒
    end: float
    x: float       # 中心
    z: float


@dataclass
class Move:
    a: Stop
    b: Stop
    net_m: float                    # A → B の直線距離
    path_m: float                   # 実際に走った道のり
    heat_before: float = 0.0
    heat_after: float = 0.0
    after_peak_t: float | None = None   # 移動後の熱が最大になった時刻（B での撃ち合い）
    meaningful: bool = False
    path: list[tuple[float, float, float]] = field(default_factory=list)  # A を出てから B に着くまで (t, x, z)

    @property
    def depart(self) -> float:
        return self.a.end

    @property
    def arrive(self) -> float:
        return self.b.start


def find_stops(positions: list[tuple[float, float, float]], radius: float = STOP_RADIUS_M,
               min_sec: float = STOP_MIN_SEC, still_speed: float = STILL_SPEED_MPS,
               span: float = SPEED_SPAN_SEC) -> list[Stop]:
    """
    止まった場所を探す。各時点の「正味の速さ」（前後 span/2 秒の位置の直線距離 ÷ 時間）が
    still_speed 未満なら止まっているとみなす。顔出し・豚飯のような前後の揺れは正味の速さが
    小さいので止まっている扱い、ゆっくりでも一方向に進んでいれば移動中になる。
    止まっている時点が min_sec 秒以上続いた塊が止まった場所（中心 = 塊の位置の平均）。
    中心が radius 以内の隣り合う止まった場所は1つにする。
    """
    n = len(positions)
    still = []
    for i, (t, x, z) in enumerate(positions):
        lo = hi = i
        while lo > 0 and t - positions[lo - 1][0] <= span / 2:
            lo -= 1
        while hi < n - 1 and positions[hi + 1][0] - t <= span / 2:
            hi += 1
        dt = positions[hi][0] - positions[lo][0]
        d = math.hypot(positions[hi][1] - positions[lo][1], positions[hi][2] - positions[lo][2])
        still.append(dt > 0 and d / dt < still_speed)
    stops: list[Stop] = []
    i = 0
    while i < n:
        if not still[i]:
            i += 1
            continue
        j = i
        while j + 1 < n and still[j + 1]:
            j += 1
        if positions[j][0] - positions[i][0] >= min_sec:
            pts = positions[i:j + 1]
            stops.append(Stop(pts[0][0], pts[-1][0], sum(p[1] for p in pts) / len(pts),
                              sum(p[2] for p in pts) / len(pts)))
        i = j + 1
    return _merge_stops(stops, radius)


def _merge_stops(stops: list[Stop], radius: float) -> list[Stop]:
    """隣り合う止まった場所の中心が radius 以内なら1つにする（少し動いて同じ場所に戻った等）。"""
    out: list[Stop] = []
    for s in stops:
        if out and math.hypot(s.x - out[-1].x, s.z - out[-1].z) <= radius:
            p = out[-1]
            wa, wb = p.end - p.start or 1.0, s.end - s.start or 1.0
            out[-1] = Stop(p.start, s.end, (p.x * wa + s.x * wb) / (wa + wb), (p.z * wa + s.z * wb) / (wa + wb))
        else:
            out.append(s)
    return out


def _path_len(pts) -> float:
    return sum(math.hypot(b[1] - a[1], b[2] - a[2]) for a, b in zip(pts, pts[1:]))


def _pos_at(positions, t):
    best = None
    for p in positions:
        if p[0] > t:
            break
        best = p
    return best or (positions[0] if positions else None)


def contribution_curve(heat):
    """自分の貢献の熱（与ダメ・命中・撃破・アシスト）の曲線。基準は heat と同じ。"""
    from src.heat import build_curve
    inputs = [h for h in list(heat.inputs) + list(getattr(heat, "side_inputs", []) or [])
              if h.kind in CONTRIB_KINDS]
    return build_curve(inputs, len(heat.values) * heat.dt, heat.xp_ref, dt=heat.dt)


def find_moves(positions: list[tuple[float, float, float]], heat=None, min_net_m: float = MIN_NET_M,
               before_sec: float = BEFORE_SEC, after_sec: float = AFTER_SEC,
               min_after: float = MIN_AFTER_HEAT, min_gain: float = MIN_GAIN,
               stops: list[Stop] | None = None, skip_initial: bool = True) -> list[Move]:
    """
    止まった場所の間の移動を全部返す（直線距離が min_net_m 未満のものも含む。meaningful で区別）。
    heat（src.heat.HeatCurve）が無ければ距離だけで判定する（meaningful = 距離を満たす）。
    """
    contrib = contribution_curve(heat) if heat is not None else None
    if stops is None:
        stops = find_stops(positions, min_sec=SHORT_STOP_SEC)
        times = [h.timestamp for h in contrib.inputs] if contrib is not None else []
        stops = [s for s in stops if s.end - s.start >= STOP_MIN_SEC
                 or any(s.start - 1.0 <= ts <= s.end + 2.0 for ts in times)]
        # 成果を出した地点も拠点にする（軽戦車は走りながら撃ち、ほとんど止まらない）
        for ts in sorted(set(times)):
            p = _pos_at(positions, ts)
            if p is not None and not any(s.start <= ts <= s.end for s in stops):
                stops.append(Stop(ts, ts, p[1], p[2]))
        stops = _merge_stops(sorted(stops, key=lambda s: s.start), STOP_RADIUS_M)
    moves = []
    for k, (a, b) in enumerate(zip(stops, stops[1:])):
        path = [p for p in positions if a.end <= p[0] <= b.start]
        m = Move(a, b, round(math.hypot(b.x - a.x, b.z - a.z), 1), round(_path_len(path), 1), path=path)
        if contrib is not None:
            dt = contrib.dt
            i0, i1 = max(0, int((a.end - before_sec) / dt)), int(a.end / dt) + 1
            m.heat_before = float(contrib.values[i0:i1].max()) if i1 > i0 else 0.0
            best, best_t = 0.0, None
            t = b.start
            while t <= b.start + after_sec:
                p = _pos_at(positions, t)
                if p is not None and math.hypot(p[1] - b.x, p[2] - b.z) <= NEAR_B_M:
                    v = contrib.at(t)
                    if v > best:
                        best, best_t = v, t
                t = round(t + dt, 3)
            m.heat_after, m.after_peak_t = round(best, 4), best_t
            m.heat_before = round(m.heat_before, 4)
            m.meaningful = (m.net_m >= min_net_m and m.heat_after >= min_after
                            and m.heat_after - m.heat_before >= min_gain)
        else:
            m.meaningful = m.net_m >= min_net_m
        if k == 0 and skip_initial:
            m.meaningful = False   # 出撃地点からの初動（初期位置は初弾マップで見せる）
        moves.append(m)
    return moves


def plan_reposition_segments(clip_windows: list[tuple[float, float]], positions, heat,
                             target_sec: float = 3.0, min_speed: float = 4.0, max_speed: float = 16.0,
                             max_out_sec: float = 5.0, min_src_sec: float = 3.0, **kwargs):
    """
    採用したクリップの間に入れる早送り（陣地転換だけ）。minimap.plan_travel_segments の置き換え。

    クリップ i と i+1 の間に、意味のある移動（find_moves の meaningful）があり、その移動先での
    撃ち合い（after_peak_t）が動画に入っている（i+1 以降のクリップの中）ときだけ入れる。
    早送りにするのはクリップの間に収まる部分（[max(出発, i の終わり), min(到着, i+1 の始まり)]）。
    最高速でも max_out_sec に収まらない長い移動は、到着直前の部分だけ使う（軌跡は出発から描く）。
    1つの間に複数あれば直線距離の長いもの。途中にクリップが挟まって同じ移動が複数の間に
    当たるときは、到着側の間だけに入れる（軌跡は出発から描くので、それまでの道のりも見える）。
    """
    from src.minimap import TravelSegment
    moves = [m for m in find_moves(positions, heat, **kwargs) if m.meaningful]
    chosen: dict[int, tuple] = {}
    for i, ((_, end_a), (start_b, _)) in enumerate(zip(clip_windows, clip_windows[1:])):
        best = None
        for m in moves:
            if m.after_peak_t is None or not any(a <= m.after_peak_t <= b for a, b in clip_windows[i + 1:]):
                continue
            s, e = max(m.depart, end_a), min(m.arrive, start_b)
            if e - s < min_src_sec:
                continue
            if best is None or m.net_m > best[0].net_m:
                best = (m, s, e)
        if best is not None:
            chosen[i] = best
    # 1つの移動は1回だけ（途中にクリップが挟まると複数の切れ目に当たる）。到着側（最後）の切れ目に入れる
    last_gap = {id(m): i for i, (m, _, _) in sorted(chosen.items())}
    out = []
    for i, (m, s, e) in sorted(chosen.items()):
        if last_gap[id(m)] != i:
            continue
        span = e - s
        speed = min(max(span / target_sec, min_speed), max_speed)
        if span / speed > max_out_sec:
            s = e - max_out_sec * speed
        out.append(TravelSegment(after_clip=i, src_start=round(s, 2), src_end=round(e, 2),
                                 speed=round(speed, 2), distance_m=m.net_m,
                                 trail=[p for p in positions if m.depart <= p[0] <= e]))
    return out


def plan_gap_moves(clip_windows: list[tuple[float, float]], positions,
                   min_net_m: float = MIN_NET_M, target_sec: float = 3.0, min_speed: float = 4.0,
                   max_speed: float = 16.0, max_out_sec: float = 5.0, depart_m: float = 10.0):
    """
    場面と場面の間の移動（2026-11-30 試作）。場面 i の終わりの位置と場面 i+1 の始まりの位置の
    直線距離が min_net_m 以上なら、その間の道のりを早送り + 軌跡で見せる。

    - 前後に揺れただけの移動は直線距離が小さいので入らない
    - 何回かに分かれた移動も1本の軌跡になる（T29 / Murovanka 216〜267秒: 215m + 63m）
    - 移動先が選ばれた場面なので、熱の比較はしない
    早送りにするのは、場面 i の位置を depart_m 以上離れてから、場面 i+1 の位置の depart_m 以内に
    着くまで。最高速でも max_out_sec に収まらなければ到着直前の部分（軌跡は出発から描く）。
    """
    from src.minimap import TravelSegment
    out = []
    for i, ((_, end_a), (start_b, _)) in enumerate(zip(clip_windows, clip_windows[1:])):
        pa, pb = _pos_at(positions, end_a), _pos_at(positions, start_b)
        if pa is None or pb is None:
            continue
        net = math.hypot(pb[1] - pa[1], pb[2] - pa[2])
        if net < min_net_m:
            continue
        inside = [p for p in positions if end_a <= p[0] <= start_b]
        left = next((p[0] for p in inside if math.hypot(p[1] - pa[1], p[2] - pa[2]) > depart_m), None)
        arrived = next((p[0] for p in inside if left is not None and p[0] > left
                        and math.hypot(p[1] - pb[1], p[2] - pb[2]) <= depart_m), None)
        if left is None:
            continue
        s, e = max(end_a, left - 1.0), min(start_b, arrived if arrived is not None else start_b)
        if e - s < 2.0:
            continue
        span = e - s
        speed = min(max(span / target_sec, min_speed), max_speed)
        s_ff = e - max_out_sec * speed if span / speed > max_out_sec else s
        out.append(TravelSegment(after_clip=i, src_start=round(s_ff, 2), src_end=round(e, 2),
                                 speed=round(speed, 2), distance_m=round(net, 1),
                                 trail=[p for p in positions if s <= p[0] <= e]))
    return out
