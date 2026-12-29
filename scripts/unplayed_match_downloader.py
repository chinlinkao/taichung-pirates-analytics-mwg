#!/usr/bin/env python3
"""雲端未開賽比賽影片循序下載器 (scripts/unplayed_match_downloader.py)。

獨立於 Meta Muse VM 套件，供 GitHub Actions / Cloud Run / VPS 以純 cookies.txt
＋ bgutil-ytdlp-pot-provider（PO Token）直連下載，並支援遠端 Google Drive
既有清單防重複下載（--existing-video-ids-file）、磁碟空間保護與告警分類摘要。

功能說明：
1. 預設讀取 GitHub `main` 分支 `data/pipeline_state.json` 指標，從 GitHub Releases
   （rolling tag `data-latest`）下載 gzip 壓縮的最新 DB，驗證 gzip 與解壓後 SHA256、
   SQLite 檔頭與必要資料表後原子寫入本機暫存路徑（2026-12-27 Muse patch，
   因 repo 已將 data/pirates.db 卸載至 Releases、舊 raw 網址回 404）；
   亦支援 `--no-sync` / `--db-path` 讀取本機既有資料庫。
2. 以台灣時間（Asia/Taipei, UTC+8）取得「執行當下時間」（支援 `--as-of` 覆寫），
   計算截止時間（預設執行當下 3 小時前，即 `now - 3 小時`），以唯讀模式篩選：
   - 勝負狀態為未開賽（`away_score IS NULL OR home_score IS NULL`）
   - 比賽時間在截止時間以前（`match_datetime <= 執行時間 - 3小時`）
3. 若資料庫中已有未開賽場次尚無 `match_videos` 紀錄（例如剛完賽超過 3 小時但官網尚未更新比分或 DB 尚未同步），
   預設啟用「即時 YouTube 頻道探測與現場配對」：輕量掃描「就是棒」兩官方頻道最新影片列表，
   抓取新候選影片開播時間（快取於 `work/live_yt_cache.json`）並進行多維度加權配對，將命中的 YouTube 影片併入下載佇列。
4. 依 `video_id` 去重並依比賽時間由舊到新排序；下載前遞迴掃描輸出目錄與 Muse 空間指定目錄
   （`--scan-dirs` / `MUSE_EXISTING_VIDEO_DIRS`），若已存在包含該 `video_id` 且驗收通過的 `.mp4` 檔案，則自動略過不再重複下載。
5. 單線程循序呼叫 `yt-dlp` 下載含視訊與音軌之 `.mp4`，於暫存目錄完成並經 `ffprobe` 雙軌驗收後原子寫入目標目錄；
   支援斷點續傳、指數退避重試、Cookie 唯讀隔離，並輸出 `download_manifest.json` 與 UTF-8-SIG `unplayed_matches_report.csv`。
6. DB 同一場比賽綁多支影片（match_videos 多筆）時，依 sort_order 下載全部分段後以 ffmpeg
   合併成一支，檔名用第一支（2026-12-29 使用者核准）；manifest 以 merged_from 記錄來源，
   只有合併檔標 status=downloaded 供 Drive 同步，分段標 merged_segment／pending 不上傳。
   任一分段失敗則不合併、不產出半成品；合併檔已存在時整組略過。頻道掃描與即時探測不合併。
"""

from __future__ import annotations

import argparse
import base64
import binascii
import csv
import gzip
import hashlib
import importlib.util
import json
import os
import random
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Iterable, Optional

# 2026-12-27 Muse patch: DB 已卸載至 GitHub Releases，預設改讀 pipeline_state.json 指標。
DEFAULT_DB_URL = (
    "https://raw.githubusercontent.com/chinlinkao/taichung-pirates-analytics-mwg/main/data/pipeline_state.json"
)
DEFAULT_DB_PATH = Path("work/pirates.db")
DEFAULT_OUTPUT_DIR = Path("downloads/unplayed_matches")
DEFAULT_YT_CACHE_PATH = Path("work/live_yt_cache.json")
# 2026-12-09 Muse patch: 可續傳暫存根目錄。每支影片用固定子目錄
# work/staging/<video_id>/，失敗時保留 .part 片段供下次重試/隔天排程續傳，
# 成功寫入正式目錄後才清掉；不再用每次重試都砍掉的 TemporaryDirectory。
DEFAULT_STAGING_DIR = Path("work/staging")
TAIPEI_TZ = timezone(timedelta(hours=8))
MIN_VALID_VIDEO_BYTES = 1 * 1024 * 1024  # 1 MB
DEFAULT_MAX_HEIGHT = 4320  # 2026-12-08 Muse merge patch: 使用者指定一律抓最高畫質，4320 等同不設上限、由來源影片的最高格式決定
DEFAULT_FRAGMENTS = 4
DEFAULT_SLEEP_SEC = 3.0
DEFAULT_RETRIES = 2
DEFAULT_HOURS_BEFORE = 3.0
DEFAULT_YT_PLAYLIST_LIMIT = 80
# 2026-12-12 Muse patch: 頻道新片掃描（使用者規則：頻道有小海盜新片就抓，不等 DB）。
# 掃描兩官方頻道最近 N 天內標題含「海盜」的比賽影片，未下載者直接併入目標清單，
# 不要求 DB 有對應未開賽場次（DB 同步落後時仍能抓到，例如 2026-12-12 U8 兩場）。
DEFAULT_CHANNEL_SCAN_DAYS = 2  # 2026-12-12 使用者調整：只掃最近 2 天（11/29 等舊比賽已處理過，不需補抓）
# 2026-12-13 patch（使用者 2026-12-13 核准套用）：頻道掃描在窗口內發現、但尚未下載成功的影片
# 釘在 pending 清單，之後即使滑出 2 天窗口仍會重試（上限 14 天），避免格式降級
# 守門跳過 / NAS 未開機連續兩晚就永久漏抓。窗口外從未被發現的舊片不會被釘入。
DEFAULT_CHANNEL_SCAN_PENDING_PATH = Path("work/channel_scan_pending.json")
CHANNEL_SCAN_PENDING_MAX_DAYS = 14
# 2026-12-09 Muse patch: 家裡網路出口（Tailscale + NAS proxy.py + 本機鏈式代理）。
# yt-dlp 只需要一個 --proxy 位址；本機鏈式代理 work/home_chain_proxy.py 負責
# 經 Muse tunnel proxy(3130) 連到 NAS 的 proxy.py，從家裡 IP 出去。
DEFAULT_HOME_PROXY_URL = "http://127.0.0.1:18899"
MIN_MATCH_DURATION_SEC = 180
LIVE_DISCOVERY_REQUEST_INTERVAL_SEC = 1.0
LIVE_MATCH_MIN_SCORE = 75.0
LIVE_MATCH_MIN_GAP = 8.0
REQUIRED_DB_TABLES = ("matches", "match_videos", "youtube_videos")
RETRY_BACKOFF_BASE_SEC = 5
SQLITE_MAGIC_HEADER = b"SQLite format 3\x00"
USER_AGENT = "TaichungPirates-MuseDownloader/1.0 (+https://github.com/chinlinkao/taichung-pirates-analytics-mwg)"
WATCH_REQUEST_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
}
_TIME_PATTERN = re.compile(r"^\s*(\d{1,2}):(\d{2})(?::(\d{2}))?\s*$")

YOUTUBE_CHANNELS: list[tuple[str, str, str]] = [
    (
        "UCPV6fPtF1DjGid4uxduEgYA",
        "@justbestgames6021",
        "https://www.youtube.com/@justbestgames6021",
    ),
    (
        "UCZBmgBnKf1GOFEGq1tMdJcg",
        "@就是棒-臺中桃園高雄",
        "https://www.youtube.com/@%E5%B0%B1%E6%98%AF%E6%A3%92-%E8%87%BA%E4%B8%AD%E6%A1%83%E5%9C%92%E9%AB%98%E9%9B%84",
    ),
]

TEAM_ALIAS_GROUPS: list[tuple[str, ...]] = [
    ("台中小海盜a", "台中小海盜白a"),
    ("台中小海盜b", "台中小海盜白b"),
    ("台中雷爵", "北勢雷爵"),
    ("台中戰狼", "戰狼"),
    ("台中道奇", "台中小道奇"),
    ("健行小牛u12大", "健行小牛"),
    ("台中向上u10", "台中向上"),
    ("台中向上u13", "台中向上"),
    ("台中向上a", "台中向上"),
]

ALIAS_LOOKUP: dict[str, set[str]] = {}
for _group in TEAM_ALIAS_GROUPS:
    _group_set = set(_group)
    for _item in _group:
        ALIAS_LOOKUP[_item] = _group_set


@dataclass
class _LiveMatchEvent:
    """代表一場待配對的真實比賽事件（合併海盜內戰雙視角）。"""

    event_key: str
    boxscore_url: Optional[str]
    league_id: Optional[int]
    league_title: str
    tournament_type: str
    age_group: str
    division: str
    match_date_iso: str
    match_time: str
    match_datetime_iso: str
    away_team: str
    home_team: str
    is_civil_war: bool
    match_ids: list[int] = field(default_factory=list)
    matchups: list[str] = field(default_factory=list)
    unmatched_rows: list[dict[str, Any]] = field(default_factory=list)


def sanitize_secret(text: str, secrets: Iterable[Optional[str]]) -> str:
    """將文字中出現的任何非空機密字串替換為遮罩，避免外洩至日誌或標準輸出。"""
    masked = text
    for secret in secrets:
        if secret:
            masked = masked.replace(secret, "***REDACTED***")
    return masked


class RunLogger:
    """同步輸出至 stdout 與可選日誌檔（寫入前自動遮罩機密）。"""

    def __init__(
        self,
        log_file: Optional[Path] = None,
        secrets: Optional[Iterable[Optional[str]]] = None,
    ) -> None:
        self._secrets = [s for s in (secrets or []) if s]
        self._fp = None
        if log_file is not None:
            log_path = Path(log_file)
            log_path.parent.mkdir(parents=True, exist_ok=True)
            self._fp = open(log_path, "a", encoding="utf-8")

    def log(self, message: str = "") -> None:
        safe_msg = sanitize_secret(str(message), self._secrets)
        print(safe_msg, flush=True)
        if self._fp is not None:
            self._fp.write(safe_msg + "\n")
            self._fp.flush()

    def close(self) -> None:
        if self._fp is not None:
            try:
                self._fp.flush()
            finally:
                self._fp.close()
                self._fp = None


def validate_sqlite_db(db_path: Path) -> None:
    """驗證檔案為合法 SQLite 資料庫且具備所有必要資料表。"""
    path = Path(db_path)
    if not path.is_file():
        raise FileNotFoundError(f"找不到資料庫檔案：{path}")

    with open(path, "rb") as f:
        header = f.read(len(SQLITE_MAGIC_HEADER))
    if header != SQLITE_MAGIC_HEADER:
        raise ValueError(f"檔案非合法 SQLite 3 格式（檔頭不符）：{path}")

    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        conn.execute("PRAGMA foreign_keys = ON;")
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table';"
        ).fetchall()
        existing_tables = {str(r[0]) for r in rows}
    except sqlite3.Error as exc:
        raise ValueError(f"SQLite 資料庫結構檢查失敗：{exc}") from exc
    finally:
        if conn is not None:
            conn.close()

    missing = [tbl for tbl in REQUIRED_DB_TABLES if tbl not in existing_tables]
    if missing:
        raise ValueError(f"資料庫缺少必要資料表：{', '.join(missing)}")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def sync_db_from_github(
    db_url: str,
    dest_path: Path,
    *,
    github_token: Optional[str] = None,
    timeout: int = 60,
) -> Path:
    """從 GitHub 同步最新資料庫，驗證完整性後原子寫入 dest_path。

    db_url 指向 pipeline_state.json 時（2026-12-27 起預設）：讀指標取得
    repository / release_tag / assets.db，從 GitHub Releases 下載 gzip 檔，
    驗證 gzip_sha256 與解壓後 raw_sha256（及 bytes）後才換入。
    db_url 直接指向 .db 檔時維持舊行為（向後相容）。
    """
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest.with_name(f"{dest.name}.downloading")
    gz_path = dest.with_name(f"{dest.name}.downloading.gz")

    headers = {"User-Agent": USER_AGENT}
    token = (github_token or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    secrets = [token] if token else []

    def _download(url: str, out_path: Path) -> None:
        req = urllib.request.Request(url, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            if status and int(status) >= 400:
                raise RuntimeError(f"下載失敗，HTTP 狀態碼：{status}（{url}）")
            with open(out_path, "wb") as out_f:
                shutil.copyfileobj(resp, out_f)

    try:
        if db_url.split("?", 1)[0].rstrip("/").endswith("pipeline_state.json"):
            req = urllib.request.Request(db_url, headers=headers, method="GET")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                state = json.loads(resp.read().decode("utf-8"))
            repository = str(state.get("repository") or "").strip()
            release_tag = str(state.get("release_tag") or "").strip()
            asset = (state.get("assets") or {}).get("db") or {}
            asset_name = str(asset.get("asset_name") or "").strip()
            if not repository or not release_tag or not asset_name:
                raise RuntimeError("pipeline_state.json 缺少 repository/release_tag/assets.db.asset_name")
            asset_url = (
                f"https://github.com/{repository}/releases/download/"
                f"{release_tag}/{asset_name}"
            )
            _download(asset_url, gz_path)
            gzip_sha = str(asset.get("gzip_sha256") or "").strip().lower()
            if gzip_sha and _sha256_file(gz_path) != gzip_sha:
                raise RuntimeError(f"DB gzip SHA256 不符（{asset_name}），拒絕換入")
            gzip_bytes = asset.get("gzip_bytes")
            if isinstance(gzip_bytes, int) and gz_path.stat().st_size != gzip_bytes:
                raise RuntimeError(f"DB gzip 大小不符（{asset_name}），拒絕換入")
            with gzip.open(gz_path, "rb") as gz_f, open(tmp_path, "wb") as out_f:
                shutil.copyfileobj(gz_f, out_f)
            raw_sha = str(asset.get("raw_sha256") or "").strip().lower()
            if raw_sha and _sha256_file(tmp_path) != raw_sha:
                raise RuntimeError("DB 解壓後 SHA256 不符，拒絕換入")
            raw_bytes = asset.get("raw_bytes")
            if isinstance(raw_bytes, int) and tmp_path.stat().st_size != raw_bytes:
                raise RuntimeError("DB 解壓後大小不符，拒絕換入")
        else:
            _download(db_url, tmp_path)

        validate_sqlite_db(tmp_path)
        os.replace(tmp_path, dest)
        return dest
    except Exception as exc:
        tmp_path.unlink(missing_ok=True)
        safe_err = sanitize_secret(str(exc), secrets)
        if isinstance(exc, urllib.error.HTTPError):
            raise RuntimeError(
                f"從 GitHub 同步資料庫失敗（HTTP {exc.code}）：{safe_err}"
            ) from exc
        raise RuntimeError(f"從 GitHub 同步資料庫失敗：{safe_err}") from exc
    finally:
        gz_path.unlink(missing_ok=True)

def open_readonly_db(db_path: Path) -> sqlite3.Connection:
    """以唯讀模式開啟 SQLite 資料庫並啟用外鍵約束。"""
    resolved = Path(db_path).resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"找不到資料庫檔案：{resolved}")
    conn = sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def resolve_taipei_now(as_of: Optional[str] = None) -> datetime:
    """取得台灣時間（UTC+8）執行基準時間，或解析使用者指定之 --as-of 時間。

    支援格式：
    - None / 空白：目前台灣時間
    - ISO-8601：如 '2026-12-08T18:00:00+08:00'、'2026-12-08 18:00'、'2026-12-08 18:00:00'
    - 純日期：'YYYY-MM-DD'（視為該日 00:00:00+08:00）
    """
    if as_of is None or not as_of.strip():
        return datetime.now(TAIPEI_TZ)

    raw = as_of.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        try:
            d = datetime.strptime(raw, "%Y-%m-%d")
        except ValueError as exc:
            raise ValueError(
                f"無效的基準時間格式「{raw}」，請使用 YYYY-MM-DD HH:MM 或 ISO-8601（例如 2026-12-08 18:00）。"
            ) from exc
        return d.replace(tzinfo=TAIPEI_TZ)

    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(
            f"無效的基準時間格式「{raw}」，請使用 YYYY-MM-DD HH:MM 或 ISO-8601（例如 2026-12-08 18:00）。"
        ) from exc

    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=TAIPEI_TZ)
    return parsed.astimezone(TAIPEI_TZ)


def resolve_taipei_today(as_of: Optional[str] = None) -> str:
    """取得台灣時間（UTC+8）基準日期 YYYY-MM-DD。"""
    return resolve_taipei_now(as_of).strftime("%Y-%m-%d")


def compute_cutoff_datetime(
    now_taipei: datetime,
    hours_before: float = DEFAULT_HOURS_BEFORE,
) -> datetime:
    """依執行基準時間與往前偏移小時數計算截止時間。"""
    if hours_before < 0:
        raise ValueError(f"--hours-before 不可小於 0（目前為 {hours_before}）。")
    base = now_taipei.astimezone(TAIPEI_TZ) if now_taipei.tzinfo else now_taipei.replace(tzinfo=TAIPEI_TZ)
    return base - timedelta(hours=float(hours_before))


