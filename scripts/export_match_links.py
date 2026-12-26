"""從 SQLite 資料庫匯出每場比賽的 YouTube 影片連結、文字記錄超連結與 Gemini 任務提示詞。

遵守台中小海盜數據專案規範 (AGENTS.md)：
- 使用唯讀模式 (mode=ro) 連線 SQLite 資料庫，並開啟 PRAGMA foreign_keys = ON;
- CSV 匯出一律使用 encoding="utf-8-sig"（含 BOM，確保 Excel 開啟不亂碼）
- 所有程式碼註解與輸出訊息一律使用繁體中文
"""

import argparse
import csv
import json
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

# 支援直接執行腳本時能匯入專案根目錄模組
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

DEFAULT_DB_PATH = Path("data/pirates.db")
DEFAULT_CSV_PATH = Path("data/match_video_pbp_links.csv")
DEFAULT_JSON_PATH = Path("data/match_video_pbp_links.json")

CSV_HEADERS = [
    "status",
    "match_date_iso",
    "match_time",
    "league_title",
    "age_group",
    "division",
    "away_team",
    "home_team",
    "score",
    "match_ids",
    "video_count",
    "video_url",
    "video_titles",
    "pbp_url",
    "boxscore_url",
    "gemini_prompt",
]


def get_readonly_connection(db_path: Path | str) -> sqlite3.Connection:
    """以唯讀模式開啟 SQLite 資料庫並啟用外鍵約束。"""
    path = Path(db_path)
    if not path.exists():
        raise FileNotFoundError(
            f"找不到資料庫檔案: {path}（請先執行：python scripts/state_store.py pull --assets db）"
        )

    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.row_factory = sqlite3.Row
    return conn


def _normalize_text(text: Optional[str]) -> str:
    """將文字正規化（統一將臺轉為台並去除前後空白）以利篩選比對。"""
    if not text:
        return ""
    return text.replace("臺", "台").strip()


def build_gemini_prompt(video_urls: list[str], pbp_url: Optional[str]) -> str:
    """依比賽 YT 連結與官網文字記錄超連結組裝 Gemini 任務模式提示詞。"""
    clean_urls = [u.strip() for u in video_urls if u and u.strip()]
    clean_pbp = (pbp_url or "").strip()
    if not clean_urls or not clean_pbp:
        return ""

    yt_part = " ".join(clean_urls)
    return (
        f"調用最新版 skill baseball-pa-highlight-clipper-gemini-vm  "
        f"將此網址 {yt_part} 比賽搭配官網文字紀錄 {clean_pbp}\n"
        f"產出的精華影片和相關檔案 存到我的google drive的指定資料夾中\n"
        f"執行前先檢查 Google Drive 指定資料夾是否已有此場次的精華影片與 manifest，若已存在請直接回報略過、不要重新剪輯"
    )


