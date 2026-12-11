"""src.heat（見どころ曲線・ヒート制）のテスト。"""

import json
from pathlib import Path

import numpy as np

from src.heat import (
    DRAMA_KILL,
    DRAMA_NO_DAMAGE_HIT,
    HeatInput,
    XP_PER_DAMAGE,
    XP_PER_DAMAGING_HIT,
    XP_PER_KILL,
    build_curve,
    heat_inputs,
    engagements,
    estimate_reload,
    plot_curve,
    select_engagements,
    xp_reference,
)

REC = 1000.0
FIXTURE = Path(__file__).parent / "fixtures" / "mod_v7_chigo_ensk.events.json"


def _data(events):
    return {"events": [dict(e, epoch=REC + e["t"]) for e in events]}


class TestHeatInputs:
    def test_none_without_v7(self):
        assert heat_inputs(_data([{"t": 10, "type": "shot"}]), REC) is None

    def test_xp_amounts(self):
        data = _data([
            {"t": 10, "type": "hit_dealt", "damage_factor": 50},
            {"t": 10, "type": "damage_dealt", "damage": 300, "killed": False},
            {"t": 20, "type": "hit_dealt", "damage_factor": 0},
            {"t": 30, "type": "damage_dealt", "damage": 150, "killed": True},
            {"t": 40, "type": "hit_taken", "damage": 200},
            {"t": -5, "type": "hit_dealt", "damage_factor": 0},   # 録画開始前は無視
        ])
        got = [(h.timestamp, h.kind, round(h.xp, 2)) for h in heat_inputs(data, REC)]
        assert got == [
            (10.0, "hit", XP_PER_DAMAGING_HIT),
            (10.0, "damage", 300 * XP_PER_DAMAGE),
            (20.0, "no_damage_hit", DRAMA_NO_DAMAGE_HIT),
            (30.0, "damage", 150 * XP_PER_DAMAGE),
            (30.0, "kill", XP_PER_KILL + DRAMA_KILL),
            (40.0, "taken", 10.0),
        ]


class TestCurve:
    def test_jump_and_half_life(self):
        c = build_curve([HeatInput(10.0, 100.0, "damage")], 60.0, xp_ref=100.0, half_life=5.0)
        assert c.at(9.9) == 0.0
        assert abs(c.at(10.0) - 1.0) < 1e-9
        assert abs(c.at(15.0) - 0.5) < 1e-6
        assert abs(c.at(20.0) - 0.25) < 1e-6

    def test_accumulates(self):
        one = build_curve([HeatInput(10.0, 50.0, "damage")], 30.0, 100.0)
        two = build_curve([HeatInput(10.0, 50.0, "damage"), HeatInput(11.0, 50.0, "damage")], 30.0, 100.0)
        assert two.at(11.0) > one.at(10.0)

    def test_normalized_by_reference(self):
        lo = build_curve([HeatInput(10.0, 50.0, "damage")], 30.0, xp_ref=100.0)
        hi = build_curve([HeatInput(10.0, 50.0, "damage")], 30.0, xp_ref=400.0)
        assert lo.at(10.0) == 4 * hi.at(10.0)

    def test_xp_reference(self):
        assert xp_reference(None) == 200.0
        assert xp_reference(999_999_999) == 200.0   # 期待値表に無い車両
        assert xp_reference(1) > 0                  # 期待値表にある車両


def _shots(times_hits, dur=300.0, ref=100.0):
    """[(射撃の秒, 与ダメ or None)] から曲線を作る（与ダメがあれば命中・ダメージも足す）。"""
    ev = []
    for ts, dmg in times_hits:
        ev.append(HeatInput(ts, 0.0, "shot"))
        if dmg:
            ev += [HeatInput(ts + 0.3, XP_PER_DAMAGING_HIT, "hit"), HeatInput(ts + 0.3, XP_PER_DAMAGE * dmg, "damage")]
    return build_curve(sorted(ev, key=lambda h: h.timestamp), dur, xp_ref=ref)


