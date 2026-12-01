"""Colab 重新辨識全庫 Before vs After 成果量化分析腳本 (scripts/analyze_colab_realign.py)。

完全離線、唯讀（不修改任何 SQLite 資料庫），支援：
1. 全庫或指定場次 (`--match-ids`) 之 Before/After 片段對比。
2. 整體與分項（打席／投球／守備）信心度對比表與 3x3 遷移矩陣。
3. align_method 分布消長統計。
4. 安全不變量審計：保護錨點是否遭 VLM 異常覆寫／降級、打席時序 >30s 倒置檢查。
5. 本地快取升級健康度掃描（transcripts large-v3-turbo、vlm_cache v3、video_timelines）。
6. 產出含 Before/After YouTube 跳轉連結之 Markdown 報告與 utf-8-sig Excel 差異明細 CSV。
"""

from __future__ import annotations

import argparse
import csv
import json
import sqlite3
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.clips_vlm_fallback import PROTECTED_ALIGN_METHODS  # noqa: E402

DEFAULT_BEFORE_DB = ROOT / "data" / "poc_eval" / "pirates_before_colab.db"
DEFAULT_AFTER_DB = ROOT / "data" / "pirates.db"
DEFAULT_DATA_DIR = ROOT / "data"
DEFAULT_OUT_DIR = ROOT / "data" / "poc_eval"

_VLM_METHODS: frozenset[str] = frozenset({"vlm_fallback", "vlm_cv_refined"})
CONF_ORDER: tuple[str, ...] = ("high", "medium", "low")
CONF_RANK: dict[str, int] = {"high": 2, "medium": 1, "low": 0}
CLIP_TYPE_ORDER: tuple[str, ...] = ("batting", "fielding", "pitching")
CLIP_TYPE_ZH: dict[str, str] = {"batting": "打席", "fielding": "守備", "pitching": "投球"}
CONF_BADGE: dict[str, str] = {"high": "🟢high", "medium": "🟡medium", "low": "🔴low"}

ClipKey = tuple[int, str, str, int, str, int]


def _open_readonly_db(db_path: Path) -> sqlite3.Connection:
    """以唯讀模式開啟 SQLite 資料庫並啟用外鍵約束檢查。"""
    resolved = Path(db_path).resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"找不到資料庫檔案：{resolved}")
    conn = sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def _load_clips_and_matches(
    db_path: Path,
    match_ids: Optional[list[int]] = None,
) -> tuple[dict[ClipKey, dict[str, Any]], dict[int, dict[str, Any]]]:
    """從 SQLite 讀取片段主鍵映射與含片段之賽事中繼資料。"""
    conn = _open_readonly_db(db_path)
    try:
        params: tuple[Any, ...] = ()
        where_clause = ""
        if match_ids:
            placeholders = ",".join("?" for _ in match_ids)
            where_clause = f"WHERE c.match_id IN ({placeholders})"
            params = tuple(int(mid) for mid in match_ids)

        rows = conn.execute(
            f"""
            SELECT
                c.match_id,
                c.player_uid,
                c.video_id,
                c.clip_type,
                c.inning,
                c.half_side,
                c.event_index,
                c.label_short,
                c.event_detail,
                c.start_sec,
                c.align_method,
                c.confidence,
                COALESCE(m.match_date_iso, '') AS match_date_iso,
                COALESCE(m.away_team, '') AS away_team,
                COALESCE(m.home_team, '') AS home_team
            FROM player_video_clips c
            LEFT JOIN matches m ON m.id = c.match_id
            {where_clause}
            """,
            params,
        ).fetchall()

        clips_map: dict[ClipKey, dict[str, Any]] = {}
        matches_map: dict[int, dict[str, Any]] = {}
        for r in rows:
            d = dict(r)
            mid = int(d["match_id"])
            key: ClipKey = (
                mid,
                str(d["player_uid"]),
                str(d["clip_type"]),
                int(d["inning"]),
                str(d["half_side"]),
                int(d["event_index"]),
            )
            clips_map[key] = d
            if mid not in matches_map:
                matches_map[mid] = {
                    "match_id": mid,
                    "match_date_iso": str(d["match_date_iso"]),
                    "away_team": str(d["away_team"]),
                    "home_team": str(d["home_team"]),
                }
        return clips_map, matches_map
    finally:
        conn.close()


