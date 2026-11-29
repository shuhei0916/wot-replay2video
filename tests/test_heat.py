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
    hot_segments,
    plot_curve,
    select_segments,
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


class TestSegments:
    def _curve(self, times, xp=100.0, dur=120.0):
        return build_curve([HeatInput(t, xp, "damage") for t in times], dur, xp_ref=100.0)

    def test_single_event_segment_has_lead_and_tail(self):
        # 入る 0.1 / 出る 0.05。熱1.0 → 0.05 に冷めるのは半減期5秒で約21.6秒後
        segs = hot_segments(self._curve([30.0]), threshold=0.1, lead=2.5, tail=0.5, gap=1.0,
                            exit_ratio=0.5)
        assert len(segs) == 1
        a, b = segs[0]
        assert a == 27.5
        assert 51.5 <= b <= 52.5

    def test_peak_barely_over_enter_still_lasts_half_life(self):
        # ヒステリシス: 入るしきい値をぎりぎり超えた山でも、出るしきい値（0.6倍）まで
        # 冷めるのに 半減期×log2(1/0.6) ≒ 3.7秒かかるので細切れにならない
        import math
        c = build_curve([HeatInput(30.0, 10.5, "damage")], 60.0, xp_ref=100.0)  # 山 0.105
        (a, b), = hot_segments(c, threshold=0.1, lead=2.5, tail=0.5, exit_ratio=0.6)
        assert b - a >= 2.5 + 5.0 * math.log2(1 / 0.6) + 0.5 - 0.2

    def test_warm_but_never_enters_is_skipped(self):
        c = build_curve([HeatInput(30.0, 8.0, "damage")], 60.0, xp_ref=100.0)  # 山 0.08 < 0.1
        assert hot_segments(c, threshold=0.1) == []

    def test_exit_ratio_one_matches_single_threshold(self):
        c = self._curve([30.0])
        (a, b), = hot_segments(c, threshold=0.1, lead=2.5, tail=0.5, exit_ratio=1.0)
        assert 46.5 <= b <= 47.5

    def test_close_events_merge_far_split(self):
        assert len(hot_segments(self._curve([30.0, 40.0]), threshold=0.1)) == 1
        assert len(hot_segments(self._curve([10.0, 90.0]), threshold=0.1)) == 2

    def test_nothing_hot(self):
        assert hot_segments(self._curve([]), threshold=0.1) == []

    def test_select_raises_threshold_to_fit_cap(self):
        c = self._curve([10.0, 40.0, 70.0, 100.0])
        segs, th = select_segments(c, max_total=20.0, min_total=0.0, threshold=0.1)
        assert sum(b - a for a, b in segs) <= 20.0
        assert th > 0.1

    def test_select_keeps_hottest(self):
        c = build_curve([HeatInput(10.0, 30.0, "damage"), HeatInput(60.0, 200.0, "kill")], 100.0, 100.0)
        segs, _ = select_segments(c, max_total=10.0, min_total=0.0, threshold=0.1)
        assert len(segs) == 1 and segs[0][0] <= 60.0 <= segs[0][1]

    def test_select_lowers_threshold_for_min_total(self):
        c = build_curve([HeatInput(10.0, 12.0, "damage")], 60.0, xp_ref=100.0)  # 0.12 の小さな山
        base = sum(b - a for a, b in hot_segments(c, 0.1))
        segs, th = select_segments(c, max_total=150.0, min_total=15.0, threshold=0.1, min_threshold=0.03)
        assert th < 0.1 and sum(b - a for a, b in segs) > base


class TestRealBattle:
    def test_fixture_curve(self, tmp_path):
        data = json.loads(FIXTURE.read_text(encoding="utf-8"))
        start = data["events"][0]["epoch"]
        c = build_curve(heat_inputs(data, start), 340.0, xp_ref=150.0)
        segs, th = select_segments(c, max_total=40.0)
        assert 0 < sum(b - a for a, b in segs) <= 40.0
        # 一番アツい瞬間（撃破付近）は必ず残る
        peak_t = float(np.argmax(c.values)) * c.dt
        assert any(a <= peak_t <= b for a, b in segs)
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
            _hold_first_shot(c, select_segments(c, 40.0, min_total=0.0, post_seed="x")[0])
        hot = build_curve([HeatInput(30.0, 100.0, "damage")], 120.0, 100.0)   # 射撃の記録なし
        segs, _, picked = select_with_exploration(hot, 40.0, "x", min_total=0.0)
        assert picked == [] and segs == select_segments(hot, 40.0, min_total=0.0, post_seed="x")[0]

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
        (a, b), = hot_segments(c, threshold=0.1, post_seed="rec")
        assert a == 27.5 and abs(b - (30.0 + post_sec("rec", 30.0))) < 0.01

    def test_first_shot_held_for_map(self):
        from src.heat import _hold_first_shot
        c = build_curve([HeatInput(10.0, 0.0, "shot"), HeatInput(10.4, 50.0, "hit")], 60.0, 100.0)
        assert _hold_first_shot(c, [(7.5, 12.0)]) == [(7.5, 13.3)]
        assert _hold_first_shot(c, [(7.5, 15.0)]) == [(7.5, 15.0)]


def test_post_trims_even_when_event_is_just_before_grid_start():
    # 撃破 276.26 秒: 曲線の区間は 276.3 秒から始まる（0.1秒刻み）。それでも余韻で切り詰める
    from src.heat import post_sec
    c = build_curve([HeatInput(276.26, 85.0, "kill")], 400.0, xp_ref=200.0)
    (a, b), = hot_segments(c, threshold=0.2, post_seed="rec")
    assert b <= 276.26 + post_sec("rec", 276.26) + 0.01
