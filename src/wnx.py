"""
1戦単位の WNX（Tomato.gg の評価指標）を計算する（2026-12-02）。

WN8 との違い: アシスト（偵察・履帯）を与ダメの 0.67 倍として足し、勝率を使わない。
偵察役の軽戦車も、ダメージを出す車両と同じ物差しで評価できる。

式（Tomato.gg。wotlytics.com/wnx/ の転記で確認）:
    combinedDamage    = damage + 0.67 × assist
    combinedExpDamage = expDamage + 0.67 × expAssist
    rDAMAGEc = max(0, combinedDamage / combinedExpDamage − 0.22)
    rFRAGSc  = max(0, min(rDAMAGEc + 0.4, (frags / expFrags − 0.12) / 0.88))
    rSPOTSc  = max(0, min(rDAMAGEc + 0.2, (spots / expSpots − 0.38) / 0.62))
    raw = 750 × rDAMAGEc + 200 × rFRAGSc + 50 × rSPOTSc
    WNX = raw × (raw / 1000)^0.45 × 1.65

期待値は Tomato.gg の WNX 期待値表（src/data/wnxexp.json。更新は scripts/update_wnx_expected.py）。
色の区切り（Tomato.gg の colors.js）: 紫（ユニカム）は WNX 2884 から（WN8 では 3015、上位0.46%）。
"""

import json
from functools import lru_cache
from pathlib import Path

EXPECTED_PATH = Path(__file__).parent / "data" / "wnxexp.json"
ASSIST_WEIGHT = 0.67
UNICUM_WNX = 2884   # Tomato.gg の色の区切りで紫（ユニカム）の始まり（WN8 の 3015 に当たる）


@lru_cache(maxsize=1)
def _expected() -> dict[int, dict]:
    try:
        data = json.loads(EXPECTED_PATH.read_text(encoding="utf-8"))["data"]
    except (OSError, ValueError, KeyError):
        return {}
    return {int(k): v for k, v in data.items()}


def battle_wnx(tank_id: int, damage: float, assist: float, frags: float, spots: float) -> float | None:
    """1戦の成績から WNX を返す。期待値の無い車両は None。assist は偵察 + 履帯のアシスト。"""
    exp = _expected().get(int(tank_id or 0))
    if not exp:
        return None
    comb_exp = exp["expDamage"] + ASSIST_WEIGHT * exp["expAssist"]
    if comb_exp <= 0:
        return None
    r_dmg = max(0.0, (damage + ASSIST_WEIGHT * assist) / comb_exp - 0.22)
    r_frag = frags / exp["expFrag"] if exp["expFrag"] > 0 else 0.0
    r_spot = spots / exp["expSpot"] if exp["expSpot"] > 0 else 0.0
    c_frag = max(0.0, min(r_dmg + 0.4, (r_frag - 0.12) / 0.88))
    c_spot = max(0.0, min(r_dmg + 0.2, (r_spot - 0.38) / 0.62))
    raw = 750 * r_dmg + 200 * c_frag + 50 * c_spot
    return raw * (raw / 1000) ** 0.45 * 1.65