class TestEngagements:
    """撃ち合い単位の選び方（2026-11-30）。"""

    def test_reload_estimate(self):
        c = _shots([(10, 300), (22, 300), (34.5, None), (47, 300), (100, 300)])
        assert 12.0 <= estimate_reload(c) <= 12.6
        assert estimate_reload(_shots([(10, 300)])) == 10.0      # 射撃が少ないときの既定値

    def test_long_reload_shots_stay_in_one_engagement(self):
        # 装填14秒の重戦車: 14秒おきの3発は1つの撃ち合い（以前は熱が冷めて分かれていた）
        c = _shots([(50, 400), (64, 400), (78, 400), (200, 400), (214, 400)])
        engs = engagements(c, seed="rec")
        assert len(engs) == 2
        a = engs[0]
        assert a.start == 47.5 and 78.3 + 1.5 <= a.end <= 78.3 + 3.5
        assert a.score > engs[1].score

    def test_select_reserves_first_hit_then_by_score(self):
        # 最初の有効打（20秒、点数低め）は尺が厳しくても入る。残りは点数の高い順
        c = _shots([(20, 100), (100, 800), (101.5, None), (180, 500), (260, 300)])
        segs, _ = select_engagements(c, max_total=16.0, seed="rec", min_total=0.0)
        assert any(a <= 20 <= b for a, b in segs)
        assert any(a <= 100 <= b for a, b in segs)
        assert not (any(a <= 180 <= b for a, b in segs) and any(a <= 260 <= b for a, b in segs))   # 尺に両方は入らない
        assert sum(b - a for a, b in segs) <= 16.0

    def test_min_score_and_floor(self):
        c = _shots([(20, 300), (120, None)])
        c.inputs.append(HeatInput(150.0, 4.0, "taken"))         # 点数 0.04 の小さな撃ち合い
        segs, _ = select_engagements(c, max_total=180.0, seed="rec", min_total=0.0)
        assert not any(a <= 150 <= b for a, b in segs)          # 下限 0.1 未満は選ばない
        segs, _ = select_engagements(c, max_total=180.0, seed="rec", min_total=15.0)
        assert any(a <= 150 <= b for a, b in segs)              # 総尺が短いときは 0.03 まで下げる


class TestRealBattle:
    def test_fixture_curve(self, tmp_path):
        data = json.loads(FIXTURE.read_text(encoding="utf-8"))
        start = data["events"][0]["epoch"]
        c = build_curve(heat_inputs(data, start), 340.0, xp_ref=150.0)
        segs, th = select_engagements(c, max_total=40.0, seed="rec")
        assert 0 < sum(b - a for a, b in segs) <= 40.0
        # 点数が一番高い撃ち合いは必ず残る
        best = max(engagements(c, seed="rec"), key=lambda e: e.score)
        assert any(a <= best.first <= b for a, b in segs)
        out = plot_curve(c, segs, th, tmp_path / "heat.png")
        assert out.exists() and out.stat().st_size > 1000


def test_blind_kill_adds_heat_with_average_damage():
    from src.heat import XP_PER_DAMAGE, XP_PER_KILL
    data = {"events": [
        {"type": "arena_info", "player_vehicle": 7, "epoch": REC},
        {"type": "hit_dealt", "damage_factor": 50, "epoch": REC + 10},
        {"type": "damage_dealt", "target": 1, "damage": 300, "killed": False, "reason": 0, "epoch": REC + 10},
        {"type": "damage_dealt", "target": 1, "damage": 100, "killed": False, "reason": 0, "epoch": REC + 20},
        {"type": "vehicle_killed", "target": 2, "attacker": 7, "reason": 0, "epoch": REC + 40},
        {"type": "vehicle_killed", "target": 3, "attacker": 9, "reason": 0, "epoch": REC + 40},  # 他人の撃破
    ]}
    blind = [h for h in heat_inputs(data, REC) if h.kind == "blind_kill"]
    assert len(blind) == 1 and blind[0].timestamp == 40.0
    assert blind[0].xp == XP_PER_DAMAGE * 200 + XP_PER_KILL   # 平均ダメ200 + 撃破


