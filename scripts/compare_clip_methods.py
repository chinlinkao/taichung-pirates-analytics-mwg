"""單一球員影片片段「三種辨識方法」比較腳本（完全離線，只讀本地快取）。

方法 1：目前方法（三軌融合：Scorebug + ASR + VLM，直接讀 pirates.db player_video_clips）
方法 2：僅 Scorebug 視覺狀態機（軌道 A，不使用語音逐字稿、不使用 VLM）
方法 3：僅 ASR 語音（軌道 B-0 + B，不使用 Scorebug；由逐字稿重建半局後做 DP 精修）

用法：.venv\\Scripts\\python.exe scripts/compare_clip_methods.py --uid 高〇展_2015-10
資料庫以記憶體副本執行，不會寫入 data/pirates.db；不會發出任何網路請求。
"""
from __future__ import annotations

import argparse
import copy
import json
import shutil
import sqlite3
import statistics
import sys
import tempfile
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.clips_asr import refine_clips_with_asr  # noqa: E402
from src.clips_pipeline import (  # noqa: E402
    _sanitize_match_clips_monotonicity,
    apply_manual_overrides,
    propagate_manual_anchors,
)
from src.clips_scorebug import DEFAULT_TIMELINE_DIR, LEGACY_POC_SCOREBUG_DIR, align_game_all_players  # noqa: E402
from src.clips_vlm_fallback import refine_clips_with_vlm_fallback  # noqa: E402
from src.match_events import fetch_and_parse_matches  # noqa: E402

DB_PATH = ROOT / "data" / "pirates.db"
TRANSCRIPT_DIR = ROOT / "data" / "transcripts"
OUT_DIR = ROOT / "data" / "poc_eval"

CONF_RANK = {"high": 3, "medium": 2, "low": 1}
Key = tuple[int, str, int, str, int]


def clip_key(c: dict[str, Any]) -> Key:
    return (int(c["match_id"]), c["clip_type"], int(c["inning"]), c["half_side"], int(c["event_index"]))


def mem_copy_of_db() -> sqlite3.Connection:
    src = sqlite3.connect(DB_PATH)
    mem = sqlite3.connect(":memory:")
    src.backup(mem)
    src.close()
    mem.row_factory = sqlite3.Row
    mem.execute("PRAGMA foreign_keys = ON;")
    return mem


def load_raw_scans(video_ids: set[str]) -> dict[str, dict[str, Any]]:
    scans: dict[str, dict[str, Any]] = {}
    for vid in video_ids:
        for d in (DEFAULT_TIMELINE_DIR, LEGACY_POC_SCOREBUG_DIR):
            p = ROOT / d / f"{vid}.json"
            if p.exists():
                scans[vid] = json.loads(p.read_text(encoding="utf-8"))["raw_scan"]
                break
    return scans