def parse_match_datetime_taipei(
    match_date_iso: Optional[str],
    match_time: Optional[str],
) -> Optional[datetime]:
    """將資料庫中的 match_date_iso 與 match_time 解析為台灣時區 datetime。

    若 match_time 缺失或無法解析，回傳當日 23:59:59+08:00（保守處理，避免當日未定時間賽事誤判過期）。
    """
    raw_date = (match_date_iso or "").strip()
    if not raw_date:
        return None
    try:
        date_obj = datetime.strptime(raw_date, "%Y-%m-%d")
    except ValueError:
        return None

    raw_time = (match_time or "").strip()
    if raw_time:
        m = _TIME_PATTERN.match(raw_time)
        if m:
            hour = int(m.group(1))
            minute = int(m.group(2))
            second = int(m.group(3) or 0)
            if 0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59:
                return date_obj.replace(
                    hour=hour,
                    minute=minute,
                    second=second,
                    tzinfo=TAIPEI_TZ,
                )

    return date_obj.replace(hour=23, minute=59, second=59, tzinfo=TAIPEI_TZ)


def query_unplayed_matches_before_cutoff(
    db_path: Path,
    cutoff_dt: datetime,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """查詢比賽時間在 cutoff_dt 以前且勝負為未開賽的比賽影片清單與無影片場次清單。

    條件對齊前端 `evaluateMatchResult`：
    - 比賽時間 <= cutoff_dt（預設執行當下 3 小時前，台灣時間 UTC+8）
    - away_score IS NULL OR home_score IS NULL（未開賽）
    """
    cutoff = (
        cutoff_dt.astimezone(TAIPEI_TZ)
        if cutoff_dt.tzinfo
        else cutoff_dt.replace(tzinfo=TAIPEI_TZ)
    )
    conn = open_readonly_db(db_path)
    try:
        has_leagues = (
            conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='leagues';"
            ).fetchone()[0]
            > 0
        )
        has_league_id_col = any(
            str(col["name"]) == "league_id"
            for col in conn.execute("PRAGMA table_info(matches);").fetchall()
        )
        if has_leagues and has_league_id_col:
            league_select = """
                m.league_id AS league_id,
                COALESCE(l.league_title, '') AS league_title,
                COALESCE(l.tournament_type, '') AS tournament_type,
                COALESCE(l.age_group, '') AS age_group,
                COALESCE(l.division, '') AS division,
            """
            league_join = "LEFT JOIN leagues l ON l.league_id = m.league_id"
        else:
            league_select = """
                NULL AS league_id,
                '' AS league_title,
                '' AS tournament_type,
                '' AS age_group,
                '' AS division,
            """
            league_join = ""

        rows = conn.execute(
            f"""
            SELECT
                m.id AS match_id,
                {league_select}
                m.match_date_iso,
                COALESCE(m.match_time, '') AS match_time,
                m.away_team,
                m.home_team,
                COALESCE(m.boxscore_url, '') AS boxscore_url,
                mv.video_id,
                COALESCE(mv.sort_order, 0) AS sort_order,
                COALESCE(yv.url, CASE WHEN mv.video_id IS NOT NULL
                    THEN 'https://www.youtube.com/watch?v=' || mv.video_id
                    ELSE '' END) AS video_url,
                COALESCE(yv.title, '') AS video_title,
                yv.duration_sec AS duration_sec
            FROM matches m
            {league_join}
            LEFT JOIN match_videos mv ON mv.match_id = m.id
            LEFT JOIN youtube_videos yv ON yv.video_id = mv.video_id
            WHERE m.match_date_iso IS NOT NULL
              AND TRIM(m.match_date_iso) != ''
              AND (m.away_score IS NULL OR m.home_score IS NULL)
            ORDER BY m.match_date_iso ASC, m.match_time ASC, m.id ASC, sort_order ASC;
            """
        ).fetchall()

        grouped_videos: dict[str, dict[str, Any]] = {}
        unmatched_by_match_id: dict[int, dict[str, Any]] = {}
        # 2026-12-29 patch: 記錄每場比賽綁定的影片順序，供同場多連結合併分組。
        match_video_order: dict[int, list[tuple[int, str]]] = {}

        for r in rows:
            match_dt = parse_match_datetime_taipei(r["match_date_iso"], r["match_time"])
            if match_dt is None or match_dt > cutoff:
                continue

            match_id = int(r["match_id"])
            match_date_iso = str(r["match_date_iso"]).strip()
            match_time = str(r["match_time"] or "").strip()
            matchup = f"{r['away_team']} vs {r['home_team']}"
            vid = str(r["video_id"]).strip() if r["video_id"] is not None else ""

            if not vid:
                if match_id not in unmatched_by_match_id:
                    unmatched_by_match_id[match_id] = {
                        "match_id": match_id,
                        "league_id": int(r["league_id"]) if r["league_id"] is not None else None,
                        "league_title": str(r["league_title"] or ""),
                        "tournament_type": str(r["tournament_type"] or ""),
                        "age_group": str(r["age_group"] or ""),
                        "division": str(r["division"] or ""),
                        "match_date_iso": match_date_iso,
                        "match_time": match_time,
                        "match_datetime_iso": match_dt.isoformat(),
                        "away_team": str(r["away_team"]),
                        "home_team": str(r["home_team"]),
                        "matchup": matchup,
                        "boxscore_url": str(r["boxscore_url"] or ""),
                        "_dt": match_dt,
                    }
                continue

            sort_order = int(r["sort_order"] or 0)
            order_list = match_video_order.setdefault(match_id, [])
            if vid not in [v for _, v in order_list]:
                order_list.append((sort_order, vid))
            entry = grouped_videos.get(vid)
            if entry is None:
                grouped_videos[vid] = {
                    "video_id": vid,
                    "url": str(r["video_url"]),
                    "title": str(r["video_title"] or ""),
                    "duration_sec": int(r["duration_sec"]) if r["duration_sec"] is not None else None,
                    "match_date_iso": match_date_iso,
                    "match_time": match_time,
                    "match_datetime_iso": match_dt.isoformat(),
                    "source": "db",
                    "_match_ids": [match_id],
                    "_matchups": [matchup],
                    "_min_dt": match_dt,
                    "_min_sort_order": sort_order,
                }
            else:
                if match_id not in entry["_match_ids"]:
                    entry["_match_ids"].append(match_id)
                if matchup not in entry["_matchups"]:
                    entry["_matchups"].append(matchup)
                if match_dt < entry["_min_dt"]:
                    entry["_min_dt"] = match_dt
                    entry["match_date_iso"] = match_date_iso
                    entry["match_time"] = match_time
                    entry["match_datetime_iso"] = match_dt.isoformat()
                if sort_order < entry["_min_sort_order"]:
                    entry["_min_sort_order"] = sort_order

        sorted_video_entries = sorted(
            grouped_videos.values(),
            key=lambda item: (item["_min_dt"], item["_min_sort_order"], item["video_id"]),
        )
        # 同場多支影片的合併分組：merged_from 為依 sort_order 排序的 video_id 清單，
        # 第一支為存續檔名（merge_primary）。一支影片若同時綁多場，取 match_id 最小
        # 且綁多支的那場為合併組；單支場次 merged_from 為空清單、不合併。
        match_groups: dict[int, list[str]] = {
            mid: [v for _, v in sorted(order_list)]
            for mid, order_list in match_video_order.items()
            if len(order_list) > 1
        }
        video_targets: list[dict[str, Any]] = []
        for item in sorted_video_entries:
            vid = item["video_id"]
            group_match_id: Optional[int] = None
            merged_from: list[str] = []
            for mid in sorted(item["_match_ids"]):
                if mid in match_groups and vid in match_groups[mid]:
                    group_match_id = mid
                    merged_from = match_groups[mid]
                    break
            video_targets.append(
                {
                    "video_id": vid,
                    "url": item["url"],
                    "title": item["title"],
                    "duration_sec": item["duration_sec"],
                    "match_date_iso": item["match_date_iso"],
                    "match_time": item["match_time"],
                    "match_datetime_iso": item["match_datetime_iso"],
                    "match_id": group_match_id
                    if group_match_id is not None
                    else (item["_match_ids"][0] if item["_match_ids"] else None),
                    "match_ids_csv": ",".join(str(mid) for mid in item["_match_ids"]),
                    "matchups": ",".join(item["_matchups"]),
                    "source": item["source"],
                    "sort_order": merged_from.index(vid) if merged_from else 0,
                    "merged_from": merged_from,
                    "merge_primary": bool(merged_from) and merged_from[0] == vid,
                }
            )

        sorted_unmatched = sorted(
            unmatched_by_match_id.values(),
            key=lambda item: (item["_dt"], item["match_id"]),
        )
        unmatched_matches: list[dict[str, Any]] = [
            {k: v for k, v in item.items() if not k.startswith("_")}
            for item in sorted_unmatched
        ]
        return video_targets, unmatched_matches
    finally:
        conn.close()


def query_unplayed_past_match_videos(
    db_path: Path,
    today_iso: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """相容舊介面：篩選基準日 00:00:00+08:00 以前（不含當天）之未開賽比賽影片。"""
    cutoff_dt = resolve_taipei_now(today_iso) - timedelta(seconds=1)
    return query_unplayed_matches_before_cutoff(db_path, cutoff_dt)


def load_db_known_videos(db_path: Path) -> tuple[set[str], dict[str, dict[str, Any]]]:
    """從唯讀資料庫讀取已綁定賽程之 video_id 集合及既有 youtube_videos 中繼資料。"""
    conn = open_readonly_db(db_path)
    try:
        bound_rows = conn.execute("SELECT DISTINCT video_id FROM match_videos;").fetchall()
        bound_ids = {str(r[0]).strip() for r in bound_rows if r[0]}

        known_map: dict[str, dict[str, Any]] = {}
        yv_cols = {
            str(col["name"])
            for col in conn.execute("PRAGMA table_info(youtube_videos);").fetchall()
        }
        select_fields = ["video_id", "title", "url", "duration_sec"]
        for opt in ("is_live_content", "broadcast_date_iso", "broadcast_time", "is_match_video"):
            if opt in yv_cols:
                select_fields.append(opt)

        for r in conn.execute(
            f"SELECT {', '.join(select_fields)} FROM youtube_videos;"
        ).fetchall():
            vid = str(r["video_id"]).strip()
            if not vid:
                continue
            d = dict(r)
            known_map[vid] = {
                "video_id": vid,
                "title": str(d.get("title") or ""),
                "url": str(d.get("url") or f"https://www.youtube.com/watch?v={vid}"),
                "duration_sec": int(d["duration_sec"]) if d.get("duration_sec") is not None else None,
                "is_live_content": (
                    bool(d["is_live_content"]) if d.get("is_live_content") is not None else None
                ),
                "broadcast_date_iso": d.get("broadcast_date_iso"),
                "broadcast_time": d.get("broadcast_time"),
                "is_match_video": d.get("is_match_video", 1),
                "is_live_now": False,
            }
        return bound_ids, known_map
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 即時 YouTube 頻道探測與多維度現場配對（自包含，不依賴母專案 src.*）
# ---------------------------------------------------------------------------


def normalize_text(text: str) -> str:
    """正規化全形字元與臺/台異體字。"""
    return unicodedata.normalize("NFKC", text).replace("臺", "台")


def _norm_basic(text: str) -> str:
    return normalize_text(text).strip()


def contains_pirates(title: str) -> bool:
    """判斷影片標題是否包含海盜關鍵字（相容 YouTube 自動翻譯英文 Pirates）。"""
    norm = normalize_text(title)
    return "海盜" in norm or "pirate" in norm.lower()


def extract_part_label(title: str) -> Optional[str]:
    """從影片標題抽取分段標記（如 Part 1 / Part 2）。"""
    norm = normalize_text(title)
    m = re.search(r"(?<![A-Za-z])(?:part|pt\.?)\s*(\d+)(?![A-Za-z0-9])", norm, re.IGNORECASE)
    if m:
        return f"Part {int(m.group(1))}"
    m_p = re.search(r"(?:^|[\s\-_(\[])p(\d+)(?:$|[\s\-_)\]])", norm, re.IGNORECASE)
    if m_p:
        return f"Part {int(m_p.group(1))}"
    if re.search(r"(?:上集|上半場|\(上\))", norm):
        return "Part 1"
    if re.search(r"(?:下集|下半場|\(下\))", norm):
        return "Part 2"
    return None


def is_obvious_non_match_title(title: str) -> bool:
    """檢查標題是否明確屬於 MVP / SVP 訪問、頒獎或花絮短片。"""
    norm = normalize_text(title)
    lower = norm.lower()
    if re.search(r"(?<![a-z])(mvp|svp)\s*[-–:：#]", lower):
        return True
    has_vs = bool(re.search(r"(?:(?<![a-z])vs\.?(?![a-z])|(?<![a-z])v\.s\.?(?![a-z])|對決)", lower))
    if not has_vs and any(
        kw in lower for kw in ("mvp", "svp", "頒獎", "訪問", "花絮", "精華", "採訪")
    ):
        return True
    return False


def classify_match_video(
    title: str,
    duration_sec: Optional[int],
    is_live_content: Optional[bool],
) -> bool:
    """判定是否為正式比賽影片（排除 MVP/SVP 賽後訪問與 <3 分鐘短片）。"""
    if not contains_pirates(title):
        return False
    if is_obvious_non_match_title(title):
        return False
    if duration_sec is not None and duration_sec < MIN_MATCH_DURATION_SEC:
        return False

    lower = normalize_text(title).lower()
    has_vs = bool(re.search(r"(?:(?<![a-z])vs\.?(?![a-z])|(?<![a-z])v\.s\.?(?![a-z])|對決)", lower))
    if has_vs:
        return True
    if is_live_content is True and (duration_sec is None or duration_sec >= MIN_MATCH_DURATION_SEC):
        return True
    return False


def _parse_iso_to_taipei(raw_ts: Optional[str]) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """將 ISO8601 時間字串轉為 (broadcast_start_utc, taipei_date_iso, taipei_time)。"""
    if not raw_ts or not isinstance(raw_ts, str):
        return (None, None, None)

    text = raw_ts.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return (None, text, None)

    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return (None, None, None)

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)

    dt_utc = dt.astimezone(timezone.utc)
    dt_tw = dt.astimezone(TAIPEI_TZ)
    return (
        dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        dt_tw.strftime("%Y-%m-%d"),
        dt_tw.strftime("%H:%M"),
    )


def _extract_json_after_marker(html: str, marker_pattern: str) -> Optional[dict[str, Any]]:
    """在 HTML 中以 JSONDecoder.raw_decode 安全擷取指定標記後的 JSON 物件。"""
    m = re.search(marker_pattern, html)
    if not m:
        return None
    start = m.end()
    while start < len(html) and html[start] in " \t\r\n=":
        start += 1
    if start >= len(html) or html[start] != "{":
        return None
    try:
        decoder = json.JSONDecoder()
        obj, _ = decoder.raw_decode(html, start)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        return None
    return None


def fetch_video_metadata_ytdlp(
    video_id: str,
    *,
    pot_server_url: Optional[str] = None,
) -> dict[str, Any]:
    """當 watch page HTML 解析不到中繼資料時，以 yt-dlp 單支抓取作備援。"""
    import yt_dlp

    url = f"https://www.youtube.com/watch?v={video_id}"
    extractor_args: dict[str, Any] = {"youtube": {"lang": ["zh-TW"]}}
    if pot_server_url:
        extractor_args["youtubepot-bgutilhttp"] = {"base_url": [pot_server_url]}
    opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "ignoreerrors": True,
        # 注意：http_headers 與 lang extractor_args 同時帶會使 yt-dlp 回傳的
        # upload_date/timestamp 變成 None（2026-12-19 實測，U12 G29 等三支
        # 當日新片因此被頻道掃描以「日期不明」略過），故此處不帶 http_headers。
        "extractor_args": extractor_args,
        "js_runtimes": {"node": {}},
        "remote_components": ["ejs:github"],
    }
    # YouTube 對 VM 直連間歇降級，upload_date/timestamp 會偶爾回 None
    # （2026-12-19 實測同一支影片連抓三次有一次缺日期，U12 G29 等三支
    # 當日新片因此被頻道掃描以「日期不明」略過）。家裡出口鏈式代理在
    # 運行時優先走它抓中繼資料（實測日期穩定），否則直連重試至多三次。
    import socket
    from urllib.parse import urlparse

    proxy_url = DEFAULT_HOME_PROXY_URL
    parsed_proxy = urlparse(proxy_url)
    proxy_alive = False
    try:
        with socket.create_connection(
            (parsed_proxy.hostname or "127.0.0.1", parsed_proxy.port or 18899),
            timeout=2,
        ):
            proxy_alive = True
    except OSError:
        proxy_alive = False
    attempts_opts = []
    if proxy_alive:
        attempts_opts.append({**opts, "proxy": proxy_url})
    attempts_opts.extend([opts, opts])
    info: dict[str, Any] = {}
    for attempt, attempt_opts in enumerate(attempts_opts):
        try:
            with yt_dlp.YoutubeDL(attempt_opts) as ydl:
                info = ydl.extract_info(url, download=False) or {}
        except Exception:
            info = {}
        if info.get("upload_date") or info.get("timestamp") or info.get("release_timestamp"):
            break
        if attempt < len(attempts_opts) - 1:
            time.sleep(3)

    ts = info.get("release_timestamp") or info.get("timestamp")
    utc_str: Optional[str] = None
    date_iso: Optional[str] = None
    time_str: Optional[str] = None
    if isinstance(ts, (int, float)) and ts > 0:
        dt_utc = datetime.fromtimestamp(ts, tz=timezone.utc)
        dt_tw = dt_utc.astimezone(TAIPEI_TZ)
        utc_str = dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        date_iso = dt_tw.strftime("%Y-%m-%d")
        time_str = dt_tw.strftime("%H:%M")
    elif info.get("upload_date"):
        ud = str(info["upload_date"])
        if re.fullmatch(r"\d{8}", ud):
            date_iso = f"{ud[:4]}-{ud[4:6]}-{ud[6:8]}"

    dur = info.get("duration")
    duration_sec = int(dur) if isinstance(dur, (int, float)) else None
    is_live = info.get("was_live")
    if is_live is None and info.get("live_status"):
        is_live = info.get("live_status") in ("was_live", "is_live", "post_live")
    is_live_now = bool(info.get("is_live")) or info.get("live_status") == "is_live"

    return {
        "title": info.get("title"),
        "duration_sec": duration_sec,
        "is_live_content": bool(is_live) if is_live is not None else None,
        "is_live_now": is_live_now,
        "broadcast_start_utc": utc_str,
        "broadcast_date_iso": date_iso,
        "broadcast_time": time_str,
    }


