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
from src.clips_scorebug import DEFAULT_TIMELINE_DIR, LEGACY_POC_SCOREBUG_DIR, align_game_all_players  # noqa: E402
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


def fmt_ts(sec: Optional[int]) -> str:
    if sec is None:
        return "-"
    sec = int(sec)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def yt(vid: str, sec: int) -> str:
    return f"https://www.youtube.com/watch?v={vid}&t={int(sec)}s"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--uid", default="高〇展_2015-10")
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

    # 比賽資訊
    game_info = {int(g["match_id"]): g for g in games}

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
        }
        for tag, src in (("m1", cur), ("m2", m2), ("m3", m3)):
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