def detect_batting_monotonicity_violations(
    clips: list[dict[str, Any]],
    threshold_sec: int = 30,
) -> list[dict[str, Any]]:
    """掃描同場同影片打席片段之時序單調性，回傳倒置超過 threshold_sec 之違規清單。"""
    grouped: dict[tuple[int, str], list[dict[str, Any]]] = {}
    for c in clips:
        if c.get("clip_type") != "batting":
            continue
        vid = str(c.get("video_id") or "").strip()
        if not vid:
            continue
        grouped.setdefault((int(c["match_id"]), vid), []).append(c)

    violations: list[dict[str, Any]] = []
    for (mid, vid), items in sorted(grouped.items()):
        items.sort(
            key=lambda x: (
                int(x["inning"]),
                0 if str(x["half_side"]).upper() == "TOP" else 1,
                int(x["event_index"]),
            )
        )
        running_max: Optional[int] = None
        max_item: Optional[dict[str, Any]] = None
        for cur in items:
            cur_sec = int(cur["start_sec"])
            if running_max is not None and cur_sec < running_max - threshold_sec:
                violations.append(
                    {
                        "match_id": mid,
                        "video_id": vid,
                        "match_date_iso": str(cur.get("match_date_iso") or ""),
                        "player_uid": str(cur["player_uid"]),
                        "inning": int(cur["inning"]),
                        "half_side": str(cur["half_side"]),
                        "event_index": int(cur["event_index"]),
                        "start_sec": cur_sec,
                        "prev_max_sec": running_max,
                        "prev_max_inning": int(max_item["inning"]) if max_item else 0,
                        "prev_max_half_side": str(max_item["half_side"]) if max_item else "",
                        "prev_max_event_index": int(max_item["event_index"]) if max_item else 0,
                        "drop_sec": running_max - cur_sec,
                        "align_method": str(cur["align_method"]),
                        "confidence": str(cur["confidence"]),
                    }
                )
            if running_max is None or cur_sec > running_max:
                running_max = cur_sec
                max_item = cur
    return violations