def fetch_watch_metadata(
    video_id: str,
    *,
    timeout: int = 20,
) -> dict[str, Any]:
    """抓取單支 YouTube watch page 以取得精確開播時間、片長與是否仍在直播。"""
    url = f"https://www.youtube.com/watch?v={video_id}"
    req = urllib.request.Request(url, headers=WATCH_REQUEST_HEADERS, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        html = resp.read().decode("utf-8", errors="replace")

    pr = _extract_json_after_marker(html, r"var\s+ytInitialPlayerResponse\s*=")
    if pr is None:
        pr = _extract_json_after_marker(html, r"ytInitialPlayerResponse\s*=")

    result: dict[str, Any] = {
        "title": None,
        "duration_sec": None,
        "is_live_content": None,
        "is_live_now": False,
        "broadcast_start_utc": None,
        "broadcast_date_iso": None,
        "broadcast_time": None,
    }
    if not pr:
        return result

    vd = pr.get("videoDetails") or {}
    mf = (pr.get("microformat") or {}).get("playerMicroformatRenderer") or {}
    live_details = mf.get("liveBroadcastDetails") or {}

    if vd.get("title"):
        result["title"] = str(vd["title"]).strip()

    raw_len = vd.get("lengthSeconds") or mf.get("lengthSeconds")
    if raw_len is not None:
        try:
            result["duration_sec"] = int(raw_len)
        except (TypeError, ValueError):
            pass

    if "isLiveContent" in vd:
        result["is_live_content"] = bool(vd["isLiveContent"])
    result["is_live_now"] = bool(vd.get("isLive")) or bool(live_details.get("isLiveNow"))

    for ts_candidate in (
        live_details.get("startTimestamp"),
        mf.get("publishDate"),
        mf.get("uploadDate"),
    ):
        utc_str, date_iso, time_str = _parse_iso_to_taipei(ts_candidate)
        if date_iso:
            result["broadcast_start_utc"] = utc_str
            result["broadcast_date_iso"] = date_iso
            result["broadcast_time"] = time_str
            if time_str is not None:
                break

    return result


def list_channel_pirate_entries(
    channels: Iterable[tuple[str, str, str]] = YOUTUBE_CHANNELS,
    *,
    playlist_limit: int = DEFAULT_YT_PLAYLIST_LIMIT,
    logger: Optional[RunLogger] = None,
) -> list[dict[str, Any]]:
    """使用 yt-dlp 列舉指定頻道 /streams 與 /videos 中標題含「海盜」的候選影片。"""
    if importlib.util.find_spec("yt_dlp") is None:
        if logger:
            logger.log("[WARN] 找不到 yt_dlp 套件，略過即時 YouTube 頻道探測。")
        return []

    import yt_dlp

    discovered: dict[str, dict[str, Any]] = {}
    for channel_id, channel_handle, base_url in channels:
        for tab in ("streams", "videos"):
            tab_url = f"{base_url}/{tab}"
            ydl_opts: dict[str, Any] = {
                "extract_flat": "in_playlist",
                "quiet": True,
                "no_warnings": True,
                "ignoreerrors": True,
                "skip_download": True,
                "playlistend": max(1, int(playlist_limit)),
                "http_headers": WATCH_REQUEST_HEADERS,
                "extractor_args": {"youtube": {"lang": ["zh-TW"]}},
            }
            try:
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    info = ydl.extract_info(tab_url, download=False)
            except Exception as exc:
                if logger:
                    logger.log(f"  [WARN] 列舉頻道 {channel_handle}/{tab} 失敗：{exc}")
                continue

            if not info or "entries" not in info:
                continue

            for entry in info.get("entries") or []:
                if not isinstance(entry, dict):
                    continue
                vid = str(entry.get("id") or "").strip()
                title = str(entry.get("title") or "").strip()
                if not vid or not title or not contains_pirates(title):
                    continue
                if is_obvious_non_match_title(title):
                    continue

                raw_dur = entry.get("duration")
                dur_sec = int(raw_dur) if isinstance(raw_dur, (int, float)) else None
                if dur_sec is not None and dur_sec < MIN_MATCH_DURATION_SEC:
                    continue

                if vid not in discovered:
                    discovered[vid] = {
                        "video_id": vid,
                        "channel_id": channel_id,
                        "channel_handle": channel_handle,
                        "source_tab": tab,
                        "title": title,
                        "url": f"https://www.youtube.com/watch?v={vid}",
                        "duration_sec": dur_sec,
                    }
    return list(discovered.values())


def normalize_team_name(name: str) -> str:
    """將隊名統一轉換為可跨格式比對的正規化字串。"""
    s = _norm_basic(name).lower()
    s = re.sub(r"[\s()（）\-_・·]+", "", s)
    return s


def strip_team_suffix(norm_name: str) -> str:
    """移除常見分隊尾綴以比對基底校隊名。"""
    s = re.sub(r"(?:major|minor|u\d+[大中小]?|[abjm紅藍灰黃白黑])$", "", norm_name)
    return s or norm_name


def extract_pirate_color(norm_name: str) -> Optional[str]:
    """抽取海盜隊之白/黑顏色標記。"""
    if "海盜" not in norm_name:
        return None
    if "白" in norm_name:
        return "白"
    if "黑" in norm_name:
        return "黑"
    return None


def extract_pirate_subtag(norm_name: str) -> Optional[str]:
    """抽取海盜隊之 A/B 組別標記。"""
    if "海盜" not in norm_name:
        return None
    if norm_name.endswith("a"):
        return "a"
    if norm_name.endswith("b"):
        return "b"
    return None


def parse_video_title(title: str) -> dict[str, Any]:
    """從 YouTube 標題解析層級、組別、賽事型態與對戰雙隊。"""
    norm = _norm_basic(title)
    bracket_chunks = re.findall(r"[【\[]([^】\]]+)[】\]]", norm)
    bracket_text = " ".join(bracket_chunks)
    full_upper = norm.upper()

    age_group: Optional[str] = None
    m_age = re.search(r"(?<![A-Z])U(8|10|12|15)(?![A-Z0-9])", full_upper)
    if m_age:
        age_group = f"U{m_age.group(1)}"

    division: Optional[str] = None
    if "大聯盟" in norm:
        division = "大聯盟"
    elif "小聯盟" in norm:
        division = "小聯盟"

    tournament_type: Optional[str] = None
    if "台灣大賽" in norm or "臺灣大賽" in title:
        tournament_type = "台灣大賽"
    elif any(k in norm for k in ("季後賽", "冠軍戰", "季軍戰", "四強", "八強", "決賽", "準決賽")):
        tournament_type = "季後賽"

    body = re.sub(r"[【\[][^】\]]+[】\]]", " ", norm)
    body = re.sub(
        r"(?:四強賽|八強賽|冠軍戰|季軍戰|準決賽|決賽|循環賽[A-Za-z0-9]*組?|[A-Za-z]組)",
        " ",
        body,
    )
    body = re.sub(r"(?<![A-Za-z])G\d+(?![A-Za-z0-9])", " ", body, flags=re.IGNORECASE)
    body = re.sub(
        r"(?<![A-Za-z])(?:part|pt\.?)\s*\d+.*$",
        "",
        body,
        flags=re.IGNORECASE,
    )
    body = re.sub(r"(?:上集|下集|上半場|下半場|\(上\)|\(下\)|重播|精華).*$", "", body)

    parts = re.split(
        r"\s*(?:(?<![A-Za-z])v\.?s\.?(?![A-Za-z])|對決)\s*",
        body,
        maxsplit=1,
        flags=re.IGNORECASE,
    )
    team_a: Optional[str] = None
    team_b: Optional[str] = None
    if len(parts) == 2:
        team_a = parts[0].strip(" -–—:：|,，。")
        team_b = parts[1].strip(" -–—:：|,，。")
        team_b = re.split(r"\s+(?:\d{4}[/-]\d{1,2}[/-]\d{1,2}|#\S+)", team_b)[0].strip()

    return {
        "bracket_text": bracket_text,
        "age_group": age_group,
        "division": division,
        "tournament_type": tournament_type,
        "team_a": team_a or None,
        "team_b": team_b or None,
    }


def _parse_hhmm_minutes(time_str: Optional[str]) -> Optional[int]:
    if not time_str:
        return None
    m = re.match(r"^\s*(\d{1,2}):(\d{2})", time_str)
    if not m:
        return None
    return int(m.group(1)) * 60 + int(m.group(2))


def _teams_match_score(vid_team: str, db_team: str) -> tuple[int, bool]:
    """比對單一對手隊名相似度，回傳 (分數 0..30, 是否判定相容)。"""
    nv = normalize_team_name(vid_team)
    nd = normalize_team_name(db_team)
    if not nv or not nd:
        return (0, False)
    if nv == nd:
        return (30, True)

    if nd in ALIAS_LOOKUP.get(nv, set()):
        return (26, True)

    if len(nv) >= 2 and len(nd) >= 2 and (nv in nd or nd in nv):
        return (24, True)

    sv = strip_team_suffix(nv)
    sd = strip_team_suffix(nd)
    if sv == sd or sd in ALIAS_LOOKUP.get(sv, set()):
        return (21, True)

    ratio = SequenceMatcher(None, nv, nd).ratio()
    if ratio >= 0.72:
        return (round(20 * ratio), True)

    return (0, False)


def _pirate_side_score(vid_pirate: str, db_pirate: str) -> tuple[int, bool]:
    """比對海盜隊自身名稱與顏色/分組，回傳 (分數 0..15, 是否相容)。"""
    nv = normalize_team_name(vid_pirate)
    nd = normalize_team_name(db_pirate)
    if nv == nd or nd in ALIAS_LOOKUP.get(nv, set()):
        return (15, True)

    cv = extract_pirate_color(nv)
    cd = extract_pirate_color(nd)
    if cv and cd and cv != cd:
        return (0, False)

    sv = extract_pirate_subtag(nv)
    sd = extract_pirate_subtag(nd)
    if sv and sd and sv != sd:
        return (0, False)

    if ("major" in nv or nv.endswith("a")) and cd == "黑":
        return (0, False)
    if ("major" in nd or nd.endswith("a")) and cv == "黑":
        return (0, False)

    if ("小海盜" in nv and "小海盜" not in nd) or ("小海盜" not in nv and "小海盜" in nd):
        if cv != cd or cv is None:
            return (6, True)

    return (10, True)


def score_video_against_event(
    video: dict[str, Any],
    parsed: dict[str, Any],
    event: _LiveMatchEvent,
) -> Optional[tuple[float, str]]:
    """計算單支候選影片對單場未開賽事件的多維度配對分數；不相容則回傳 None。"""
    v_date_str = video.get("broadcast_date_iso")
    m_date_str = event.match_date_iso
    if not v_date_str or not m_date_str:
        return None

    try:
        date_diff = (date.fromisoformat(v_date_str) - date.fromisoformat(m_date_str)).days
    except ValueError:
        return None

    if abs(date_diff) > 1:
        return None

    v_age = parsed.get("age_group")
    if v_age and event.age_group and v_age != event.age_group:
        return None

    team_a = parsed.get("team_a")
    team_b = parsed.get("team_b")
    if not team_a or not team_b:
        return None

    a_has_p = "海盜" in _norm_basic(team_a)
    b_has_p = "海盜" in _norm_basic(team_b)
    if not a_has_p and not b_has_p:
        return None

    vid_is_civil = a_has_p and b_has_p
    if vid_is_civil != event.is_civil_war:
        return None

    score = 0.0
    reasons: list[str] = []

    if date_diff == 0:
        score += 40
        reasons.append("同日")
    else:
        score += 20
        reasons.append(f"日差{date_diff:+d}")

    if v_age and v_age == event.age_group:
        score += 15
        reasons.append(v_age)

    v_tourney = parsed.get("tournament_type")
    if v_tourney == "台灣大賽":
        if event.tournament_type == "台灣大賽":
            score += 10
            reasons.append("台灣大賽")
        else:
            score -= 15
    elif v_tourney == "季後賽":
        if event.tournament_type in ("季後賽", "台灣大賽"):
            score += 5
            reasons.append("季後賽")

    v_div = parsed.get("division")
    if v_div and event.division in ("大聯盟", "小聯盟"):
        if v_div == event.division:
            score += 5
            reasons.append(v_div)
        else:
            score -= 15

    if vid_is_civil:
        _, ok1 = _pirate_side_score(team_a, event.away_team)
        _, ok2 = _pirate_side_score(team_b, event.home_team)
        _, ok1_rev = _pirate_side_score(team_a, event.home_team)
        _, ok2_rev = _pirate_side_score(team_b, event.away_team)
        if ok1 and ok2:
            score += 45
            reasons.append("內戰雙隊吻合")
        elif ok1_rev and ok2_rev:
            score += 40
            reasons.append("內戰雙隊吻合(主客互調)")
        else:
            return None
    else:
        vid_pirate = team_a if a_has_p else team_b
        vid_opp = team_b if a_has_p else team_a

        event_away_has_p = "海盜" in _norm_basic(event.away_team)
        if event_away_has_p:
            db_pirate, db_opp = event.away_team, event.home_team
            same_order = a_has_p
        else:
            db_pirate, db_opp = event.home_team, event.away_team
            same_order = b_has_p

        opp_pts, opp_ok = _teams_match_score(vid_opp, db_opp)
        if not opp_ok:
            return None
        if abs(date_diff) == 1 and opp_pts < 21:
            return None

        pirate_pts, pirate_ok = _pirate_side_score(vid_pirate, db_pirate)
        if not pirate_ok:
            return None

        order_bonus = 5 if same_order else 0
        score += opp_pts + pirate_pts + order_bonus
        reasons.append(f"對手:{opp_pts}+海盜:{pirate_pts}")

    v_min = _parse_hhmm_minutes(video.get("broadcast_time"))
    m_min = _parse_hhmm_minutes(event.match_time)
    if v_min is not None and m_min is not None:
        diff_min = abs(v_min - m_min)
        if diff_min <= 45:
            score += 12
            reasons.append(f"時間差{diff_min}m")
        elif diff_min <= 105:
            score += 5
            reasons.append(f"時間差{diff_min}m")
        elif diff_min > 180:
            score -= 5

    return (round(max(0.0, score), 1), " / ".join(reasons))


def load_live_yt_cache(cache_path: Path) -> dict[str, dict[str, Any]]:
    """讀取即時探測影片中繼資料本地快取。"""
    p = Path(cache_path)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    videos = data.get("videos") if isinstance(data, dict) else None
    return videos if isinstance(videos, dict) else {}


def save_live_yt_cache(cache_path: Path, videos: dict[str, dict[str, Any]]) -> None:
    """以原子寫入保存即時探測影片中繼資料快取。"""
    p = Path(cache_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.tmp")
    payload = {
        "updated_at_taipei": datetime.now(TAIPEI_TZ).isoformat(),
        "videos": videos,
    }
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, p)


def load_channel_scan_pending(path: Path) -> dict[str, dict[str, Any]]:
    p = Path(path)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    videos = data.get("videos") if isinstance(data, dict) else None
    return videos if isinstance(videos, dict) else {}


def save_channel_scan_pending(path: Path, videos: dict[str, dict[str, Any]]) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.tmp")
    payload = {"updated_at_taipei": datetime.now(TAIPEI_TZ).isoformat(), "videos": videos}
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, p)


def _group_unmatched_events(unmatched_matches: list[dict[str, Any]]) -> list[_LiveMatchEvent]:
    """將未配對的未開賽場次依真實比賽合併（海盜內戰雙筆紀錄合併為同一 Event）。"""
    events_by_key: dict[str, _LiveMatchEvent] = {}
    for um in unmatched_matches:
        box_url = (um.get("boxscore_url") or "").strip() or None
        if box_url:
            event_key = box_url
        else:
            event_key = (
                f"{um.get('league_id') or ''}|{um.get('match_date_iso') or ''}|"
                f"{um.get('match_time') or ''}|{um.get('away_team') or ''}|{um.get('home_team') or ''}"
            )
        ev = events_by_key.get(event_key)
        if ev is None:
            away_t = str(um.get("away_team") or "")
            home_t = str(um.get("home_team") or "")
            ev = _LiveMatchEvent(
                event_key=event_key,
                boxscore_url=box_url,
                league_id=um.get("league_id"),
                league_title=str(um.get("league_title") or ""),
                tournament_type=str(um.get("tournament_type") or ""),
                age_group=str(um.get("age_group") or ""),
                division=str(um.get("division") or ""),
                match_date_iso=str(um.get("match_date_iso") or ""),
                match_time=str(um.get("match_time") or ""),
                match_datetime_iso=str(um.get("match_datetime_iso") or ""),
                away_team=away_t,
                home_team=home_t,
                is_civil_war=("海盜" in _norm_basic(away_t) and "海盜" in _norm_basic(home_t)),
            )
            events_by_key[event_key] = ev
        mid = int(um["match_id"])
        if mid not in ev.match_ids:
            ev.match_ids.append(mid)
        matchup = str(um.get("matchup") or f"{ev.away_team} vs {ev.home_team}")
        if matchup not in ev.matchups:
            ev.matchups.append(matchup)
        ev.unmatched_rows.append(um)
    return list(events_by_key.values())