def load_transcripts(video_ids: set[str]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for vid in video_ids:
        p = TRANSCRIPT_DIR / f"{vid}.json"
        if p.exists():
            out[vid] = json.loads(p.read_text(encoding="utf-8"))
    return out


def blank_scans(raw_scans: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """移除所有 Scorebug 偵測結果，模擬「完全沒有視覺資訊」，僅保留片長。"""
    blank = copy.deepcopy(raw_scans)
    for scan in blank.values():
        scan["samples"] = [
            {"t": s["t"], "detected": False} for s in scan.get("samples", [])
        ]
    return blank


def run_method1_current(uid: str) -> dict[Key, dict[str, Any]]:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT * FROM player_video_clips WHERE player_uid = ?", (uid,)).fetchall()
    conn.close()
    return {clip_key(dict(r)): dict(r) for r in rows}


def run_method2_scorebug_only(games, raw_scans, mem, uid) -> dict[Key, dict[str, Any]]:
    out: dict[Key, dict[str, Any]] = {}
    for g in games:
        clips = align_game_all_players(g, raw_scans, conn=mem, transcripts_by_vid=None)
        for c in clips:
            if c["player_uid"] == uid:
                out[clip_key(c)] = c
    return out


def run_method3_asr_only(games, raw_scans, transcripts, mem, uid) -> dict[Key, dict[str, Any]]:
    blank = blank_scans(raw_scans)
    clips_by_match: dict[int, list[dict[str, Any]]] = {}
    for g in games:
        clips_by_match[int(g["match_id"])] = align_game_all_players(
            g, blank, conn=mem, transcripts_by_vid=transcripts
        )
    refine_clips_with_asr(
        games=games,
        clips_by_match=clips_by_match,
        conn=mem,
        asr_mode="speech_pa",
        align_only=True,
    )
    out: dict[Key, dict[str, Any]] = {}
    for clist in clips_by_match.values():
        for c in clist:
            if c["player_uid"] == uid:
                out[clip_key(c)] = c
    return out


def _count_batting_inversions(clips_by_match: dict[int, list[dict[str, Any]]], threshold_sec: int = 30) -> int:
    """統計各場同影片打席出現 > threshold_sec 時序倒置的總次數。"""
    inv = 0
    for clist in clips_by_match.values():
        by_vid: dict[str, list[dict[str, Any]]] = {}
        for c in clist:
            if c.get("clip_type") == "batting":
                by_vid.setdefault(str(c["video_id"]), []).append(c)
        for v_clips in by_vid.values():
            v_clips.sort(key=lambda c: (int(c["inning"]), 0 if c["half_side"] == "TOP" else 1, int(c["event_index"])))
            max_t = -1
            for c in v_clips:
                t = int(c["start_sec"])
                if max_t >= 0 and t < max_t - threshold_sec:
                    inv += 1
                if t > max_t:
                    max_t = t
    return inv


def run_method4_voice_first(
    games: list[dict[str, Any]],
    raw_scans: dict[str, dict[str, Any]],
    transcripts: dict[str, dict[str, Any]],
    mem: sqlite3.Connection,
    uid: str,
) -> tuple[dict[Key, dict[str, Any]], dict[str, Any]]:
    """方法4：Voice-First 新版三軌流程（混合半局骨架 + 語音優先 + VLM 快取補盲 + 單調性淨化）。"""
    clips_by_match: dict[int, list[dict[str, Any]]] = {}
    for g in games:
        clips_by_match[int(g["match_id"])] = align_game_all_players(
            g, raw_scans, conn=mem, transcripts_by_vid=transcripts
        )
    apply_manual_overrides(clips_by_match)
    propagate_manual_anchors(clips_by_match)
    refine_clips_with_asr(
        games=games,
        clips_by_match=clips_by_match,
        conn=mem,
        asr_mode="voice_first",
        align_only=True,
    )
    refine_clips_with_vlm_fallback(
        games=games,
        clips_by_match=clips_by_match,
        conn=mem,
        vlm_mode="blind_only",
        align_only=True,
    )
    sanitized_cnt = sum(_sanitize_match_clips_monotonicity(clist) for clist in clips_by_match.values())
    apply_manual_overrides(clips_by_match)

    inv_cnt = _count_batting_inversions(clips_by_match, threshold_sec=30)
    all_clips_total = sum(len(v) for v in clips_by_match.values())
    sb_starter_kept = sum(
        1
        for clist in clips_by_match.values()
        for c in clist
        if c.get("clip_type") == "pitching" and c.get("align_method") == "scorebug_half_start"
    )
    out: dict[Key, dict[str, Any]] = {}
    for clist in clips_by_match.values():
        for c in clist:
            if c["player_uid"] == uid:
                out[clip_key(c)] = c
    return out, {
        "total_clips_in_matches": all_clips_total,
        "batting_inversions_gt30s": inv_cnt,
        "sanitized_count": sanitized_cnt,
        "scorebug_half_start_count": sb_starter_kept,
    }


def fmt_ts(sec: Optional[int]) -> str:
    if sec is None:
        return "-"
    sec = int(sec)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def yt(vid: str, sec: int) -> str:
    return f"https://www.youtube.com/watch?v={vid}&t={int(sec)}s"


def build_voice_first_report(
    uid: str,
    rows: list[dict[str, Any]],
    audit_info: dict[str, Any],
) -> str:
    """產出 Before（現版 m1）vs After（Voice-First m4）實證對照報告。"""
    n = len(rows)
    L: list[str] = []
    L.append(f"# {uid} 全參賽場次 Voice-First 三軌辨識實證報告\n")
    L.append(
        f"- **驗證範圍**：`{uid}` 全部參賽 **{len({r['match_id'] for r in rows})} 場**、共 **{n} 筆片段**"
        f"（打席 {sum(r['clip_type']=='batting' for r in rows)}／投球 {sum(r['clip_type']=='pitching' for r in rows)}／守備 {sum(r['clip_type']=='fielding' for r in rows)}）\n"
    )
    L.append("- **Before (`m1`)**：現有正式資料庫 `data/pirates.db` 之舊版三軌結果（唯讀對照，未改動正式庫）。\n")
    L.append("- **After (`m4`)**：新版 `voice_first` 離線重算（混合半局骨架 ＋ 跨無 Scorebug 半局序貫 DP ＋ 放寬語音覆寫 `scorebug_anchor` ＋ 既有 VLM 快取補盲 ＋ 單調性淨化）。\n")

    in_tr_rows = [r for r in rows if r.get("in_transcript")]
    missing_tr_rows = [r for r in rows if not r.get("in_transcript")]
    in_bh = sum(1 for r in in_tr_rows if r["m1"] and r["m1"]["confidence"] == "high")
    in_ah = sum(1 for r in in_tr_rows if r["m4"] and r["m4"]["confidence"] == "high")
    L.append(
        f"- **本地逐字稿覆蓋現況**：{len(in_tr_rows)}/{n} 筆已落在本地 `data/transcripts/` 轉錄視窗內（此子集 high：{in_bh} → {in_ah}）；"
        f"另有 **{len(missing_tr_rows)} 筆（{sum(1 for r in missing_tr_rows if r['clip_type']=='fielding')} 守備 / {sum(1 for r in missing_tr_rows if r['clip_type']=='pitching')} 投球 / {sum(1 for r in missing_tr_rows if r['clip_type']=='batting')} 打席）** 所在半局目前尚未轉錄（標示 `🔇未轉錄`），將於 Colab GPU `large-v3-turbo` 補轉全片後補齊。\n"
    )

    L.append("## 一、整體與分項信心度 Before vs After\n")
    L.append("| 類型 | 總數 | 🟢high (Before → After) | 🟡medium (Before → After) | 🔴low (Before → After) | high 變化 |")
    L.append("|---|---:|---:|---:|---:|---:|")
    for label_t, sub in [("全體合計", rows)] + [
        (TYPE_ZH[ct], [r for r in rows if r["clip_type"] == ct]) for ct in ("batting", "pitching", "fielding")
    ]:
        bh = sum(1 for r in sub if r["m1"] and r["m1"]["confidence"] == "high")
        bm = sum(1 for r in sub if r["m1"] and r["m1"]["confidence"] == "medium")
        bl = sum(1 for r in sub if r["m1"] and r["m1"]["confidence"] == "low")
        ah = sum(1 for r in sub if r["m4"] and r["m4"]["confidence"] == "high")
        am = sum(1 for r in sub if r["m4"] and r["m4"]["confidence"] == "medium")
        al = sum(1 for r in sub if r["m4"] and r["m4"]["confidence"] == "low")
        diff_h = ah - bh
        sign = f"+{diff_h}" if diff_h > 0 else str(diff_h)
        L.append(f"| **{label_t}** | {len(sub)} | {bh} → {ah} | {bm} → {am} | {bl} → {al} | {sign} |")

    # 信心度遷移矩陣
    up_cnt = 0
    same_cnt = 0
    down_cnt = 0
    matrix: dict[tuple[str, str], int] = {}
    for r in rows:
        c1 = r["m1"]["confidence"] if r["m1"] else "none"
        c4 = r["m4"]["confidence"] if r["m4"] else "none"
        matrix[(c1, c4)] = matrix.get((c1, c4), 0) + 1
        r1 = CONF_RANK.get(c1, 0)
        r4 = CONF_RANK.get(c4, 0)
        if r4 > r1:
            up_cnt += 1
        elif r4 < r1:
            down_cnt += 1
        else:
            same_cnt += 1

    L.append("\n## 二、信心度遷移矩陣與 `align_method` 變化\n")
    L.append(f"- **升級**：**{up_cnt}** 筆 ｜ **持平**：**{same_cnt}** 筆 ｜ **降級**：**{down_cnt}** 筆\n")
    L.append("| Before \\ After | 🟢 high | 🟡 medium | 🔴 low |")
    L.append("|---|---:|---:|---:|")
    for bc in ("high", "medium", "low"):
        L.append(
            f"| {CONF_ICON[bc]} | {matrix.get((bc, 'high'), 0)} | {matrix.get((bc, 'medium'), 0)} | {matrix.get((bc, 'low'), 0)} |"
        )

    methods_all = sorted(
        {r["m1"]["align_method"] for r in rows if r["m1"]}
        | {r["m4"]["align_method"] for r in rows if r["m4"]}
    )
    L.append("\n| `align_method` | Before (`m1`) | After (`m4`) | 變化 |")
    L.append("|---|---:|---:|---:|")
    for am in methods_all:
        c_b = sum(1 for r in rows if r["m1"] and r["m1"]["align_method"] == am)
        c_a = sum(1 for r in rows if r["m4"] and r["m4"]["align_method"] == am)
        d = c_a - c_b
        L.append(f"| `{am}` | {c_b} | {c_a} | {('+' + str(d)) if d > 0 else d} |")

    L.append("\n## 三、安全不變量審計（涵蓋 13 場全部海盜球員）\n")
    L.append("| 審計項目 | 結果 |")
    L.append("|---|---:|")
    L.append(f"| 13 場全部片段總數 | {audit_info['total_clips_in_matches']} 筆 |")
    L.append(f"| 打席時序 `>30s` 倒置檢查 | {audit_info['batting_inversions_gt30s']} 筆 |")
    L.append(f"| 單調性淨化觸發次數 | {audit_info['sanitized_count']} 筆 |")
    L.append(f"| 可靠先發開局 `scorebug_half_start` 保留數 | {audit_info['scorebug_half_start_count']} 筆 |")

    # scorebug_anchor -> dual_track 覆寫清單
    sb_overridden = [
        r
        for r in rows
        if r["m1"]
        and r["m4"]
        and r["m1"]["align_method"] in ("scorebug_anchor", "scorebug_bs_reset")
        and r["m4"]["align_method"] == "dual_track"
    ]
    L.append(f"\n## 四、`scorebug_anchor` 被語音直接覆寫明細（共 {len(sb_overridden)} 筆）\n")
    if sb_overridden:
        L.append("| 比賽 | 類型 / 局數 / 事件 | Before (`m1`) | After (`m4` Voice-First) | Δt |")
        L.append("|---|---|---|---|---:|")
        for r in sb_overridden:
            half = "上" if r["half_side"] == "TOP" else "下"
            dt = r["m4"]["start_sec"] - r["m1"]["start_sec"]
            dt_str = f"{dt:+d}s" if r["m4"]["video_id"] == r["m1"]["video_id"] else "跨片"
            L.append(
                f"| {r['date']} {r['away']} vs {r['home']} (`{r['match_id']}`) | "
                f"{TYPE_ZH[r['clip_type']]} {r['inning']}局{half} ({r['label']}) | "
                f"{cell(r['m1'])} | {cell(r['m4'])} | {dt_str} |"
            )
    else:
        L.append("（無 `scorebug_anchor` 遭覆寫片段）\n")

    # 逐片段完整明細
    L.append("\n## 五、全部 13 場 55 筆逐片段明細（附 YouTube 跳轉連結）\n")
    L.append("`Δt (m4-m1)` 為新版 Voice-First 相對現版之位移秒數；🚩 表示 `|Δt| > 30s`。\n")
    cur_match = None
    for r in rows:
        if r["match_id"] != cur_match:
            cur_match = r["match_id"]
            L.append(f"\n### {r['date']}　{r['away']} vs {r['home']}（match_id {cur_match}）\n")
            L.append("| 類型 | 局 | 事件 | Before (`m1`) | After (`m4` Voice-First) | 僅 Scorebug (`m2`) | 僅 ASR (`m3`) | Δt (`m4-m1`) |")
            L.append("|---|---|---|---|---|---|---|---:|")
        half = "上" if r["half_side"] == "TOP" else "下"
        tr_tag = "" if r.get("in_transcript", True) else "<br><sub>🔇未轉錄</sub>"
        if r["m1"] and r["m4"] and r["m1"]["video_id"] == r["m4"]["video_id"]:
            dt = r["m4"]["start_sec"] - r["m1"]["start_sec"]
            dt_txt = f"🚩{dt:+d}s" if abs(dt) > 30 else f"{dt:+d}s"
        else:
            dt_txt = "-"
        L.append(
            f"| {TYPE_ZH[r['clip_type']]} | {r['inning']}局{half} | {r['label']}{tr_tag} | "
            f"{cell(r['m1'])} | {cell(r['m4'])} | {cell(r['m2'])} | {cell(r['m3'])} | {dt_txt} |"
        )
    L.append("")
    return "\n".join(L)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--uid", default="高〇展_2015-10")
    ap.add_argument("--voice-first-report", action="store_true", help="產出 Voice-First Before/After 實證對照報告")
    args = ap.parse_args()
    uid = args.uid

    cur = run_method1_current(uid)
    match_ids = sorted({k[0] for k in cur})
    print(f"[方法1] 目前資料庫片段 {len(cur)} 筆，涵蓋 {len(match_ids)} 場")

    # 解析函式會重寫 match_events / match_lineups，因此改用暫存副本，避免動到正式資料庫
    with tempfile.TemporaryDirectory() as td:
        tmp_db = Path(td) / "pirates_copy.db"
        shutil.copy2(DB_PATH, tmp_db)
        games = fetch_and_parse_matches(db_path=tmp_db, since_date=None, match_ids=match_ids, parse_only=True)
    print(f"  解析本地快取取得 {len(games)} 場")
    vids = {str(v["video_id"]) for g in games for v in g.get("youtube_videos", [])}
    raw_scans = load_raw_scans(vids)
    transcripts = load_transcripts(vids)
    print(f"  Scorebug 快取 {len(raw_scans)}/{len(vids)}；逐字稿 {len(transcripts)}/{len(vids)}")

    m2 = run_method2_scorebug_only(games, raw_scans, mem_copy_of_db(), uid)
    print(f"[方法2 僅 Scorebug] {len(m2)} 筆")
    m3 = run_method3_asr_only(games, raw_scans, transcripts, mem_copy_of_db(), uid)
    print(f"[方法3 僅 ASR] {len(m3)} 筆")
    m4: dict[Key, dict[str, Any]] = {}
    audit_info: dict[str, Any] = {}
    if args.voice_first_report:
        m4, audit_info = run_method4_voice_first(games, raw_scans, transcripts, mem_copy_of_db(), uid)
        print(f"[方法4 Voice-First] {len(m4)} 筆 (全13場倒置={audit_info['batting_inversions_gt30s']})")

    # 比賽資訊
    game_info = {int(g["match_id"]): g for g in games}

    def _in_transcript_win(vid: str, sec: int) -> bool:
        for ws, we in transcripts.get(vid, {}).get("windows", []):
            if int(ws) - 15 <= sec <= int(we) + 15:
                return True
        return False

    rows: list[dict[str, Any]] = []
    for k in sorted(cur, key=lambda k: (game_info[k[0]]["match_date_iso"], k[0], {"batting": 0, "pitching": 1, "fielding": 2}[k[1]], k[2], 0 if k[3] == "TOP" else 1, k[4])):
        base = cur[k]
        g = game_info[k[0]]
        row: dict[str, Any] = {
            "match_id": k[0],
            "date": g["match_date_iso"],
            "away": g["away_team"],
            "home": g["home_team"],
            "clip_type": k[1],
            "inning": k[2],
            "half_side": k[3],
            "event_index": k[4],
            "label": base["label_short"],
            "in_transcript": _in_transcript_win(str(base["video_id"]), int(base["start_sec"])),
        }
        tags: list[tuple[str, dict[Key, dict[str, Any]]]] = [
            ("m1", cur),
            ("m2", m2),
            ("m3", m3),
        ]
        if args.voice_first_report:
            tags.append(("m4", m4))
        for tag, src in tags:
            c = src.get(k)
            if c is None:
                row[tag] = None
            else:
                row[tag] = {
                    "video_id": c["video_id"],
                    "start_sec": int(c["start_sec"]),
                    "align_method": c["align_method"],
                    "confidence": c["confidence"],
                    "url": yt(c["video_id"], int(c["start_sec"])),
                }
        secs = [row[t]["start_sec"] for t in ("m1", "m2", "m3") if row[t] and row[t]["video_id"] == row["m1"]["video_id"]]
        row["spread_sec"] = (max(secs) - min(secs)) if len(secs) >= 2 else None
        row["median_sec"] = int(statistics.median(secs)) if secs else None
        rows.append(row)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    if args.voice_first_report:
        vf_json = OUT_DIR / f"{uid}_voice_first_report.json"
        vf_json.write_text(json.dumps({"audit": audit_info, "rows": rows}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"已輸出 {vf_json}")
        vf_md = OUT_DIR / f"{uid}_voice_first_report.md"
        vf_md.write_text(build_voice_first_report(uid, rows, audit_info), encoding="utf-8")
        print(f"已輸出 {vf_md}")
    else:
        out_json = OUT_DIR / f"{uid}_three_methods.json"
        out_json.write_text(json.dumps(rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"已輸出 {out_json}")
        out_md = OUT_DIR / f"{uid}_three_methods.md"
        out_md.write_text(build_report(uid, rows), encoding="utf-8")
        print(f"已輸出 {out_md}")


CONF_ICON = {"high": "🟢high", "medium": "🟡medium", "low": "🔴low"}
TYPE_ZH = {"batting": "打席", "pitching": "投球", "fielding": "守備"}
METHOD_NAMES = {
    "m1": "方法1 目前（三軌融合）",
    "m2": "方法2 僅 Scorebug",
    "m3": "方法3 僅 ASR 語音",
}


def cell(c: Optional[dict[str, Any]]) -> str:
    if not c:
        return "—（未辨識）"
    return f"[{fmt_ts(c['start_sec'])}]({c['url']})<br>{CONF_ICON[c['confidence']]}<br><sub>{c['align_method']}</sub>"


def pair_gaps(rows: list[dict[str, Any]], a: str, b: str) -> list[int]:
    return [
        abs(r[a]["start_sec"] - r[b]["start_sec"])
        for r in rows
        if r[a] and r[b] and r[a]["video_id"] == r[b]["video_id"]
    ]


def build_report(uid: str, rows: list[dict[str, Any]]) -> str:
    n = len(rows)
    L: list[str] = []
    L.append(f"# {uid} 影片片段：三種辨識方法信心度與 YouTube 連結比較\n")
    L.append(f"- 片段總數：**{n}**（打席 {sum(r['clip_type']=='batting' for r in rows)}／投球 {sum(r['clip_type']=='pitching' for r in rows)}／守備 {sum(r['clip_type']=='fielding' for r in rows)}），橫跨 {len({r['match_id'] for r in rows})} 場\n")
    L.append("- 連結秒數即各方法判定的片段起點（已含前置緩衝），點擊會直接跳到該秒數。\n")
    L.append("## 一、三種辨識方法定義\n")
    L.append("| 代號 | 方法 | 使用資料 | 主要 `align_method` |")
    L.append("|---|---|---|---|")
    L.append("| 方法1 | **目前方法**：三軌融合（Scorebug → ASR 雙軌 DP → VLM 盲區 → 單調性淨化 → 人工覆寫），直接讀 `pirates.db` | 畫面計分板 OCR + 語音逐字稿 + Gemini 九宮格 + OpenCV | `scorebug_*`、`dual_track*`、`vlm_*` |")
    L.append("| 方法2 | **僅 Scorebug 視覺狀態機**（軌道 A 獨立執行） | 本地 Scorebug OCR 時間軸（局數／上下半／出局數／好壞球） | `scorebug_*`、`bracket_interp` |")
    L.append("| 方法3 | **僅 ASR 語音**（軌道 B-0 + B 獨立執行，完全不看計分板） | 本地 faster-whisper 逐字稿：由語音重建半局 → 球員唱名／背號／結果詞全局 DP | `dual_track*`、`asr_half_*` |")
    L.append("\n> [!NOTE]\n> 三個方法的信心度標籤都是各自管線的自評，標準並不完全相同；方法1 融合了另外兩者，因此並非獨立驗證。下方「差距」欄以三個起點秒數的最大差值，作為不需人工看片的一致性指標。\n")

    # 總覽
    L.append("## 二、信心度分布總覽\n")
    L.append("| 方法 | 🟢high | 🟡medium | 🔴low | 未辨識 |")
    L.append("|---|---:|---:|---:|---:|")
    for t in ("m1", "m2", "m3"):
        cnt = {k: sum(1 for r in rows if r[t] and r[t]["confidence"] == k) for k in ("high", "medium", "low")}
        miss = sum(1 for r in rows if not r[t])
        L.append(f"| {METHOD_NAMES[t]} | {cnt['high']} | {cnt['medium']} | {cnt['low']} | {miss} |")

    L.append("\n### 各片段類型的 high 比例\n")
    L.append("| 類型 | 片段數 | 方法1 high | 方法2 high | 方法3 high |")
    L.append("|---|---:|---:|---:|---:|")
    for ct in ("batting", "pitching", "fielding"):
        sub = [r for r in rows if r["clip_type"] == ct]
        hs = [sum(1 for r in sub if r[t] and r[t]["confidence"] == "high") for t in ("m1", "m2", "m3")]
        L.append(f"| {TYPE_ZH[ct]} | {len(sub)} | {hs[0]} | {hs[1]} | {hs[2]} |")

    L.append("\n## 三、方法間起點秒數一致性\n")
    L.append("| 兩兩比較 | 片段數 | 中位數差距 | ≤10 秒 | ≤30 秒 | >60 秒 |")
    L.append("|---|---:|---:|---:|---:|---:|")
    for a, b, name in (("m1", "m2", "方法1 vs 方法2"), ("m1", "m3", "方法1 vs 方法3"), ("m2", "m3", "方法2 vs 方法3")):
        g = pair_gaps(rows, a, b)
        L.append(f"| {name} | {len(g)} | {statistics.median(g):.0f} 秒 | {sum(x<=10 for x in g)} | {sum(x<=30 for x in g)} | {sum(x>60 for x in g)} |")
    three = [r["spread_sec"] for r in rows if r["spread_sec"] is not None]
    agree3 = sum(1 for s in three if s <= 30)
    L.append(f"\n三方法最大差距 ≤30 秒的片段：**{agree3}/{n}**；>60 秒的片段：**{sum(s > 60 for s in three)}/{n}**。\n")

    # 同意度 × 信心度
    both_high = [r for r in rows if all(r[t] and r[t]["confidence"] == "high" for t in ("m1", "m2", "m3"))]
    L.append(f"三方法同時為 high 的片段：**{len(both_high)}** 筆，其中三者差距 ≤30 秒的有 **{sum(1 for r in both_high if (r['spread_sec'] or 0) <= 30)}** 筆。\n")

    # 逐場明細
    L.append("## 四、逐片段明細\n")
    L.append("「差距」＝三個方法起點秒數的最大值減最小值；🚩 表示差距 >60 秒，建議人工看片確認。\n")
    cur_match = None
    for r in rows:
        if r["match_id"] != cur_match:
            cur_match = r["match_id"]
            L.append(f"\n### {r['date']}　{r['away']} vs {r['home']}（match_id {cur_match}）\n")
            L.append("| 類型 | 局 | 事件 | 方法1 目前 | 方法2 僅Scorebug | 方法3 僅ASR | 差距 |")
            L.append("|---|---|---|---|---|---|---:|")
        half = "上" if r["half_side"] == "TOP" else "下"
        sp = r["spread_sec"]
        sp_txt = "-" if sp is None else (f"🚩{sp}s" if sp > 60 else f"{sp}s")
        L.append(
            f"| {TYPE_ZH[r['clip_type']]} | {r['inning']}局{half} | {r['label']} | "
            f"{cell(r['m1'])} | {cell(r['m2'])} | {cell(r['m3'])} | {sp_txt} |"
        )
    L.append("")
    return "\n".join(L)


if __name__ == "__main__":
    main()
