"""
車両タグ（.wotreplay の playerVehicle）→ 公式表示名の解決。

対応表は tools/extract_vehicle_names.py が WoT クライアントから生成した
src/data/vehicle_names.json（コミット済み静的データ）を使う。WG の車両改名・
再編で内部タグと現行の公式名がズレることがあるため（例:
'china-Ch43_WZ_122_2' は現在「122 TM」）、単純な文字列加工では正しい名前に
ならない。クライアント更新後、新規追加車両を反映するにはツールを再実行する。
"""

import json
from functools import lru_cache
from pathlib import Path

DATA_PATH = Path(__file__).parent / "data" / "vehicle_names.json"


@lru_cache(maxsize=1)
def _data() -> dict:
    return json.loads(DATA_PATH.read_text(encoding="utf-8"))


def _load() -> dict[str, str]:
    return _data()["vehicles"]


def official_vehicle_name(vehicle_tag: str) -> str | None:
    """
    'sweden-S29_UDES_14_5' のようなタグから公式表示名を返す。
    対応表に無ければ None（呼び出し側は文字列加工にフォールバックする）。
    """
    return _load().get(vehicle_tag)


def short_vehicle_name(vehicle_tag: str) -> str | None:
    """
    戦闘画面で使う略称（例: 'italy-It23_CC_3' → 'Minotauro'）。無ければ None。
    タイトルは略称が基本（正式名は長すぎる。2026-12-19 ユーザー判断）。
    """
    short = _data().get("short", {}).get(vehicle_tag)
    if short is None or short in _ambiguous_shorts():
        return None
    return short


@lru_cache(maxsize=1)
def _ambiguous_shorts() -> frozenset[str]:
    """
    別の戦車（正式名が違う）と同じになる略称。これらは略称を使わない
    （例: Type 97 Chi-Ha と Type 2597 Chi-Ha がどちらも 'Chi-Ha'、T1 Cunningham と T1 Heavy が 'T1'）。
    """
    vehicles = _load()
    fulls: dict[str, set[str]] = {}
    for tag, short in _data().get("short", {}).items():
        fulls.setdefault(short, set()).add(vehicles.get(tag, tag))
    return frozenset(s for s, names in fulls.items() if len(names) > 1)
