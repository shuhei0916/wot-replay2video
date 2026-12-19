"""
upload_youtube モジュールの純粋ロジック部分のテスト。
YouTube API 通信・OAuth フローはテスト対象外。
"""

import json
import pytest
from pathlib import Path
import src.upload_youtube as upload_youtube_mod

from src.upload_youtube import (
    extract_tags_from_title,
    build_video_metadata,
    get_video_id,
    is_uploaded,
    mark_as_uploaded,
    record_video_id,
    replay_stem_from_video,
    should_retry,
)


# ---- localizations ----

class TestLocalizations:
    def test_no_localizations_omits_fields(self):
        body = build_video_metadata("タイトル", privacy="public")
        assert "localizations" not in body
        assert "defaultLanguage" not in body["snippet"]

    def test_localizations_included(self):
        body = build_video_metadata(
            "弾あたらん😡", privacy="public",
            localizations={"ja": "弾あたらん😡", "en": "Can't hit anything"},
        )
        assert body["snippet"]["defaultLanguage"] == "ja"
        # デフォルト言語 (ja) は localizations から除外される
        assert body["localizations"] == {
            "en": {"title": "Can't hit anything", "description": ""},
        }


# ---- replay_stem_from_video ----

class TestReplayStemFromVideo:
    def test_strips_timestamp_and_shorts(self):
        stem = "20260621_0052_japan-J28_O_I_100_45_north_america_20260703_120449_shorts"
        assert replay_stem_from_video(stem) == "20260621_0052_japan-J28_O_I_100_45_north_america"

    def test_strips_timestamp_only(self):
        stem = "20260621_0052_japan-J28_O_I_100_45_north_america_20260703_120449"
        assert replay_stem_from_video(stem) == "20260621_0052_japan-J28_O_I_100_45_north_america"

    def test_no_suffix_unchanged(self):
        assert replay_stem_from_video("foo_bar") == "foo_bar"


# ---- extract_tags_from_title ----

class TestExtractTagsFromTitle:
    def test_extracts_hashtags(self):
        title = "【WoT】O I 100 / 5kill / 3,800DMG / エル・ハルフ / 勝利 #Shorts #WorldOfTanks"
        tags = extract_tags_from_title(title)
        assert "Shorts" in tags
        assert "WorldOfTanks" in tags

    def test_returns_empty_when_no_hashtags(self):
        title = "【WoT】T34 1 / 0kill / 1,267DMG"
        assert extract_tags_from_title(title) == []

    def test_does_not_include_hash_symbol(self):
        tags = extract_tags_from_title("動画 #Shorts")
        assert all(not t.startswith("#") for t in tags)

    def test_multiple_tags(self):
        tags = extract_tags_from_title("title #A #B #C")
        assert tags == ["A", "B", "C"]


# ---- build_video_metadata ----

class TestBuildVideoMetadata:
    def test_overlong_titles_are_fitted(self):
        long_en = "Tank | 9 kills | 7,863 damage" + " | Some Long Medal Name" * 5
        long_ja = "Tank | 9キル | 7,863ダメージ" + " | とても長い勲章の名前です" * 8
        body = build_video_metadata(
            long_en, privacy="public", localizations={"en": long_en, "ja": long_ja},
        )
        assert len(body["snippet"]["title"]) <= 100
        assert body["snippet"]["defaultLanguage"] == "en"
        assert len(body["localizations"]["ja"]["title"]) <= 100

    def test_title_is_set(self):
        meta = build_video_metadata("テストタイトル", privacy="private")
        assert meta["snippet"]["title"] == "テストタイトル"

    def test_privacy_status(self):
        meta = build_video_metadata("t", privacy="unlisted")
        assert meta["status"]["privacyStatus"] == "unlisted"

    def test_default_category_is_gaming(self):
        meta = build_video_metadata("t", privacy="private")
        assert meta["snippet"]["categoryId"] == "20"

    def test_custom_category(self):
        meta = build_video_metadata("t", privacy="private", category_id="22")
        assert meta["snippet"]["categoryId"] == "22"

    def test_hashtags_become_tags(self):
        meta = build_video_metadata("title #Shorts #WorldOfTanks", privacy="private")
        assert "Shorts" in meta["snippet"]["tags"]
        assert "WorldOfTanks" in meta["snippet"]["tags"]

    def test_extra_tags_are_merged(self):
        meta = build_video_metadata("title", privacy="private", extra_tags=["WoT", "戦車"])
        assert "WoT" in meta["snippet"]["tags"]
        assert "戦車" in meta["snippet"]["tags"]

    def test_tags_deduplicated(self):
        meta = build_video_metadata("title #WoT", privacy="private", extra_tags=["WoT"])
        assert meta["snippet"]["tags"].count("WoT") == 1

    def test_publish_at_forces_private(self):
        # 予約投稿: privacy=public 指定でも private + publishAt になる
        meta = build_video_metadata(
            "t", privacy="public", publish_at="2026-07-18T10:00:00Z"
        )
        assert meta["status"] == {
            "privacyStatus": "private",
            "publishAt": "2026-07-18T10:00:00Z",
        }

    def test_no_publish_at_keeps_privacy(self):
        meta = build_video_metadata("t", privacy="public")
        assert meta["status"] == {"privacyStatus": "public"}

    def test_description_included_when_given(self):
        meta = build_video_metadata("t", privacy="public", description="説明文")
        assert meta["snippet"]["description"] == "説明文"

    def test_description_omitted_when_not_given(self):
        meta = build_video_metadata("t", privacy="public")
        assert "description" not in meta["snippet"]


