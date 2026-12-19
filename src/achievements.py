"""
バトルリザルトの勲章 ID → タイトルに載せる価値のある勲章名（日本語）の解決。

ID → 名前の対応表は tools/extract_achievements.py が WoT クライアントから
生成した src/data/achievements.json（コミット済み静的データ）を使う。
DB ID は dossiers2 の RECORD_DB_IDS 由来の安定 ID なので、クライアント更新で
変わることは基本ないが、新勲章の追加時はツールを再実行して更新する。
"""

import json
from functools import lru_cache
from pathlib import Path

DATA_PATH = Path(__file__).parent / "data" / "achievements.json"

# エピック勲章（dossiers2 EPIC_MEDAL_SET 相当）。1戦で取るのが極めて難しい、
# タイトルに必ず入れたいもの
EPIC_MEDALS = {
    "medalKolobanov",
    "medalLafayettePool",
    "medalRadleyWalters",
    "heroesOfRassenay",
    "medalBillotte",
    "medalBurda",
    "medalDumitru",
    "medalOskin",
    "medalNikolas",
    "medalOrlik",
    "medalFadin",
    "medalDeLanglade",
    "medalGore",
    "huntsman",
    "medalTamadaYoshio",
    "medalHalonen",
    "medalLehvaslaiho",
    "medalPascucci",
    "medalTarczay",
    "medalBrunoPietro",
    "medalStark",
}


@lru_cache(maxsize=1)
def _load() -> dict[int, dict]:
    data = json.loads(DATA_PATH.read_text(encoding="utf-8"))
    return {int(k): v for k, v in data["achievements"].items()}


# タイトル対象勲章の英語名（WoT 英語クライアントでの表記）。
# ASIA クライアントには日本語の .mo しか無く抽出できないため静的辞書で持つ。
EN_NAMES = {
    "medalKolobanov": "Kolobanov's Medal",
    "medalLafayettePool": "Pool's Medal",
    "medalRadleyWalters": "Radley-Walters' Medal",
    "heroesOfRassenay": "Raseiniai Heroes Medal",
    "medalBillotte": "Billotte's Medal",
    "medalBurda": "Burda's Medal",
    "medalDumitru": "Dumitru's Medal",
    "medalOskin": "Oskin's Medal",
    "medalNikolas": "Nicols' Medal",
    "medalOrlik": "Orlik's Medal",
    "medalFadin": "Fadin's Medal",
    "medalDeLanglade": "de Langlade's Medal",
    "medalGore": "Gore's Medal",
    "huntsman": "Naidin's Medal",
    "medalTamadaYoshio": "Tamada Yoshio's Medal",
    "medalHalonen": "Halonen's Medal",
    "medalLehvaslaiho": "Lehväslaiho's Medal",
    "medalPascucci": "Pascucci's Medal",
    "medalTarczay": "Tarczay's Medal",
    "medalBrunoPietro": "Bruno's Medal",
    "medalStark": "Stark's Medal",
}


def notable_medals(achievement_ids: list[int], lang: str = "ja") -> list[str]:
    """
    勲章 ID のリストから、タイトルに載せる英雄勲章（EPIC_MEDALS）の名前を返す（lang: "ja" / "en"）。

    トップガン・大口径などの戦功章（バトルヒーロー）は載せない（2026-12-19〜）。
    分類は https://wikiwiki.jp/wotanks/BattleHero の「英雄勲章」に合わせてある。
    """
    table = _load()
    labels = []
    for aid in achievement_ids:
        entry = table.get(aid)
        if entry is None or entry["name"] not in EPIC_MEDALS:
            continue
        label = EN_NAMES.get(entry["name"]) if lang == "en" else entry.get("ja")
        if label:
            labels.append(label)
    return labels