class TestExploration:
    """ランダム枠: 外れた射撃の場面を総尺の一部に混ぜる（2026-11-29）。"""

    def _curve(self):
        from src.heat import heat_inputs as hi
        data = _data([
            {"t": 20, "type": "shot"}, {"t": 20.5, "type": "hit_dealt", "damage_factor": 50},
            {"t": 20.5, "type": "damage_dealt", "damage": 400, "killed": True},
            {"t": 60, "type": "shot"},                                              # 外れ
            {"t": 100, "type": "shot"}, {"t": 100.6, "type": "hit_dealt", "damage_factor": 0},  # 非貫通
            {"t": 140, "type": "shot"}, {"t": 140.4, "type": "hit_dealt", "damage_factor": 50},
            {"t": 140.4, "type": "damage_dealt", "damage": 300, "killed": False},
        ])
        return build_curve(hi(data, REC), 180.0, xp_ref=150.0)

    def test_candidates_are_shots_without_damage(self):
        from src.heat import miss_candidates
        cands = miss_candidates(self._curve(), exclude=[])
        assert cands == [(57.5, 63.0), (97.5, 103.0)]
        assert miss_candidates(self._curve(), exclude=[(55.0, 65.0)]) == [(97.5, 103.0)]

    def test_adds_random_slot_within_budget_and_is_deterministic(self):
        from src.heat import select_with_exploration
        c = self._curve()
        segs, _, picked = select_with_exploration(c, max_total=40.0, seed="rec_a", ratio=0.5, min_total=0.0)
        assert len(picked) >= 1 and all(p[0] in (57.5, 97.5) for p in picked)
        assert sum(b - a for a, b in segs) <= 40.0 + 1e-6
        assert any(a <= picked[0][0] and picked[0][1] <= b for a, b in segs)
        assert select_with_exploration(c, max_total=40.0, seed="rec_a", ratio=0.5, min_total=0.0) == (segs, _, picked)

    def test_ratio_zero_or_no_candidates_falls_back(self):
        from src.heat import _hold_first_shot, select_with_exploration
        c = self._curve()
        assert select_with_exploration(c, 40.0, "x", ratio=0.0, min_total=0.0)[0] == \
            _hold_first_shot(c, select_engagements(c, 40.0, "x", min_total=0.0)[0])
        hot = build_curve([HeatInput(30.0, 100.0, "damage")], 120.0, 100.0)   # 射撃の記録なし
        segs, _, picked = select_with_exploration(hot, 40.0, "x", min_total=0.0)
        assert picked == [] and segs == select_engagements(hot, 40.0, "x", min_total=0.0)[0]

    def test_overlapping_pick_merges_into_one_segment(self):
        from src.heat import _merge
        assert _merge([(10.0, 20.0), (19.0, 25.0), (25.5, 30.0), (40.0, 45.0)]) == [(10.0, 30.0), (40.0, 45.0)]


class TestOpenWithDamagingShot:
    """初弾は必ず有効打（2026-11-29）。"""

    def _curve(self, events, dur=120.0):
        from src.heat import heat_inputs as hi
        return build_curve(hi(_data(events), REC), dur, xp_ref=150.0)

    def test_drops_earlier_segment_with_miss_and_trims_first_hit_segment(self):
        from src.heat import open_with_damaging_shot
        c = self._curve([
            {"t": 10, "type": "shot"}, {"t": 10.5, "type": "hit_dealt", "damage_factor": 0},  # 非貫通
            {"t": 30, "type": "hit_taken", "damage": 300},                                    # 撃たれただけ
            {"t": 50, "type": "shot"},                                                         # 外れ
            {"t": 53, "type": "shot"}, {"t": 53.4, "type": "hit_dealt", "damage_factor": 50},
            {"t": 53.4, "type": "damage_dealt", "damage": 400, "killed": False},
            {"t": 80, "type": "shot"},                                                         # 後の外れは残る
        ])
        segs = [(7.5, 14.0), (27.5, 34.0), (47.5, 60.0), (77.5, 83.0)]
        assert open_with_damaging_shot(c, segs) == [(27.5, 34.0), (51.0, 60.0), (77.5, 83.0)]

    def test_long_wait_after_miss_is_cut_to_lead(self):
        # 非貫通の後、有効打まで装填待ちで約11秒ある: 有効打の 2.5 秒前から始める
        from src.heat import LEAD_SEC, open_with_damaging_shot
        c = self._curve([
            {"t": 106.7, "type": "shot"}, {"t": 107.0, "type": "hit_dealt", "damage_factor": 0},
            {"t": 117.5, "type": "shot"}, {"t": 117.8, "type": "hit_dealt", "damage_factor": 50},
            {"t": 117.8, "type": "damage_dealt", "damage": 400, "killed": False},
        ], dur=150.0)
        (a, b), = open_with_damaging_shot(c, [(104.2, 121.0)])
        assert (a, b) == (round(117.5 - LEAD_SEC, 2), 121.0)

    def test_no_damaging_shot_keeps_segments(self):
        from src.heat import open_with_damaging_shot
        c = self._curve([{"t": 10, "type": "shot"}, {"t": 10.5, "type": "hit_dealt", "damage_factor": 0}])
        assert open_with_damaging_shot(c, [(7.5, 14.0)]) == [(7.5, 14.0)]

    def test_random_slot_never_before_first_damaging_shot(self):
        from src.heat import select_with_exploration, shot_outcomes
        c = self._curve([
            {"t": 15, "type": "shot"},                                                         # 外れ（最初）
            {"t": 40, "type": "shot"}, {"t": 40.3, "type": "hit_dealt", "damage_factor": 50},
            {"t": 40.3, "type": "damage_dealt", "damage": 500, "killed": True},
            {"t": 90, "type": "shot"},                                                         # 外れ（後）
        ], dur=150.0)
        for seed in ("a", "b", "c", "d"):
            segs, _, picked = select_with_exploration(c, 40.0, seed, min_total=0.0)
            good, miss = shot_outcomes(c)
            shown = sorted(s for s in good + miss if any(a <= s <= b for a, b in segs))
            assert shown and shown[0] in good
            assert all(a > 40 for a, _ in picked)



