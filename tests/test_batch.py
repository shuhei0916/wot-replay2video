"""batch モジュールのロジック（録画価値フィルタ・ヘッダ判定）のテスト。"""

import shutil
import struct
from pathlib import Path

import src.batch as batch
from src.batch import _has_result, _select_worthy, meets_criteria, order_by_score
from src.parse_replay import BattleInfo, PlayerStats

FIXTURE_REPLAY = Path(__file__).parent / "fixtures" / \
    "20260604_1729_china-Ch20_Type58_115_sweden.wotreplay"


def _stats(kills=0, damage=0, mastery=0) -> PlayerStats:
    return PlayerStats(
        kills=kills, damage_dealt=damage, shots=10, direct_hits=5,
        survived=True, hp_remaining=100, spotted=0,
        damage_assisted_radio=0, xp=500, credits=10000,
        mark_of_mastery=mastery,
    )


def _info(battle_type=1, kills=0, damage=0, mastery=0) -> BattleInfo:
    return BattleInfo(
        player_name="p", player_vehicle="v", map_name="m", game_version="1",
        region="ASIA", battle_time=None, duration_seconds=600,
        winner_team=1, player_team=1,
        player_stats=_stats(kills=kills, damage=damage, mastery=mastery),
        battle_type=battle_type,
    )


class TestMeetsCriteria:
    def test_low_stats_rejected(self):
        assert not meets_criteria(_stats(kills=1, damage=800, mastery=1))

    def test_zero_stats_rejected(self):
        assert not meets_criteria(_stats())

    def test_kills_qualify(self):
        assert meets_criteria(_stats(kills=2))

    def test_damage_qualifies(self):
        assert meets_criteria(_stats(damage=1500))

    def test_mastery_qualifies(self):
        assert meets_criteria(_stats(mastery=3))

    def test_or_semantics(self):
        # どれか1つ満たせばよい
        assert meets_criteria(_stats(kills=0, damage=0, mastery=4))

    def test_custom_thresholds(self):
        s = _stats(kills=2, damage=1600, mastery=0)
        assert not meets_criteria(s, min_kills=3, min_damage=2000, min_mastery=4)
        assert meets_criteria(s, min_kills=2, min_damage=2000, min_mastery=4)


class TestHasResult:
    def test_two_blocks_header(self, tmp_path):
        p = tmp_path / "a.wotreplay"
        p.write_bytes(b"\x12\x32\x34\x11" + struct.pack("<I", 2) + b"rest")
        assert _has_result(p)

    def test_one_block_header(self, tmp_path):
        p = tmp_path / "b.wotreplay"
        p.write_bytes(b"\x12\x32\x34\x11" + struct.pack("<I", 1) + b"rest")
        assert not _has_result(p)

    def test_truncated_file(self, tmp_path):
        p = tmp_path / "c.wotreplay"
        p.write_bytes(b"\x12\x32")
        assert not _has_result(p)

    def test_real_fixture(self):
        assert _has_result(FIXTURE_REPLAY)


LEGACY = {"batch": {"criteria": "legacy"}}


class TestSelectWorthy:
    """フィクスチャリプレイの成績: 1kill / 974dmg / M章2級（以前の基準 legacy で判定）。"""

    @staticmethod
    def _legacy(monkeypatch):
        monkeypatch.setattr(batch, "load_config", lambda: LEGACY)

    def test_below_default_thresholds_excluded(self, tmp_path, monkeypatch):
        self._legacy(monkeypatch)
        replay = tmp_path / FIXTURE_REPLAY.name
        shutil.copy(FIXTURE_REPLAY, replay)
        assert _select_worthy([replay], min_kills=2, min_damage=1500, min_mastery=3) == []

    def test_lower_thresholds_included(self, tmp_path, monkeypatch):
        self._legacy(monkeypatch)
        replay = tmp_path / FIXTURE_REPLAY.name
        shutil.copy(FIXTURE_REPLAY, replay)
        assert _select_worthy([replay], min_kills=1, min_damage=1500, min_mastery=3) == [replay]

    def test_unparseable_excluded(self, tmp_path):
        broken = tmp_path / "broken.wotreplay"
        broken.write_bytes(b"\x12\x32\x34\x11" + struct.pack("<I", 2) + b"garbage")
        assert _select_worthy([broken], min_kills=1, min_damage=1, min_mastery=1) == []


class TestSelectWorthyRandomBattlesOnly:
    """ランダム戦以外（battle_type != 1）は成績に関わらず除外される。"""

    def _fake_path(self, tmp_path, name="story.wotreplay"):
        p = tmp_path / name
        p.write_bytes(b"")
        return p

    def test_non_random_excluded_even_with_high_stats(self, tmp_path, monkeypatch):
        # 単純な閾値強化では防げない「非ランダム戦の“通常の”見せ場試合」を模擬
        p = self._fake_path(tmp_path)
        monkeypatch.setattr(
            batch, "parse_replay",
            lambda path: _info(battle_type=104, kills=10, damage=5000, mastery=4),
        )
        assert _select_worthy([p]) == []

    def test_non_random_included_when_toggle_disabled(self, tmp_path, monkeypatch):
        p = self._fake_path(tmp_path)
        monkeypatch.setattr(
            batch, "parse_replay",
            lambda path: _info(battle_type=104, kills=10, damage=5000, mastery=4),
        )
        monkeypatch.setattr(
            batch, "load_config",
            lambda: {"batch": {"random_battles_only": False, "criteria": "legacy"}},
        )
        assert _select_worthy([p]) == [p]

    def test_random_battle_still_uses_stat_filter(self, tmp_path, monkeypatch):
        # battle_type=1（ランダム戦）は従来通り成績フィルタが効く（回帰なし）
        p = self._fake_path(tmp_path)
        monkeypatch.setattr(
            batch, "parse_replay",
            lambda path: _info(battle_type=1, kills=0, damage=0, mastery=0),
        )
        assert _select_worthy([p]) == []


