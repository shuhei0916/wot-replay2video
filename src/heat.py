"""
見どころ曲線（ヒート制）: 横軸=録画の時間、縦軸=その瞬間がどれだけ「アツいか」。

出来事（与ダメ・命中・撃破・被弾）があると熱が上がり、何もなければ指数的に冷めていく。
撃ち合いが続くと冷めきる前に熱が積み上がり、長い山になる。熱がしきい値を超えている
区間（+ 頭に照準の溜め）を Shorts に切り出す。場面の選択・長さ・まとめが1本の曲線で決まる。

熱の量は WoT の経験値の推定値を土台にする（有志の線形回帰、15万リプレイ、R²=0.88:
reddit r/WorldofTanks 92c3c4 "Approximate XP calculation values"）。経験値に出ない
映像としての見どころ（撃破の決定的瞬間・非貫通・被弾）は DRAMA_* で足す。

車両の Tier による差（高 Tier ほどダメージが大きく熱が高くなる）は、その車両の平均的な
1戦の戦闘経験値（WN8 期待値表の expDamage / expFrag / expSpot から換算）で割って揃える。
つまり熱 1.0 = 「この車両の平均的な1戦ぶんの戦闘経験値」。

前提: mod v7 の hit_dealt / damage_dealt がある録画。無ければ None を返し、
呼び出し側は従来の場面単位の選択（edit_video.select_scenes）を使う。
"""

from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

# 経験値の推定値（1あたり）
XP_PER_DAMAGE = 0.1
XP_PER_DAMAGING_HIT = 10.0
XP_PER_KILL = 54.0
XP_PER_SPOT = 7.2
XP_PER_ASSIST = 0.05   # アシスト（偵察・履帯・スタン）1ダメージあたり。仮に与ダメの半分（2026-11-29）

# 経験値に出ない、映像としての見どころ（経験値換算）
DRAMA_KILL = 0.0               # 撃破の上乗せ（2026-11-27: 経験値どおりにする。撃破は経験値54だけで十分目立つ）
DRAMA_NO_DAMAGE_HIT = 5.0      # 非貫通・跳弾（当たったが抜けない「溜め」）
DRAMA_PER_DAMAGE_TAKEN = 0.05  # 被弾（受けたダメージ1あたり。与ダメの半分）

# 曲線と切り出し
DT = 0.1                 # 曲線の刻み（秒）
HALF_LIFE_SEC = 5.0      # 熱が半分に冷めるまでの秒数
THRESHOLD = 0.1          # 入るしきい値: 熱がこれを超えた山を見どころとみなす（熱 = 平均的な
                         # 1戦の戦闘経験値に対する割合。T29 では普通の命中1発で約0.2）
EXIT_RATIO = 0.6         # 出るしきい値 = 入るしきい値 × これ。区間は熱がここを下回るまで続く
                         # （0.5 だと T29 の近い撃破2つが間の命中とつながり28秒の1区間になって40秒版から落ちた）
                         # （ヒステリシス。入るぎりぎりの山でも約3.7秒は熱が残り、細切れにならない）
MIN_THRESHOLD = 0.03     # 総尺が下限に届かないとき、ここまでしきい値を下げてよい
LEAD_SEC = 2.5           # 区間の頭に足す照準の溜め（熱は出来事の瞬間に跳ね上がるため）
TAIL_SEC = 0.0           # 区間の終わりに足す余韻。射撃後の長さは熱の冷め方と出るしきい値で決まるので
                         # 足さない（2026-11-28。役割が重なっていた）
MERGE_GAP_SEC = 1.0      # 区間の間がこれ未満ならつなぐ
# 余韻（2026-11-29 改）: 区間の終わりは「熱が冷めるまで」ではなく、区間の最後の出来事から
# POST_BASE_SEC ± POST_JITTER_SEC 秒（撃破かどうかにかかわらず。毎回同じ長さだと単調なのでランダム）。
# 以前は熱が冷めて出るしきい値を下回るまでで、良い場面ほど余韻が長く（8〜15秒）なっていた
POST_BASE_SEC = 2.5
POST_JITTER_SEC = 1.0
FIRST_SHOT_HOLD_SEC = 3.3  # 動画で最初に見せる射撃の後は、初弾マップ（約3秒）を見せ終わるまで残す
MIN_TOTAL_SEC = 15.0     # 総尺の下限（これ未満ならしきい値を下げて広げる）
FALLBACK_XP_REF = 200.0  # 期待値表に無い車両の基準

