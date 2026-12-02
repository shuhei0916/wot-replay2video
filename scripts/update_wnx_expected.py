"""
WNX の期待値表（src/data/wnxexp.json）を Tomato.gg の WNX ページから更新する。

使い方: python scripts/update_wnx_expected.py
Tomato.gg は WNX の期待値をファイルとしては配布していないので、https://tomato.gg/wnx の
ページに埋め込まれている表（tank_id ごとの expected_damage / frags / spots / assistance）を
取り出す。ページの形式が変わったら失敗する（そのときは同梱の表をそのまま使う）。
"""

import json
import re
import sys
import urllib.request
from pathlib import Path

URL = "https://tomato.gg/wnx"
OUT = Path(__file__).resolve().parent.parent / "src" / "data" / "wnxexp.json"

_META = re.compile(r'wnx:\$R\[\d+\]=\{meta:\$R\[\d+\]=\{status:"(\w+)",updated:"([^"]+)"\},data:')
_ROW = re.compile(
    r'tank_id:(\d+),name:"((?:[^"\\]|\\.)*)",tier:(\d+),class:"(\w*)"'
    r'.*?expected_damage:([\d.eE+-]+),expected_frags:([\d.eE+-]+),'
    r'expected_spots:([\d.eE+-]+),expected_assistance:([\d.eE+-]+),'
    r'unique_players:(\d+),total_battles_analyzed:(\d+).*?is_fallback:(!0|!1)',
    re.S)


def parse_page(html: str) -> dict:
    m = _META.search(html)
    if not m:
        raise ValueError("WNX の表がページに見つかりません（形式が変わった可能性）")
    data = {}
    for r in _ROW.finditer(html, m.end()):
        tid = int(r.group(1))
        if tid in data:
            continue
        data[tid] = {
            "name": r.group(2), "tier": int(r.group(3)), "class": r.group(4),
            "expDamage": float(r.group(5)), "expFrag": float(r.group(6)),
            "expSpot": float(r.group(7)), "expAssist": float(r.group(8)),
            "players": int(r.group(9)), "battles": int(r.group(10)),
            "fallback": r.group(11) == "!0",
        }
    if len(data) < 100:
        raise ValueError(f"WNX の表が少なすぎます（{len(data)} 両）")
    return {"source": URL, "updated": m.group(2), "status": m.group(1),
            "data": {str(k): v for k, v in sorted(data.items())}}


def main() -> int:
    req = urllib.request.Request(URL, headers={"User-Agent": "Mozilla/5.0"})
    html = urllib.request.urlopen(req, timeout=60).read().decode("utf-8", "replace")
    table = parse_page(html)
    OUT.write_text(json.dumps(table, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"WNX 期待値: {len(table['data'])} 両（更新 {table['updated']}）→ {OUT}")
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 1:   # 保存済みの HTML から作る（テスト・オフライン用）
        t = parse_page(Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace"))
        OUT.write_text(json.dumps(t, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"WNX 期待値: {len(t['data'])} 両（更新 {t['updated']}）→ {OUT}")
        sys.exit(0)
    sys.exit(main())