def discover_live_youtube_for_unmatched(
    db_path: Path,
    unmatched_matches: list[dict[str, Any]],
    *,
    yt_cache_path: Path = DEFAULT_YT_CACHE_PATH,
    playlist_limit: int = DEFAULT_YT_PLAYLIST_LIMIT,
    channels: Iterable[tuple[str, str, str]] = YOUTUBE_CHANNELS,
    logger: Optional[RunLogger] = None,
    pot_server_url: Optional[str] = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """對尚未綁定影片之未開賽場次，即時探測兩官方頻道並執行多維度現場配對。"""
    if not unmatched_matches:
        return [], []

    events = _group_unmatched_events(unmatched_matches)
    target_dates: list[date] = []
    for ev in events:
        try:
            target_dates.append(date.fromisoformat(ev.match_date_iso))
        except ValueError:
            continue
    if not target_dates:
        return [], unmatched_matches

    min_target_date = min(target_dates) - timedelta(days=1)
    max_target_date = max(target_dates) + timedelta(days=1)

    if logger:
        logger.log(
            f"[*] 啟動即時 YouTube 頻道探測：針對 {len(events)} 場未開賽無影片場次"
            f"（目標日期範圍 {min_target_date} ~ {max_target_date}）..."
        )

    bound_ids, db_known_videos = load_db_known_videos(db_path)
    live_cache = load_live_yt_cache(yt_cache_path)

    entries = list_channel_pirate_entries(
        channels=channels,
        playlist_limit=playlist_limit,
        logger=logger,
    )
    if not entries:
        if logger:
            logger.log("  [INFO] 未取得任何頻道候選影片，保留原未配對清單。")
        return [], unmatched_matches

    candidate_videos: list[dict[str, Any]] = []
    cache_dirty = False
    fetched_count = 0

    for entry in entries:
        vid = entry["video_id"]
        if vid in bound_ids:
            continue
        if is_obvious_non_match_title(entry["title"]):
            continue
        if entry.get("duration_sec") is not None and int(entry["duration_sec"]) < MIN_MATCH_DURATION_SEC:
            continue

        db_meta = db_known_videos.get(vid)
        if db_meta is not None and not db_meta.get("broadcast_date_iso"):
            # 2026-12-08 Muse merge patch: DB 已知影片若缺少開播日期，原邏輯直接
            # 合併 db_meta，導致 score_video_against_event 因 broadcast_date_iso
            # 為空而一律回傳 None、永遠配不到（實測 2026-12-06 三支直播皆中招）。
            # 改為先用即時快取補日期；快取也沒有時，落入下方 watch page 抓取流程。
            cached_meta = live_cache.get(vid)
            if cached_meta and cached_meta.get("broadcast_date_iso"):
                db_meta = {**db_meta, **cached_meta}
            else:
                db_meta = None
        if db_meta is not None:
            if db_meta.get("is_match_video") == 0:
                continue
            b_date_str = db_meta.get("broadcast_date_iso")
            if b_date_str:
                try:
                    b_date = date.fromisoformat(str(b_date_str))
                    if b_date < min_target_date or b_date > max_target_date:
                        continue
                except ValueError:
                    pass
            merged = {**entry, **db_meta}
        else:
            cached = live_cache.get(vid)
            need_fetch = (
                cached is None
                or not cached.get("broadcast_date_iso")
                or bool(cached.get("is_live_now"))
            )
            if not need_fetch and cached is not None:
                merged = {**entry, **cached}
            else:
                if fetched_count > 0 and LIVE_DISCOVERY_REQUEST_INTERVAL_SEC > 0:
                    time.sleep(LIVE_DISCOVERY_REQUEST_INTERVAL_SEC)
                fetched_count += 1
                meta: dict[str, Any] = {}
                try:
                    meta = fetch_watch_metadata(vid)
                except Exception as exc:
                    if logger:
                        logger.log(f"  [WARN] 抓取 {vid} watch page 失敗 ({exc})，嘗試 yt-dlp 備援...")
                if not meta.get("broadcast_date_iso"):
                    try:
                        meta_fb = fetch_video_metadata_ytdlp(vid, pot_server_url=pot_server_url)
                        for k, val in meta_fb.items():
                            if meta.get(k) is None and val is not None:
                                meta[k] = val
                        if meta_fb.get("is_live_now"):
                            meta["is_live_now"] = True
                    except Exception as exc:
                        if logger:
                            logger.log(f"  [WARN] yt-dlp 取得 {vid} 中繼資料失敗 ({exc})")

                merged = {
                    **entry,
                    "title": meta.get("title") or entry["title"],
                    "duration_sec": (
                        meta.get("duration_sec")
                        if meta.get("duration_sec") is not None
                        else entry.get("duration_sec")
                    ),
                    "is_live_content": meta.get("is_live_content"),
                    "is_live_now": bool(meta.get("is_live_now")),
                    "broadcast_start_utc": meta.get("broadcast_start_utc"),
                    "broadcast_date_iso": meta.get("broadcast_date_iso"),
                    "broadcast_time": meta.get("broadcast_time"),
                }
                live_cache[vid] = merged
                cache_dirty = True

        if merged.get("is_live_now"):
            continue

        if not classify_match_video(
            merged["title"],
            merged.get("duration_sec"),
            merged.get("is_live_content"),
        ):
            continue

        b_date_str = merged.get("broadcast_date_iso")
        if b_date_str:
            try:
                b_date = date.fromisoformat(str(b_date_str))
                if b_date < min_target_date or b_date > max_target_date:
                    continue
            except ValueError:
                pass

        candidate_videos.append(merged)

    if cache_dirty:
        try:
            save_live_yt_cache(yt_cache_path, live_cache)
        except OSError as exc:
            if logger:
                logger.log(f"  [WARN] 寫入即時探測快取失敗 ({exc})")

    discovered_targets: list[dict[str, Any]] = []
    matched_event_keys: set[str] = set()
    seen_vids: set[str] = set()

    for v in candidate_videos:
        vid = v["video_id"]
        if vid in seen_vids:
            continue
        parsed = parse_video_title(v["title"])
        scored: list[tuple[float, _LiveMatchEvent, str]] = []
        for ev in events:
            res = score_video_against_event(v, parsed, ev)
            if res is not None:
                scored.append((res[0], ev, res[1]))

        if not scored:
            continue

        scored.sort(key=lambda item: item[0], reverse=True)
        top_score, top_ev, top_reason = scored[0]
        second_score = scored[1][0] if len(scored) > 1 else -1.0

        if top_score >= LIVE_MATCH_MIN_SCORE and (
            len(scored) == 1 or (top_score - second_score) >= LIVE_MATCH_MIN_GAP
        ):
            seen_vids.add(vid)
            matched_event_keys.add(top_ev.event_key)
            conf = min(100.0, top_score)
            if logger:
                logger.log(
                    f"  [+] 即時配對成功 ({conf:.0f}分 | {top_reason})："
                    f"{top_ev.match_date_iso} {top_ev.match_time} | "
                    f"{','.join(top_ev.matchups)} -> {vid} ({v['title']})"
                )
            discovered_targets.append(
                {
                    "video_id": vid,
                    "url": v["url"],
                    "title": v["title"],
                    "duration_sec": v.get("duration_sec"),
                    "match_date_iso": top_ev.match_date_iso,
                    "match_time": top_ev.match_time,
                    "match_datetime_iso": top_ev.match_datetime_iso,
                    "match_ids_csv": ",".join(str(mid) for mid in top_ev.match_ids),
                    "matchups": ",".join(top_ev.matchups),
                    "source": "live_youtube_discovery",
                    "match_confidence": conf,
                    "match_reason": top_reason,
                }
            )

    remaining_unmatched: list[dict[str, Any]] = []
    for ev in events:
        if ev.event_key not in matched_event_keys:
            remaining_unmatched.extend(ev.unmatched_rows)

    return discovered_targets, remaining_unmatched


def scan_channel_new_pirate_videos(
    *,
    exclude_video_ids: set[str],
    output_dir: Path,
    scan_dirs: Iterable[Path] = (),
    today: date,
    scan_days: int = DEFAULT_CHANNEL_SCAN_DAYS,
    yt_cache_path: Path = DEFAULT_YT_CACHE_PATH,
    playlist_limit: int = DEFAULT_YT_PLAYLIST_LIMIT,
    channels: Iterable[tuple[str, str, str]] = YOUTUBE_CHANNELS,
    logger: Optional[RunLogger] = None,
    pending_path: Path = DEFAULT_CHANNEL_SCAN_PENDING_PATH,
    remote_existing_video_ids: Optional[set[str]] = None,
    pot_server_url: Optional[str] = None,
) -> list[dict[str, Any]]:
    """頻道新片掃描：兩官方頻道最近 scan_days 天內的小海盜比賽影片，未下載者直接列入目標。

    與即時探測不同：不要求 DB 有未開賽場次可配對。判準為標題含「海盜」、
    非明顯非比賽標題、片長達門檻、開播/上傳日期在 [today-scan_days, today]、
    未在直播中、且本機尚無有效檔案。日期不明者不列入（避免誤抓舊片）。
    """
    min_date = today - timedelta(days=max(0, int(scan_days)))
    if logger:
        logger.log(
            f"[*] 啟動頻道新片掃描：兩官方頻道 {min_date} ~ {today} 的小海盜比賽影片"
            "（不等 DB，未下載者直接列入目標）..."
        )
    entries = list_channel_pirate_entries(
        channels=channels, playlist_limit=playlist_limit, logger=logger
    )
    pending = load_channel_scan_pending(pending_path)
    pending_dirty = False
    # 過期釘選（首次發現超過上限天數）移除，避免無限重試
    for vid in list(pending):
        try:
            first_seen = date.fromisoformat(str(pending[vid].get("first_seen_iso")))
        except (ValueError, AttributeError):
            first_seen = None
        if first_seen is None or (today - first_seen).days > CHANNEL_SCAN_PENDING_MAX_DAYS:
            del pending[vid]
            pending_dirty = True
    listed_ids = {e["video_id"] for e in entries}
    for vid, rec in pending.items():
        if vid not in listed_ids:
            entries.append({
                "video_id": vid,
                "url": rec.get("url") or f"https://www.youtube.com/watch?v={vid}",
                "title": rec.get("title") or "",
                "duration_sec": rec.get("duration_sec"),
            })
    if not entries:
        if pending_dirty:
            save_channel_scan_pending(pending_path, pending)
        if logger:
            logger.log("  [INFO] 頻道掃描未取得任何候選影片。")
        return []

    live_cache = load_live_yt_cache(yt_cache_path)
    cache_dirty = False
    fetched_count = 0
    targets: list[dict[str, Any]] = []

    for entry in entries:
        vid = entry["video_id"]
        if vid in exclude_video_ids:
            continue
        if is_obvious_non_match_title(entry["title"]):
            continue
        if entry.get("duration_sec") is not None and int(entry["duration_sec"]) < MIN_MATCH_DURATION_SEC:
            continue
        # 遠端（Google Drive）已存在之影片直接略過並移出 pending，防止乾淨 Runner 重覆追抓
        if remote_existing_video_ids and vid in remote_existing_video_ids:
            if vid in pending:
                del pending[vid]
                pending_dirty = True
            continue
        # 本機已有有效檔案（任一日期前綴）就不再列入
        already = None
        for d in [output_dir, *scan_dirs]:
            for cand in Path(d).glob(f"*_{vid}.mp4"):
                try:
                    if cand.stat().st_size > MIN_VALID_VIDEO_BYTES:
                        already = cand
                        break
                except OSError:
                    continue
            if already is not None:
                break
        if already is not None:
            if vid in pending:
                del pending[vid]
                pending_dirty = True
            continue

        cached = live_cache.get(vid)
        need_fetch = (
            cached is None
            or not cached.get("broadcast_date_iso")
            or bool(cached.get("is_live_now"))
        )
        if not need_fetch and cached is not None:
            merged = {**entry, **cached}
        else:
            if fetched_count > 0 and LIVE_DISCOVERY_REQUEST_INTERVAL_SEC > 0:
                time.sleep(LIVE_DISCOVERY_REQUEST_INTERVAL_SEC)
            fetched_count += 1
            meta: dict[str, Any] = {}
            try:
                meta = fetch_watch_metadata(vid)
            except Exception as exc:
                if logger:
                    logger.log(f"  [WARN] 頻道掃描抓取 {vid} watch page 失敗 ({exc})，嘗試 yt-dlp 備援...")
            if not meta.get("broadcast_date_iso"):
                try:
                    meta_fb = fetch_video_metadata_ytdlp(vid, pot_server_url=pot_server_url)
                    for k, val in meta_fb.items():
                        if meta.get(k) is None and val is not None:
                            meta[k] = val
                    if meta_fb.get("is_live_now"):
                        meta["is_live_now"] = True
                except Exception as exc:
                    if logger:
                        logger.log(f"  [WARN] 頻道掃描 yt-dlp 取得 {vid} 中繼資料失敗 ({exc})")
            merged = {
                **entry,
                "title": meta.get("title") or entry["title"],
                "duration_sec": (
                    meta.get("duration_sec")
                    if meta.get("duration_sec") is not None
                    else entry.get("duration_sec")
                ),
                "is_live_content": meta.get("is_live_content"),
                "is_live_now": bool(meta.get("is_live_now")),
                "broadcast_start_utc": meta.get("broadcast_start_utc"),
                "broadcast_date_iso": meta.get("broadcast_date_iso"),
                "broadcast_time": meta.get("broadcast_time"),
            }
            live_cache[vid] = merged
            cache_dirty = True

        if merged.get("is_live_now"):
            continue
        if not classify_match_video(
            merged["title"], merged.get("duration_sec"), merged.get("is_live_content")
        ):
            continue
        b_date_str = merged.get("broadcast_date_iso")
        if not b_date_str:
            if logger:
                logger.log(f"  [INFO] 頻道掃描略過日期不明影片 {vid}（{merged['title']}）")
            continue
        try:
            b_date = date.fromisoformat(str(b_date_str))
        except ValueError:
            continue
        if (b_date < min_date or b_date > today) and vid not in pending:
            continue

        b_time = str(merged.get("broadcast_time") or "00:00")
        parsed = parse_video_title(merged["title"])
        matchup = ""
        if parsed.get("away_team") and parsed.get("home_team"):
            matchup = f"{parsed['away_team']} vs {parsed['home_team']}"
        if logger:
            logger.log(
                f"  [+] 頻道新片列入目標：{b_date_str} {b_time} | {vid}（{merged['title']}）"
            )
        targets.append(
            {
                "video_id": vid,
                "url": merged["url"],
                "title": merged["title"],
                "duration_sec": merged.get("duration_sec"),
                "match_date_iso": str(b_date_str),
                "match_time": b_time,
                "match_datetime_iso": f"{b_date_str}T{b_time}:00+08:00",
                "match_ids_csv": "",
                "matchups": matchup,
                "source": "channel_scan",
                "match_confidence": None,
                "match_reason": "頻道新片掃描（不等 DB）",
            }
        )
        exclude_video_ids.add(vid)
        if vid not in pending:
            pending[vid] = {
                "url": merged["url"],
                "title": merged["title"],
                "duration_sec": merged.get("duration_sec"),
                "broadcast_date_iso": str(b_date_str),
                "first_seen_iso": today.isoformat(),
            }
            pending_dirty = True

    if pending_dirty:
        try:
            save_channel_scan_pending(pending_path, pending)
        except OSError as exc:
            if logger:
                logger.log(f"  [WARN] 寫入頻道掃描 pending 清單失敗 ({exc})")
    if cache_dirty:
        try:
            save_live_yt_cache(yt_cache_path, live_cache)
        except OSError as exc:
            if logger:
                logger.log(f"  [WARN] 寫入頻道掃描快取失敗 ({exc})")
    return targets


def prepare_working_cookies(
    cookies_path: Optional[str],
    cookies_b64: Optional[str],
    work_dir: Path,
) -> Optional[Path]:
    """建立唯讀隔離之暫存 Cookie 工作副本，絕不覆寫原始檔案。"""
    work_dir.mkdir(parents=True, exist_ok=True)
    dst = work_dir / "cookies_working.txt"

    raw_path = (cookies_path or "").strip()
    raw_b64 = (cookies_b64 or "").strip()

    if raw_path:
        src = Path(raw_path)
        if not src.is_file() or src.stat().st_size == 0:
            raise FileNotFoundError(f"指定的 cookies 檔案不存在或為空白：{src}")
        shutil.copy2(src, dst)
    elif raw_b64:
        try:
            decoded = base64.b64decode(raw_b64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError(f"YT_COOKIES_BASE64 解碼失敗，請確認為合法 Base64 字串：{exc}") from exc
        if not decoded.strip():
            raise ValueError("YT_COOKIES_BASE64 解碼結果為空白。")
        dst.write_bytes(decoded)
    else:
        return None

    try:
        os.chmod(dst, 0o600)
    except OSError:
        pass
    return dst


def build_format_selector(max_height: int = DEFAULT_MAX_HEIGHT) -> str:
    """組合強制含視訊與音軌的 yt-dlp 格式選擇鏈（絕不回落至純影像或純音訊）。"""
    h = max(144, int(max_height))
    # 2026-12-08 Muse merge patch: 使用者要真正的最高畫質，不要合一格式優先。
    # 原順序把 best（合一 mp4）排第一，會先選到只有 360p 的 format 18；
    # 改為分離的 bestvideo+bestaudio 優先，下載後由 yt-dlp 合併為 mp4，
    # 合一格式只留作最後回落選項。
    return "/".join(
        [
            f"bestvideo[height<={h}][vcodec^=avc1][ext=mp4]+bestaudio[ext=m4a]",
            f"bestvideo[height<={h}][ext=mp4]+bestaudio[ext=m4a]",
            f"bestvideo[height<={h}]+bestaudio",
            f"best[height<={h}][ext=mp4][vcodec!=none][acodec!=none]",
            f"best[height<={h}][vcodec!=none][acodec!=none]",
            "best[vcodec!=none][acodec!=none]",
        ]
    )


def build_output_filename(match_date_iso: str, video_id: str) -> str:
    """產生兼顧日期排序與唯一性的純 ASCII 安全 MP4 檔名。"""
    clean_date = re.sub(r"[^0-9-]", "", (match_date_iso or "").strip())
    if clean_date:
        return f"{clean_date}_{video_id}.mp4"
    return f"{video_id}.mp4"


def verify_video_file(
    video_path: Path,
    *,
    min_bytes: int = MIN_VALID_VIDEO_BYTES,
    skip_ffprobe: bool = False,
) -> dict[str, Any]:
    """以檔案大小與 ffprobe 驗證影片是否同時具備視訊軌與音訊軌。"""
    p = Path(video_path)
    result: dict[str, Any] = {
        "valid": False,
        "reason": "",
        "path": str(p),
        "size_bytes": 0,
        "video_codec": None,
        "audio_codec": None,
        "width": None,
        "height": None,
        "duration_sec": None,
    }
    if not p.is_file():
        result["reason"] = "檔案不存在"
        return result

    try:
        size_bytes = int(p.stat().st_size)
    except OSError as exc:
        result["reason"] = f"無法讀取檔案大小 ({exc})"
        return result

    result["size_bytes"] = size_bytes
    if size_bytes <= min_bytes:
        result["reason"] = f"檔案過小 (<=1MB，目前 {size_bytes:,} bytes)"
        return result

    if skip_ffprobe:
        result["valid"] = True
        result["reason"] = "OK (僅驗證檔案大小)"
        return result

    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "stream=codec_type,codec_name,width,height",
        "-show_entries",
        "format=duration,size",
        "-of",
        "json",
        str(p),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except FileNotFoundError:
        result["reason"] = "找不到 ffprobe 指令，請先安裝 ffmpeg/ffprobe（或加上 --skip-ffprobe）"
        return result
    except Exception as exc:
        result["reason"] = f"ffprobe 執行失敗 ({exc})"
        return result

    if proc.returncode != 0:
        err_lines = [ln.strip() for ln in (proc.stderr or "").splitlines() if ln.strip()]
        tail = err_lines[-1] if err_lines else "未知錯誤"
        result["reason"] = f"ffprobe 解析失敗 ({tail})"
        return result

    try:
        info = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        result["reason"] = "ffprobe 回傳非合法 JSON"
        return result

    streams = info.get("streams") or []
    fmt = info.get("format") or {}
    video_streams = [s for s in streams if s.get("codec_type") == "video"]
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]

    if not video_streams:
        result["reason"] = "缺少視訊軌"
        return result
    if not audio_streams:
        result["reason"] = "缺少音訊軌"
        return result

    v0 = video_streams[0]
    a0 = audio_streams[0]
    raw_dur = fmt.get("duration")
    dur_val: Optional[float] = None
    if raw_dur is not None:
        try:
            dur_val = round(float(raw_dur), 1)
        except (TypeError, ValueError):
            dur_val = None

    result.update(
        {
            "valid": True,
            "reason": "OK",
            "video_codec": v0.get("codec_name"),
            "audio_codec": a0.get("codec_name"),
            "width": v0.get("width"),
            "height": v0.get("height"),
            "duration_sec": dur_val,
        }
    )
    return result


def _dedupe_dirs(dirs: Iterable[Path]) -> list[Path]:
    """去除重複目錄路徑並保持原順序。"""
    unique: list[Path] = []
    seen: set[Path] = set()
    for d in dirs:
        p = Path(d)
        try:
            key = p.resolve()
        except OSError:
            key = p
        if key in seen:
            continue
        seen.add(key)
        unique.append(p)
    return unique


def find_existing_valid_video(
    output_dir: Path,
    match_date_iso: str,
    video_id: str,
    *,
    scan_dirs: Optional[Iterable[Path]] = None,
    skip_ffprobe: bool = False,
) -> Optional[Path]:
    """檢查 Muse 空間內是否已存在通過驗收的對應影片，避免重複下載。"""
    vid = (video_id or "").strip()
    if not vid:
        return None

    checked: set[Path] = set()
    exact_candidates = [
        output_dir / build_output_filename(match_date_iso, vid),
        output_dir / f"{vid}.mp4",
    ]
    for candidate in exact_candidates:
        try:
            key = candidate.resolve()
        except OSError:
            key = candidate
        if key in checked:
            continue
        checked.add(key)
        if candidate.is_file():
            ver = verify_video_file(candidate, skip_ffprobe=skip_ffprobe)
            if ver["valid"]:
                return candidate

    all_dirs = _dedupe_dirs([output_dir, *(scan_dirs or [])])
    for root_dir in all_dirs:
        if not root_dir.is_dir():
            continue
        for candidate in sorted(root_dir.rglob("*.mp4")):
            if candidate.name.endswith(".tmp.mp4"):
                continue
            if vid not in candidate.stem:
                continue
            try:
                key = candidate.resolve()
            except OSError:
                key = candidate
            if key in checked:
                continue
            checked.add(key)
            ver = verify_video_file(candidate, skip_ffprobe=skip_ffprobe)
            if ver["valid"]:
                return candidate

    return None


def build_ytdlp_command(
    video_id: str,
    out_template: Path,
    *,
    max_height: int = DEFAULT_MAX_HEIGHT,
    fragments: int = DEFAULT_FRAGMENTS,
    working_cookies: Optional[Path] = None,
    proxy_url: Optional[str] = None,
    pot_server_url: Optional[str] = None,
) -> list[str]:
    """組裝 yt-dlp 下載指令。"""
    extra_args: list[str] = []
    if working_cookies is not None:
        extra_args += ["--cookies", str(working_cookies)]
    if proxy_url:
        extra_args += ["--proxy", proxy_url]
    if pot_server_url:
        extra_args += ["--extractor-args", f"youtubepot-bgutilhttp:base_url={pot_server_url}"]

    url = f"https://www.youtube.com/watch?v={video_id}"
    return [
        sys.executable,
        "-m",
        "yt_dlp",
        "-f",
        build_format_selector(max_height),
        "--merge-output-format",
        "mp4",
        # 2026-12-08 Muse merge patch (1/2): googlevideo 對大檔分段下載容易中途
        # 限速/斷線，實測舊版 3 次嘗試都死在片段中斷；加上片段重試後一次成功。
        "--retries",
        "20",
        "--fragment-retries",
        "20",
        "--retry-sleep",
        "fragment:5",
        "--concurrent-fragments",
        str(max(1, int(fragments))),
        # 2026-12-09 Muse patch: 可續傳重試 — 拿掉 --no-part、改用 --continue，
        # 讓 yt-dlp 保留 .part 片段並從斷點續傳。舊版每次重試都砍掉暫存重下，
        # 遇到 googlevideo 節流時 3 次嘗試等於 3 次從零開始（12/9 實測教訓）。
        "--continue",
        "--no-playlist",
        "--newline",
        # 2026-12-08 Muse merge patch (2/2): YouTube n challenge 需要 JS runtime
        # + EJS 解算元件，否則即使有 cookies 也只會拿到縮圖格式（403）。
        "--js-runtimes",
        "node",
        "--remote-components",
        "ejs:github",
        *extra_args,
        "-o",
        str(out_template),
        url,
    ]


def _locate_staged_mp4(staging_dir: Path, video_id: str) -> Optional[Path]:
    """在暫存目錄尋找對應之 .mp4 主檔案。"""
    exact = staging_dir / f"{video_id}.mp4"
    if exact.is_file():
        return exact
    mp4s = sorted(
        staging_dir.glob(f"{video_id}*.mp4"),
        key=lambda p: p.stat().st_size,
        reverse=True,
    )
    return mp4s[0] if mp4s else None


def _is_youtube_bot_or_auth_error(text: str) -> bool:
    """偵測 YouTube 風控或需要登入驗證之常見錯誤訊號。"""
    lowered = text.lower()
    keywords = (
        "sign in to confirm",
        "not a bot",
        "http error 403",
        "forbidden",
        "cookies",
        "login required",
    )
    return any(kw in lowered for kw in keywords)


def _is_format_degraded_error(text: str) -> bool:
    """偵測 YouTube 僅回傳 360p 合併格式、純圖片或無可用格式之降級錯誤。"""
    raw = text or ""
    lowered = raw.lower()
    return (
        "360p 合併格式" in raw
        or "requested format is not available" in lowered
        or "only images are available" in lowered
    )


def load_existing_inventory(path: Optional[Path]) -> tuple[set[str], dict[str, int]]:
    """讀取遠端（如 Google Drive）既有影片清單 JSON，供乾淨 Runner 防重複下載。

    格式：
        {"video_ids": ["..."], "filename_sizes": {"YYYY-MM-DD_vid.mp4": 1234567}}
    """
    if path is None:
        return set(), {}
    inv_path = Path(path)
    if not inv_path.is_file():
        return set(), {}
    data = json.loads(inv_path.read_text(encoding="utf-8"))
    raw_ids = data.get("video_ids") or []
    video_ids = {str(v).strip() for v in raw_ids if str(v).strip()}
    raw_sizes = data.get("filename_sizes") or {}
    filename_sizes: dict[str, int] = {}
    if isinstance(raw_sizes, dict):
        for name, size in raw_sizes.items():
            key = str(name).strip()
            if not key:
                continue
            try:
                filename_sizes[key] = int(size)
            except (TypeError, ValueError):
                continue
    return video_ids, filename_sizes


def ensure_home_chain_proxy(proxy_url: str) -> bool:
    """確保本機鏈式代理（家裡出口）在 proxy_url 的埠上可用。

    2026-12-09 Muse patch：鏈式代理 work/home_chain_proxy.py 把 yt-dlp 的
    連線經 Muse tunnel proxy 轉到 NAS 的 proxy.py，從家裡 IP 出去。
    若該埠已有人聽（例如先前執行留下的程序），直接沿用；否則以分離程序
    方式啟動並等待就緒。回傳是否可用；不可用時呼叫端應改走備援路線。
    """
    m = re.match(r"http://(127\.0\.0\.1|localhost):(\d+)", proxy_url or "")
    if not m:
        return False
    port = int(m.group(2))

    def _ready() -> bool:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1.5):
                return True
        except OSError:
            return False

    if _ready():
        return True
    script = Path(__file__).resolve().parent / "work" / "home_chain_proxy.py"
    if not script.is_file():
        return False
    try:
        log_path = script.parent / "home_chain_proxy.log"
        with open(log_path, "ab") as log_f:
            subprocess.Popen(
                [sys.executable, str(script)],
                stdout=log_f,
                stderr=log_f,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
                cwd=str(script.parent.parent),
            )
    except Exception:
        return False
    for _ in range(20):
        if _ready():
            return True
        time.sleep(0.75)
    return False