# ランダム枠（2026-11-29）: 上位の区間だけだと「全部当たる」動画になり、外れの緊張感がない。
# 総尺の一部を、ダメージを与えられなかった射撃（外れ・非貫通）の場面からランダムに選ぶ。
# どれを選ぶかは録画ファイル名から決まる（作り直しても同じ）。選んだ区間は記録しておき、
# 視聴維持率の分析で「下位の場面を混ぜると離脱が増えるか」を比べる
EXPLORE_RATIO = 0.22     # 総尺のうちランダム枠に回す割合
EXPLORE_POST_SEC = 3.0   # 外れた射撃の後に残す秒数（着弾・弾かれる瞬間まで）
MISS_WINDOW_SEC = 3.0    # 射撃からこの秒数以内にダメージを与えた命中が無ければ「外れ」
# 初弾は必ず有効打（2026-11-29）: Shorts は最初の数秒で離脱が決まるので、動画の中で最初に
# 見せる自分の射撃はダメージを与えたものにする。それより前の外れた射撃は動画に入れない
MISS_CUT_AFTER_SEC = 1.0  # 最初の有効打の区間の頭を削るとき、外れた射撃の何秒後から始めるか


@dataclass
class HeatInput:
    timestamp: float  # 録画内の秒
    xp: float         # 経験値換算の熱の量
    kind: str


@dataclass
class HeatCurve:
    values: np.ndarray  # 熱（基準で割った値）。index * dt 秒
    dt: float
    xp_ref: float
    inputs: list[HeatInput]
    side_inputs: list[HeatInput] = field(default_factory=list)  # 曲線には入れない出来事（アシスト等。陣地転換の判定用）

    def at(self, t: float) -> float:
        i = int(round(t / self.dt))
        return float(self.values[i]) if 0 <= i < len(self.values) else 0.0


# ---------------------------------------------------------------------------
# 入力: mod の記録 → 熱の出来事
# ---------------------------------------------------------------------------

def heat_inputs(data: dict, rec_start_epoch: float) -> list[HeatInput] | None:
    """mod の記録から熱の出来事を作る。v7 の与ダメ・命中記録が無ければ None。"""
    events = data.get("events", [])
    if not any(e.get("type") in ("hit_dealt", "damage_dealt") for e in events):
        return None
    out: list[HeatInput] = []
    for e in events:
        et = e.get("type")
        try:
            ts = round(float(e["epoch"]) - rec_start_epoch, 2)
        except (KeyError, TypeError, ValueError):
            continue
        if ts < 0:
            continue
        if et == "damage_dealt":
            dmg = float(e.get("damage") or 0)
            if dmg > 0:
                out.append(HeatInput(ts, XP_PER_DAMAGE * dmg, "damage"))
            if e.get("killed"):
                out.append(HeatInput(ts, XP_PER_KILL + DRAMA_KILL, "kill"))
        elif et == "hit_dealt":
            if e.get("damage_factor"):
                out.append(HeatInput(ts, XP_PER_DAMAGING_HIT, "hit"))
            else:
                out.append(HeatInput(ts, DRAMA_NO_DAMAGE_HIT, "no_damage_hit"))
        elif et == "hit_taken":
            dmg = float(e.get("damage") or 0)
            if dmg > 0:
                out.append(HeatInput(ts, DRAMA_PER_DAMAGE_TAKEN * dmg, "taken"))
        elif et == "shot":
            out.append(HeatInput(ts, 0.0, "shot"))   # 熱は足さない（ランダム枠の候補探し用）
    out += _blind_kill_inputs(data, rec_start_epoch)
    return sorted(out, key=lambda h: h.timestamp)


def _blind_kill_inputs(data: dict, rec_start_epoch: float) -> list[HeatInput]:
    """
    視認外の敵の撃破（src.detect_mod_events.blind_kills）の熱。ダメージ量は届いていないので、
    その試合で自車が射撃で与えた1発あたりの平均ダメージで代用する（無ければ撃破の経験値だけ）。
    時刻はキルログの時刻（撃破の瞬間）。
    """
    from src.detect_mod_events import blind_kills
    kills = blind_kills(data)
    if not kills:
        return []
    dealt = [float(e.get("damage") or 0) for e in data.get("events", [])
             if e.get("type") == "damage_dealt" and e.get("reason", 0) in (0, None)]
    avg = sum(dealt) / len(dealt) if dealt else 0.0
    out = []
    for e in kills:
        try:
            ts = round(float(e["epoch"]) - rec_start_epoch, 2)
        except (KeyError, TypeError, ValueError):
            continue
        if ts >= 0:
            out.append(HeatInput(ts, XP_PER_DAMAGE * avg + XP_PER_KILL + DRAMA_KILL, "blind_kill"))
    return out


