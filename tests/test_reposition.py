"""src.reposition（意味のある移動 = 陣地転換の判定）のテスト。"""

from src.heat import HeatInput, build_curve
from src.reposition import Stop, find_moves, find_stops, plan_reposition_segments


def _track(segments):
    """[(秒数, (x0, z0), (x1, z1))] を1秒ごとの位置列にする（等速で移動）。"""
    out, t = [], 0.0
    for dur, (xa, za), (xb, zb) in segments:
        for k in range(int(dur)):
            f = k / dur
            out.append((t, xa + (xb - xa) * f, za + (zb - za) * f))
            t += 1.0
    return out


def _wiggle(dur, x, z, amp=8.0):
    """その場で前後に揺れる（顔出し・豚飯）。"""
    return [(2, (x, z), (x + amp, z)), (2, (x + amp, z), (x, z))] * int(dur // 4)


def _curve(events, dur=400.0):
    return build_curve([HeatInput(t, xp, kind) for t, xp, kind in events], dur, xp_ref=100.0)


class TestStops:
    def test_wiggle_in_place_is_one_stop(self):
        pos = _track([(20, (0, 0), (0, 0))] + _wiggle(40, 0, 0) + [(20, (0, 0), (0, 0))])
        stops = find_stops(pos)
        assert len(stops) == 1
        assert stops[0].end - stops[0].start >= 70

    def test_drive_between_two_places(self):
        pos = _track([(20, (0, 0), (0, 0)), (25, (0, 0), (250, 0)), (20, (250, 0), (250, 0))])
        a, b = find_stops(pos)
        assert abs(a.x) < 5 and abs(b.x - 250) < 5

    def test_slow_creep_is_not_a_chain_of_stops(self):
        # 4 m/s で 160m 進む: 止まった場所に数えない（以前は 25m ごとに細切れになった）
        pos = _track([(20, (0, 0), (0, 0)), (40, (0, 0), (160, 0)), (20, (160, 0), (160, 0))])
        assert len(find_stops(pos)) == 2


class TestMoves:
    def _pos(self):
        # 出撃地点 → A（撃ち合いなし）→ 250m 移動 → B（撃ち合い）→ 出て戻る（直線距離は小さい）
        return _track([
            (30, (-400, 0), (-400, 0)),
            (30, (-400, 0), (0, 0)),          # 初動
            (40, (0, 0), (0, 0)),             # A
            (25, (0, 0), (250, 0)),           # 陣地転換
            (50, (250, 0), (250, 0)),         # B
            (15, (250, 0), (250, 200)),       # 出て行って
            (15, (250, 200), (250, 0)),       # 戻る
            (40, (250, 0), (250, 0)),
        ])

    def test_reposition_with_fight_after_is_meaningful(self):
        pos = self._pos()
        heat = _curve([(140.0, 40.0, "hit"), (140.0, 30.0, "damage")])   # B に着いて少し後に命中
        moves = find_moves(pos, heat)
        good = [m for m in moves if m.meaningful]
        assert len(good) == 1
        m = good[0]
        assert 240 <= m.net_m <= 260 and 95 <= m.depart <= 105 and 120 <= m.arrive <= 130
        assert m.heat_after >= 0.1 and abs(m.after_peak_t - 140.0) < 0.2

    def test_initial_move_and_back_and_forth_are_not_meaningful(self):
        pos = self._pos()
        heat = _curve([(70.0, 50.0, "hit"), (140.0, 40.0, "hit"), (230.0, 40.0, "hit")])
        moves = find_moves(pos, heat)
        assert not moves[0].meaningful                      # 初動（出撃地点から）
        assert [m for m in moves if m.meaningful and m.depart > 150] == []   # 出て戻っただけ

    def test_taken_damage_does_not_count(self):
        pos = self._pos()
        heat = _curve([(140.0, 80.0, "taken")])             # B で撃たれただけ
        assert not any(m.meaningful for m in find_moves(pos, heat))

    def test_assist_counts(self):
        pos = self._pos()
        heat = _curve([])
        heat.side_inputs = [HeatInput(140.0, 30.0, "assist")]
        assert any(m.meaningful for m in find_moves(pos, heat))

    def test_no_gain_when_already_fighting_before(self):
        pos = self._pos()
        heat = _curve([(95.0, 60.0, "hit"), (140.0, 30.0, "hit")])   # 出発直前の方がアツい
        assert not any(m.meaningful for m in find_moves(pos, heat))


def test_plan_segment_only_when_destination_fight_is_in_video():
    pos = TestMoves()._pos()
    heat = _curve([(140.0, 40.0, "hit"), (140.0, 30.0, "damage")])
    segs = plan_reposition_segments([(80.0, 95.0), (135.0, 150.0)], pos, heat)
    assert len(segs) == 1
    s = segs[0]
    assert s.after_clip == 0 and s.src_start >= 95.0 and s.src_end <= 135.0
    assert s.trail and s.trail[0][0] >= 95.0
    # 移動先の撃ち合い（140秒）が動画に入っていなければ入れない
    assert plan_reposition_segments([(80.0, 95.0), (200.0, 210.0)], pos, heat) == []


def test_stop_dataclass():
    s = Stop(1.0, 2.0, 3.0, 4.0)
    assert (s.start, s.end, s.x, s.z) == (1.0, 2.0, 3.0, 4.0)


def test_render_trail_frames(tmp_path):
    import cv2
    from src.minimap import TRAIL_FPS, render_trail_frames
    src = {"x": 0, "y": 0, "w": 507, "h": 507}
    trail = [(10.0, -400.0, 0.0), (15.0, -200.0, 50.0), (20.0, 0.0, 0.0), (25.0, 200.0, -50.0)]
    pattern = render_trail_frames(trail, (-500, -500, 500, 500), src, 1000, src_start=15.0, speed=5.0,
                                  out_duration=2.0, out_dir=tmp_path)
    frames = sorted(tmp_path.glob("*.png"))
    assert pattern and len(frames) == 2 * TRAIL_FPS
    first = cv2.imread(str(frames[0]), cv2.IMREAD_UNCHANGED)
    last = cv2.imread(str(frames[-1]), cv2.IMREAD_UNCHANGED)
    assert first.shape == (1000, 1000, 4)
    # 早送りより前の部分（10〜15秒）は最初から描かれ、線は伸びていく。半透明
    assert 0 < (first[..., 3] > 0).sum() < (last[..., 3] > 0).sum()
    assert last[..., 3].max() <= 255 * 0.7 + 1


def test_smooth_path_keeps_ends():
    from src.minimap import smooth_path
    pts = [(0.0, 0.0, 0.0), (1.0, 10.0, 0.0), (2.0, 10.0, 10.0)]
    out = smooth_path(pts)
    assert out[0] == pts[0] and out[-1] == pts[-1] and len(out) > len(pts)


def test_vec2_forms():
    from src.wot_assets import _vec2
    assert _vec2([1.0, 2.0]) == (1.0, 2.0)
    assert _vec2("-500.0 300.5") == (-500.0, 300.5)
    assert _vec2({"": [3.0, 4.0]}) == (3.0, 4.0)


def test_same_move_used_once_when_a_clip_sits_inside_it():
    pos = TestMoves()._pos()
    heat = _curve([(140.0, 40.0, "hit"), (140.0, 30.0, "damage")])
    # 移動中（100〜125秒）の 110〜113 秒にクリップ（ランダム枠など）が挟まる
    segs = plan_reposition_segments([(80.0, 95.0), (110.0, 113.0), (135.0, 150.0)], pos, heat)
    assert [s.after_clip for s in segs] == [1]
    assert segs[0].trail[0][0] < 110.0      # 軌跡は出発から


def test_gap_moves_between_scenes():
    from src.reposition import plan_gap_moves
    # A(0,0) で場面 → 2回に分けて前進（150m + 80m、途中で止まる）→ B で場面。前後に揺れるだけの間は入れない
    pos = _track([(30, (0, 0), (0, 0)), (12, (0, 0), (150, 0)), (15, (150, 0), (150, 0)),
                  (8, (150, 0), (230, 0)), (40, (230, 0), (230, 0))] + _wiggle(40, 230, 0))
    segs = plan_gap_moves([(20.0, 28.0), (70.0, 80.0), (100.0, 110.0)], pos)
    assert len(segs) == 1 and segs[0].after_clip == 0
    s = segs[0]
    assert 220 <= s.distance_m <= 240                     # 2回の移動の合計の直線距離
    assert 28.0 <= s.src_start and s.src_end <= 70.0
    assert s.trail[0][0] <= 31.0 and s.trail[-1][0] >= 64.0   # 軌跡は出発から到着まで
