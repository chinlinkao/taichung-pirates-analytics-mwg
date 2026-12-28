#!/usr/bin/env python3
"""
Deterministic parser for myscore.games play-by-play pages (`show_text.php`).

Classifies every play-by-play line into four explicit structures:
  1. `pas` (formal terminal Plate Appearances): hits, errors, walks/HBP,
     strikeouts, flyouts/groundouts/lineouts, sacrifices, fielder's choices.
  2. `attached_scoring_events` (scoring directly caused by the immediately
     preceding PA, e.g. '壘上跑者XXX回本壘得分' without wild pitch/passed ball/
     steal/pickoff): attached to the preceding PA with `has_scoring_play: true`
     and appended to `official_summary_zh` so clip tails never truncate scoring.
  3. `non_pa_events_by_inning` (standalone non-PA baserunning & substitution
     events: caught stealing, pickoffs, wild-pitch/passed-ball advances or
     tag-outs, stolen bases, pitching changes): NEVER counted as formal PAs,
     but preserved per half-inning so Stage 1.6 ALWAYS triggers
     `baserunning_shift_risk` when a half-inning contains a baserunning out.
  4. `chronological_events_by_inning`: Full interleaved timeline per half-inning
     combining formal PAs (`kind: "pa"`) and standalone non-PA events
     (`kind: "non_pa"`) in exact official play-by-play order so Stage 1.6 can
     enforce chronological ordering between PAs and baserunning events.
"""

from __future__ import annotations

import argparse
import html as html_lib
import json
import re
import urllib.request
from pathlib import Path

from config import normalize_inning_label


USER_AGENT = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"

NON_PA_BASERUNNING_PREFIXES = ("壘上跑者",)
NON_PA_META_PREFIXES = ("先發：", "換投：", "代打：", "代跑：", "守備異動：", "投手異動：")
NON_PA_EVENT_KEYWORDS = (
    "盜壘", "盜二壘", "盜三壘", "盜本壘",
    "暴投", "捕逸", "牽制", "夾殺", "提早離壘",
    "觸殺出局", "在本壘遭到", "在二壘遭到", "在三壘遭到", "在一壘遭到",
)
BASERUNNING_OUT_KEYWORDS = (
    "盜壘失敗", "盜二壘失敗", "盜三壘失敗",
    "牽制", "遭牽制", "觸殺出局", "提早離壘", "夾殺", "在本壘遭到",
)

PA_RESULT_PATTERNS = [
    ("全壘打", "全壘打"),
    ("三壘安打", "三壘安打"),
    ("二壘安打", "二壘安打"),
    ("內野安打", "一壘安打"),
    ("一壘安打", "一壘安打"),
    ("安打", "一壘安打"),
    ("觸身球", "觸身球保送"),
    ("四壞球", "四壞球保送"),
    ("保送", "四壞球保送"),
    ("揮棒落空", "揮空三振"),
    ("未出棒", "站著三振"),
    ("遭到投手三振", "三振"),
    ("三振", "三振"),
    ("失誤上壘", "失誤上壘"),
    ("失誤", "失誤上壘"),
    ("犧牲", "犧牲打"),
    ("野手選擇", "野手選擇"),
    ("雙殺", "滾地出局"),
    ("滾地球", "滾地出局"),
    ("平飛球", "平飛出局"),
    ("飛球", "飛球出局"),
    ("接殺出局", "飛球出局"),
    ("刺殺打者出局", "滾地出局"),
]


def _strip_tags(raw: str) -> str:
    txt = re.sub(r"<[^>]+>", "", raw)
    return html_lib.unescape(txt).strip()


def _extract_batter_name(line: str) -> str:
    m = re.match(
        r"^([^\s，,。：:]{2,6}?)(?:打擊|擊出|擊到|打到|獲得|遭到|揮棒|未出棒|觸擊|選到|靠著|靠|被)",
        line,
    )
    return m.group(1).strip() if m else ""


def _infer_result_zh(line: str) -> str:
    for kw, label in PA_RESULT_PATTERNS:
        if kw in line:
            return label
    return "出局" if "出局" in line else "其他"


def _is_formal_pa_line(line: str) -> bool:
    if not line:
        return False
    if any(line.startswith(p) for p in NON_PA_META_PREFIXES):
        return False
    if any(line.startswith(p) for p in NON_PA_BASERUNNING_PREFIXES):
        return False
    return any(
        k in line
        for k in (
            "打擊", "擊出", "獲得四壞", "觸身球", "保送",
            "三振", "失誤上壘", "犧牲", "野手選擇", "全壘打",
            "安打", "飛球", "滾地球", "平飛球", "刺殺打者", "接殺出局",
        )
    )


def _is_attached_scoring_line(line: str) -> bool:
    """True if a runner-scoring line is a direct consequence of the immediately preceding PA."""
    if not line.startswith("壘上跑者"):
        return False
    if "回本壘得分" not in line:
        return False
    if any(k in line for k in NON_PA_EVENT_KEYWORDS):
        return False
    return True