def xp_reference(type_comp_descr: int | None) -> float:
    """
    その車両の平均的な1戦の戦闘経験値（熱の基準）。WN8 期待値表の
    expDamage / expFrag / expSpot を経験値に換算する。表に無ければ FALLBACK_XP_REF。
    """
    from src.wn8 import _expected
    exp = _expected().get(int(type_comp_descr)) if type_comp_descr else None
    if not exp:
        return FALLBACK_XP_REF
    return (XP_PER_DAMAGE * exp["expDamage"] + XP_PER_KILL * exp["expFrag"]
            + XP_PER_SPOT * exp["expSpot"])


# ---------------------------------------------------------------------------
# 曲線と切り出し
# ---------------------------------------------------------------------------

def build_curve(inputs: list[HeatInput], duration: float, xp_ref: float,
                dt: float = DT, half_life: float = HALF_LIFE_SEC) -> HeatCurve:
    """出来事で熱が上がり、半減期 half_life で冷めていく曲線を作る。"""
    n = max(int(duration / dt) + 1, 1)
    add = np.zeros(n)
    for h in inputs:
        i = int(round(h.timestamp / dt))
        if 0 <= i < n:
            add[i] += h.xp / xp_ref
    decay = 0.5 ** (dt / half_life)
    values = np.zeros(n)
    acc = 0.0
    for i in range(n):
        acc = acc * decay + add[i]
        values[i] = acc
    return HeatCurve(values, dt, xp_ref, inputs)


def post_sec(seed: str, t: float) -> float:
    """出来事 t の後の余韻（POST_BASE_SEC ± POST_JITTER_SEC）。録画ファイル名と時刻で決まる（作り直しても同じ）。"""
    import zlib
    u = zlib.crc32(f"{seed}:{t:.1f}".encode("utf-8")) / 0xFFFFFFFF
    return round(POST_BASE_SEC + POST_JITTER_SEC * (2 * u - 1), 2)


def hot_segments(curve: HeatCurve, threshold: float, lead: float = LEAD_SEC,
                 tail: float = TAIL_SEC, gap: float = MERGE_GAP_SEC,
                 exit_ratio: float = EXIT_RATIO, post_seed: str | None = None) -> list[tuple[float, float]]:
    """
    見どころの区間（2つのしきい値 = ヒステリシス）。熱が「出るしきい値」
    （threshold × exit_ratio）以上の連続区間のうち、「入るしきい値」threshold に
    届いた山を含むものだけを採る。どの山を選ぶかは入るしきい値、区間の長さは
    出るしきい値で決まるので、入るぎりぎりの山でも細切れにならない。
    頭に lead、終わりに tail を足し、間が gap 未満の区間はつなぐ。
    post_seed があれば、終わりを「区間の最後の出来事 + post_sec(post_seed, その時刻)」までに
    切り詰める（熱が冷めるまで待たない）。
    """
    exit_th = threshold * exit_ratio
    warm = curve.values >= exit_th
    raw: list[tuple[float, float]] = []
    i, n = 0, len(warm)
    while i < n:
        if warm[i]:
            j = i
            while j + 1 < n and warm[j + 1]:
                j += 1
            if curve.values[i:j + 1].max() >= threshold:
                raw.append((i * curve.dt, (j + 1) * curve.dt))
            i = j + 1
        else:
            i += 1
    end_limit = n * curve.dt
    segs: list[tuple[float, float]] = []
    times = [h.timestamp for h in curve.inputs]
    for a, b in raw:
        if post_seed is not None:
            # 曲線は dt 刻みなので、区間の頭はその出来事の時刻より最大 dt 遅れる（1刻みぶん広げて探す）
            last = max((ts for ts in times if a - curve.dt <= ts <= b), default=None)
            if last is not None:
                b = min(b, last + post_sec(post_seed, last))
        a, b = max(0.0, a - lead), min(end_limit, b + tail)
        if segs and a < segs[-1][1] + gap:
            segs[-1] = (segs[-1][0], max(segs[-1][1], b))
        else:
            segs.append((a, b))
    return [(round(a, 2), round(b, 2)) for a, b in segs]