def scan_cache_health(data_dir: Path) -> dict[str, Any]:
    """掃描本地 transcripts / vlm_cache / video_timelines 快取升級與覆蓋狀況。"""
    base = Path(data_dir)

    tr_dir = base / "transcripts"
    tr_files = 0
    tr_models: Counter[str] = Counter()
    tr_total_covered_sec = 0
    if tr_dir.is_dir():
        for p in tr_dir.glob("*.json"):
            tr_files += 1
            try:
                doc = json.loads(p.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                tr_models["invalid_json"] += 1
                continue
            model = str(doc.get("model") or "unknown")
            tr_models[model] += 1
            for w in doc.get("windows", []):
                if isinstance(w, (list, tuple)) and len(w) >= 2:
                    tr_total_covered_sec += max(0, int(round(float(w[1]) - float(w[0]))))

    vlm_dir = base / "vlm_cache"
    vlm_files = 0
    vlm_versions: Counter[str] = Counter()
    if vlm_dir.is_dir():
        for p in vlm_dir.glob("*.json"):
            vlm_files += 1
            try:
                doc = json.loads(p.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                vlm_versions["invalid_json"] += 1
                continue
            for w_key, w_val in doc.get("windows", {}).items():
                if isinstance(w_val, dict) and w_val.get("prompt_version"):
                    ver = str(w_val["prompt_version"])
                elif "_" in str(w_key):
                    ver = str(w_key).rsplit("_", 1)[-1]
                else:
                    ver = "unknown"
                vlm_versions[ver] += 1

    vt_dir = base / "video_timelines"
    vt_files = len(list(vt_dir.glob("*.json"))) if vt_dir.is_dir() else 0

    return {
        "transcripts": {
            "files": tr_files,
            "models": dict(sorted(tr_models.items(), key=lambda kv: (-kv[1], kv[0]))),
            "total_covered_sec": tr_total_covered_sec,
        },
        "vlm_cache": {
            "files": vlm_files,
            "window_versions": dict(sorted(vlm_versions.items(), key=lambda kv: (-kv[1], kv[0]))),
            "total_windows": sum(vlm_versions.values()),
        },
        "video_timelines": {
            "files": vt_files,
        },
    }


def _count_confidences(clips: list[dict[str, Any]]) -> dict[str, int]:
    cnt = {c: 0 for c in CONF_ORDER}
    for row in clips:
        conf = str(row.get("confidence") or "")
        if conf in cnt:
            cnt[conf] += 1
    cnt["total"] = len(clips)
    return cnt


def _yt_url(video_id: str, start_sec: Optional[int]) -> str:
    if not video_id or start_sec is None:
        return ""
    return f"https://www.youtube.com/watch?v={video_id}&t={max(0, int(start_sec))}s"


def _fmt_ts(sec: Optional[int]) -> str:
    if sec is None:
        return "-"
    s = max(0, int(sec))
    h, rem = divmod(s, 3600)
    m, ss = divmod(rem, 60)
    return f"{h}:{m:02d}:{ss:02d}" if h else f"{m:02d}:{ss:02d}"


def analyze_databases(
    before_db: Path | str,
    after_db: Path | str,
    data_dir: Optional[Path | str] = DEFAULT_DATA_DIR,
    match_ids: Optional[list[int]] = None,
) -> dict[str, Any]:
    """對比 Before 與 After SQLite 資料庫之影片片段、信心度遷移、安全不變量與快取健康度。"""
    before_path = Path(before_db)
    after_path = Path(after_db)

    before_map, before_matches = _load_clips_and_matches(before_path, match_ids=match_ids)
    after_map, after_matches = _load_clips_and_matches(after_path, match_ids=match_ids)

    before_list = list(before_map.values())
    after_list = list(after_map.values())

    all_keys = set(before_map.keys()) | set(after_map.keys())
    common_keys = set(before_map.keys()) & set(after_map.keys())
    added_keys = set(after_map.keys()) - set(before_map.keys())
    removed_keys = set(before_map.keys()) - set(after_map.keys())

    # 1. 整體與分項信心度對比
    conf_summary: dict[str, Any] = {
        "overall": {
            "before": _count_confidences(before_list),
            "after": _count_confidences(after_list),
        },
        "by_type": {},
    }
    for ct in CLIP_TYPE_ORDER:
        b_sub = [c for c in before_list if c["clip_type"] == ct]
        a_sub = [c for c in after_list if c["clip_type"] == ct]
        conf_summary["by_type"][ct] = {
            "before": _count_confidences(b_sub),
            "after": _count_confidences(a_sub),
        }

    # 2. 3x3 遷移矩陣
    matrix: dict[str, dict[str, int]] = {
        bc: {ac: 0 for ac in CONF_ORDER} for bc in CONF_ORDER
    }
    upgraded_cnt = 0
    unchanged_cnt = 0
    downgraded_cnt = 0
    for k in common_keys:
        bc = str(before_map[k]["confidence"])
        ac = str(after_map[k]["confidence"])
        if bc in matrix and ac in matrix[bc]:
            matrix[bc][ac] += 1
        br = CONF_RANK.get(bc, -1)
        ar = CONF_RANK.get(ac, -1)
        if ar > br:
            upgraded_cnt += 1
        elif ar < br:
            downgraded_cnt += 1
        else:
            unchanged_cnt += 1

    # 3. align_method 分布前後對比
    b_methods = Counter(str(c["align_method"]) for c in before_list)
    a_methods = Counter(str(c["align_method"]) for c in after_list)
    all_methods = sorted(set(b_methods.keys()) | set(a_methods.keys()), key=lambda m: (-a_methods[m], -b_methods[m], m))
    align_method_stats = [
        {
            "align_method": m,
            "before": b_methods[m],
            "after": a_methods[m],
            "delta": a_methods[m] - b_methods[m],
        }
        for m in all_methods
    ]

    # 4. 逐筆差異與安全不變量審計
    diff_rows: list[dict[str, Any]] = []
    protected_vlm_overwrites: list[dict[str, Any]] = []
    protected_downgrades: list[dict[str, Any]] = []
    time_changed_cnt = 0
    method_changed_cnt = 0
    conf_changed_cnt = 0

    type_sort_idx = {"batting": 0, "pitching": 1, "fielding": 2}

    def _row_sort_key(k: ClipKey) -> tuple[str, int, int, int, int, int, str]:
        ref = after_map.get(k) or before_map[k]
        return (
            str(ref.get("match_date_iso") or ""),
            k[0],
            type_sort_idx.get(k[2], 9),
            k[3],
            0 if k[4] == "TOP" else 1,
            k[5],
            k[1],
        )

    for k in sorted(all_keys, key=_row_sort_key):
        b = before_map.get(k)
        a = after_map.get(k)
        ref = a or b
        assert ref is not None

        if b is not None and a is not None:
            same_vid = str(b["video_id"]) == str(a["video_id"])
            time_diff = int(a["start_sec"]) != int(b["start_sec"])
            method_diff = str(a["align_method"]) != str(b["align_method"])
            conf_diff = str(a["confidence"]) != str(b["confidence"])
            if not (not same_vid or time_diff or method_diff or conf_diff):
                continue
            status = "changed"
            if time_diff or not same_vid:
                time_changed_cnt += 1
            if method_diff:
                method_changed_cnt += 1
            if conf_diff:
                conf_changed_cnt += 1
            delta_sec: Optional[int] = int(a["start_sec"]) - int(b["start_sec"]) if same_vid else None
            conf_delta: Optional[int] = CONF_RANK.get(str(a["confidence"]), 0) - CONF_RANK.get(str(b["confidence"]), 0)
        elif a is not None:
            status = "added"
            delta_sec = None
            conf_delta = None
        else:
            status = "removed"
            delta_sec = None
            conf_delta = None

        b_method = str(b["align_method"]) if b else ""
        a_method = str(a["align_method"]) if a else ""
        b_conf = str(b["confidence"]) if b else ""
        a_conf = str(a["confidence"]) if a else ""

        is_prot_vlm = bool(
            b is not None
            and a is not None
            and b_method in PROTECTED_ALIGN_METHODS
            and a_method in _VLM_METHODS
        )
        is_prot_down = bool(
            b is not None
            and a is not None
            and b_method in PROTECTED_ALIGN_METHODS
            and CONF_RANK.get(a_conf, -1) < CONF_RANK.get(b_conf, -1)
        )

        row_dict: dict[str, Any] = {
            "status": status,
            "match_id": int(ref["match_id"]),
            "match_date_iso": str(ref.get("match_date_iso") or ""),
            "away_team": str(ref.get("away_team") or ""),
            "home_team": str(ref.get("home_team") or ""),
            "player_uid": str(ref["player_uid"]),
            "clip_type": str(ref["clip_type"]),
            "inning": int(ref["inning"]),
            "half_side": str(ref["half_side"]),
            "event_index": int(ref["event_index"]),
            "label_short": str(ref.get("label_short") or ""),
            "before_video_id": str(b["video_id"]) if b else "",
            "before_start_sec": int(b["start_sec"]) if b else None,
            "before_align_method": b_method,
            "before_confidence": b_conf,
            "before_url": _yt_url(str(b["video_id"]), int(b["start_sec"])) if b else "",
            "after_video_id": str(a["video_id"]) if a else "",
            "after_start_sec": int(a["start_sec"]) if a else None,
            "after_align_method": a_method,
            "after_confidence": a_conf,
            "after_url": _yt_url(str(a["video_id"]), int(a["start_sec"])) if a else "",
            "delta_sec": delta_sec,
            "abs_delta_sec": abs(delta_sec) if delta_sec is not None else None,
            "conf_delta": conf_delta,
            "is_protected_vlm_overwrite": is_prot_vlm,
            "is_protected_downgrade": is_prot_down,
        }
        diff_rows.append(row_dict)
        if is_prot_vlm:
            protected_vlm_overwrites.append(row_dict)
        if is_prot_down:
            protected_downgrades.append(row_dict)

    before_violations = detect_batting_monotonicity_violations(before_list, threshold_sec=30)
    after_violations = detect_batting_monotonicity_violations(after_list, threshold_sec=30)

    cache_health = (
        scan_cache_health(Path(data_dir))
        if data_dir is not None
        else {
            "transcripts": {"files": 0, "models": {}, "total_covered_sec": 0},
            "vlm_cache": {"files": 0, "window_versions": {}, "total_windows": 0},
            "video_timelines": {"files": 0},
        }
    )

    missing_matches = sorted(set(before_matches.keys()) - set(after_matches.keys()))
    added_matches = sorted(set(after_matches.keys()) - set(before_matches.keys()))

    return {
        "meta": {
            "before_db": str(before_path),
            "after_db": str(after_path),
            "match_ids_filter": list(match_ids) if match_ids else None,
            "before_match_count": len(before_matches),
            "after_match_count": len(after_matches),
            "before_clip_count": len(before_list),
            "after_clip_count": len(after_list),
            "common_count": len(common_keys),
            "added_count": len(added_keys),
            "removed_count": len(removed_keys),
            "changed_count": len(diff_rows) - len(added_keys) - len(removed_keys),
            "total_diff_rows": len(diff_rows),
            "time_changed_count": time_changed_cnt,
            "method_changed_count": method_changed_cnt,
            "conf_changed_count": conf_changed_cnt,
            "missing_in_after_matches": missing_matches,
            "added_in_after_matches": added_matches,
        },
        "confidence_summary": conf_summary,
        "transition_matrix": {
            "matrix": matrix,
            "upgraded_count": upgraded_cnt,
            "unchanged_count": unchanged_cnt,
            "downgraded_count": downgraded_cnt,
        },
        "align_method_stats": align_method_stats,
        "audit": {
            "protected_vlm_overwrites": protected_vlm_overwrites,
            "protected_downgrades": protected_downgrades,
            "before_monotonicity_violations": before_violations,
            "after_monotonicity_violations": after_violations,
        },
        "cache_health": cache_health,
        "diff_rows": diff_rows,
    }


def _pct(part: int, total: int) -> str:
    if total <= 0:
        return "0.0%"
    return f"{(part / total) * 100:.1f}%"


def _fmt_delta(n: int) -> str:
    return f"+{n}" if n > 0 else str(n)


def _render_spot_check_table(rows: list[dict[str, Any]]) -> list[str]:
    if not rows:
        return ["_無符合條件之片段。_\n"]
    lines = [
        "| 比賽 | 球員 | 類型 / 局數 / 事件 | Before | After | Δt | 備註 |",
        "|---|---|---|---|---|---:|---|",
    ]
    for r in rows:
        half_zh = "上" if r["half_side"] == "TOP" else "下"
        ctype_zh = CLIP_TYPE_ZH.get(r["clip_type"], r["clip_type"])
        match_str = f"{r['match_date_iso']} {r['away_team']} vs {r['home_team']} (`{r['match_id']}`)"
        ev_str = f"{ctype_zh} {r['inning']}局{half_zh} #{r['event_index']} ({r['label_short']})"

        if r["before_url"]:
            b_cell = (
                f"[{_fmt_ts(r['before_start_sec'])}]({r['before_url']}) "
                f"{CONF_BADGE.get(r['before_confidence'], r['before_confidence'])}<br>"
                f"<sub>`{r['before_align_method']}`</sub>"
            )
        else:
            b_cell = "—"

        if r["after_url"]:
            a_cell = (
                f"[{_fmt_ts(r['after_start_sec'])}]({r['after_url']}) "
                f"{CONF_BADGE.get(r['after_confidence'], r['after_confidence'])}<br>"
                f"<sub>`{r['after_align_method']}`</sub>"
            )
        else:
            a_cell = "—"

        dt = r["delta_sec"]
        dt_str = "-" if dt is None else _fmt_delta(dt)

        notes: list[str] = []
        if r["is_protected_vlm_overwrite"]:
            notes.append("🚨保護錨點遭VLM覆寫")
        if r["is_protected_downgrade"]:
            notes.append("🚨保護錨點降級")
        if r["conf_delta"] is not None and r["conf_delta"] < 0:
            notes.append("⚠️信心降級")
        elif r["conf_delta"] is not None and r["conf_delta"] > 0:
            notes.append("⬆️信心升級")
        if r["abs_delta_sec"] is not None and r["abs_delta_sec"] > 60:
            notes.append("🚩大位移>60s")
        if r["status"] != "changed":
            notes.append(r["status"])

        lines.append(
            f"| {match_str} | `{r['player_uid']}` | {ev_str} | {b_cell} | {a_cell} | {dt_str}s | {' '.join(notes) or '-'} |"
        )
    lines.append("")
    return lines


def render_markdown_report(result: dict[str, Any], top_n: int = 30) -> str:
    """產出繁體中文 Before vs After 全庫重辨識成果 Markdown 總報告。"""
    meta = result["meta"]
    cs = result["confidence_summary"]
    tm = result["transition_matrix"]
    audit = result["audit"]
    ch = result["cache_health"]
    diff_rows = result["diff_rows"]

    L: list[str] = []
    L.append("# Colab 三軌重新辨識 Before vs After 成果分析報告\n")
    scope = (
        f"指定場次 `{', '.join(str(x) for x in meta['match_ids_filter'])}`"
        if meta["match_ids_filter"]
        else "全庫對比"
    )
    L.append(f"- **比較範圍**：{scope}")
    L.append(f"- **Before DB**：`{meta['before_db']}`（{meta['before_match_count']} 場 / {meta['before_clip_count']} 筆片段）")
    L.append(f"- **After DB**：`{meta['after_db']}`（{meta['after_match_count']} 場 / {meta['after_clip_count']} 筆片段）")
    L.append(
        f"- **鍵值異動統計**：共同鍵 **{meta['common_count']}** 筆（實質異動 **{meta['changed_count']}** 筆："
        f"時間變動 {meta['time_changed_count']}、方法變動 {meta['method_changed_count']}、信心度變動 {meta['conf_changed_count']}），"
        f"新增 **{meta['added_count']}** 筆、移除 **{meta['removed_count']}** 筆。\n"
    )

    if meta["missing_in_after_matches"] or meta["added_in_after_matches"]:
        L.append(
            f"> [!WARNING]\n> 場次集合差異：After 缺少場次 `{meta['missing_in_after_matches']}`；"
            f"After 新增場次 `{meta['added_in_after_matches']}`。\n"
        )

    # 1. 整體與分項信心度對比
    L.append("## 一、整體與分項信心度前後對比\n")
    L.append("| 類別 | 總數 (Before → After) | 🟢 high (Before → After) | 🟡 medium (Before → After) | 🔴 low (Before → After) | high 佔比變化 |")
    L.append("|---|---:|---:|---:|---:|---:|")

    def _append_conf_row(label: str, b_cnt: dict[str, int], a_cnt: dict[str, int]) -> None:
        b_tot = b_cnt["total"]
        a_tot = a_cnt["total"]
        b_hp = (b_cnt["high"] / b_tot * 100) if b_tot else 0.0
        a_hp = (a_cnt["high"] / a_tot * 100) if a_tot else 0.0
        hp_diff = a_hp - b_hp
        hp_diff_str = f"{hp_diff:+.1f} pp"
        L.append(
            f"| {label} | {b_tot} → {a_tot} | "
            f"{b_cnt['high']} ({_pct(b_cnt['high'], b_tot)}) → {a_cnt['high']} ({_pct(a_cnt['high'], a_tot)}) [{_fmt_delta(a_cnt['high'] - b_cnt['high'])}] | "
            f"{b_cnt['medium']} → {a_cnt['medium']} [{_fmt_delta(a_cnt['medium'] - b_cnt['medium'])}] | "
            f"{b_cnt['low']} → {a_cnt['low']} [{_fmt_delta(a_cnt['low'] - b_cnt['low'])}] | "
            f"{hp_diff_str} |"
        )

    _append_conf_row("**全庫合計**", cs["overall"]["before"], cs["overall"]["after"])
    for ct in CLIP_TYPE_ORDER:
        _append_conf_row(CLIP_TYPE_ZH[ct], cs["by_type"][ct]["before"], cs["by_type"][ct]["after"])
    L.append("")

    # 2. 3x3 信心度遷移矩陣
    L.append("## 二、信心度遷移矩陣（共同片段）\n")
    L.append(
        f"- 升級：**{tm['upgraded_count']}** 筆 ｜ 持平：**{tm['unchanged_count']}** 筆 ｜ "
        f"降級：**{tm['downgraded_count']}** 筆\n"
    )
    L.append("| Before \\ After | 🟢 high | 🟡 medium | 🔴 low |")
    L.append("|---|---:|---:|---:|")
    mat = tm["matrix"]
    for bc in CONF_ORDER:
        L.append(
            f"| {CONF_BADGE[bc]} | {mat[bc]['high']} | {mat[bc]['medium']} | {mat[bc]['low']} |"
        )
    L.append("")

    # 3. align_method 分布
    L.append("## 三、`align_method` 分布變化\n")
    L.append("| `align_method` | Before | After | 變化 |")
    L.append("|---|---:|---:|---:|")
    for row in result["align_method_stats"]:
        L.append(f"| `{row['align_method']}` | {row['before']} | {row['after']} | {_fmt_delta(row['delta'])} |")
    L.append("")

    # 4. 安全不變量與退化審計
    L.append("## 四、安全不變量與退化審計\n")
    prot_vlm = audit["protected_vlm_overwrites"]
    prot_down = audit["protected_downgrades"]
    b_viol = audit["before_monotonicity_violations"]
    a_viol = audit["after_monotonicity_violations"]

    L.append("| 審計項目 | 結果 | 數量 / 詳情 |")
    L.append("|---|---|---:|")
    L.append(
        f"| 保護錨點遭 VLM 覆寫檢查 (`PROTECTED_ALIGN_METHODS` → VLM) | "
        f"{'✅ 通過' if not prot_vlm else '🚨 發現違規'} | {len(prot_vlm)} |"
    )
    L.append(
        f"| 保護錨點信心降級檢查 | "
        f"{'✅ 通過' if not prot_down else '🚨 發現降級'} | {len(prot_down)} |"
    )
    L.append(
        f"| 打席時序 `>30s` 倒置檢查（Before → After） | "
        f"{'✅ 零倒置' if not a_viol else '⚠️ 仍有倒置'} | {len(b_viol)} → {len(a_viol)} |"
    )
    L.append("")

    if a_viol:
        L.append("### 打席時序 `>30s` 倒置明細（After）\n")
        L.append("| match_id | video_id | 球員 | 局數 | 事件 | start_sec | 前序最大秒數 | 倒退秒數 | 方法 |")
        L.append("|---:|---|---|---|---:|---:|---:|---:|---|")
        for v in a_viol[:top_n]:
            half_zh = "上" if v["half_side"] == "TOP" else "下"
            L.append(
                f"| {v['match_id']} | `{v['video_id']}` | `{v['player_uid']}` | "
                f"{v['inning']}局{half_zh} | #{v['event_index']} | {v['start_sec']} | "
                f"{v['prev_max_sec']} | -{v['drop_sec']}s | `{v['align_method']}` |"
            )
        L.append("")

    # 5. 快取升級健康度
    L.append("## 五、快取升級健康度（本地 `data/`）\n")
    tr = ch["transcripts"]
    vlm = ch["vlm_cache"]
    vt = ch["video_timelines"]
    tr_hours = tr["total_covered_sec"] / 3600.0
    models_str = ", ".join(f"`{k}`: {v}" for k, v in tr["models"].items()) or "無"
    vlm_vers_str = ", ".join(f"`{k}`: {v}" for k, v in vlm["window_versions"].items()) or "無"
    L.append(f"- **逐字稿快取 (`transcripts/`)**：{tr['files']} 檔，總覆蓋時長 **{tr_hours:.1f} 小時**（{tr['total_covered_sec']:,} 秒），模型分布：{models_str}")
    L.append(f"- **VLM 快取 (`vlm_cache/`)**：{vlm['files']} 檔、共 {vlm['total_windows']} 視窗，版本分布：{vlm_vers_str}")
    L.append(f"- **Scorebug 快取 (`video_timelines/`)**：{vt['files']} 檔\n")

    # 6. 三份人工抽檢看片清單
    L.append("## 六、人工抽檢看片清單（附 Before / After YouTube 跳轉連結）\n")

    low_to_high = [
        r
        for r in diff_rows
        if r["before_confidence"] == "low" and r["after_confidence"] == "high"
    ]
    low_to_high.sort(key=lambda r: (-(r["abs_delta_sec"] or 0), r["match_date_iso"], r["match_id"]))
    L.append(f"### 清單 A：`low → high` 大幅升級抽檢（共 {len(low_to_high)} 筆，顯示前 {min(top_n, len(low_to_high))} 筆）\n")
    L.extend(_render_spot_check_table(low_to_high[:top_n]))

    vlm_changed = [
        r
        for r in diff_rows
        if r["after_align_method"] in _VLM_METHODS
    ]
    vlm_changed.sort(key=lambda r: (-(r["abs_delta_sec"] or 0), r["match_date_iso"], r["match_id"]))
    L.append(f"### 清單 B：VLM 盲區變動抽檢（共 {len(vlm_changed)} 筆，顯示前 {min(top_n, len(vlm_changed))} 筆）\n")
    L.extend(_render_spot_check_table(vlm_changed[:top_n]))

    alerts_and_shifts = [
        r
        for r in diff_rows
        if r["is_protected_vlm_overwrite"]
        or r["is_protected_downgrade"]
        or (r["conf_delta"] is not None and r["conf_delta"] < 0)
        or (r["abs_delta_sec"] is not None and r["abs_delta_sec"] > 60)
    ]
    alerts_and_shifts.sort(
        key=lambda r: (
            0 if (r["is_protected_vlm_overwrite"] or r["is_protected_downgrade"]) else (1 if (r["conf_delta"] or 0) < 0 else 2),
            -(r["abs_delta_sec"] or 0),
            r["match_date_iso"],
            r["match_id"],
        )
    )
    L.append(f"### 清單 C：警示與大位移（`|Δt| > 60s` 或降級）抽檢（共 {len(alerts_and_shifts)} 筆，顯示前 {min(top_n, len(alerts_and_shifts))} 筆）\n")
    L.extend(_render_spot_check_table(alerts_and_shifts[:top_n]))

    return "\n".join(L)


CSV_FIELDS: tuple[str, ...] = (
    "status",
    "match_id",
    "match_date_iso",
    "away_team",
    "home_team",
    "player_uid",
    "clip_type",
    "inning",
    "half_side",
    "event_index",
    "label_short",
    "before_video_id",
    "before_start_sec",
    "before_align_method",
    "before_confidence",
    "before_url",
    "after_video_id",
    "after_start_sec",
    "after_align_method",
    "after_confidence",
    "after_url",
    "delta_sec",
    "abs_delta_sec",
    "conf_delta",
    "is_protected_vlm_overwrite",
    "is_protected_downgrade",
)


def export_diff_csv(diff_rows: list[dict[str, Any]], csv_path: Path | str) -> None:
    """將所有異動片段明細以 UTF-8 BOM (utf-8-sig) 寫入 CSV，確保 Excel 開啟不亂碼。"""
    p = Path(csv_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, mode="w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=list(CSV_FIELDS))
        writer.writeheader()
        for r in diff_rows:
            writer.writerow({k: ("" if r.get(k) is None else r.get(k)) for k in CSV_FIELDS})


def main() -> int:
    parser = argparse.ArgumentParser(description="Colab 重新辨識全庫 Before vs After 成果分析工具")
    parser.add_argument("--before-db", type=Path, default=DEFAULT_BEFORE_DB, help="Colab 執行前之基準 SQLite 資料庫")
    parser.add_argument("--after-db", type=Path, default=DEFAULT_AFTER_DB, help="Colab 回寫後之最新 SQLite 資料庫")
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR, help="本地快取資料夾 (含 transcripts/ 與 vlm_cache/)")
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR, help="報告與 CSV 輸出目錄")
    parser.add_argument("--match-ids", type=str, default=None, help="僅分析指定場次 match_id（逗號分隔）")
    parser.add_argument("--top-n", type=int, default=30, help="抽檢清單最大顯示筆數")
    args = parser.parse_args()

    parsed_match_ids: Optional[list[int]] = None
    if args.match_ids:
        parsed_match_ids = [int(x.strip()) for x in args.match_ids.split(",") if x.strip()]

    result = analyze_databases(
        before_db=args.before_db,
        after_db=args.after_db,
        data_dir=args.data_dir,
        match_ids=parsed_match_ids,
    )

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    md_path = out_dir / "colab_realign_report.md"
    csv_path = out_dir / "colab_realign_diff.csv"

    md_text = render_markdown_report(result, top_n=args.top_n)
    md_path.write_text(md_text, encoding="utf-8")
    export_diff_csv(result["diff_rows"], csv_path)

    meta = result["meta"]
    tm = result["transition_matrix"]
    audit = result["audit"]
    overall_b = result["confidence_summary"]["overall"]["before"]
    overall_a = result["confidence_summary"]["overall"]["after"]

    print(
        f"[分析完成] Before={meta['before_clip_count']} 筆 ({meta['before_match_count']} 場) "
        f"-> After={meta['after_clip_count']} 筆 ({meta['after_match_count']} 場)"
    )
    print(
        f"  信心度 high: {overall_b['high']} -> {overall_a['high']} "
        f"| medium: {overall_b['medium']} -> {overall_a['medium']} "
        f"| low: {overall_b['low']} -> {overall_a['low']}"
    )
    print(
        f"  共同片段遷移: 升級={tm['upgraded_count']}, 持平={tm['unchanged_count']}, 降級={tm['downgraded_count']} "
        f"| 實質異動={meta['changed_count']} (新增={meta['added_count']}, 移除={meta['removed_count']})"
    )
    print(
        f"  安全審計: 保護錨點VLM覆寫={len(audit['protected_vlm_overwrites'])}, "
        f"保護錨點降級={len(audit['protected_downgrades'])}, "
        f"打席倒置(>30s)={len(audit['before_monotonicity_violations'])} -> {len(audit['after_monotonicity_violations'])}"
    )
    print(f"  報告輸出：{md_path}")
    print(f"  明細輸出：{csv_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