def load_match_link_records(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """從資料庫讀取並依場次歸併每場比賽的影片連結、文字記錄與組裝後提示詞。"""
    rows = conn.execute(
        """
        SELECT m.id AS match_id,
               m.match_date,
               m.match_date_iso,
               m.match_time,
               m.away_team,
               m.home_team,
               m.away_score,
               m.home_score,
               m.boxscore_url,
               m.pbp_url,
               l.league_id,
               l.league_title,
               l.age_group,
               l.division,
               t.team_name,
               mv.video_id,
               mv.label AS video_label,
               mv.sort_order,
               yv.url AS yt_url,
               yv.title AS yt_title,
               yv.part_label
        FROM matches m
        JOIN leagues l ON m.league_id = l.league_id
        JOIN teams t ON m.team_id = t.team_id
        LEFT JOIN match_videos mv ON mv.match_id = m.id
        LEFT JOIN youtube_videos yv ON yv.video_id = mv.video_id
        ORDER BY m.match_date_iso DESC, m.match_time DESC, m.id ASC, mv.sort_order ASC
        """
    ).fetchall()

    grouped: dict[str, dict[str, Any]] = {}
    for row in rows:
        pbp_url = (row["pbp_url"] or "").strip()
        boxscore_url = (row["boxscore_url"] or "").strip()
        event_key = pbp_url or boxscore_url or f"match:{row['match_id']}"

        entry = grouped.get(event_key)
        if entry is None:
            away_score = row["away_score"]
            home_score = row["home_score"]
            score = (
                f"{away_score}:{home_score}"
                if away_score is not None and home_score is not None
                else ""
            )
            entry = {
                "event_key": event_key,
                "match_ids": set(),
                "team_names": set(),
                "match_date_iso": row["match_date_iso"] or "",
                "match_time": row["match_time"] or "",
                "league_id": row["league_id"],
                "league_title": row["league_title"] or "",
                "age_group": row["age_group"] or "",
                "division": row["division"] or "",
                "away_team": row["away_team"] or "",
                "home_team": row["home_team"] or "",
                "score": score,
                "pbp_url": pbp_url,
                "boxscore_url": boxscore_url,
                "_videos_by_id": {},
            }
            grouped[event_key] = entry

        entry["match_ids"].add(int(row["match_id"]))
        if row["team_name"]:
            entry["team_names"].add(row["team_name"])

        video_id = row["video_id"]
        yt_url = (row["yt_url"] or "").strip()
        if video_id and yt_url and video_id not in entry["_videos_by_id"]:
            sort_order = int(row["sort_order"]) if row["sort_order"] is not None else 0
            entry["_videos_by_id"][video_id] = {
                "video_id": video_id,
                "url": yt_url,
                "title": (row["yt_title"] or "").strip(),
                "label": (row["video_label"] or "比賽影片").strip(),
                "part_label": row["part_label"],
                "sort_order": sort_order,
            }

    records: list[dict[str, Any]] = []
    for entry in grouped.values():
        videos = sorted(
            entry.pop("_videos_by_id").values(),
            key=lambda v: (v["sort_order"], v["video_id"]),
        )
        pbp_url = entry["pbp_url"]
        if not pbp_url:
            status = "missing_pbp"
        elif len(videos) == 0:
            status = "missing_video"
        elif len(videos) == 1:
            status = "ready"
        else:
            status = "multi_video"

        video_urls = [v["url"] for v in videos]
        video_titles = [v["title"] for v in videos if v["title"]]

        record = {
            "event_key": entry["event_key"],
            "match_ids": sorted(entry["match_ids"]),
            "team_names": sorted(entry["team_names"]),
            "status": status,
            "match_date_iso": entry["match_date_iso"],
            "match_time": entry["match_time"],
            "league_id": entry["league_id"],
            "league_title": entry["league_title"],
            "age_group": entry["age_group"],
            "division": entry["division"],
            "away_team": entry["away_team"],
            "home_team": entry["home_team"],
            "score": entry["score"],
            "video_count": len(videos),
            "video_url": " | ".join(video_urls),
            "video_titles": " | ".join(video_titles),
            "videos": videos,
            "pbp_url": pbp_url,
            "boxscore_url": entry["boxscore_url"],
            "gemini_prompt": build_gemini_prompt(video_urls, pbp_url),
        }
        records.append(record)

    records.sort(
        key=lambda r: (r["match_date_iso"], r["match_time"], r["event_key"]),
        reverse=True,
    )
    return records


def filter_records(
    records: list[dict[str, Any]],
    *,
    date: Optional[str] = None,
    time: Optional[str] = None,
    team: Optional[str] = None,
    match_id: Optional[int] = None,
) -> list[dict[str, Any]]:
    """依日期、時間、隊名關鍵字或 match_id 篩選場次。"""
    team_norm = _normalize_text(team)
    filtered: list[dict[str, Any]] = []
    for record in records:
        if date and record["match_date_iso"] != date.strip():
            continue
        if time and record["match_time"] != time.strip():
            continue
        if match_id is not None and match_id not in record["match_ids"]:
            continue
        if team_norm:
            away_norm = _normalize_text(record["away_team"])
            home_norm = _normalize_text(record["home_team"])
            if team_norm not in away_norm and team_norm not in home_norm:
                continue
        filtered.append(record)
    return filtered


def build_summary(records: list[dict[str, Any]]) -> dict[str, int]:
    """統計各狀態場次數量。"""
    counts = Counter(r["status"] for r in records)
    return {
        "total": len(records),
        "ready": counts.get("ready", 0),
        "multi_video": counts.get("multi_video", 0),
        "missing_video": counts.get("missing_video", 0),
        "missing_pbp": counts.get("missing_pbp", 0),
    }


def export_match_links(
    db_path: Path | str = DEFAULT_DB_PATH,
    csv_path: Path | str = DEFAULT_CSV_PATH,
    json_path: Path | str = DEFAULT_JSON_PATH,
) -> dict[str, Any]:
    """唯讀讀取資料庫並匯出 CSV (UTF-8 BOM) 與 JSON 檔案。"""
    conn = get_readonly_connection(db_path)
    try:
        records = load_match_link_records(conn)
    finally:
        conn.close()

    summary = build_summary(records)
    csv_out = Path(csv_path)
    json_out = Path(json_path)
    csv_out.parent.mkdir(parents=True, exist_ok=True)
    json_out.parent.mkdir(parents=True, exist_ok=True)

    with csv_out.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_HEADERS)
        writer.writeheader()
        for r in records:
            writer.writerow(
                {
                    "status": r["status"],
                    "match_date_iso": r["match_date_iso"],
                    "match_time": r["match_time"],
                    "league_title": r["league_title"],
                    "age_group": r["age_group"],
                    "division": r["division"],
                    "away_team": r["away_team"],
                    "home_team": r["home_team"],
                    "score": r["score"],
                    "match_ids": "|".join(str(mid) for mid in r["match_ids"]),
                    "video_count": r["video_count"],
                    "video_url": r["video_url"],
                    "video_titles": r["video_titles"],
                    "pbp_url": r["pbp_url"],
                    "boxscore_url": r["boxscore_url"],
                    "gemini_prompt": r["gemini_prompt"],
                }
            )

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source_db": str(db_path),
        "summary": summary,
        "matches": records,
    }
    json_out.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return payload


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="匯出每場比賽 YouTube 影片連結、文字記錄超連結與 Gemini 任務模式提示詞。"
    )
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH, help="SQLite 資料庫路徑")
    parser.add_argument("--csv", type=Path, default=DEFAULT_CSV_PATH, help="匯出 CSV 路徑")
    parser.add_argument("--json", type=Path, default=DEFAULT_JSON_PATH, help="匯出 JSON 路徑")
    parser.add_argument("--date", type=str, default=None, help="依比賽日期篩選 (YYYY-MM-DD)")
    parser.add_argument("--time", type=str, default=None, help="依比賽時間篩選 (HH:MM)")
    parser.add_argument("--team", type=str, default=None, help="依對戰隊名關鍵字篩選")
    parser.add_argument("--match-id", type=int, default=None, help="依 match_id 篩選")
    parser.add_argument(
        "--only-print-prompt",
        action="store_true",
        help="不匯出檔案，僅印出唯一命中場次的 Gemini 提示詞純文字",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")

    args = _build_arg_parser().parse_args(argv)
    has_filter = any(
        val is not None for val in (args.date, args.time, args.team, args.match_id)
    )

    if args.only_print_prompt:
        conn = get_readonly_connection(args.db)
        try:
            records = load_match_link_records(conn)
        finally:
            conn.close()

        matched = filter_records(
            records,
            date=args.date,
            time=args.time,
            team=args.team,
            match_id=args.match_id,
        )
        if len(matched) != 1:
            print(
                f"錯誤：--only-print-prompt 需恰好命中 1 場比賽，實際命中 {len(matched)} 場。",
                file=sys.stderr,
            )
            return 1
        prompt = matched[0]["gemini_prompt"]
        if not prompt:
            print(
                f"錯誤：命中場次缺少 YT 影片或文字記錄超連結 (status={matched[0]['status']})。",
                file=sys.stderr,
            )
            return 1
        print(prompt)
        return 0

    payload = export_match_links(args.db, args.csv, args.json)
    summary = payload["summary"]
    print(
        f"匯出完成：共 {summary['total']} 場 "
        f"(ready={summary['ready']}, multi_video={summary['multi_video']}, "
        f"missing_video={summary['missing_video']}, missing_pbp={summary['missing_pbp']})"
    )
    print(f"CSV：{args.csv}")
    print(f"JSON：{args.json}")

    if has_filter:
        matched = filter_records(
            payload["matches"],
            date=args.date,
            time=args.time,
            team=args.team,
            match_id=args.match_id,
        )
        print(f"\n符合篩選條件共 {len(matched)} 場：")
        for r in matched:
            print(
                f"- [{r['status']}] {r['match_date_iso']} {r['match_time']} "
                f"{r['away_team']} vs {r['home_team']} ({r['score']}) "
                f"match_ids={r['match_ids']}"
            )
            print(f"  YT：{r['video_url'] or '(無)'}")
            print(f"  PBP：{r['pbp_url'] or '(無)'}")
            if r["gemini_prompt"]:
                print(f"  Prompt：\n{r['gemini_prompt']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