def _total(segs: list[tuple[float, float]]) -> float:
    return sum(b - a for a, b in segs)


def select_segments(curve: HeatCurve, max_total: float, min_total: float = MIN_TOTAL_SEC,
                    threshold: float = THRESHOLD,
                    min_threshold: float = MIN_THRESHOLD,
                    post_seed: str | None = None) -> tuple[list[tuple[float, float]], float]:
    """
    しきい値を基準に区間を選ぶ。総尺が max_total を超えるならしきい値を上げて絞り
    （アツい部分ほど残る）、min_total に届かないなら min_threshold まで下げて広げる。
    Returns: (区間, 使ったしきい値)
    """
    def hs(th):
        return hot_segments(curve, th, post_seed=post_seed)

    segs = hs(threshold)
    if _total(segs) > max_total:
        lo, hi = threshold, float(curve.values.max())
        for _ in range(40):
            mid = (lo + hi) / 2
            if _total(hs(mid)) > max_total:
                lo = mid
            else:
                hi = mid
        threshold = hi
        segs = hs(threshold)
    elif _total(segs) < min_total and threshold > min_threshold:
        lo, hi = min_threshold, threshold
        if _total(hs(lo)) <= min_total:
            threshold = lo
        else:
            for _ in range(40):
                mid = (lo + hi) / 2
                if _total(hs(mid)) < min_total:
                    hi = mid
                else:
                    lo = mid
            threshold = lo
        segs = hs(threshold)
    return segs, round(threshold, 4)


def _merge(segs: list[tuple[float, float]], gap: float = MERGE_GAP_SEC) -> list[tuple[float, float]]:
    """重なる・間が gap 未満の区間をつなぐ（時系列順）。"""
    out: list[tuple[float, float]] = []
    for a, b in sorted(segs):
        if out and a < out[-1][1] + gap:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return [(round(a, 2), round(b, 2)) for a, b in out]


def shot_outcomes(curve: HeatCurve, window: float = MISS_WINDOW_SEC) -> tuple[list[float], list[float]]:
    """自分の射撃の時刻を (ダメージを与えた射撃, 与えられなかった射撃 = 外れ・非貫通) に分ける。"""
    damaging = [h.timestamp for h in curve.inputs if h.kind in ("hit", "damage")]
    good, miss = [], []
    for h in curve.inputs:
        if h.kind == "shot":
            s = h.timestamp
            (good if any(s <= d <= s + window for d in damaging) else miss).append(s)
    return good, miss


def miss_candidates(curve: HeatCurve, exclude: list[tuple[float, float]],
                    lead: float = LEAD_SEC, post: float = EXPLORE_POST_SEC,
                    window: float = MISS_WINDOW_SEC, after: float = 0.0,
                    post_seed: str | None = None) -> list[tuple[float, float]]:
    """
    ランダム枠の候補: ダメージを与えられなかった射撃（射撃から window 秒以内に
    ダメージのある命中が無い = 外れ・非貫通）の場面 [射撃 - lead, 射撃 + post]。
    exclude（すでに選んだ区間）に入っている射撃と、after より前の射撃は除く。近い射撃どうしはつなぐ。
    """
    end_limit = len(curve.values) * curve.dt
    segs = []
    for s in shot_outcomes(curve, window)[1]:
        if s < after or any(a <= s <= b for a, b in exclude):
            continue
        p = post_sec(post_seed, s) if post_seed is not None else post
        segs.append((max(0.0, s - lead), min(end_limit, s + p)))
    return _merge(segs)


def _first_damaging_shot(curve: HeatCurve, segs: list[tuple[float, float]]) -> float | None:
    good = shot_outcomes(curve)[0]
    inside = [s for s in good if any(a <= s <= b for a, b in segs)]
    return min(inside) if inside else None


