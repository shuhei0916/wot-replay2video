"""
見どころの選び方（2026-11-30 に「撃ち合い単位」へ作り直し）。

1. 自分の出来事（射撃・命中・与ダメ・撃破・被弾）を時刻順に並べ、間隔が
   「装填時間 + GROUP_MARGIN_SEC」以内のものを1つの撃ち合いにまとめる。装填時間はその試合の
   射撃間隔から推定する（estimate_reload）。装填の長い車両でも同じ撃ち合いの射撃が分かれない。
2. 撃ち合いの区間 = 最初の出来事の LEAD_SEC 前（照準の溜め）〜 最後の出来事の 2.5±1 秒後（余韻）。
3. 点数 = 撃ち合いの中の経験値の合計 ÷ その車両の平均的な1戦の戦闘経験値。
4. 試合で最初の有効打の撃ち合いを先に確保し（初弾マップで初期位置を見せるため）、
   残りを点数の高い順に尺いっぱいまで選ぶ。
   その後ランダム枠（外れた射撃）、初弾が有効打になるように頭を整える処理が続く。

以前（〜2026-11-29）は、出来事で上がり半減期5秒で冷める「熱の曲線」をしきい値で切っていた。
装填の長い車両では次の射撃までに冷めて撃ち合いが分かれ、良い場面ほど余韻が長く、
しきい値・ヒステリシス・二分探索と仕組みも複雑だった。曲線（build_curve）は陣地転換の判定
（src.reposition）と確認用のグラフにだけ残る。

点数は WoT の経験値の推定値を土台にする（有志の線形回帰、15万リプレイ、R²=0.88:
reddit r/WorldofTanks 92c3c4 "Approximate XP calculation values"）。経験値に出ない
映像としての見どころ（非貫通・被弾）は DRAMA_* で足す。
点数 1.0 = 「この車両の平均的な1戦ぶんの戦闘経験値」（WN8 期待値表から換算）。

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

# 曲線（陣地転換の判定と確認用のグラフ用）
DT = 0.1                 # 曲線の刻み（秒）
HALF_LIFE_SEC = 5.0      # 熱が半分に冷めるまでの秒数

# 撃ち合いと切り出し
GROUP_MARGIN_SEC = 3.0   # 出来事の間隔が「装填時間 + これ」以内なら同じ撃ち合い
FALLBACK_RELOAD_SEC = 10.0  # 射撃が少なくて装填時間を推定できないとき
MAX_SEGMENT_RATIO = 0.35  # 1区間の長さの上限（総尺に対する割合）。超える撃ち合いは間隔の大きいところで分ける
                          # （40秒版で、待ちを含む27秒の撃ち合い1つが尺の大半を占めていた）
FIRST_HIT_RATIO = 0.25    # 先に確保する「最初の有効打」の部分の長さの上限（総尺に対する割合）
MIN_SPLIT_GAP_SEC = 1.0   # 撃ち合いを分けるのは、出来事の間隔がこれ以上あるところだけ
MIN_SCORE = 0.1          # 点数がこれ未満の撃ち合いは選ばない（T29 の普通の命中1発で約0.2）
MIN_SCORE_FLOOR = 0.03   # 総尺が MIN_TOTAL_SEC に届かないとき、ここまで下げてよい
LEAD_SEC = 2.5           # 区間の頭に足す照準の溜め
MERGE_GAP_SEC = 1.0      # 区間の間がこれ未満ならつなぐ
# 余韻（2026-11-29）: 区間の最後の出来事から POST_BASE_SEC ± POST_JITTER_SEC 秒
# （撃破かどうかにかかわらず。毎回同じ長さだと単調なのでランダム）
POST_BASE_SEC = 2.5
POST_JITTER_SEC = 1.0
FIRST_SHOT_HOLD_SEC = 3.3  # 動画で最初に見せる射撃の後は、初弾マップ（約3秒）を見せ終わるまで残す
MIN_TOTAL_SEC = 15.0     # 総尺の下限（これ未満なら点数の下限を下げて広げる）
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


OWN_KINDS = ("shot", "hit", "damage", "kill", "blind_kill", "no_damage_hit", "taken")


@dataclass
class Engagement:
    start: float     # 区間の始まり（最初の出来事 - LEAD_SEC）
    end: float       # 区間の終わり（最後の出来事 + 余韻）
    first: float     # 最初の出来事の時刻
    last: float      # 最後の出来事の時刻
    score: float     # 経験値の合計 ÷ 基準
    events: list = field(default_factory=list, repr=False, compare=False)  # 含まれる出来事（HeatInput）

    @property
    def duration(self) -> float:
        return self.end - self.start


def estimate_reload(curve: HeatCurve) -> float:
    """
    その試合の装填時間の推定（秒）: 射撃間隔の下位10%。照準の時間が足されるので最短付近が
    装填時間に近い。自動装填砲は弾倉内の間隔になり、弾倉交換の待ちで撃ち合いが自然に分かれる。
    """
    shots = sorted(h.timestamp for h in curve.inputs if h.kind == "shot")
    gaps = [b - a for a, b in zip(shots, shots[1:]) if b - a >= 1.0]
    if len(gaps) < 2:
        return FALLBACK_RELOAD_SEC
    return float(min(30.0, max(2.0, np.percentile(gaps, 10))))


def engagements(curve: HeatCurve, seed: str = "", reload: float | None = None,
                lead: float = LEAD_SEC, margin: float = GROUP_MARGIN_SEC) -> list[Engagement]:
    """自分の出来事を、間隔が reload + margin 以内ならまとめて撃ち合いにする（時系列順）。"""
    reload = estimate_reload(curve) if reload is None else reload
    events = sorted((h for h in curve.inputs if h.kind in OWN_KINDS), key=lambda h: h.timestamp)
    end_limit = len(curve.values) * curve.dt
    groups: list[list[HeatInput]] = []
    for h in events:
        if groups and h.timestamp - groups[-1][-1].timestamp <= reload + margin:
            groups[-1].append(h)
        else:
            groups.append([h])
    return [_engagement(g, curve, seed, lead, end_limit) for g in groups]


def _engagement(g: list, curve: HeatCurve, seed: str, lead: float = LEAD_SEC,
                end_limit: float | None = None) -> Engagement:
    end_limit = len(curve.values) * curve.dt if end_limit is None else end_limit
    first, last = g[0].timestamp, g[-1].timestamp
    return Engagement(start=round(max(0.0, first - lead), 2),
                      end=round(min(end_limit, last + post_sec(seed, last)), 2),
                      first=first, last=last,
                      score=round(sum(h.xp for h in g) / curve.xp_ref, 4), events=list(g))


def split_engagement(e: Engagement, curve: HeatCurve, seed: str) -> list[Engagement]:
    """出来事の間隔が一番大きいところで2つに分ける（装填待ち・様子見の間を切る）。分けられなければ []。"""
    ev = e.events
    if len(ev) < 2:
        return []
    gaps = [b.timestamp - a.timestamp for a, b in zip(ev, ev[1:])]
    i = max(range(len(gaps)), key=lambda k: gaps[k])
    if gaps[i] < MIN_SPLIT_GAP_SEC:   # 同じ瞬間の出来事（射撃・命中・ダメージ）は分けない
        return []
    return [_engagement(ev[:i + 1], curve, seed), _engagement(ev[i + 1:], curve, seed)]


def _priority(e: Engagement) -> float:
    """1秒あたりの点数（尺が限られるので、短くて濃い場面を先に。合計点の順だと自動装填砲の
    10〜13秒の撃ち合いが丸ごと入り、40秒版が4区間で埋まって撃破を取りこぼした）。"""
    return e.score / max(e.duration, 1.0)


def _best_priority(e: Engagement, curve: HeatCurve, seed: str, depth: int = 0) -> float:
    """e とそれを分けた破片の中で一番濃い値（長い撃ち合いの中の撃破の瞬間を、分ける前から評価する）。"""
    best = _priority(e)
    if depth < 12:
        for part in split_engagement(e, curve, seed):
            best = max(best, _best_priority(part, curve, seed, depth + 1))
    return best


def select_engagements(curve: HeatCurve, max_total: float, seed: str = "",
                       min_score: float = MIN_SCORE, min_total: float = MIN_TOTAL_SEC,
                       reserve_first_hit: bool = True) -> tuple[list[tuple[float, float]], float]:
    """
    撃ち合いを選ぶ。試合で最初の有効打の撃ち合いを先に確保し（reserve_first_hit）、残りを
    点数の高い順に max_total まで。残りの尺に入らない長い撃ち合いは、出来事の間隔が一番大きい
    ところで分けて（split_engagement）、破片を全体の候補の列に戻す（他の撃ち合いと点数で比べる）。尺に余裕のある版では撃ち合いはそのまま、
    きつい版（40秒）では装填待ちや様子見の間が切られて一番良い部分が残る。
    点数が min_score 未満は選ばない。総尺が min_total に届かなければ MIN_SCORE_FLOOR 以上から足す。
    Returns: (区間（時系列順・近いものはつなぐ）, 点数の下限)
    """
    engs = engagements(curve, seed)
    chosen: list[Engagement] = []
    total = 0.0
    max_seg = max_total * MAX_SEGMENT_RATIO
    # 尺がきついか（選ぶ候補を全部入れると max_total を超える）。きついときは撃ち合いを濃い部分に
    # 分けて比べる（40秒版）。余裕があるときは撃ち合いをそのまま入れる（上限なし版で流れを残す）
    tight = sum(e.duration for e in engs if e.score >= min_score) > max_total

    def overlaps(e: Engagement) -> bool:
        return any(e.first <= c.last and c.first <= e.last for c in chosen)

    def fill(cands: list[Engagement], floor: float, until: float) -> None:
        """
        候補を1つの列（1秒あたりの点数の高い順）にして選ぶ。入らない撃ち合いは分けて、破片を同じ列に戻す
        （破片も他の撃ち合いと点数で比べる。2026-11-30: 以前は破片をその撃ち合いの中だけで
        入れられるだけ入れていて、T29 で普通の命中の破片が別の撃ち合いの撃破より先に尺を使い切った）。
        """
        import heapq
        nonlocal total
        def key(x: Engagement) -> float:
            return _best_priority(x, curve, seed) if tight else _priority(x)

        heap = [(-key(c), k, c) for k, c in enumerate(cands)]
        heapq.heapify(heap)
        k = len(heap)
        while heap and total < until:
            _, _, c = heapq.heappop(heap)
            if c.score < floor:
                continue
            if overlaps(c):   # 選んだ部分と重なる → 重ならない残りを候補に戻す
                rest = [h for h in c.events if not any(x.first <= h.timestamp <= x.last for x in chosen)]
                if rest and len(rest) < len(c.events):
                    r = _engagement(rest, curve, seed)
                    heapq.heappush(heap, (-key(r), k, r))
                    k += 1
                continue
            parts = split_engagement(c, curve, seed) if tight else []
            if parts and key(c) > _priority(c):
                # 尺がきつい版: 分けた方が濃い破片がある（撃破の瞬間など）なら、分けて破片で比べる
                for part in parts:
                    heapq.heappush(heap, (-key(part), k, part))
                    k += 1
                continue
            if total + c.duration <= max_total and c.duration <= max_seg:
                chosen.append(c)
                total += c.duration
                continue
            for part in split_engagement(c, curve, seed):
                heapq.heappush(heap, (-key(part), k, part))
                k += 1

    good = shot_outcomes(curve)[0]
    first = None
    if reserve_first_hit and good:
        first = next((e for e in engs if e.first <= good[0] <= e.last), None)
        if first is not None:
            # 最初の有効打を含む部分を確保する（分けたときは有効打を含む側を優先）
            part = first
            while part.duration > max_total * FIRST_HIT_RATIO:
                parts = split_engagement(part, curve, seed)
                if not parts:
                    break
                part = next((x for x in parts if x.first <= good[0] <= x.last), parts[0])
            if part.duration <= max_total:   # 1区間の上限（max_seg）は確保する部分には当てない
                chosen.append(part)
                total += part.duration
    fill(engs, min_score, max_total)   # 確保した撃ち合いの残りも、重なりの処理で候補に戻る
    if total < min_total:
        fill(engs, MIN_SCORE_FLOOR, min_total)
    return _merge([(e.start, e.end) for e in chosen]), min_score


def _total(segs: list[tuple[float, float]]) -> float:
    return sum(b - a for a, b in segs)


def score_of(curve: HeatCurve, start: float, end: float) -> float:
    """区間に入っている出来事の点数の合計（ログ表示用）。"""
    return round(sum(h.xp for h in curve.inputs if start <= h.timestamp <= end) / curve.xp_ref, 3)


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
                # 外れの後から、ただし有効打の LEAD_SEC 前より前は切る（装填待ちの何も起きない時間を
                # 見せない。2026-12-11: T29 / Lakeville で非貫通 → 有効打の間の約10秒が冒頭に残った）
                a = round(min(max(max(before) + MISS_CUT_AFTER_SEC, first - LEAD_SEC), first - 0.5), 2)
            out.append((a, b))
        else:
            out.append((a, b))
    return out


def select_with_exploration(curve: HeatCurve, max_total: float, seed: str,
                            ratio: float = EXPLORE_RATIO, **kwargs
                            ) -> tuple[list[tuple[float, float]], float, list[tuple[float, float]]]:
    """
    上位の撃ち合い（select_engagements）＋ランダム枠。上位は総尺の (1 - ratio) までで選び、
    残りを外れた射撃の場面からランダムに埋める。上位が点数の下限だけで尺に届かない
    （上限なし版）ときは、上位の長さに対して同じ割合ぶんを足す。
    候補が無い・どれも入らないなら上位だけで尺いっぱいまで選ぶ（今までと同じ）。
    最後に重なる・近い区間を1つにまとめ、初弾が有効打になるように頭を整える
    （open_with_damaging_shot。ランダム枠の候補も最初の有効打より後だけ）。
    Returns: (区間, 点数の下限, ランダム枠で選んだ区間)
    """
    import random
    if ratio > 0:
        top, th = select_engagements(curve, max_total * (1 - ratio), seed, **kwargs)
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
            top, th = select_engagements(curve, max_total - _total(picked), seed, **kwargs)
            picked = [p for p in picked if not any(a <= p[0] and p[1] <= b for a, b in top)]
            segs = _hold_first_shot(curve, open_with_damaging_shot(curve, _merge(top + picked)))
            picked = [p for p in picked if any(a <= p[0] and p[1] <= b for a, b in segs)]
            return segs, th, sorted(picked)
    top, th = select_engagements(curve, max_total, seed, **kwargs)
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


def plot_curve(curve: HeatCurve, segments: list[tuple[float, float]], min_score: float,
               out_path: Path, width: int = 1600, height: int = 600,
               explored: list[tuple[float, float]] | None = None, seed: str = "") -> Path:
    """
    確認用のグラフ: 撃ち合いごとの点数（枠）、選んだ区間（緑）、ランダム枠（水色）、出来事（点）。
    下に凡例を描く（OpenCV は日本語を描けないので英語の短い表記）。
    """
    import cv2
    pad_l, pad_r, pad_t, pad_b = 60, 20, 30, 150
    img = np.full((height, width, 3), 255, np.uint8)
    w, h = width - pad_l - pad_r, height - pad_t - pad_b
    duration = len(curve.values) * curve.dt
    engs = engagements(curve, seed)
    vmax = max([e.score for e in engs] + [min_score]) * 1.1 or 1.0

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
    for e in engs:
        cv2.rectangle(img, (x(e.start), y(e.score)), (max(x(e.end), x(e.start) + 2), pad_t + h), (60, 60, 60), 1)
        cv2.putText(img, f"{e.score:.2f}", (x(e.start), y(e.score) - 4),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.4, (60, 60, 60), 1, cv2.LINE_AA)
    cv2.line(img, (pad_l, y(min_score)), (pad_l + w, y(min_score)), (0, 0, 200), 1, cv2.LINE_AA)
    cv2.putText(img, f"min score {min_score:.2f}", (pad_l + 5, y(min_score) - 6),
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
    cv2.putText(img, f"selected {len(segments)} segments / {total:.1f}s   "
                     f"score 1.0 = this tank's average combat XP per battle ({curve.xp_ref:.0f} XP)   "
                     f"estimated reload {estimate_reload(curve):.1f}s",
                (pad_l, 20), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 0), 1, cv2.LINE_AA)
    _draw_legend(img, pad_l, pad_t + h + 50)
    out_path = Path(out_path)
    cv2.imwrite(str(out_path), img)
    return out_path


def _draw_legend(img, x0: int, y0: int) -> None:
    """グラフの凡例（2行）。"""
    import cv2
    font, fs, col = cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 0)

    def text(x, y, s):
        cv2.putText(img, s, (x, y + 5), font, fs, col, 1, cv2.LINE_AA)
        return x + cv2.getTextSize(s, font, fs, 1)[0][0] + 28

    # 1行目: 区間と枠
    x, y = x0, y0
    cv2.rectangle(img, (x, y - 9), (x + 26, y + 9), (210, 245, 210), -1)
    x = text(x + 34, y, "selected (in the video)")
    cv2.rectangle(img, (x, y - 9), (x + 26, y + 9), (245, 225, 190), -1)
    x = text(x + 34, y, "random slot (missed / non-pen shot)")
    cv2.rectangle(img, (x, y - 9), (x + 26, y + 9), (60, 60, 60), 1)
    x = text(x + 34, y, "engagement (width = time span, height & number = score)")
    cv2.line(img, (x, y), (x + 26, y), (0, 0, 200), 1, cv2.LINE_AA)
    text(x + 34, y, "min score (lower ones are not selected)")
    # 2行目: 出来事
    x, y = x0, y0 + 32
    cv2.line(img, (x + 13, y - 4), (x + 13, y + 3), (90, 90, 90), 1)
    x = text(x + 34, y, "own shot")
    for kind, label in (("damage", "damage dealt"), ("kill", "kill"), ("blind_kill", "kill (unspotted)"),
                        ("no_damage_hit", "non-pen hit"), ("taken", "damage taken")):
        cv2.circle(img, (x + 13, y), 5 if "kill" in kind else 4, _KIND_COLORS[kind], -1)
        x = text(x + 34, y, label)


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