class TestStopRequested:
    def test_no_file(self, tmp_path):
        from src.batch import stop_requested
        assert stop_requested(tmp_path / "STOP_BATCH") is False

    def test_file_present(self, tmp_path):
        from src.batch import stop_requested
        f = tmp_path / "STOP_BATCH"
        f.touch()
        assert stop_requested(f) is True


def test_process_replays_stops_after_max_count(tmp_path, monkeypatch):
    # 夜間の自動バッチ: 指定の本数を処理したら終える
    paths = [tmp_path / f"2026120{i}_0000_x.wotreplay" for i in range(1, 6)]
    for p in paths:
        p.write_bytes(b"")
    monkeypatch.setattr(batch, "DONE_LOG", tmp_path / "processed.json")
    monkeypatch.setattr(batch, "STOP_FILE", tmp_path / "STOP_BATCH")
    monkeypatch.setattr(batch, "_has_result", lambda p: True)
    monkeypatch.setattr(batch, "_select_worthy", lambda ps: ps)
    seen = []
    monkeypatch.setattr(batch, "process_replay", lambda p: seen.append(p) or p)
    batch.process_replays(paths, preflight=False, max_count=2)
    assert seen == paths[:2]



class TestSelectWorthyWnx:
    """既定の基準: 自分も Web 由来も、その1戦の WNX がユニカム（2884）以上（2026-12-02〜）。"""

    def test_fixture_passes_by_assist(self, tmp_path, monkeypatch):
        # フィクスチャ（Type 58）: 974dmg / 1kill だが偵察 + 履帯アシスト 1173 → WNX 約3319（WN8 は約2315）
        monkeypatch.setattr(batch, "load_config", lambda: {"batch": {}})
        replay = tmp_path / FIXTURE_REPLAY.name
        shutil.copy(FIXTURE_REPLAY, replay)
        assert _select_worthy([replay]) == [replay]

    def test_threshold_applies_to_own_and_web(self, tmp_path, monkeypatch):
        monkeypatch.setattr(batch, "load_config", lambda: {"batch": {"min_wnx": 4000}})
        own = tmp_path / FIXTURE_REPLAY.name
        web = tmp_path / "20260604_1729_china-Ch20_Type58_web-wot_record-1.wotreplay"
        shutil.copy(FIXTURE_REPLAY, own)
        shutil.copy(FIXTURE_REPLAY, web)
        assert _select_worthy([own, web]) == []


class TestOrderByScore:
    """録画順: WNX の高い順。ただし直近 gap 本と同じ戦車は後ろに回す（2026-12-16〜）。"""

    def test_highest_first(self):
        items = [(3000, "a", "p1"), (9000, "b", "p2"), (5000, "c", "p3")]
        assert order_by_score(items) == ["p2", "p3", "p1"]

    def test_same_vehicle_pushed_back(self):
        items = [(9000, "chigo", "c1"), (8000, "chigo", "c2"), (7000, "chigo", "c3"),
                 (6000, "is4", "i1"), (5000, "t150", "t1")]
        assert order_by_score(items, gap=2) == ["c1", "i1", "t1", "c2", "c3"]

    def test_vehicle_allowed_again_after_gap(self):
        items = [(9, "a", "a1"), (8, "a", "a2"), (7, "b", "b1"), (6, "c", "c1")]
        assert order_by_score(items, gap=2) == ["a1", "b1", "c1", "a2"]
        assert order_by_score(items, gap=1) == ["a1", "b1", "a2", "c1"]

    def test_gap_zero_is_plain_score_order(self):
        items = [(9, "a", "a1"), (8, "a", "a2"), (7, "b", "b1")]
        assert order_by_score(items, gap=0) == ["a1", "a2", "b1"]


def test_battle_wnx_formula():
    from src.wnx import _expected, battle_wnx
    tid, exp = next(iter(_expected().items()))
    # 期待値ちょうどの成績: rDAMAGEc = 0.78、frags は 1、spots は上限 rDAMAGEc + 0.2 = 0.98 で頭打ち
    raw = 750 * 0.78 + 200 * 1.0 + 50 * 0.98
    want = raw * (raw / 1000) ** 0.45 * 1.65
    got = battle_wnx(tid, exp["expDamage"], exp["expAssist"], exp["expFrag"], exp["expSpot"])
    assert abs(got - want) < 1e-6
    assert battle_wnx(999_999_999, 1000, 0, 1, 1) is None