def open_with_damaging_shot(curve: HeatCurve, segs: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """
    動画の中で最初に見せる自分の射撃を有効打（ダメージを与えた射撃）にする。最初の有効打より
    前の区間のうち、外れた射撃を含むものは落とし、有効打を含む区間は外れた射撃の後から始める。
    自分の射撃が無い区間（撃たれているだけ等）はそのまま。有効打が1つも無ければ変えない。
    """
    first = _first_damaging_shot(curve, segs)
    if first is None:
        return segs
    misses = [s for s in shot_outcomes(curve)[1] if s < first]
    out = []
    for a, b in segs:
        before = [m for m in misses if a <= m <= b]
        if b < first:
            if not before:
                out.append((a, b))
        elif a <= first:
            if before:
                a = round(min(max(before) + MISS_CUT_AFTER_SEC, first - 0.5), 2)
            out.append((a, b))
        else:
            out.append((a, b))
    return out


def select_with_exploration(curve: HeatCurve, max_total: float, seed: str,
                            ratio: float = EXPLORE_RATIO, **kwargs
                            ) -> tuple[list[tuple[float, float]], float, list[tuple[float, float]]]:
    """
    上位の区間（select_segments）＋ランダム枠。上位は総尺の (1 - ratio) までで選び、
    残りを外れた射撃の場面からランダムに埋める。上位がしきい値だけで尺に届かない
    （上限なし版）ときは、上位の長さに対して同じ割合ぶんを足す。
    候補が無い・どれも入らないなら上位だけで尺いっぱいまで選ぶ（今までと同じ）。
    最後に重なる・近い区間を1つにまとめ、初弾が有効打になるように頭を整える
    （open_with_damaging_shot。ランダム枠の候補も最初の有効打より後だけ）。
    Returns: (区間, しきい値, ランダム枠で選んだ区間)
    """
    import random
    if ratio > 0:
        top, th = select_segments(curve, max_total * (1 - ratio), post_seed=seed, **kwargs)
        # 最初の有効打より後の外れだけを候補にする（初弾は有効打）
        cands = miss_candidates(curve, top, after=_first_damaging_shot(curve, top) or 0.0, post_seed=seed)
        room = min(max_total - _total(top), _total(top) * ratio / (1 - ratio))
        rng = random.Random(seed)
        rng.shuffle(cands)
        picked = []
        for a, b in cands:
            if b - a <= room:
                picked.append((a, b))
                room -= b - a
        if picked:
            # 上位を、ランダム枠を除いた残りの尺いっぱいまで選び直す（上限ありの版で尺が余らないように）
            top, th = select_segments(curve, max_total - _total(picked), post_seed=seed, **kwargs)
            picked = [p for p in picked if not any(a <= p[0] and p[1] <= b for a, b in top)]
            segs = _hold_first_shot(curve, open_with_damaging_shot(curve, _merge(top + picked)))
            picked = [p for p in picked if any(a <= p[0] and p[1] <= b for a, b in segs)]
            return segs, th, sorted(picked)
    top, th = select_segments(curve, max_total, post_seed=seed, **kwargs)
    return _hold_first_shot(curve, open_with_damaging_shot(curve, top)), th, []


def _hold_first_shot(curve: HeatCurve, segs: list[tuple[float, float]],
                     hold: float = FIRST_SHOT_HOLD_SEC) -> list[tuple[float, float]]:
    """動画で最初に見せる射撃の区間は、射撃の hold 秒後まで残す（初弾マップを見せ終わるまで）。"""
    shots = sorted(h.timestamp for h in curve.inputs if h.kind == "shot")
    end_limit = len(curve.values) * curve.dt
    for i, (a, b) in enumerate(segs):
        first = next((s for s in shots if a <= s <= b), None)
        if first is not None:
            segs = list(segs)
            segs[i] = (a, round(min(end_limit, max(b, first + hold)), 2))
            return _merge(segs)
    return segs


# ---------------------------------------------------------------------------
# 確認用のグラフ画像（OpenCV で描く。matplotlib は使わない）
# ---------------------------------------------------------------------------

_KIND_COLORS = {  # BGR
    "kill": (60, 60, 230), "blind_kill": (200, 60, 200), "damage": (40, 170, 255), "hit": (40, 200, 255),
    "no_damage_hit": (200, 200, 200), "taken": (230, 140, 60),
}


def plot_curve(curve: HeatCurve, segments: list[tuple[float, float]], threshold: float,
               out_path: Path, width: int = 1600, height: int = 500,
               explored: list[tuple[float, float]] | None = None) -> Path:
    import cv2
    pad_l, pad_r, pad_t, pad_b = 60, 20, 30, 50
    img = np.full((height, width, 3), 255, np.uint8)
    w, h = width - pad_l - pad_r, height - pad_t - pad_b
    duration = len(curve.values) * curve.dt
    vmax = max(float(curve.values.max()), threshold) * 1.1 or 1.0

    def x(t):
        return int(pad_l + t / duration * w)

    def y(v):
        return int(pad_t + h - v / vmax * h)

    for a, b in segments:
        cv2.rectangle(img, (x(a), pad_t), (x(b), pad_t + h), (210, 245, 210), -1)
    for a, b in explored or []:   # ランダム枠（水色）
        cv2.rectangle(img, (x(a), pad_t), (x(b), pad_t + h), (245, 225, 190), -1)
    for t in range(0, int(duration) + 1, 30):
        cv2.line(img, (x(t), pad_t + h), (x(t), pad_t + h + 5), (0, 0, 0), 1)
        cv2.putText(img, f"{t // 60}:{t % 60:02d}", (x(t) - 18, pad_t + h + 22),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 0, 0), 1, cv2.LINE_AA)
    pts = np.array([[x(i * curve.dt), y(v)] for i, v in enumerate(curve.values)], np.int32)
    cv2.polylines(img, [pts], False, (30, 30, 30), 2, cv2.LINE_AA)
    cv2.line(img, (pad_l, y(threshold)), (pad_l + w, y(threshold)), (0, 0, 200), 1, cv2.LINE_AA)
    exit_th = threshold * EXIT_RATIO
    cv2.line(img, (pad_l, y(exit_th)), (pad_l + w, y(exit_th)), (0, 140, 255), 1, cv2.LINE_AA)
    cv2.putText(img, f"exit {exit_th:.3f}", (pad_l + 5, y(exit_th) - 6),
                cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 140, 255), 1, cv2.LINE_AA)
    cv2.putText(img, f"enter {threshold:.3f}", (pad_l + 5, y(threshold) - 6),
                cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 0, 200), 1, cv2.LINE_AA)
    for hi in curve.inputs:
        if hi.kind == "shot":   # 射撃は短い縦線
            cv2.line(img, (x(hi.timestamp), pad_t + h - 18), (x(hi.timestamp), pad_t + h - 11),
                     (90, 90, 90), 1)
            continue
        color = _KIND_COLORS.get(hi.kind, (120, 120, 120))
        cv2.circle(img, (x(hi.timestamp), pad_t + h - 6), 5 if hi.kind in ("kill", "blind_kill") else 3, color, -1)
    cv2.rectangle(img, (pad_l, pad_t), (pad_l + w, pad_t + h), (0, 0, 0), 1)
    total = _total(segments)
    cv2.putText(img, f"heat (1.0 = avg battle combat XP {curve.xp_ref:.0f})   "
                     f"selected {len(segments)} segments / {total:.1f}s (light blue = random)   "
                     f"dots: red=kill purple=blind kill orange=damage gray=no-pen blue=taken",
                (pad_l, 20), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 0), 1, cv2.LINE_AA)
    out_path = Path(out_path)
    cv2.imwrite(str(out_path), img)
    return out_path