def _extract_ytdlp_error_tail(
    stderr: Optional[str],
    stdout: Optional[str],
    returncode: int,
) -> str:
    """從 yt-dlp 失敗輸出抽取具診斷意義之錯誤訊息（優先取 stderr ERROR 行，避開 stdout 結尾 null）。"""
    stderr_lines = [ln.strip() for ln in (stderr or "").splitlines() if ln.strip()]
    error_lines = [ln for ln in stderr_lines if "ERROR:" in ln]
    if error_lines:
        return error_lines[-1]
    if stderr_lines:
        return stderr_lines[-1]
    stdout_lines = [
        ln.strip()
        for ln in (stdout or "").splitlines()
        if ln.strip() and ln.strip().lower() != "null"
    ]
    if stdout_lines:
        return stdout_lines[-1]
    return f"exit={returncode}"


def _probe_video_only_formats(
    video_id: str,
    working_cookies: Optional[Path] = None,
    proxy_url: Optional[str] = None,
    pot_server_url: Optional[str] = None,
) -> dict[str, Any]:
    """探測影片可用格式，回傳純視訊分流高度清單。

    2026-12-09 patch：YouTube 偶爾對此 VM IP 回 403，格式清單會降級為只剩
    storyboard + 360p 合併檔（format 18），此時絕不能將就下載 360p 並標記完成。
    健康的回應一定含有純視訊分流（有 vcodec、無 acodec）；若一個都沒有，
    即視為降級。回傳 {"heights": [...], "error": None 或錯誤訊息}。
    """
    url = f"https://www.youtube.com/watch?v={video_id}"
    cmd = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--dump-single-json",
        "--skip-download",
        "--no-playlist",
        "--js-runtimes",
        "node",
        "--remote-components",
        "ejs:github",
    ]
    if working_cookies is not None:
        cmd += ["--cookies", str(working_cookies)]
    if proxy_url:
        cmd += ["--proxy", proxy_url]
    if pot_server_url:
        cmd += ["--extractor-args", f"youtubepot-bgutilhttp:base_url={pot_server_url}"]
    cmd.append(url)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except Exception as exc:
        return {"heights": [], "error": f"格式探測執行例外 ({exc})", "warnings": []}
    diag_lines = [
        ln.strip()
        for ln in (proc.stderr or "").splitlines()
        if any(tok in ln for tok in ("WARNING:", "ERROR:", "[pot", "[jsc"))
    ][:8]
    if proc.returncode != 0:
        tail = _extract_ytdlp_error_tail(proc.stderr, proc.stdout, proc.returncode)
        return {"heights": [], "error": tail, "warnings": diag_lines}
    try:
        info = json.loads(proc.stdout)
    except Exception:
        return {"heights": [], "error": "格式 JSON 解析失敗", "warnings": diag_lines}
    return {"heights": _video_only_heights(info), "error": None, "warnings": diag_lines}


def _video_only_heights(info: dict[str, Any]) -> list[int]:
    """從 yt-dlp --dump-single-json 的 formats 欄位抽出純視訊分流高度。"""
    heights: list[int] = []
    for fmt in info.get("formats") or []:
        vcodec = fmt.get("vcodec")
        acodec = fmt.get("acodec")
        if vcodec and vcodec != "none" and (not acodec or acodec == "none"):
            height = fmt.get("height")
            if isinstance(height, int):
                heights.append(height)
    return heights