# ---- is_uploaded / mark_as_uploaded ----

class TestUploadLog:
    def test_is_uploaded_false_when_log_missing(self, tmp_path):
        log = tmp_path / "upload_log.json"
        assert not is_uploaded("video_stem", log)

    def test_is_uploaded_false_when_not_in_log(self, tmp_path):
        log = tmp_path / "upload_log.json"
        log.write_text(json.dumps(["other_video"]), encoding="utf-8")
        assert not is_uploaded("video_stem", log)

    def test_is_uploaded_true_when_in_log(self, tmp_path):
        log = tmp_path / "upload_log.json"
        log.write_text(json.dumps(["video_stem"]), encoding="utf-8")
        assert is_uploaded("video_stem", log)

    def test_mark_as_uploaded_creates_log(self, tmp_path):
        log = tmp_path / "upload_log.json"
        mark_as_uploaded("new_video", log)
        assert log.exists()
        assert "new_video" in json.loads(log.read_text(encoding="utf-8"))

    def test_mark_as_uploaded_appends(self, tmp_path):
        log = tmp_path / "upload_log.json"
        mark_as_uploaded("video_a", log)
        mark_as_uploaded("video_b", log)
        entries = json.loads(log.read_text(encoding="utf-8"))
        assert "video_a" in entries
        assert "video_b" in entries

    def test_mark_as_uploaded_no_duplicates(self, tmp_path):
        log = tmp_path / "upload_log.json"
        mark_as_uploaded("video_a", log)
        mark_as_uploaded("video_a", log)
        entries = json.loads(log.read_text(encoding="utf-8"))
        assert entries.count("video_a") == 1


# ---- get_video_id / record_video_id ----

class TestVideoIdLog:
    def test_get_video_id_none_when_log_missing(self, tmp_path):
        log = tmp_path / "video_ids.json"
        assert get_video_id("video_stem", log) is None

    def test_get_video_id_none_when_not_in_log(self, tmp_path):
        log = tmp_path / "video_ids.json"
        log.write_text(json.dumps({"other_video": "abc"}), encoding="utf-8")
        assert get_video_id("video_stem", log) is None

    def test_record_video_id_creates_log(self, tmp_path):
        log = tmp_path / "video_ids.json"
        record_video_id("video_stem", "xyz123", log)
        assert get_video_id("video_stem", log) == "xyz123"

    def test_record_video_id_preserves_other_entries(self, tmp_path):
        log = tmp_path / "video_ids.json"
        record_video_id("video_a", "id_a", log)
        record_video_id("video_b", "id_b", log)
        assert get_video_id("video_a", log) == "id_a"
        assert get_video_id("video_b", log) == "id_b"

    def test_record_video_id_overwrites_same_stem(self, tmp_path):
        log = tmp_path / "video_ids.json"
        record_video_id("video_stem", "old_id", log)
        record_video_id("video_stem", "new_id", log)
        assert get_video_id("video_stem", log) == "new_id"


# ---- should_retry ----

class TestShouldRetry:
    def test_retries_on_503(self):
        assert should_retry(status_code=503, attempt=1, max_attempts=3)

    def test_retries_on_500(self):
        assert should_retry(status_code=500, attempt=1, max_attempts=3)

    def test_retries_on_502(self):
        assert should_retry(status_code=502, attempt=1, max_attempts=3)

    def test_no_retry_on_403(self):
        assert not should_retry(status_code=403, attempt=1, max_attempts=3)

    def test_no_retry_on_400(self):
        assert not should_retry(status_code=400, attempt=1, max_attempts=3)

    def test_no_retry_when_max_reached(self):
        assert not should_retry(status_code=503, attempt=3, max_attempts=3)

    def test_retries_when_below_max(self):
        assert should_retry(status_code=503, attempt=2, max_attempts=3)


class TestDefaultLanguageInference:
    def test_english_title_makes_en_default(self):
        body = build_video_metadata(
            "T95, 2 kills, 2,416 damage", "public",
            localizations={"en": "T95, 2 kills, 2,416 damage", "ja": "T95, 2キル, 2,416ダメージ"},
        )
        assert body["snippet"]["defaultLanguage"] == "en"
        assert body["localizations"] == {
            "ja": {"title": "T95, 2キル, 2,416ダメージ", "description": ""}
        }

    def test_description_copied_to_localizations(self):
        body = build_video_metadata(
            "T95", "public", localizations={"en": "T95", "ja": "T95 日本語"}, description="Player: X",
        )
        assert body["snippet"]["description"] == "Player: X"
        assert body["localizations"]["ja"]["description"] == "Player: X"

    def test_legacy_japanese_title_stays_ja(self):
        # 旧バックログ（.txt が日本語）でも従来どおり ja が既定になる
        body = build_video_metadata(
            "T95, 2キル, 2,416ダメージ", "public",
            localizations={"ja": "T95, 2キル, 2,416ダメージ"},
        )
        assert body["snippet"]["defaultLanguage"] == "ja"
        assert body["localizations"] == {}


class TestUnscheduledStatus:
    def test_drops_publish_at_and_keeps_flags(self):
        out = upload_youtube_mod.unscheduled_status({
            "privacyStatus": "private", "publishAt": "2026-11-23T22:00:00Z",
            "uploadStatus": "processed", "selfDeclaredMadeForKids": False,
            "embeddable": True,
        })
        assert out == {"privacyStatus": "private", "selfDeclaredMadeForKids": False,
                       "embeddable": True}