def load_heat(recording_path: Path, type_comp_descr: int | None, duration: float) -> HeatCurve | None:
    """録画のサイドカー（.meta.json / .events.json）から曲線を作る。v7 でなければ None。"""
    import json
    recording_path = Path(recording_path)
    try:
        meta = json.loads(recording_path.with_suffix(".meta.json").read_text(encoding="utf-8"))
        data = json.loads(recording_path.with_suffix(".events.json").read_text(encoding="utf-8"))
        rec_start = float(meta["rec_start_epoch"])
    except (OSError, ValueError, KeyError):
        return None
    inputs = heat_inputs(data, rec_start)
    if inputs is None:
        return None
    curve = build_curve(inputs, duration, xp_reference(type_comp_descr))
    curve.side_inputs = assist_inputs(data, rec_start)
    return curve


_ASSIST_EVENTS = ("RADIO_ASSIST", "TRACK_ASSIST", "STUN_ASSIST")


def assist_inputs(data: dict, rec_start_epoch: float) -> list[HeatInput]:
    """mod v10 の戦果イベントのアシスト（偵察・履帯・スタン）。見どころ曲線には入れない（陣地転換の判定用）。"""
    out = []
    for e in data.get("events", []):
        if e.get("type") != "battle_event" or e.get("name") not in _ASSIST_EVENTS:
            continue
        d = e.get("details")
        amount = d[0] if isinstance(d, list) and d and isinstance(d[0], (int, float)) else 0
        try:
            ts = round(float(e["epoch"]) - rec_start_epoch, 2)
        except (KeyError, TypeError, ValueError):
            continue
        if amount and ts >= 0:
            out.append(HeatInput(ts, XP_PER_ASSIST * amount, "assist"))
    return sorted(out, key=lambda h: h.timestamp)