def download_single_video(
    video_id: str,
    match_date_iso: str,
    output_dir: Path,
    *,
    max_height: int = DEFAULT_MAX_HEIGHT,
    fragments: int = DEFAULT_FRAGMENTS,
    retries: int = DEFAULT_RETRIES,
    working_cookies: Optional[Path] = None,
    skip_ffprobe: bool = False,
    staging_parent: Optional[Path] = None,
    logger: Optional[RunLogger] = None,
    home_proxy_url: Optional[str] = None,
    pot_server_url: Optional[str] = None,
) -> dict[str, Any]:
    """下載單支影片至固定暫存目錄，通過雙軌驗收後原子寫入輸出目錄。

    可續傳重試（2026-12-09 patch）：每支影片使用固定暫存目錄
    ``<staging_parent>/<video_id>/``（預設 ``work/staging/<video_id>/``），
    失敗時保留已下載的 .part 片段，下一次重試、甚至下一次排程執行，
    都用 yt-dlp ``--continue`` 從斷點續傳；只有成功寫入正式目錄後才清掉暫存。
    若暫存目錄已有完整合併檔且驗收通過，直接寫入，不重新下載。
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    final_name = build_output_filename(match_date_iso, video_id)
    final_dst = output_dir / final_name
    tmp_dst = output_dir / f"{final_name}.tmp.mp4"
    max_attempts = max(1, int(retries) + 1)
    last_error = "未知錯誤"

    # 固定暫存目錄：跨重試、跨執行都保留，成功後才清除。
    staging_base = Path(staging_parent) if staging_parent is not None else DEFAULT_STAGING_DIR
    staging_dir = staging_base / video_id
    staging_dir.mkdir(parents=True, exist_ok=True)
    merged_path = staging_dir / f"{video_id}.mp4"

    def _log(msg: str) -> None:
        if logger is not None:
            logger.log(msg)
        else:
            print(msg, flush=True)

    def _accept_staged(staged_mp4: Path) -> Optional[dict[str, Any]]:
        """驗收暫存完整檔並原子寫入正式目錄；成功時清掉暫存目錄。"""
        nonlocal last_error
        ver = verify_video_file(staged_mp4, skip_ffprobe=skip_ffprobe)
        if not ver["valid"]:
            last_error = f"影片驗收失敗：{ver['reason']}"
            return None
        try:
            tmp_dst.unlink(missing_ok=True)
            shutil.copy2(staged_mp4, tmp_dst)
            os.replace(tmp_dst, final_dst)
        except Exception as exc:
            last_error = f"寫入目標目錄失敗 ({exc})"
            tmp_dst.unlink(missing_ok=True)
            return None
        finally:
            tmp_dst.unlink(missing_ok=True)
        shutil.rmtree(staging_dir, ignore_errors=True)
        return {"ok": True, "path": final_dst, "verify": ver}

    # 下載路線（2026-12-09 Muse patch）：有家裡出口時，先走「家裡出口
    # （免 cookies）」，該路線重試用盡才切到「直連＋cookies 備援」；兩條路線
    # 共用同一個固定暫存目錄，切換路線時已下載片段照樣續傳。
    routes: list[tuple[str, Optional[str], Optional[Path]]] = []
    if home_proxy_url:
        routes.append(("家裡出口", home_proxy_url, None))
        routes.append(("直連＋cookies 備援", None, working_cookies))
    else:
        routes.append(("直連", None, working_cookies))
    schedule: list[tuple[str, Optional[str], Optional[Path], int]] = []
    for _r_name, _r_proxy, _r_cookies in routes:
        for _a in range(max_attempts):
            schedule.append((_r_name, _r_proxy, _r_cookies, _a))

    _prev_route: Optional[str] = None
    for route_name, route_proxy, route_cookies, attempt in schedule:
        if route_name != _prev_route:
            _log(
                f"    -> 下載路線：{route_name}"
                + ("（經家裡網路出口、免 cookies）" if route_proxy else "")
            )
            _prev_route = route_name
        if attempt > 0:
            backoff_sec = RETRY_BACKOFF_BASE_SEC * (3 ** (attempt - 1))
            if backoff_sec > 0:
                _log(f"    -> [重試 {attempt}/{retries}] 等待 {backoff_sec}s 後重試 {video_id}...")
                time.sleep(backoff_sec)

        # 若上一次嘗試已完成合併（可能死在驗收/寫入階段），直接驗收寫入。
        # 只認完整合併檔 {video_id}.mp4；分流檔 {video_id}.f136.mp4 等不算，
        # 避免把尚未合併的純視訊流誤判為完整影片。
        if merged_path.is_file():
            ver = verify_video_file(merged_path, skip_ffprobe=skip_ffprobe)
            if ver["valid"]:
                _log(f"    -> 暫存目錄已有完整影片 {merged_path.name}，直接驗收寫入，不重新下載。")
                accepted = _accept_staged(merged_path)
                if accepted is not None:
                    return accepted
            else:
                _log(f"    -> 暫存的 {merged_path.name} 驗收未通過（{ver['reason']}），刪除後重新下載。")
                merged_path.unlink(missing_ok=True)

        partial_files = [p for p in staging_dir.glob("*.part") if p.is_file()]
        partial_bytes = sum(p.stat().st_size for p in partial_files)
        if partial_bytes > 0:
            _log(
                f"    -> 偵測到未完成片段 {len(partial_files)} 個、"
                f"共 {partial_bytes / (1024 * 1024):.1f} MB，將從斷點續傳 {video_id}..."
            )

        # 格式清單降級守門（2026-12-09 patch）：先探測可用格式，若 YouTube 只回
        # 360p 合併檔而無任何純視訊分流，代表 player API 被 403 降級；此時跳過
        # 下載、留待下次重試，絕不把 360p 當成最高畫質歸檔（否則之後會被視為
        # 已下載而鎖死低畫質）。每次重試都會重新探測，403 解除就正常下載。
        fmt_probe = _probe_video_only_formats(
            video_id,
            route_cookies,
            proxy_url=route_proxy,
            pot_server_url=pot_server_url,
        )
        if fmt_probe["error"]:
            for _diag in fmt_probe.get("warnings") or []:
                _log(f"    -> [diag] {_diag}")
            last_error = f"格式探測失敗 ({fmt_probe['error']})"
            _log(f"    -> {last_error}")
            continue
        if not fmt_probe["heights"]:
            for _diag in fmt_probe.get("warnings") or []:
                _log(f"    -> [diag] {_diag}")
            last_error = (
                "YouTube 僅回傳 360p 合併格式、無純視訊分流"
                "（疑似 player API 403 降級），跳過本次下載以免鎖死低畫質，留待下次重試"
            )
            _log(f"    -> {last_error}")
            continue
        _log(f"    -> 格式清單正常：純視訊分流最高 {max(fmt_probe['heights'])}p")

        out_template = staging_dir / f"{video_id}.%(ext)s"
        cmd = build_ytdlp_command(
            video_id,
            out_template,
            max_height=max_height,
            fragments=fragments,
            working_cookies=route_cookies,
            proxy_url=route_proxy,
            pot_server_url=pot_server_url,
        )
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True)
        except Exception as exc:
            last_error = f"yt-dlp 執行例外 ({exc})"
            continue

        if proc.returncode != 0:
            raw_out = (proc.stderr or "") + "\n" + (proc.stdout or "")
            tail = _extract_ytdlp_error_tail(proc.stderr, proc.stdout, proc.returncode)
            last_error = f"yt-dlp 下載失敗 ({tail})"
            if _is_youtube_bot_or_auth_error(raw_out):
                last_error += "；建議匯出無痕視窗 cookies.txt 並設定 YT_COOKIES_BASE64 或 --cookies"
            continue

        staged_mp4 = _locate_staged_mp4(staging_dir, video_id)
        if staged_mp4 is None:
            produced = [p.name for p in staging_dir.iterdir()]
            last_error = f"未產出 .mp4 檔案 (暫存目錄內容: {produced})"
            continue

        accepted = _accept_staged(staged_mp4)
        if accepted is not None:
            return accepted

    _log(
        f"    -> {video_id} 全部路線共 {len(schedule)} 次嘗試皆失敗，"
        f"已下載片段保留在 {staging_dir}，下次執行將從斷點續傳。"
    )
    return {"ok": False, "error": last_error}


def verify_existing_videos(
    output_dir: Path,
    *,
    skip_ffprobe: bool = False,
    logger: Optional[RunLogger] = None,
) -> tuple[int, dict[str, Any]]:
    """稽核既有輸出目錄內所有 .mp4 檔案（支援 --verify-only）。"""

    def _log(msg: str) -> None:
        if logger is not None:
            logger.log(msg)
        else:
            print(msg, flush=True)

    if not output_dir.exists():
        _log(f"❌ 找不到影片輸出目錄：{output_dir}")
        return 1, {"total": 0, "valid": 0, "invalid": 0, "total_bytes": 0, "failures": []}

    files = sorted(
        p for p in output_dir.rglob("*.mp4") if not p.name.endswith(".tmp.mp4")
    )
    if not files:
        _log(f"ℹ️ 目錄中尚無 .mp4 檔案：{output_dir}")
        return 0, {"total": 0, "valid": 0, "invalid": 0, "total_bytes": 0, "failures": []}

    valid_cnt = 0
    total_bytes = 0
    failures: list[tuple[str, str]] = []
    _log(f"正在驗證 {len(files)} 支影片 ({output_dir})...")
    for idx, fp in enumerate(files, start=1):
        res = verify_video_file(fp, skip_ffprobe=skip_ffprobe)
        total_bytes += int(res["size_bytes"])
        if res["valid"]:
            valid_cnt += 1
            mb = res["size_bytes"] / (1024 * 1024)
            _log(
                f"  [{idx}/{len(files)}] ✅ {fp.name} ({mb:.1f} MB, "
                f"{res['width']}x{res['height']}, v={res['video_codec']}, a={res['audio_codec']})"
            )
        else:
            failures.append((fp.name, res["reason"]))
            _log(f"  [{idx}/{len(files)}] ❌ {fp.name} -> {res['reason']}")

    gb = total_bytes / (1024 ** 3)
    _log("=" * 60)
    _log(
        f"總體檢結果：共 {len(files)} 支 | ✅ 通過 {valid_cnt} 支 | "
        f"❌ 異常 {len(failures)} 支 | 總容量 {gb:.2f} GB"
    )
    return (0 if not failures else 1), {
        "total": len(files),
        "valid": valid_cnt,
        "invalid": len(failures),
        "total_bytes": total_bytes,
        "failures": failures,
    }


def _check_runtime_dependencies(*, skip_ffprobe: bool) -> Optional[str]:
    """檢查 yt-dlp 與 ffmpeg/ffprobe 是否就緒。"""
    if importlib.util.find_spec("yt_dlp") is None:
        return "找不到 yt_dlp 套件，請先執行：pip install -r requirements.txt"
    if not skip_ffprobe and not shutil.which("ffprobe"):
        return "找不到 ffprobe，請先安裝 FFmpeg（或加上 --skip-ffprobe 略過雙軌檢查）"
    if not shutil.which("ffmpeg"):
        return "找不到 ffmpeg，無法合併高畫質影音串流，請先安裝 FFmpeg。"
    return None


def _get_disk_free_gb(target_dir: Path) -> Optional[float]:
    probe = Path(target_dir).resolve()
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        usage = shutil.disk_usage(probe)
        return usage.free / (1024 ** 3)
    except OSError:
        return None


def _parse_scan_dirs(
    cli_dirs: Optional[Iterable[Path | str]] = None,
    env_dirs: Optional[str] = None,
) -> list[Path]:
    """解析額外掃描防重目錄清單（支援重複傳入、逗號與系統路徑分隔符）。"""
    raw_tokens: list[str] = []
    for item in cli_dirs or []:
        text = str(item).strip()
        if text:
            raw_tokens.append(text)
    if env_dirs and env_dirs.strip():
        raw_tokens.append(env_dirs.strip())

    parsed: list[Path] = []
    for token in raw_tokens:
        for part in token.replace(",", os.pathsep).split(os.pathsep):
            clean = part.strip()
            if clean:
                parsed.append(Path(clean))
    return _dedupe_dirs(parsed)


def _probe_stream_signature(path: Path) -> Optional[dict[str, Any]]:
    """ffprobe 讀取串流參數簽名與時長，供合併前判斷能否 concat copy。"""
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries",
        "stream=codec_type,codec_name,width,height,r_frame_rate,pix_fmt,sample_rate,channels",
        "-show_entries", "format=duration",
        "-of", "json", str(path),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if proc.returncode != 0:
            return None
        info = json.loads(proc.stdout or "{}")
    except Exception:
        return None
    streams = info.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if video is None or audio is None:
        return None
    try:
        duration = float((info.get("format") or {}).get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    return {
        "stream_order": tuple(s.get("codec_type") for s in streams),
        "video_codec": video.get("codec_name"),
        "width": video.get("width"),
        "height": video.get("height"),
        "r_frame_rate": video.get("r_frame_rate"),
        "pix_fmt": video.get("pix_fmt"),
        "audio_codec": audio.get("codec_name"),
        "sample_rate": str(audio.get("sample_rate") or ""),
        "channels": audio.get("channels"),
        "duration_sec": duration,
    }


def merge_segment_files(
    segment_paths: list[Path],
    output_path: Path,
    *,
    logger: Optional[RunLogger] = None,
) -> dict[str, Any]:
    """將同場多支分段合併為 output_path（先寫 .tmp、驗證後原子換名）。

    影像/音訊參數一致走 concat demuxer -c copy；不一致才重編碼統一
    （解析度/幀率取第一支、音訊取樣率與聲道取多數）。回傳
    {ok, method, error, duration_sec, size_bytes}。
    """
    def _log(msg: str) -> None:
        if logger is not None:
            logger.log(msg)

    result: dict[str, Any] = {
        "ok": False, "method": "", "error": "", "duration_sec": None, "size_bytes": 0,
    }
    if len(segment_paths) < 2:
        result["error"] = "合併分段少於 2 支"
        return result
    sigs = [_probe_stream_signature(p) for p in segment_paths]
    if any(s is None for s in sigs):
        result["error"] = "分段 ffprobe 失敗，無法合併"
        return result
    assert all(s is not None for s in sigs)
    expected_duration = sum(float(s["duration_sec"]) for s in sigs if s)
    sig_keys = (
        "stream_order", "video_codec", "width", "height", "r_frame_rate",
        "pix_fmt", "audio_codec", "sample_rate", "channels",
    )
    uniform = all(
        all(s[k] == sigs[0][k] for k in sig_keys) for s in sigs[1:] if s
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output_path.with_name(output_path.name + ".merge.tmp.mp4")
    tmp_path.unlink(missing_ok=True)

    if uniform:
        result["method"] = "concat_copy"
        list_path = output_path.with_name(output_path.name + ".concat.txt")
        try:
            list_path.write_text(
                "".join(
                    "file '" + str(p.resolve()).replace("'", "'\\''") + "'\n"
                    for p in segment_paths
                ),
                encoding="utf-8",
            )
            cmd = [
                "ffmpeg", "-y", "-v", "error",
                "-f", "concat", "-safe", "0", "-i", str(list_path),
                "-c", "copy", "-movflags", "+faststart", str(tmp_path),
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
        finally:
            list_path.unlink(missing_ok=True)
    else:
        result["method"] = "reencode"
        first = sigs[0]
        assert first is not None
        width, height = int(first["width"]), int(first["height"])
        fps = str(first["r_frame_rate"] or "30/1")

        def _majority(key: str) -> Any:
            counts: dict[Any, int] = {}
            for s in sigs:
                if s:
                    counts[s[key]] = counts.get(s[key], 0) + 1
            return max(counts.items(), key=lambda kv: kv[1])[0]

        sample_rate = int(_majority("sample_rate") or 44100)
        channels = int(_majority("channels") or 2)
        n = len(segment_paths)
        filters: list[str] = []
        for i in range(n):
            filters.append(
                f"[{i}:v]scale={width}:{height}:force_original_aspect_ratio=decrease,"
                f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={fps},"
                f"format=yuv420p[v{i}]"
            )
            filters.append(
                f"[{i}:a]aresample={sample_rate},"
                f"aformat=sample_fmts=fltp:channel_layouts="
                f"{'stereo' if channels == 2 else 'mono'}[a{i}]"
            )
        concat_inputs = "".join(f"[v{i}][a{i}]" for i in range(n))
        filters.append(f"{concat_inputs}concat=n={n}:v=1:a=1[vout][aout]")
        cmd = ["ffmpeg", "-y", "-v", "error"]
        for p in segment_paths:
            cmd += ["-i", str(p)]
        cmd += [
            "-filter_complex", ";".join(filters),
            "-map", "[vout]", "-map", "[aout]",
            "-c:v", "libx264", "-preset", "medium", "-crf", "18",
            "-c:a", "aac", "-b:a", "192k", "-ar", str(sample_rate),
            "-ac", str(channels), "-movflags", "+faststart", str(tmp_path),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=7200)

    if proc.returncode != 0 or not tmp_path.is_file():
        tail = [ln.strip() for ln in (proc.stderr or "").splitlines() if ln.strip()]
        result["error"] = f"ffmpeg 合併失敗（{result['method']}）：{tail[-1] if tail else '未知錯誤'}"
        tmp_path.unlink(missing_ok=True)
        return result

    ver = verify_video_file(tmp_path)
    if not ver["valid"]:
        result["error"] = f"合併檔驗收未通過：{ver['reason']}"
        tmp_path.unlink(missing_ok=True)
        return result
    merged_duration = float(ver["duration_sec"] or 0)
    if expected_duration > 0 and abs(merged_duration - expected_duration) > max(
        5.0, expected_duration * 0.01
    ):
        result["error"] = (
            f"合併檔時長異常：{merged_duration:.1f}s，分段合計 {expected_duration:.1f}s"
        )
        tmp_path.unlink(missing_ok=True)
        return result
    os.replace(tmp_path, output_path)
    result.update(
        ok=True,
        duration_sec=merged_duration,
        size_bytes=int(output_path.stat().st_size),
    )
    _log(
        f"      🔗 同場 {len(segment_paths)} 支合併完成（{result['method']}）："
        f"{output_path.name}（{merged_duration:.1f}s, "
        f"{result['size_bytes'] / (1024 * 1024):.1f} MB）"
    )
    return result


def _find_merged_groups(
    video_targets: list[dict[str, Any]],
) -> dict[tuple[str, ...], list[dict[str, Any]]]:
    """依 merged_from 把 DB 同場多連結目標分組（依 sort_order 排序）。"""
    groups: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for item in video_targets:
        merged_from = item.get("merged_from") or []
        if item.get("source", "db") == "db" and len(merged_from) > 1:
            groups.setdefault(tuple(merged_from), []).append(item)
    for items in groups.values():
        items.sort(key=lambda it: it.get("sort_order", 0))
    # 只保留分段全數在目標清單內的組（--limit 截斷時不合併半組）。
    return {
        key: items for key, items in groups.items() if len(items) == len(key)
    }


def _merged_output_already_exists(
    output_dir: Path,
    group_items: list[dict[str, Any]],
    prev_manifest_videos: list[dict[str, Any]],
    *,
    skip_ffprobe: bool = False,
    remote_filename_sizes: Optional[dict[str, int]] = None,
) -> Optional[Path]:
    """判斷合併檔是否已存在且有效（避免每晚重合併、避免重下載已刪分段）。

    依據：上一份 manifest 已記錄相同 merged_from 且本機或遠端（Drive）已有
    合併檔；或本機第一支檔名檔案的時長明顯大於第一支本身、且接近各分段
    DB 時長合計（回溯合併等舊情境）。
    """
    primary = group_items[0]
    merged_name = build_output_filename(
        primary["match_date_iso"], primary["video_id"]
    )
    merged_path = output_dir / merged_name
    merged_from = [it["video_id"] for it in group_items]
    prev_matched = any(
        prev.get("merged_from") == merged_from
        and prev.get("status") in ("downloaded", "skipped_existing", "merged_segment")
        for prev in prev_manifest_videos
    )

    if merged_path.is_file():
        ver = verify_video_file(merged_path, skip_ffprobe=skip_ffprobe)
        if not ver["valid"]:
            return None
        if prev_matched:
            return merged_path
        durations = [it.get("duration_sec") for it in group_items]
        file_duration = ver.get("duration_sec")
        if (
            file_duration
            and all(isinstance(d, (int, float)) and d > 0 for d in durations)
            and float(file_duration) >= 0.9 * sum(float(d) for d in durations if d)
            and float(file_duration) > 1.15 * float(durations[0] or 0)
        ):
            return merged_path
        return None

    # 遠端 Drive 模式：只有上一份 manifest 確認過相同 merged_from 才略過，
    # 若 DB 新增分段組成合併組而 Drive 僅有舊單段檔，則不略過以便重新合併覆蓋。
    if (
        prev_matched
        and remote_filename_sizes
        and int(remote_filename_sizes.get(merged_name, 0)) > MIN_VALID_VIDEO_BYTES
    ):
        return merged_path
    return None


def write_reports(
    output_dir: Path,
    manifest: dict[str, Any],
) -> tuple[Path, Path]:
    """輸出結構化 JSON 清單與 UTF-8-SIG 含 BOM CSV 報告。"""
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / "download_manifest.json"
    csv_path = output_dir / "unplayed_matches_report.csv"

    json_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    fieldnames = [
        "record_type",
        "source",
        "match_date_iso",
        "match_time",
        "match_datetime_iso",
        "match_ids",
        "matchups",
        "video_id",
        "url",
        "title",
        "status",
        "local_path",
        "size_mb",
        "merged_from",
        "detail",
    ]
    with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for item in manifest.get("videos", []):
            size_bytes = item.get("size_bytes")
            size_mb = f"{size_bytes / (1024 * 1024):.2f}" if size_bytes else ""
            writer.writerow(
                {
                    "record_type": "video",
                    "source": item.get("source", "db"),
                    "match_date_iso": item.get("match_date_iso", ""),
                    "match_time": item.get("match_time", ""),
                    "match_datetime_iso": item.get("match_datetime_iso", ""),
                    "match_ids": item.get("match_ids_csv", ""),
                    "matchups": item.get("matchups", ""),
                    "video_id": item.get("video_id", ""),
                    "url": item.get("url", ""),
                    "title": item.get("title", ""),
                    "status": item.get("status", ""),
                    "local_path": item.get("local_path", ""),
                    "size_mb": size_mb,
                    "merged_from": ",".join(item.get("merged_from") or []),
                    "detail": item.get("detail", ""),
                }
            )
        for um in manifest.get("unmatched_matches", []):
            writer.writerow(
                {
                    "record_type": "unmatched_match",
                    "source": "unmatched",
                    "match_date_iso": um.get("match_date_iso", ""),
                    "match_time": um.get("match_time", ""),
                    "match_datetime_iso": um.get("match_datetime_iso", ""),
                    "match_ids": str(um.get("match_id", "")),
                    "matchups": um.get("matchup", ""),
                    "video_id": "",
                    "url": um.get("boxscore_url", ""),
                    "title": "",
                    "status": "no_video_linked",
                    "local_path": "",
                    "size_mb": "",
                    "merged_from": "",
                    "detail": "資料庫與即時頻道探測皆未找到對應 YouTube 影片",
                }
            )

    return json_path, csv_path


def run_downloader(
    *,
    db_url: str = DEFAULT_DB_URL,
    db_path: Path = DEFAULT_DB_PATH,
    no_sync: bool = False,
    output_dir: Path = DEFAULT_OUTPUT_DIR,
    scan_dirs: Optional[Iterable[Path | str]] = None,
    as_of: Optional[str] = None,
    hours_before: float = DEFAULT_HOURS_BEFORE,
    max_height: int = DEFAULT_MAX_HEIGHT,
    fragments: int = DEFAULT_FRAGMENTS,
    sleep_sec: float = DEFAULT_SLEEP_SEC,
    retries: int = DEFAULT_RETRIES,
    limit: Optional[int] = None,
    cookies_path: Optional[str] = None,
    cookies_b64: Optional[str] = None,
    github_token: Optional[str] = None,
    live_yt_discovery: bool = True,
    channel_scan: bool = True,
    channel_scan_days: int = DEFAULT_CHANNEL_SCAN_DAYS,
    yt_cache_path: Path = DEFAULT_YT_CACHE_PATH,
    yt_playlist_limit: int = DEFAULT_YT_PLAYLIST_LIMIT,
    dry_run: bool = False,
    verify_only: bool = False,
    skip_ffprobe: bool = False,
    log_file: Optional[Path] = None,
    home_proxy: bool = False,
    home_proxy_url: str = DEFAULT_HOME_PROXY_URL,
    existing_video_ids_file: Optional[Path] = None,
    pot_server_url: Optional[str] = None,
    pending_path: Path = DEFAULT_CHANNEL_SCAN_PENDING_PATH,
    staging_dir: Path = DEFAULT_STAGING_DIR,
    max_new_downloads: Optional[int] = None,
    min_free_gb: float = 0.0,
) -> int:
    """執行未開賽比賽影片下載主流程，回傳程序結束碼。"""
    logger = RunLogger(
        log_file=log_file,
        secrets=[github_token, cookies_b64],
    )
    try:
        out_dir = Path(output_dir)
        if verify_only:
            code, _ = verify_existing_videos(
                out_dir,
                skip_ffprobe=skip_ffprobe,
                logger=logger,
            )
            return code

        now_taipei = resolve_taipei_now(as_of)
        cutoff_dt = compute_cutoff_datetime(now_taipei, hours_before=hours_before)
        resolved_db = Path(db_path)
        extra_scan_dirs = _parse_scan_dirs(cli_dirs=scan_dirs)
        all_scanned_dirs = _dedupe_dirs([out_dir, *extra_scan_dirs])
        remote_video_ids, remote_filename_sizes = load_existing_inventory(
            existing_video_ids_file
        )

        logger.log("=" * 60)
        logger.log("【雲端未開賽比賽影片下載器】啟動")
        logger.log(f"  執行基準時間（台灣時間）：{now_taipei.strftime('%Y-%m-%d %H:%M:%S %z')}")
        logger.log(
            f"  篩選截止時間（{hours_before:g} 小時前）："
            f"{cutoff_dt.strftime('%Y-%m-%d %H:%M:%S %z')}（篩選比賽時間 <= 截止時間且未開賽）"
        )
        logger.log(f"  輸出目錄：{out_dir}")
        if extra_scan_dirs:
            logger.log(
                f"  額外防重掃描目錄：{', '.join(str(p) for p in extra_scan_dirs)}"
            )
        if remote_video_ids:
            logger.log(
                f"  遠端既有影片清單：{existing_video_ids_file}（共 {len(remote_video_ids)} 支）"
            )
        if pot_server_url:
            logger.log(f"  PO Token 服務位址：{pot_server_url}")

        if not no_sync:
            logger.log(f"[*] 正在從 GitHub 同步最新資料庫：{db_url}")
            sync_db_from_github(
                db_url,
                resolved_db,
                github_token=github_token,
            )
            logger.log(f"[+] 資料庫已同步並通過結構驗證：{resolved_db}")
        else:
            validate_sqlite_db(resolved_db)
            logger.log(f"[*] 使用本機資料庫（--no-sync）：{resolved_db}")

        video_targets, unmatched_matches = query_unplayed_matches_before_cutoff(
            resolved_db,
            cutoff_dt,
        )

        live_discovered_cnt = 0
        if unmatched_matches and live_yt_discovery:
            discovered_videos, unmatched_matches = discover_live_youtube_for_unmatched(
                resolved_db,
                unmatched_matches,
                yt_cache_path=Path(yt_cache_path),
                playlist_limit=yt_playlist_limit,
                logger=logger,
                pot_server_url=pot_server_url,
            )
            if discovered_videos:
                existing_vids = {v["video_id"] for v in video_targets}
                for dv in discovered_videos:
                    if dv["video_id"] not in existing_vids:
                        video_targets.append(dv)
                        existing_vids.add(dv["video_id"])
                        live_discovered_cnt += 1
                video_targets.sort(
                    key=lambda item: (item.get("match_datetime_iso") or "", item["video_id"])
                )

        channel_scan_cnt = 0
        if channel_scan:
            scan_targets = scan_channel_new_pirate_videos(
                exclude_video_ids={v["video_id"] for v in video_targets},
                output_dir=out_dir,
                scan_dirs=extra_scan_dirs,
                today=now_taipei.date(),
                scan_days=channel_scan_days,
                yt_cache_path=Path(yt_cache_path),
                playlist_limit=yt_playlist_limit,
                logger=logger,
                pending_path=Path(pending_path),
                remote_existing_video_ids=remote_video_ids,
                pot_server_url=pot_server_url,
            )
            if scan_targets:
                video_targets.extend(scan_targets)
                channel_scan_cnt = len(scan_targets)
                video_targets.sort(
                    key=lambda item: (item.get("match_datetime_iso") or "", item["video_id"])
                )

        if limit is not None and limit > 0:
            video_targets = video_targets[:limit]

        logger.log(
            f"[*] 最終目標清單：可下載 YouTube 影片 {len(video_targets)} 支"
            f"（DB 既有 {len(video_targets) - live_discovered_cnt - channel_scan_cnt} 支"
            f" + 即時探測 {live_discovered_cnt} 支 + 頻道新片掃描 {channel_scan_cnt} 支），"
            f"仍無影片連結之未開賽場次 {len(unmatched_matches)} 筆。"
        )

        # 2026-12-29 patch: DB 同場多連結合併分組與已合併偵測。
        merge_groups = _find_merged_groups(video_targets)
        merge_group_vids = {
            it["video_id"] for items in merge_groups.values() for it in items
        }
        prev_manifest_videos: list[dict[str, Any]] = []
        prev_manifest_path = out_dir / "download_manifest.json"
        if prev_manifest_path.is_file():
            try:
                prev_manifest_videos = (
                    json.loads(prev_manifest_path.read_text(encoding="utf-8")).get(
                        "videos"
                    )
                    or []
                )
            except (OSError, json.JSONDecodeError):
                prev_manifest_videos = []
        merged_exists_by_vid: dict[str, Path] = {}
        for merged_from_key, items in merge_groups.items():
            logger.log(
                f"[*] 同場多連結（match_id={items[0].get('match_id')}，"
                f"{items[0]['match_date_iso']} {items[0].get('matchups', '')}）："
                f"{' + '.join(merged_from_key)}，下載後合併為 "
                f"{build_output_filename(items[0]['match_date_iso'], items[0]['video_id'])}"
            )
            existing_merged = _merged_output_already_exists(
                out_dir,
                items,
                prev_manifest_videos,
                skip_ffprobe=skip_ffprobe,
                remote_filename_sizes=remote_filename_sizes,
            )
            if existing_merged is not None:
                for it in items:
                    merged_exists_by_vid[it["video_id"]] = existing_merged
                logger.log(f"    合併檔已存在，整組略過：{existing_merged}")

        if unmatched_matches:
            logger.log("[-] 以下未開賽場次目前仍無對應 YouTube 影片連結（已列入報告提醒）：")
            for um in unmatched_matches:
                logger.log(
                    f"    - {um['match_date_iso']} {um['match_time']} | {um['matchup']} "
                    f"(match_id={um['match_id']})"
                )

        if not dry_run and video_targets:
            dep_err = _check_runtime_dependencies(skip_ffprobe=skip_ffprobe)
            if dep_err:
                logger.log(f"❌ {dep_err}")
                return 1

        free_gb = _get_disk_free_gb(out_dir)
        if free_gb is not None:
            logger.log(f"[*] 目標磁碟可用空間：約 {free_gb:.2f} GB")

        video_records: list[dict[str, Any]] = []
        downloaded_cnt = 0
        skipped_cnt = 0
        failed_cnt = 0
        deferred_cnt = 0
        auth_or_bot_failures = 0
        format_degraded_failures = 0

        if dry_run:
            for idx, item in enumerate(video_targets, start=1):
                vid = item["video_id"]
                merged_existing = merged_exists_by_vid.get(vid)
                existing = merged_existing or find_existing_valid_video(
                    out_dir,
                    item["match_date_iso"],
                    vid,
                    scan_dirs=extra_scan_dirs,
                    skip_ffprobe=True,
                )
                is_remote_single = (
                    existing is None
                    and vid not in merge_group_vids
                    and vid in remote_video_ids
                )
                src_tag = item.get("source", "db")
                if existing is not None:
                    skipped_cnt += 1
                    status = "skipped_existing"
                    local_size = existing.stat().st_size if existing.is_file() else int(remote_filename_sizes.get(existing.name, 0))
                    detail = (
                        f"同場合併檔已存在：{existing}"
                        if merged_existing is not None
                        else f"本機空間已存在：{existing}"
                    )
                elif is_remote_single:
                    skipped_cnt += 1
                    status = "skipped_existing"
                    expected_name = build_output_filename(item["match_date_iso"], vid)
                    local_size = int(remote_filename_sizes.get(expected_name, 0))
                    detail = f"Google Drive 已存在（video_id={vid}）"
                else:
                    local_size = 0
                    status = "dry_run"
                    if src_tag == "channel_scan":
                        detail = "頻道新片掃描列入（不等 DB），dry-run 預檢待下載"
                    elif src_tag == "live_youtube_discovery":
                        detail = (
                            f"即時頻道探測配對 ({item.get('match_confidence', '')}分: "
                            f"{item.get('match_reason', '')})"
                        )
                    elif vid in merge_group_vids:
                        detail = (
                            "dry-run 預檢待下載（同場多連結分段，"
                            f"合併來源 {','.join(item.get('merged_from') or [])}）"
                        )
                    else:
                        detail = "dry-run 預檢待下載"
                logger.log(
                    f"  [{idx}/{len(video_targets)}] ({status} | {src_tag}) {item['match_date_iso']} "
                    f"{item['match_time']} | {vid} | {item['url']} | {item['title']}"
                )
                video_records.append(
                    {
                        **item,
                        "status": status,
                        "local_path": str(existing) if existing and existing.is_file() else "",
                        "size_bytes": local_size,
                        "detail": detail,
                    }
                )
        elif video_targets:
            if home_proxy:
                if ensure_home_chain_proxy(home_proxy_url):
                    logger.log(
                        f"[*] 家裡網路出口已就緒：下載將經 {home_proxy_url} 走家裡 IP"
                        "（免 cookies），失敗時自動切直連＋cookies 備援。"
                    )
                else:
                    logger.log(
                        "[!] 家裡網路出口（本機鏈式代理）啟動失敗，"
                        "本次改走直連＋cookies 路線。"
                    )
                    home_proxy = False
            with tempfile.TemporaryDirectory(prefix="pirates_cookies_") as cookie_td:
                working_cookies = prepare_working_cookies(
                    cookies_path,
                    cookies_b64,
                    Path(cookie_td),
                )
                if working_cookies is not None:
                    logger.log("[*] 已建立唯讀隔離 Cookie 工作副本供 yt-dlp 使用。")

                total = len(video_targets)
                new_attempt_cnt = 0
                started_merge_groups: set[tuple[str, ...]] = set()
                stop_reason: Optional[str] = None
                for idx, item in enumerate(video_targets, start=1):
                    vid = item["video_id"]
                    mdate = item["match_date_iso"]
                    group_key = tuple(item.get("merged_from") or ())
                    in_active_merge_group = (
                        vid in merge_group_vids and group_key in started_merge_groups
                    )
                    merged_existing = merged_exists_by_vid.get(vid)
                    if merged_existing is not None:
                        # 合併檔已存在：整組略過，不因分段檔已移除而重下載。
                        skipped_cnt += 1
                        is_primary = bool(item.get("merge_primary"))
                        if is_primary:
                            size_bytes = (
                                int(merged_existing.stat().st_size)
                                if merged_existing.is_file()
                                else int(remote_filename_sizes.get(merged_existing.name, 0))
                            )
                        else:
                            size_bytes = 0
                        logger.log(
                            f"  [{idx}/{total}] ⏭️ 同場合併檔已存在，略過分段："
                            f"{vid} -> {merged_existing.name}"
                        )
                        video_records.append(
                            {
                                **item,
                                "status": "skipped_existing",
                                "local_path": str(merged_existing) if merged_existing.is_file() else "",
                                "size_bytes": size_bytes,
                                "detail": "同場多連集合併檔已存在且驗收通過，整組略過",
                            }
                        )
                        continue
                    existing = find_existing_valid_video(
                        out_dir,
                        mdate,
                        vid,
                        scan_dirs=extra_scan_dirs,
                        skip_ffprobe=skip_ffprobe,
                    )
                    if existing is not None:
                        skipped_cnt += 1
                        size_bytes = int(existing.stat().st_size)
                        logger.log(
                            f"  [{idx}/{total}] ⏭️ 略過已下載檔案（本機空間已存在）：{existing} "
                            f"({size_bytes / (1024 * 1024):.1f} MB)"
                        )
                        video_records.append(
                            {
                                **item,
                                "status": "skipped_existing",
                                "local_path": str(existing),
                                "size_bytes": size_bytes,
                                "detail": (
                                    "本機空間已存在且驗收通過（同場多連結分段，待合併）"
                                    if vid in merge_group_vids
                                    else "本機空間已存在且驗收通過"
                                ),
                            }
                        )
                        continue

                    if vid not in merge_group_vids and vid in remote_video_ids:
                        skipped_cnt += 1
                        expected_name = build_output_filename(mdate, vid)
                        size_bytes = int(remote_filename_sizes.get(expected_name, 0))
                        logger.log(
                            f"  [{idx}/{total}] ⏭️ 略過遠端已存在影片（Google Drive）：{vid}"
                        )
                        video_records.append(
                            {
                                **item,
                                "status": "skipped_existing",
                                "local_path": "",
                                "size_bytes": size_bytes,
                                "detail": f"Google Drive 已存在（video_id={vid}）",
                            }
                        )
                        continue

                    if stop_reason is not None and not in_active_merge_group:
                        deferred_cnt += 1
                        video_records.append(
                            {
                                **item,
                                "status": "deferred",
                                "local_path": "",
                                "size_bytes": 0,
                                "detail": stop_reason,
                            }
                        )
                        continue

                    if (
                        max_new_downloads is not None
                        and max_new_downloads > 0
                        and new_attempt_cnt >= max_new_downloads
                        and not in_active_merge_group
                    ):
                        stop_reason = f"已達單輪新下載上限（--max-new-downloads {max_new_downloads}），留待下次執行"
                        logger.log(f"  [!] {stop_reason}")
                        deferred_cnt += 1
                        video_records.append(
                            {
                                **item,
                                "status": "deferred",
                                "local_path": "",
                                "size_bytes": 0,
                                "detail": stop_reason,
                            }
                        )
                        continue

                    if min_free_gb and min_free_gb > 0 and not in_active_merge_group:
                        cur_free_gb = _get_disk_free_gb(out_dir)
                        if cur_free_gb is not None and cur_free_gb < min_free_gb:
                            stop_reason = (
                                f"磁碟可用空間不足（{cur_free_gb:.2f} GB < {min_free_gb:.2f} GB），"
                                "提前止損留待下次執行"
                            )
                            logger.log(f"  [!] {stop_reason}")
                            deferred_cnt += 1
                            video_records.append(
                                {
                                    **item,
                                    "status": "deferred",
                                    "local_path": "",
                                    "size_bytes": 0,
                                    "detail": stop_reason,
                                }
                            )
                            continue

                    new_attempt_cnt += 1
                    if vid in merge_group_vids and group_key:
                        started_merge_groups.add(group_key)

                    logger.log(
                        f"  [{idx}/{total}] ⬇️ 開始下載 ({item.get('source', 'db')})："
                        f"{mdate} {item['match_time']} | {vid} | {item['title']}"
                    )
                    res = download_single_video(
                        vid,
                        mdate,
                        out_dir,
                        max_height=max_height,
                        fragments=fragments,
                        retries=retries,
                        working_cookies=working_cookies,
                        skip_ffprobe=skip_ffprobe,
                        staging_parent=Path(staging_dir),
                        logger=logger,
                        home_proxy_url=home_proxy_url if home_proxy else None,
                        pot_server_url=pot_server_url,
                    )
                    if res["ok"]:
                        saved_path: Path = res["path"]
                        ver = res["verify"]
                        size_bytes = int(ver["size_bytes"])
                        logger.log(
                            f"      ✅ 下載並驗收成功：{saved_path.name} "
                            f"({size_bytes / (1024 * 1024):.1f} MB)"
                        )
                        if vid in merge_group_vids:
                            # 合併組分段先標 pending：Drive 同步只上傳
                            # status=downloaded，確保不把分段檔上傳；
                            # 全組齊全合併後才把合併檔標 downloaded。
                            video_records.append(
                                {
                                    **item,
                                    "status": "downloaded_segment_pending_merge",
                                    "local_path": str(saved_path),
                                    "size_bytes": size_bytes,
                                    "detail": (
                                        f"{ver.get('reason', 'OK')}；同場多連結分段，"
                                        f"待合併（來源 {','.join(item.get('merged_from') or [])}）"
                                    ),
                                }
                            )
                        else:
                            downloaded_cnt += 1
                            video_records.append(
                                {
                                    **item,
                                    "status": "downloaded",
                                    "local_path": str(saved_path),
                                    "size_bytes": size_bytes,
                                    "detail": ver.get("reason", "OK"),
                                }
                            )
                    else:
                        failed_cnt += 1
                        err_msg = str(res["error"])
                        if _is_youtube_bot_or_auth_error(err_msg):
                            auth_or_bot_failures += 1
                        if _is_format_degraded_error(err_msg):
                            format_degraded_failures += 1
                        logger.log(f"      ❌ 下載失敗：{vid} -> {err_msg}")
                        video_records.append(
                            {
                                **item,
                                "status": "failed",
                                "local_path": "",
                                "size_bytes": 0,
                                "detail": err_msg,
                            }
                        )

                    if idx < total and sleep_sec > 0:
                        jitter = random.uniform(0.0, 1.0)
                        wait_s = sleep_sec + jitter
                        logger.log(f"      ⏳ 禮貌間隔 {wait_s:.1f}s...")
                        time.sleep(wait_s)

        # 2026-12-29 patch: 同場多連結分段全數齊全後合併；任一分段失敗或尚未下載則不合併。
        merged_groups_done = 0
        merge_failed_cnt = 0
        if not dry_run and merge_groups:
            records_by_vid = {r["video_id"]: r for r in video_records}
            for merged_from_key, items in merge_groups.items():
                if items[0]["video_id"] in merged_exists_by_vid:
                    continue
                group_records = [records_by_vid[it["video_id"]] for it in items]
                if any(r["status"] in ("failed", "deferred") or not r.get("local_path") for r in group_records):
                    if any(r["status"] == "failed" for r in group_records):
                        logger.log(
                            f"[!] 同場多連結 {' + '.join(merged_from_key)} 有分段下載失敗，"
                            "本次不合併、不產出半成品，保留暫存下次續傳補齊再合併。"
                        )
                    continue
                segment_paths = [Path(r["local_path"]) for r in group_records]
                primary = items[0]
                merged_path = out_dir / build_output_filename(
                    primary["match_date_iso"], primary["video_id"]
                )
                logger.log(
                    f"[*] 合併同場 {len(items)} 支分段（match_id={primary.get('match_id')}）："
                    f"{' + '.join(merged_from_key)} -> {merged_path.name}"
                )
                merge_res = merge_segment_files(
                    segment_paths, merged_path, logger=logger
                )
                if not merge_res["ok"]:
                    merge_failed_cnt += 1
                    logger.log(f"      ❌ 合併失敗：{merge_res['error']}")
                    for r in group_records:
                        r["detail"] = (
                            f"{r.get('detail', '')}；合併失敗：{merge_res['error']}"
                        )
                    continue
                merged_groups_done += 1
                for pos, (it, r) in enumerate(zip(items, group_records)):
                    if pos == 0:
                        r["status"] = "downloaded"
                        r["local_path"] = str(merged_path)
                        r["size_bytes"] = int(merge_res["size_bytes"])
                        r["detail"] = (
                            f"同場 {len(items)} 支合併完成（{merge_res['method']}，"
                            f"{float(merge_res['duration_sec'] or 0):.1f}s）；"
                            f"merged_from={','.join(merged_from_key)}"
                        )
                    else:
                        segment_path = segment_paths[pos]
                        r["status"] = "merged_segment"
                        r["local_path"] = str(merged_path)
                        r["size_bytes"] = 0
                        r["detail"] = (
                            f"已合併入 {merged_path.name}"
                            f"（merged_from={','.join(merged_from_key)}），分段不上傳 Drive"
                        )
                        # 只移除輸出目錄內的分段檔；掃描目錄找到的檔案不動。
                        if (
                            segment_path.parent == out_dir
                            and segment_path.name
                            == build_output_filename(
                                it["match_date_iso"], it["video_id"]
                            )
                            and segment_path != merged_path
                        ):
                            segment_path.unlink(missing_ok=True)
                            logger.log(f"      已移除本機分段檔：{segment_path.name}")
            # 合併後依最終 status 重算計數（downloaded 只含可上傳的合併檔/單支）。
            downloaded_cnt = sum(
                1 for r in video_records if r["status"] == "downloaded"
            )
            skipped_cnt = sum(
                1 for r in video_records if r["status"] == "skipped_existing"
            )
            failed_cnt = sum(1 for r in video_records if r["status"] == "failed")

        manifest = {
            "generated_at_taipei": datetime.now(TAIPEI_TZ).isoformat(),
            "executed_at_taipei": now_taipei.isoformat(),
            "cutoff_at_taipei": cutoff_dt.isoformat(),
            "hours_before": float(hours_before),
            "as_of_date": now_taipei.strftime("%Y-%m-%d"),
            "db_path": str(resolved_db),
            "db_synced_from": None if no_sync else db_url,
            "pot_server_url": pot_server_url,
            "existing_video_ids_file": str(existing_video_ids_file) if existing_video_ids_file else None,
            "max_new_downloads": max_new_downloads,
            "min_free_gb": float(min_free_gb),
            "live_yt_discovery": bool(live_yt_discovery),
            "channel_scan": bool(channel_scan),
            "channel_scan_days": int(channel_scan_days),
            "output_dir": str(out_dir),
            "scanned_dirs": [str(p) for p in all_scanned_dirs],
            "dry_run": dry_run,
            "summary": {
                "target_videos": len(video_targets),
                "live_discovered_videos": live_discovered_cnt,
                "channel_scan_videos": channel_scan_cnt,
                "downloaded": downloaded_cnt,
                "skipped_existing": skipped_cnt,
                "failed": failed_cnt,
                "deferred": deferred_cnt,
                "auth_or_bot_failures": auth_or_bot_failures,
                "format_degraded_failures": format_degraded_failures,
                "merged_groups": merged_groups_done,
                "merge_failed": merge_failed_cnt,
                "merged_segment_videos": sum(
                    1 for r in video_records if r["status"] == "merged_segment"
                ),
                "pending_merge_videos": sum(
                    1
                    for r in video_records
                    if r["status"] == "downloaded_segment_pending_merge"
                ),
                "unmatched_unplayed_matches": len(unmatched_matches),
            },
            "videos": video_records,
            "unmatched_matches": unmatched_matches,
        }
        json_path, csv_path = write_reports(out_dir, manifest)

        logger.log("=" * 60)
        logger.log(
            f"[完成摘要] 目標 {len(video_targets)} 支（即時撈出 {live_discovered_cnt} 支、頻道新片 {channel_scan_cnt} 支）| "
            f"新下載 {downloaded_cnt} 支 | 略過既有 {skipped_cnt} 支 | 失敗 {failed_cnt} 支 | "
            f"仍無影片場次 {len(unmatched_matches)} 筆"
        )
        if merged_groups_done or merge_failed_cnt:
            logger.log(
                f"  同場合併：完成 {merged_groups_done} 組、失敗 {merge_failed_cnt} 組"
            )
        logger.log(f"  JSON 清單：{json_path}")
        logger.log(f"  CSV 報告：{csv_path}")
        return 1 if failed_cnt > 0 or merge_failed_cnt > 0 else 0
    finally:
        logger.close()


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    """解析 CLI 參數並支援環境變數預設值。"""
    parser = argparse.ArgumentParser(
        description="Meta Muse VM：下載執行當下 3 小時前且未開賽之比賽 YouTube 影片"
    )
    parser.add_argument(
        "--db-url",
        default=os.environ.get("PIRATES_DB_URL", DEFAULT_DB_URL),
        help="DB 同步來源網址（預設 pipeline_state.json 指標，經 GitHub Releases 下載；亦可直接給 .db 網址）",
    )
    parser.add_argument(
        "--db-path",
        type=Path,
        default=DEFAULT_DB_PATH,
        help="本機 SQLite 資料庫路徑（預設 work/pirates.db）",
    )
    parser.add_argument(
        "--no-sync",
        action="store_true",
        help="略過從 GitHub 同步，直接讀取 --db-path 本機資料庫",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path(os.environ.get("MUSE_DOWNLOAD_DIR", str(DEFAULT_OUTPUT_DIR))),
        help="下載影片與報告輸出目錄（預設 downloads/unplayed_matches）",
    )
    parser.add_argument(
        "--scan-dirs",
        action="append",
        default=[],
        help="額外遞迴掃描已下載影片之 Muse VM 目錄（可重複指定，避免重複下載）",
    )
    parser.add_argument(
        "--as-of",
        default=None,
        help="覆寫執行基準時間（支援 YYYY-MM-DD HH:MM、ISO-8601 或 YYYY-MM-DD，預設台灣時間現在）",
    )
    parser.add_argument(
        "--hours-before",
        type=float,
        default=DEFAULT_HOURS_BEFORE,
        help=f"篩選比賽時間在執行當下幾小時以前（預設 {DEFAULT_HOURS_BEFORE:g} 小時）",
    )
    parser.add_argument(
        "--no-live-yt-discovery",
        action="store_true",
        help="停用即時 YouTube 官方頻道探測與現場配對，僅讀取資料庫既有 match_videos",
    )
    parser.add_argument(
        "--no-channel-scan",
        action="store_true",
        help="停用頻道新片掃描（預設開啟：兩官方頻道最近 N 天小海盜新片不等 DB 直接下載）",
    )
    parser.add_argument(
        "--channel-scan-days",
        type=int,
        default=DEFAULT_CHANNEL_SCAN_DAYS,
        help=f"頻道新片掃描回溯天數（預設 {DEFAULT_CHANNEL_SCAN_DAYS} 天）",
    )
    parser.add_argument(
        "--yt-cache-path",
        type=Path,
        default=DEFAULT_YT_CACHE_PATH,
        help="即時 YouTube 探測影片中繼資料本地快取路徑（預設 work/live_yt_cache.json）",
    )
    parser.add_argument(
        "--yt-playlist-limit",
        type=int,
        default=DEFAULT_YT_PLAYLIST_LIMIT,
        help=f"即時探測各官方頻道頁籤掃描筆數上限（預設 {DEFAULT_YT_PLAYLIST_LIMIT}）",
    )
    parser.add_argument(
        "--max-height",
        type=int,
        default=DEFAULT_MAX_HEIGHT,
        help=f"影片最高解析度（預設 {DEFAULT_MAX_HEIGHT}）",
    )
    parser.add_argument(
        "--fragments",
        type=int,
        default=DEFAULT_FRAGMENTS,
        help=f"yt-dlp 併發分片數（預設 {DEFAULT_FRAGMENTS}）",
    )
    parser.add_argument(
        "--sleep-sec",
        type=float,
        default=DEFAULT_SLEEP_SEC,
        help=f"每支影片下載間隔基礎秒數（預設 {DEFAULT_SLEEP_SEC}）",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=DEFAULT_RETRIES,
        help=f"單支影片失敗重試次數（預設 {DEFAULT_RETRIES}）",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="限制單次最多處理支數（適合測試）",
    )
    parser.add_argument(
        "--cookies",
        default=os.environ.get("YT_COOKIES_PATH", ""),
        help="YouTube cookies.txt 路徑（會複製為唯讀工作副本使用）",
    )
    parser.add_argument(
        "--home-proxy",
        action="store_true",
        help="下載改走家裡網路出口（本機鏈式代理 -> Tailscale -> NAS proxy.py，免 cookies），失敗自動切直連＋cookies 備援",
    )
    parser.add_argument(
        "--home-proxy-url",
        default=DEFAULT_HOME_PROXY_URL,
        help=f"本機鏈式代理位址（預設 {DEFAULT_HOME_PROXY_URL}）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="僅查詢篩選結果與輸出報告清單，不實際下載影片",
    )
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="僅驗收輸出目錄既有 .mp4 檔案完整性",
    )
    parser.add_argument(
        "--skip-ffprobe",
        action="store_true",
        help="略過 ffprobe 雙軌驗收（僅檢查檔案大小 > 1MB）",
    )
    parser.add_argument(
        "--existing-video-ids-file",
        type=Path,
        default=None,
        help="遠端（如 Google Drive）既有影片清單 JSON 路徑，用於乾淨 Runner 防重複下載",
    )
    parser.add_argument(
        "--pot-server-url",
        default=os.environ.get("BGUTIL_POT_SERVER_URL") or None,
        help="bgutil-ytdlp-pot-provider HTTP Server 位址（如 http://127.0.0.1:4416）",
    )
    parser.add_argument(
        "--pending-path",
        type=Path,
        default=DEFAULT_CHANNEL_SCAN_PENDING_PATH,
        help="頻道新片掃描 pending 清單 JSON 路徑（預設 work/channel_scan_pending.json）",
    )
    parser.add_argument(
        "--staging-dir",
        type=Path,
        default=DEFAULT_STAGING_DIR,
        help="下載可續傳暫存目錄路徑（預設 work/staging）",
    )
    parser.add_argument(
        "--max-new-downloads",
        type=int,
        default=None,
        help="限制單輪實際新下載／嘗試支數（略過既有影片不計入配額）",
    )
    parser.add_argument(
        "--min-free-gb",
        type=float,
        default=0.0,
        help="每支新下載前檢查可用磁碟空間下限（GB，0 表示不限制）",
    )
    parser.add_argument(
        "--log-file",
        type=Path,
        default=None,
        help="將執行日誌額外寫入指定檔案路徑",
    )
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    scan_dirs = _parse_scan_dirs(
        cli_dirs=args.scan_dirs,
        env_dirs=os.environ.get("MUSE_EXISTING_VIDEO_DIRS"),
    )
    return run_downloader(
        db_url=args.db_url,
        db_path=args.db_path,
        no_sync=args.no_sync,
        output_dir=args.output_dir,
        scan_dirs=scan_dirs,
        as_of=args.as_of,
        hours_before=args.hours_before,
        max_height=args.max_height,
        fragments=args.fragments,
        sleep_sec=args.sleep_sec,
        retries=args.retries,
        limit=args.limit,
        cookies_path=args.cookies or None,
        cookies_b64=os.environ.get("YT_COOKIES_BASE64") or None,
        github_token=os.environ.get("GITHUB_TOKEN") or None,
        live_yt_discovery=not args.no_live_yt_discovery,
        channel_scan=not args.no_channel_scan,
        channel_scan_days=args.channel_scan_days,
        yt_cache_path=args.yt_cache_path,
        yt_playlist_limit=args.yt_playlist_limit,
        dry_run=args.dry_run,
        verify_only=args.verify_only,
        skip_ffprobe=args.skip_ffprobe,
        log_file=args.log_file,
        home_proxy=args.home_proxy,
        home_proxy_url=args.home_proxy_url,
        existing_video_ids_file=args.existing_video_ids_file,
        pot_server_url=args.pot_server_url,
        pending_path=args.pending_path,
        staging_dir=args.staging_dir,
        max_new_downloads=args.max_new_downloads,
        min_free_gb=args.min_free_gb,
    )


if __name__ == "__main__":
    sys.exit(main())