def parse_myscore_html(html_text: str) -> dict:
    """Parse myscore.games show_text.php HTML into structured formal PAs, non-PA events, and chronological timeline."""
    block_pattern = re.compile(
        r"<b>\s*(\d+\s*局\s*[上下])\s*</b>(.*?)</div>",
        re.S,
    )
    pas: list[dict] = []
    non_pa_events_by_inning: dict[str, list[str]] = {}
    chronological_events_by_inning: dict[str, list[dict]] = {}

    for inn_raw, body_html in block_pattern.findall(html_text):
        inn = normalize_inning_label(inn_raw)
        non_pa_events_by_inning.setdefault(inn, [])
        chronological_events_by_inning.setdefault(inn, [])
        raw_lines = re.split(r"<br\s*/?>", body_html, flags=re.I)
        inning_pas: list[dict] = []
        non_pa_idx = 0

        for raw_line in raw_lines:
            line = _strip_tags(raw_line)
            line = re.sub(r"\s+", " ", line).strip()
            if not line:
                continue
            if any(line.startswith(p) for p in NON_PA_META_PREFIXES):
                continue

            if _is_formal_pa_line(line):
                pa_idx_in_inning = len(inning_pas) + 1
                entry = {
                    "inning_half": inn,
                    "pa_index_in_inning": pa_idx_in_inning,
                    "batter": _extract_batter_name(line),
                    "official_result_zh": _infer_result_zh(line),
                    "official_summary_zh": line,
                    "has_scoring_play": ("得分" in line or "打點" in line),
                    "attached_scoring_events": [],
                }
                inning_pas.append(entry)
                pas.append(entry)
                chronological_events_by_inning[inn].append({
                    "kind": "pa",
                    "pa_index_in_inning": pa_idx_in_inning,
                    "batter": entry["batter"],
                    "official_result_zh": entry["official_result_zh"],
                    "text": line,
                })
            elif _is_attached_scoring_line(line) and inning_pas:
                prev_pa = inning_pas[-1]
                prev_pa["has_scoring_play"] = True
                prev_pa["attached_scoring_events"].append(line)
                prev_pa["official_summary_zh"] = f"{prev_pa['official_summary_zh']}；{line}"
                # Also append to the corresponding chronological PA entry
                for ce in reversed(chronological_events_by_inning[inn]):
                    if ce["kind"] == "pa" and ce["pa_index_in_inning"] == prev_pa["pa_index_in_inning"]:
                        ce["text"] = prev_pa["official_summary_zh"]
                        break
            else:
                non_pa_idx += 1
                non_pa_events_by_inning[inn].append(line)
                chronological_events_by_inning[inn].append({
                    "kind": "non_pa",
                    "non_pa_index_in_inning": non_pa_idx,
                    "after_pa_index": len(inning_pas),
                    "is_baserunning_out": any(k in line for k in BASERUNNING_OUT_KEYWORDS),
                    "text": line,
                })

    return {
        "total_formal_pas": len(pas),
        "pas": pas,
        "non_pa_events_by_inning": non_pa_events_by_inning,
        "chronological_events_by_inning": chronological_events_by_inning,
    }


def fetch_html(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=25) as resp:
        return resp.read().decode("utf-8", errors="replace")


def main() -> None:
    p = argparse.ArgumentParser(description="Parse myscore.games show_text.php into official_pas.json")
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--url", type=str, help="myscore.games show_text.php URL")
    src.add_argument("--html-file", type=Path, help="Local HTML file path")
    p.add_argument("--out", type=Path, required=True, help="Output JSON path (official_pas.json)")
    p.add_argument("--inning", type=str, default="", help="Optional filter for a single half-inning (e.g. '1下')")
    args = p.parse_args()

    html_text = fetch_html(args.url) if args.url else args.html_file.read_text(encoding="utf-8")
    parsed = parse_myscore_html(html_text)

    if args.inning:
        target = normalize_inning_label(args.inning)
        parsed["pas"] = [x for x in parsed["pas"] if x["inning_half"] == target]
        parsed["total_formal_pas"] = len(parsed["pas"])
        parsed["non_pa_events_by_inning"] = {
            k: v for k, v in parsed["non_pa_events_by_inning"].items() if k == target
        }
        parsed["chronological_events_by_inning"] = {
            k: v for k, v in parsed["chronological_events_by_inning"].items() if k == target
        }

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(parsed, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[parse_myscore_pbp] Saved {args.out}: {parsed['total_formal_pas']} formal PAs across {len(parsed['non_pa_events_by_inning'])} half-innings.")
    for inn, evs in parsed["non_pa_events_by_inning"].items():
        inn_pas = [x for x in parsed["pas"] if x["inning_half"] == inn]
        print(f"  {inn}: {len(inn_pas)} formal PAs, {len(evs)} non-PA baserunning/other events")


if __name__ == "__main__":
    main()