class TestPost:
    """余韻は最後の出来事から 2.5±1 秒（2026-11-29）。"""

    def test_post_range_and_deterministic(self):
        from src.heat import post_sec
        vals = [post_sec("rec", t) for t in range(200)]
        assert all(1.5 <= v <= 3.5 for v in vals)
        assert max(vals) - min(vals) > 1.0                 # ばらつく
        assert vals == [post_sec("rec", t) for t in range(200)]

    def test_segment_ends_shortly_after_last_event(self):
        from src.heat import post_sec
        c = build_curve([HeatInput(30.0, 100.0, "kill")], 120.0, xp_ref=100.0)
        (e,) = engagements(c, seed="rec")
        a, b = e.start, e.end
        assert a == 27.5 and abs(b - (30.0 + post_sec("rec", 30.0))) < 0.01

    def test_first_shot_held_for_map(self):
        from src.heat import _hold_first_shot
        c = build_curve([HeatInput(10.0, 0.0, "shot"), HeatInput(10.4, 50.0, "hit")], 60.0, 100.0)
        assert _hold_first_shot(c, [(7.5, 12.0)]) == [(7.5, 13.3)]
        assert _hold_first_shot(c, [(7.5, 15.0)]) == [(7.5, 15.0)]


def test_long_engagement_is_split_to_fit_budget():
    # 1つの長い撃ち合い（装填12秒で8発 ≒ 90秒）: 40秒には丸ごと入らないので、間隔の大きいところで
    # 分けて点数の高い部分を残す。1区間の上限（総尺の35%）を超えなければ（総尺300秒）そのまま1区間
    hits = [(50 + 12 * k, 300 if k != 5 else 1500) for k in range(8)]
    c = _shots(hits)
    segs, _ = select_engagements(c, max_total=40.0, seed="rec", min_total=0.0)
    assert 0 < sum(b - a for a, b in segs) <= 40.0
    assert any(a <= 110 <= b for a, b in segs)          # 一番大きいダメージ（110秒）は残る
    assert any(a <= 50 <= b for a, b in segs)           # 最初の有効打も残る
    segs, _ = select_engagements(c, max_total=300.0, seed="rec", min_total=0.0)
    # 最初の有効打の部分（総尺の25%まで）を先に確保し、残りは重なりの処理で続けて入る
    assert len(segs) <= 2 and sum(b - a for a, b in segs) > 80.0


def test_split_pieces_compete_with_other_engagements():
    # T29 で起きたこと: 一番点数の高い長い撃ち合い（普通の命中の連続 + 大ダメ）を分けた破片が、
    # 別の撃ち合いの撃破より先に尺を使い切っていた。破片も全体で点数順に比べる
    long_fight = [(100 + 11 * k, 250) for k in range(6)] + [(166, 1200)]   # 100〜170秒
    c = _shots([(20, 300)] + long_fight + [(230, 500)])
    c.inputs.append(HeatInput(230.3, XP_PER_KILL, "kill"))   # 230秒に撃破
    c.inputs.sort(key=lambda h: h.timestamp)
    segs, _ = select_engagements(c, max_total=25.0, seed="rec", min_total=0.0)
    assert any(a <= 230 <= b for a, b in segs)               # 撃破は入る
    assert any(a <= 166 <= b for a, b in segs)               # 長い撃ち合いの大ダメも入る
