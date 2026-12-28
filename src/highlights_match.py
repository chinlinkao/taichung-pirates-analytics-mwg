"""賽事精華影片檔名解析、三層賽程配對、自動標題組裝與報表匯出模組 (src/highlights_match.py)。

功能職責：
- 純離線讀取本地註冊表 data/highlight_videos.json 與 SQLite data/pirates.db
- 解析標準／精簡精華影片檔名（及選填上層場次資料夾名稱）
- 依三層優先級配對賽程：
  1. 第一層（精準鍵）：原完整比賽 YouTube video_id、官網場次 ID (id9685)、資料庫場次 ID (match157/m157)
  2. 第二層（標準人類可讀檔名）：嚴格同日 match_date_iso + league_id + 層級 + 賽制/組別 + 雙隊名 + 時間提示
  3. 第三層（人工覆寫）：data/highlight_manual_overrides.csv (bind / unbind / ignore)
- 自動組裝 YouTube 標題與說明欄（預先查詢 pirates.db，超過 100 字元安全截斷）
- 將結果冪等寫入 highlight_videos 與 match_highlights（完全隔離 match_videos 與 player_video_clips）
- 匯出對照報表 data/highlight_match_mapping_report.csv (utf-8-sig)
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sqlite3
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any, Optional

# 支援直接執行腳本時能匯入根目錄模組
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.db import DEFAULT_DB_PATH, get_db_connection, init_db
from src.youtube_match import (
    OVERRIDES_HEADERS,
    MatchEvent,
    _format_duration,
    _norm_basic,
    _parse_hhmm_minutes,
    _part_sort_num,
    _pirate_side_score,
    _teams_match_score,
    load_manual_overrides,
    load_match_events,
)
from src.youtube_sync import extract_part_label

DEFAULT_HIGHLIGHTS_CACHE_PATH = Path("data/highlight_videos.json")
DEFAULT_HIGHLIGHT_OVERRIDES_PATH = Path("data/highlight_manual_overrides.csv")
DEFAULT_HIGHLIGHT_REPORT_PATH = Path("data/highlight_match_mapping_report.csv")

KNOWN_VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".m4v", ".webm", ".avi"}
_COMMON_NON_VIDEO_ID_TOKENS = {"highlights", "highlight", "baseball", "pirates"}


def load_highlights_cache(
    cache_path: Path | str = DEFAULT_HIGHLIGHTS_CACHE_PATH,
) -> dict[str, Any]:
    """讀取本地精華影片註冊表 JSON；若不存在則回傳初始結構。"""
    path = Path(cache_path)
    if not path.exists():
        return {"schema_version": "1.0.0", "updated_at": None, "videos": {}}
    with open(path, mode="r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        return {"schema_version": "1.0.0", "updated_at": None, "videos": {}}
    data.setdefault("schema_version", "1.0.0")
    data.setdefault("updated_at", None)
    if not isinstance(data.get("videos"), dict):
        data["videos"] = {}
    return data


def save_highlights_cache(
    cache_path: Path | str,
    data: dict[str, Any],
) -> None:
    """以原子替換方式寫入本地精華影片註冊表 JSON，避免中斷損毀。"""
    path = Path(cache_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    with open(tmp_path, mode="w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp_path, path)


def _strip_video_extension(name: str) -> str:
    p = Path(name)
    if p.suffix.lower() in KNOWN_VIDEO_EXTENSIONS:
        return p.stem
    return name


def _extract_valid_date(year_s: str, month_s: str, day_s: str) -> Optional[str]:
    try:
        d = date(int(year_s), int(month_s), int(day_s))
    except ValueError:
        return None
    if not (2000 <= d.year <= 2099):
        return None
    return d.isoformat()


def _is_plausible_yt_id(token: str) -> bool:
    if len(token) != 11:
        return False
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", token):
        return False
    if token.isdigit():
        return False
    if token.lower() in _COMMON_NON_VIDEO_ID_TOKENS:
        return False
    if not re.search(r"[A-Za-z]", token):
        return False
    # 排除純英文單字（一般 YouTube 11 碼幾乎皆含大小寫混排、數字或 -/_）
    if token.isalpha() and (token.islower() or token.isupper()):
        return False
    return True


_STRUCTURED_DATE_WITH_ID_PREFIX_RE = re.compile(
    r"^(?:20\d{2}[-./]?\d{2}[-./]?\d{2})_(?:(?:id|match|m)[_-]?\d{1,6}|\d{3,6})_",
    re.IGNORECASE,
)
_STRUCTURED_DATE_ONLY_PREFIX_RE = re.compile(
    r"^(?:20\d{2}[-./]?\d{2}[-./]?\d{2})_"
)
_STRUCTURED_VID_SEG_RE = re.compile(
    r"^([A-Za-z0-9_-]{11})(?=$|[\s_\[\]()【】.])"
)
_METADATA_SUBTOKEN_RE = re.compile(
    r"^(?:u(?:8|10|12|15)|part\d*|pt\d*|major|minor|highlights?|\d{3,4}p\d*)$",
    re.IGNORECASE,
)


def _is_plausible_structured_yt_id(token: str) -> bool:
    """檢查結構化前綴位置之 11 碼候選字串是否為合法 YouTube video_id。

    除沿用 `_is_plausible_yt_id()` 規則外，當候選含底線 `_` 時，
    額外排除含有常見中繼詞子片段（如 `U12_Major_1`、`Part1_720p3`）的組合。
    """
    if not _is_plausible_yt_id(token):
        return False
    if "_" in token:
        for part in token.split("_"):
            if part and _METADATA_SUBTOKEN_RE.match(part):
                return False
    return True


def _extract_structured_prefix_video_ids(norm: str) -> list[str]:
    """從標準場次命名（`日期_[編號_]video_id_...`）依固定位置萃取 11 碼 video_id。

    支援開頭底線、中段底線、多底線、結尾底線與多段影片連續拼接之 11 碼 ID。
    """
    for prefix_re in (_STRUCTURED_DATE_WITH_ID_PREFIX_RE, _STRUCTURED_DATE_ONLY_PREFIX_RE):
        m_pre = prefix_re.match(norm)
        if not m_pre:
            continue
        pos = m_pre.end()
        extracted: list[str] = []
        seen: set[str] = set()
        while pos < len(norm):
            m_seg = _STRUCTURED_VID_SEG_RE.match(norm[pos:])
            if not m_seg:
                break
            cand = m_seg.group(1)
            if not _is_plausible_structured_yt_id(cand):
                break
            if cand not in seen:
                seen.add(cand)
                extracted.append(cand)
            pos += 11
            if pos < len(norm) and norm[pos] == "_":
                pos += 1
            else:
                break
        if extracted:
            return extracted
    return []


def _parse_single_name(raw_name: str, is_filename: bool = True) -> dict[str, Any]:
    """從單一檔名或資料夾名稱解析所有配對線索。"""
    base = _strip_video_extension(raw_name) if is_filename else raw_name
    norm = _norm_basic(base)

    # 1. Tier 1 精準識別鍵
    site_match_id: Optional[int] = None
    m_site = re.search(r"(?<![A-Za-z0-9])id[_-]?(\d{3,6})(?![A-Za-z0-9])", norm, re.IGNORECASE)
    if m_site:
        site_match_id = int(m_site.group(1))

    db_match_id: Optional[int] = None
    m_db = re.search(
        r"(?<![A-Za-z0-9\u4e00-\u9fff])(?:match|m)[_-]?(\d{1,6})(?![A-Za-z0-9])",
        norm,
        re.IGNORECASE,
    )
    if m_db:
        db_match_id = int(m_db.group(1))

    source_video_ids: list[str] = []
    seen_vid: set[str] = set()

    def _add_vid(candidate: str) -> None:
        if candidate not in seen_vid and _is_plausible_yt_id(candidate):
            seen_vid.add(candidate)
            source_video_ids.append(candidate)

    for m_yt in re.finditer(r"(?<![A-Za-z0-9])yt[_-]([A-Za-z0-9_-]{11})(?![A-Za-z0-9-])", norm):
        _add_vid(m_yt.group(1))
    for m_br in re.finditer(r"[\[\(]([A-Za-z0-9_-]{11})[\]\)]", norm):
        _add_vid(m_br.group(1))
    for svid in _extract_structured_prefix_video_ids(norm):
        _add_vid(svid)
    for tok in re.split(r"[\s_\[\]()【】]+", norm):
        if _is_plausible_yt_id(tok):
            _add_vid(tok)

    # 2. 比賽日期
    match_date_iso: Optional[str] = None
    m_date_sep = re.search(r"(?<!\d)(20\d{2})[-./](\d{1,2})[-./](\d{1,2})(?!\d)", norm)
    if m_date_sep:
        match_date_iso = _extract_valid_date(*m_date_sep.groups())
    if match_date_iso is None:
        m_date_compact = re.search(r"(?<!\d)(20\d{2})(\d{2})(\d{2})(?!\d)", norm)
        if m_date_compact:
            match_date_iso = _extract_valid_date(*m_date_compact.groups())

    # 3. 層級、組別、賽制與分段標記
    upper = norm.upper()
    age_group: Optional[str] = None
    m_age = re.search(r"(?<![A-Z])U(8|10|12|15)(?![0-9])", upper)
    if m_age:
        age_group = f"U{m_age.group(1)}"

    division: Optional[str] = None
    if "大聯盟" in norm:
        division = "大聯盟"
    elif "小聯盟" in norm:
        division = "小聯盟"

    tournament_type: Optional[str] = None
    if "台灣大賽" in norm:
        tournament_type = "台灣大賽"
    elif any(k in norm for k in ("季後賽", "冠軍戰", "季軍戰", "四強", "八強", "決賽", "準決賽")):
        tournament_type = "季後賽"

    part_label = extract_part_label(norm)

    # 4. league_id 與時間提示（從殘餘 Token 抽取，避免與日期或精準鍵混淆）
    cleaned = norm
    if m_date_sep:
        cleaned = cleaned.replace(m_date_sep.group(0), " ")
    elif match_date_iso:
        m_dc = re.search(r"(?<!\d)20\d{6}(?!\d)", cleaned)
        if m_dc:
            cleaned = cleaned.replace(m_dc.group(0), " ")

    cleaned = re.sub(r"(?<![A-Za-z0-9])yt[_-][A-Za-z0-9_-]{11}(?![A-Za-z0-9-])", " ", cleaned)
    for vid in source_video_ids:
        cleaned = re.sub(
            rf"(?<![A-Za-z0-9-]){re.escape(vid)}(?![A-Za-z0-9-])",
            " ",
            cleaned,
        )
    cleaned = re.sub(r"(?<![A-Za-z0-9])id[_-]?\d{3,6}(?![A-Za-z0-9])", " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(
        r"(?<![A-Za-z0-9\u4e00-\u9fff])(?:match|m)[_-]?\d{1,6}(?![A-Za-z0-9])",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )

    match_time_hint: Optional[str] = None
    m_hhmm_colon = re.search(r"(?<!\d)([01]?\d|2[0-3]):([0-5]\d)(?!\d)", cleaned)
    if m_hhmm_colon:
        hh, mm = int(m_hhmm_colon.group(1)), int(m_hhmm_colon.group(2))
        if 6 <= hh <= 22:
            match_time_hint = f"{hh:02d}:{mm:02d}"
            cleaned = cleaned.replace(m_hhmm_colon.group(0), " ", 1)

    league_id: Optional[int] = None
    for tok in re.split(r"[\s_\-\[\]()【】]+", cleaned):
        if not tok.isdigit():
            continue
        if len(tok) == 3:
            val = int(tok)
            if league_id is None and 100 <= val <= 999:
                league_id = val
        elif len(tok) == 4 and match_time_hint is None:
            hh, mm = int(tok[:2]), int(tok[2:])
            if 7 <= hh <= 21 and 0 <= mm <= 59 and not (2020 <= int(tok) <= 2035):
                match_time_hint = f"{hh:02d}:{mm:02d}"

    if league_id is not None:
        cleaned = re.sub(rf"(?<!\d){league_id}(?!\d)", " ", cleaned, count=1)
    if match_time_hint is not None:
        compact_t = match_time_hint.replace(":", "")
        cleaned = re.sub(rf"(?<!\d){compact_t}(?!\d)", " ", cleaned, count=1)

    # 5. 清除賽事標頭與尾綴，切出對戰雙隊
    body = re.sub(r"[【\[][^】\]]+[】\]]", " ", cleaned)
    body = body.replace("_", " ")
    # 移除場次與賽制標籤
    body = re.sub(
        r"(?:四強賽|八強賽|冠軍戰|季軍戰|準決賽|決賽|循環賽[A-Za-z0-9]*組?|[A-Za-z]組)",
        " ",
        body,
    )
    body = re.sub(r"(?<![A-Za-z0-9])G\d+(?![A-Za-z0-9])", " ", body, flags=re.IGNORECASE)
    # 移除連寫或分寫的地區／聯賽／層級／組別前綴（如「台中U12小聯盟」、「台灣大賽U10」）
    body = re.sub(
        r"(?:就是棒|全國社區棒球|春季聯賽|秋季聯賽|春季|秋季|台灣大賽|季後賽|臺中|台中|桃園|高雄|彰化|南投|苗栗)?\s*"
        r"(?:U(?:8|10|12|15))?\s*(?:大聯盟|小聯盟|一般組?)",
        " ",
        body,
        flags=re.IGNORECASE,
    )
    body = re.sub(
        r"(?:臺中|台中|桃園|高雄|台灣大賽|季後賽)?\s*(?<![A-Za-z])U(?:8|10|12|15)(?![0-9])",
        " ",
        body,
        flags=re.IGNORECASE,
    )
    # 移除結尾常見標籤與解析度／集數
    body = re.sub(
        r"(?<![A-Za-z])(?:part|pt\.?)\s*\d+.*$",
        "",
        body,
        flags=re.IGNORECASE,
    )
    body = re.sub(r"(?:^|\s)p\d+(?:\s|$).*$", "", body, flags=re.IGNORECASE)
    body = re.sub(
        r"(?:賽事精華|精華影片|精彩精華|精華|highlights?|pa\s*highlights?|\d{3,4}p\d*|上集|下集|上半場|下半場|\(上\)|\(下\)).*$",
        "",
        body,
        flags=re.IGNORECASE,
    )

    parts = re.split(
        r"\s*(?:(?<![A-Za-z])v\.?s\.?(?![A-Za-z])|對決|\s對\s)\s*",
        body,
        maxsplit=1,
        flags=re.IGNORECASE,
    )
    team_a: Optional[str] = None
    team_b: Optional[str] = None
    if len(parts) == 2:
        raw_a = parts[0].strip(" -–—:：|,，。")
        raw_b = parts[1].strip(" -–—:：|,，。")
        raw_b = re.split(r"\s+(?:\d{4}[/-]\d{1,2}[/-]\d{1,2}|#\S+)", raw_b)[0].strip()
        # 移除隊名之間或尾端殘餘時間與標籤
        raw_b = re.sub(
            r"\s+(?:賽事精華|精華|highlights?|part\s*\d+).*$",
            "",
            raw_b,
            flags=re.IGNORECASE,
        ).strip(" -–—:：|,，。")
        team_a = raw_a or None
        team_b = raw_b or None

    return {
        "site_match_id": site_match_id,
        "db_match_id": db_match_id,
        "source_video_ids": source_video_ids,
        "match_date_iso": match_date_iso,
        "league_id": league_id,
        "match_time_hint": match_time_hint,
        "age_group": age_group,
        "division": division,
        "tournament_type": tournament_type,
        "part_label": part_label,
        "team_a": team_a,
        "team_b": team_b,
        "raw_norm": norm,
    }


def parse_highlight_filename(
    file_name: str,
    parent_folder_name: Optional[str] = None,
) -> dict[str, Any]:
    """解析精華影片檔名；若關鍵欄位缺漏且提供上層資料夾名，則以資料夾名自動補齊。"""
    primary = _parse_single_name(file_name, is_filename=True)
    if not parent_folder_name:
        return primary

    fallback = _parse_single_name(parent_folder_name, is_filename=False)
    merged = dict(primary)
    for key in (
        "site_match_id",
        "db_match_id",
        "match_date_iso",
        "league_id",
        "match_time_hint",
        "age_group",
        "division",
        "tournament_type",
        "part_label",
        "team_a",
        "team_b",
    ):
        if not merged.get(key) and fallback.get(key):
            merged[key] = fallback[key]

    seen_vids = set(merged["source_video_ids"])
    for vid in fallback["source_video_ids"]:
        if vid not in seen_vids:
            seen_vids.add(vid)
            merged["source_video_ids"].append(vid)

    merged["raw_combined"] = f"{primary['raw_norm']} {fallback['raw_norm']}".strip()
    return merged


def _build_tier1_indexes(
    conn: sqlite3.Connection,
    events: list[MatchEvent],
) -> tuple[dict[str, MatchEvent], dict[int, MatchEvent], dict[int, MatchEvent]]:
    """建立 Tier 1 精準查詢索引：source_video_id / site_match_id / db_match_id。"""
    event_by_db_id: dict[int, MatchEvent] = {}
    event_by_site_id: dict[int, MatchEvent] = {}

    for ev in events:
        for m_row in ev.match_rows:
            event_by_db_id[int(m_row["id"])] = ev
        if ev.boxscore_url:
            m_site = re.search(r"[?&]id=(\d+)", ev.boxscore_url)
            if m_site:
                event_by_site_id[int(m_site.group(1))] = ev

    event_by_source_vid: dict[str, MatchEvent] = {}
    has_mv = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='match_videos';"
    ).fetchone()[0]
    if has_mv:
        rows = conn.execute("SELECT match_id, video_id FROM match_videos;").fetchall()
        for row in rows:
            ev = event_by_db_id.get(int(row["match_id"]))
            if ev is not None and row["video_id"] not in event_by_source_vid:
                event_by_source_vid[str(row["video_id"])] = ev

    return event_by_source_vid, event_by_site_id, event_by_db_id


def score_highlight_against_event(
    parsed: dict[str, Any],
    event: MatchEvent,
) -> Optional[tuple[float, str]]:
    """計算精華影片 Tier 2 欄位對單場 MatchEvent 的分數；不相容回傳 None。"""
    p_date = parsed.get("match_date_iso")
    m_date = event.match_date_iso
    if not p_date or not m_date or p_date != m_date:
        return None

    p_age = parsed.get("age_group")
    if p_age and event.age_group and p_age != event.age_group:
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

    score = 40.0
    reasons: list[str] = ["同日"]

    # 聯賽編號 league_id（精準加權）
    p_league = parsed.get("league_id")
    if p_league is not None:
        if p_league == event.league_id:
            score += 20.0
            reasons.append(f"聯賽#{p_league}")
        else:
            score -= 25.0

    if p_age and p_age == event.age_group:
        score += 15.0
        reasons.append(p_age)

    p_tourney = parsed.get("tournament_type")
    if p_tourney == "台灣大賽":
        if event.tournament_type == "台灣大賽":
            score += 10.0
            reasons.append("台灣大賽")
        else:
            score -= 15.0
    elif p_tourney == "季後賽" and event.tournament_type in ("季後賽", "台灣大賽"):
        score += 5.0
        reasons.append("季後賽")

    p_div = parsed.get("division")
    if p_div and event.division in ("大聯盟", "小聯盟"):
        if p_div == event.division:
            score += 5.0
            reasons.append(p_div)
        else:
            score -= 15.0

    # 雙方隊名匹配（最高 +45）
    if vid_is_civil:
        _, ok1 = _pirate_side_score(team_a, event.away_team)
        _, ok2 = _pirate_side_score(team_b, event.home_team)
        _, ok1_rev = _pirate_side_score(team_a, event.home_team)
        _, ok2_rev = _pirate_side_score(team_b, event.away_team)
        if ok1 and ok2:
            score += 45.0
            reasons.append("內戰雙隊吻合")
        elif ok1_rev and ok2_rev:
            score += 40.0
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

        pirate_pts, pirate_ok = _pirate_side_score(vid_pirate, db_pirate)
        if not pirate_ok:
            return None

        order_bonus = 5 if same_order else 0
        score += opp_pts + pirate_pts + order_bonus
        reasons.append(f"對手:{opp_pts}+海盜:{pirate_pts}")

    # 同日時間提示消歧義
    p_min = _parse_hhmm_minutes(parsed.get("match_time_hint"))
    m_min = _parse_hhmm_minutes(event.match_time)
    if p_min is not None and m_min is not None:
        diff_min = abs(p_min - m_min)
        if diff_min <= 30:
            score += 15.0
            reasons.append(f"時間差{diff_min}m")
        elif diff_min <= 75:
            score += 5.0
            reasons.append(f"時間差{diff_min}m")
        elif diff_min > 120:
            score -= 10.0

    return (round(max(0.0, score), 1), " / ".join(reasons))


def resolve_highlight_event(
    conn: sqlite3.Connection,
    file_name: str,
    parent_folder_name: Optional[str] = None,
    events: Optional[list[MatchEvent]] = None,
    indexes: Optional[tuple[dict[str, MatchEvent], dict[int, MatchEvent], dict[int, MatchEvent]]] = None,
) -> dict[str, Any]:
    """執行 Tier 1 -> Tier 2 賽程配對，回傳解析結果、命中 MatchEvent 與配對狀態。"""
    if events is None:
        events = load_match_events(conn)
    if indexes is None:
        indexes = _build_tier1_indexes(conn, events)
    event_by_source_vid, event_by_site_id, event_by_db_id = indexes

    parsed = parse_highlight_filename(file_name, parent_folder_name=parent_folder_name)
    combined_text = parsed.get("raw_combined") or parsed.get("raw_norm") or ""

    # Tier 1-A：比對來源完整比賽 video_id（含精準邊界掃描，支援含底線之 11 碼 ID）
    for src_vid in parsed["source_video_ids"]:
        if src_vid in event_by_source_vid:
            ev = event_by_source_vid[src_vid]
            return {
                "status": "matched",
                "confidence": 100.0,
                "tier": "tier1_video_id",
                "event": ev,
                "parsed": parsed,
                "note": f"Tier1 命中原比賽影片 {src_vid}",
            }

    for known_vid, ev in event_by_source_vid.items():
        if re.search(rf"(?<![A-Za-z0-9-]){re.escape(known_vid)}(?![A-Za-z0-9-])", combined_text):
            return {
                "status": "matched",
                "confidence": 100.0,
                "tier": "tier1_video_id",
                "event": ev,
                "parsed": parsed,
                "note": f"Tier1 命中原比賽影片 {known_vid}",
            }

    # Tier 1-B：官網場次 ID (id9685)
    site_id = parsed.get("site_match_id")
    if site_id is not None and site_id in event_by_site_id:
        ev = event_by_site_id[site_id]
        return {
            "status": "matched",
            "confidence": 100.0,
            "tier": "tier1_site_id",
            "event": ev,
            "parsed": parsed,
            "note": f"Tier1 命中官網場次 id={site_id}",
        }

    # Tier 1-C：資料庫場次 ID (match157 / m157)
    db_id = parsed.get("db_match_id")
    if db_id is not None and db_id in event_by_db_id:
        ev = event_by_db_id[db_id]
        return {
            "status": "matched",
            "confidence": 100.0,
            "tier": "tier1_match_id",
            "event": ev,
            "parsed": parsed,
            "note": f"Tier1 命中資料庫場次 match_id={db_id}",
        }

    # Tier 2：標準檔名嚴格同日比對
    scored: list[tuple[float, MatchEvent, str]] = []
    for ev in events:
        res = score_highlight_against_event(parsed, ev)
        if res is not None:
            scored.append((res[0], ev, res[1]))
    scored.sort(key=lambda item: item[0], reverse=True)

    if scored:
        top_score, top_ev, top_reason = scored[0]
        second_score = scored[1][0] if len(scored) > 1 else -1.0
        if top_score >= 75.0 and (len(scored) == 1 or (top_score - second_score) >= 8.0):
            return {
                "status": "matched",
                "confidence": min(100.0, top_score),
                "tier": "tier2_filename",
                "event": top_ev,
                "parsed": parsed,
                "note": f"Tier2 {top_reason}",
            }
        if top_score >= 55.0:
            cand_desc = f"次高 {min(100.0, second_score)}" if len(scored) > 1 else ""
            return {
                "status": "ambiguous",
                "confidence": min(100.0, top_score),
                "tier": "tier2_filename",
                "event": top_ev,
                "parsed": parsed,
                "note": f"需人工確認 ({top_reason}{'；' + cand_desc if cand_desc else ''})",
            }
        return {
            "status": "unmatched",
            "confidence": None,
            "tier": "tier2_filename",
            "event": None,
            "parsed": parsed,
            "note": f"最高分不足 ({top_score}: {top_reason})",
        }

    if not parsed.get("match_date_iso"):
        reason = "檔名缺少比賽日期且無 Tier 1 精準識別鍵"
    elif not parsed.get("team_a") or not parsed.get("team_b"):
        reason = "檔名無法解析出 vs 對戰雙隊"
    else:
        reason = "資料庫無同日符合隊名與層級之賽程（可能官網尚未公布）"

    return {
        "status": "unmatched",
        "confidence": None,
        "tier": "unmatched",
        "event": None,
        "parsed": parsed,
        "note": reason,
    }


def _truncate_youtube_title(title: str, max_len: int = 100) -> str:
    if len(title) <= max_len:
        return title
    return title[: max_len - 1].rstrip() + "…"


def build_highlight_youtube_metadata(
    file_name: str,
    event: Optional[MatchEvent],
    parsed: dict[str, Any],
) -> tuple[str, str]:
    """依賽程資訊或檔名解析結果自動組裝 YouTube 標題 (<=100字元) 與說明欄。"""
    part_label = parsed.get("part_label")
    part_suffix = f" ({part_label})" if part_label else ""

    if event is not None:
        if event.tournament_type == "台灣大賽":
            tag_prefix = f"{event.year}台灣大賽 {event.age_group}"
        else:
            season_txt = event.season if event.season in ("春季", "秋季") else event.tournament_type
            tag_prefix = f"{event.year}{season_txt} {event.age_group}"

        base_title = f"【{tag_prefix}】{event.away_team} vs {event.home_team} 賽事精華{part_suffix}"
        title = _truncate_youtube_title(base_title, 100)

        score_line = (
            f"{event.away_team} {event.away_score} : {event.home_score} {event.home_team}"
            if event.away_score is not None and event.home_score is not None
            else f"{event.away_team} vs {event.home_team}（未完賽／尚未登錄比分）"
        )
        time_txt = f" {event.match_time}" if event.match_time else ""
        venue_txt = next(
            (r.get("venue") for r in event.match_rows if r.get("venue")),
            None,
        )
        lines = [
            f"聯賽名稱：{event.league_title}",
            f"比賽時間：{event.match_date_iso or '-'}{time_txt}",
            f"對戰比分：{score_line}",
        ]
        if venue_txt:
            lines.append(f"比賽場地：{venue_txt}")
        if event.boxscore_url:
            lines.append(f"官網戰況：{event.boxscore_url}")
        lines.append(f"來源檔案：{file_name}")
        return title, "\n".join(lines)

    # 尚未命中場次之安全後備標題
    age_txt = parsed.get("age_group") or "台中小海盜"
    date_txt = parsed.get("match_date_iso") or ""
    team_a = parsed.get("team_a")
    team_b = parsed.get("team_b")
    if team_a and team_b:
        body = f"{team_a} vs {team_b} 賽事精華{part_suffix}"
    else:
        body = f"{_strip_video_extension(file_name)} 賽事精華{part_suffix}"
    header = f"【{date_txt} {age_txt}】".strip() if date_txt else f"【{age_txt}】"
    title = _truncate_youtube_title(f"{header}{body}", 100)

    lines = [
        "台中小海盜賽事精華自動上傳紀錄",
        f"比賽日期：{date_txt or '待補綁'}",
        f"來源檔案：{file_name}",
    ]
    return title, "\n".join(lines)


def match_and_store_highlights(
    db_path: Path | str = DEFAULT_DB_PATH,
    cache_path: Path | str = DEFAULT_HIGHLIGHTS_CACHE_PATH,
    overrides_path: Path | str = DEFAULT_HIGHLIGHT_OVERRIDES_PATH,
    report_path: Path | str = DEFAULT_HIGHLIGHT_REPORT_PATH,
) -> dict[str, Any]:
    """離線執行賽事精華影片配對、寫入 highlight_videos / match_highlights 並匯出報表。"""
    cache_file = Path(cache_path)
    if not cache_file.exists():
        print(f"  [WARN] 找不到精華影片註冊表 {cache_file}，略過精華配對。")
        return {"total_videos": 0, "matched_videos": 0, "matched_matches": 0}

    init_db(db_path)
    cache_data = load_highlights_cache(cache_file)
    videos_map: dict[str, dict[str, Any]] = cache_data.get("videos", {})
    overrides = load_manual_overrides(Path(overrides_path))

    ignore_vids = {o["video_id"] for o in overrides if o["action"] == "ignore"}
    active_vids = {vid for vid in videos_map.keys() if vid not in ignore_vids}
    unbind_pairs = {
        (o["video_id"], o["boxscore_url"])
        for o in overrides
        if o["action"] == "unbind"
    }
    bind_overrides = [o for o in overrides if o["action"] == "bind" and o["boxscore_url"]]

    conn = get_db_connection(db_path)
    try:
        events = load_match_events(conn)
        events_by_key = {ev.event_key: ev for ev in events}
        tier1_indexes = _build_tier1_indexes(conn, events)

        with conn:
            # 0. 先清空 match_highlights（解除外鍵參照，以便安全刪除 highlight_videos 舊／忽略孤兒列）
            conn.execute("DELETE FROM match_highlights;")

            # 1. 僅將非 ignore 影片 upsert 至 highlight_videos，並清除 DB 內舊／已忽略孤兒列
            for vid, v in videos_map.items():
                if vid not in active_vids:
                    continue
                conn.execute(
                    """
                    INSERT INTO highlight_videos (
                        video_id, drive_file_id, drive_file_name, channel_id,
                        title, url, privacy_status, duration_sec,
                        match_date_hint, part_label, uploaded_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(video_id) DO UPDATE SET
                        drive_file_id=excluded.drive_file_id,
                        drive_file_name=excluded.drive_file_name,
                        channel_id=excluded.channel_id,
                        title=excluded.title,
                        url=excluded.url,
                        privacy_status=excluded.privacy_status,
                        duration_sec=excluded.duration_sec,
                        match_date_hint=excluded.match_date_hint,
                        part_label=excluded.part_label,
                        uploaded_at=excluded.uploaded_at;
                    """,
                    (
                        vid,
                        v.get("drive_file_id"),
                        v.get("drive_file_name") or v.get("title") or vid,
                        v.get("channel_id"),
                        v["title"],
                        v.get("url") or f"https://www.youtube.com/watch?v={vid}",
                        v.get("privacy_status") or "unlisted",
                        v.get("duration_sec"),
                        v.get("match_date_hint"),
                        v.get("part_label"),
                        v.get("uploaded_at"),
                    ),
                )

            existing_hl_vids = [
                str(r[0]) for r in conn.execute("SELECT video_id FROM highlight_videos;").fetchall()
            ]
            stale_hl_vids = [(vid,) for vid in existing_hl_vids if vid not in active_vids]
            if stale_hl_vids:
                conn.executemany(
                    "DELETE FROM highlight_videos WHERE video_id = ?;",
                    stale_hl_vids,
                )

            videos_list = sorted(
                videos_map.values(),
                key=lambda x: (
                    x.get("match_date_hint") or "",
                    x.get("uploaded_at") or "",
                    x.get("video_id") or "",
                ),
                reverse=True,
            )

            event_bindings: dict[str, list[dict[str, Any]]] = {}
            report_rows: list[dict[str, Any]] = []

            for v in videos_list:
                vid = v["video_id"]
                if vid in ignore_vids:
                    report_rows.append(
                        {
                            "status": "ignored",
                            "confidence": "",
                            "video": v,
                            "event": None,
                            "note": "人工設定 ignore",
                        }
                    )
                    continue

                res = resolve_highlight_event(
                    conn,
                    file_name=v.get("drive_file_name") or v.get("title") or "",
                    parent_folder_name=v.get("parent_folder_name"),
                    events=events,
                    indexes=tier1_indexes,
                )
                status = res["status"]
                chosen_ev: Optional[MatchEvent] = res["event"]
                chosen_conf: Optional[float] = res["confidence"]
                note = res["note"]

                if status == "matched" and chosen_ev is not None:
                    if (vid, chosen_ev.event_key) in unbind_pairs or (vid, "") in unbind_pairs:
                        status = "unbound"
                        chosen_ev = None
                        chosen_conf = None
                        note = "人工設定 unbind"
                    else:
                        event_bindings.setdefault(chosen_ev.event_key, []).append(
                            {
                                "video": v,
                                "confidence": chosen_conf,
                                "source": "auto",
                                "custom_label": None,
                            }
                        )

                report_rows.append(
                    {
                        "status": status,
                        "confidence": chosen_conf if chosen_conf is not None else "",
                        "video": v,
                        "event": chosen_ev,
                        "note": note,
                    }
                )

            # 套用人工強制綁定 (bind)
            manual_bound_count = 0
            for ov in bind_overrides:
                vid = ov["video_id"]
                box_url = ov["boxscore_url"]
                if vid not in active_vids:
                    print(f"  [WARN] 精華人工覆寫 bind 跳過不存在或已忽略之 video_id: {vid}")
                    continue
                ev = events_by_key.get(box_url)
                if ev is None:
                    print(f"  [WARN] 精華人工覆寫 bind 找不到賽程 boxscore_url: {box_url}")
                    continue
                existing_list = event_bindings.setdefault(ev.event_key, [])
                existing_list = [b for b in existing_list if b["video"]["video_id"] != vid]
                existing_list.append(
                    {
                        "video": videos_map[vid],
                        "confidence": 100.0,
                        "source": "manual",
                        "custom_label": ov["label"] or None,
                    }
                )
                event_bindings[ev.event_key] = existing_list
                manual_bound_count += 1
                for rr in report_rows:
                    if rr["video"]["video_id"] == vid:
                        rr["status"] = "matched_manual"
                        rr["confidence"] = 100.0
                        rr["event"] = ev
                        rr["note"] = ov["note"] or "人工手動綁定"

            # 2. 寫入重建之 match_highlights（嚴格隔離 match_videos 與 player_video_clips）
            total_links = 0
            matched_match_ids: set[int] = set()
            matched_video_ids: set[str] = set()

            for ev_key, bindings in event_bindings.items():
                ev = events_by_key[ev_key]
                bindings.sort(
                    key=lambda b: (
                        _part_sort_num(b["video"].get("part_label")),
                        b["video"].get("uploaded_at") or "",
                        b["video"]["video_id"],
                    )
                )
                multi = len(bindings) > 1
                for idx, b in enumerate(bindings):
                    v = b["video"]
                    if b["custom_label"]:
                        label = b["custom_label"]
                    elif multi:
                        part = v.get("part_label") or f"Part {idx + 1}"
                        label = f"賽事精華 ({part})"
                    else:
                        label = "賽事精華"

                    for m_row in ev.match_rows:
                        conn.execute(
                            """
                            INSERT INTO match_highlights (
                                match_id, video_id, label, match_confidence, match_source, sort_order
                            )
                            VALUES (?, ?, ?, ?, ?, ?);
                            """,
                            (
                                m_row["id"],
                                v["video_id"],
                                label,
                                b["confidence"],
                                b["source"],
                                idx,
                            ),
                        )
                        total_links += 1
                        matched_match_ids.add(m_row["id"])
                        matched_video_ids.add(v["video_id"])

        # 3. 輸出 UTF-8 BOM 對照報表 CSV
        out_report = Path(report_path)
        out_report.parent.mkdir(parents=True, exist_ok=True)
        with open(out_report, mode="w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(
                [
                    "狀態",
                    "信心分數",
                    "權限",
                    "日期提示",
                    "片長",
                    "來源檔名",
                    "YouTube標題",
                    "影片連結",
                    "video_id",
                    "對應聯賽",
                    "對應日期",
                    "對應時間",
                    "客隊",
                    "主隊",
                    "比數",
                    "boxscore_url",
                    "備註",
                ]
            )
            for rr in report_rows:
                v = rr["video"]
                ev = rr["event"]
                score_text = (
                    f"{ev.away_score}:{ev.home_score}"
                    if ev and ev.away_score is not None and ev.home_score is not None
                    else ""
                )
                writer.writerow(
                    [
                        rr["status"],
                        rr["confidence"],
                        v.get("privacy_status", ""),
                        v.get("match_date_hint") or "",
                        _format_duration(v.get("duration_sec")),
                        v.get("drive_file_name", ""),
                        v.get("title", ""),
                        v.get("url", ""),
                        v["video_id"],
                        ev.league_title if ev else "",
                        ev.match_date_iso or "" if ev else "",
                        ev.match_time or "" if ev else "",
                        ev.away_team if ev else "",
                        ev.home_team if ev else "",
                        score_text,
                        ev.boxscore_url or "" if ev else "",
                        rr["note"],
                    ]
                )

        total_matches_cnt = conn.execute("SELECT COUNT(*) FROM matches;").fetchone()[0]
        ambiguous_cnt = sum(1 for r in report_rows if r["status"] == "ambiguous")
        unmatched_cnt = sum(1 for r in report_rows if r["status"] == "unmatched")
        print(
            f"[+] 賽事精華配對完成: 收錄精華 {len(videos_list)} 支 | "
            f"成功綁定 {len(matched_video_ids)} 支 -> 涵蓋 {len(matched_match_ids)}/{total_matches_cnt} 筆賽程列 "
            f"(共 {total_links} 筆關聯；待確認={ambiguous_cnt}，未匹配={unmatched_cnt}"
            + (f"，人工={manual_bound_count}" if manual_bound_count else "")
            + ")"
        )
        print(f"  - 精華配對報表已匯出: {out_report}")
        return {
            "total_videos": len(videos_list),
            "matched_videos": len(matched_video_ids),
            "matched_matches": len(matched_match_ids),
            "total_matches": total_matches_cnt,
            "ambiguous": ambiguous_cnt,
            "unmatched": unmatched_cnt,
        }
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="台中小海盜 賽事精華影片與賽程離線配對器")
    parser.add_argument("--db", type=str, default=str(DEFAULT_DB_PATH), help="SQLite 資料庫路徑")
    parser.add_argument(
        "--cache",
        type=str,
        default=str(DEFAULT_HIGHLIGHTS_CACHE_PATH),
        help="精華影片註冊表 JSON 路徑",
    )
    parser.add_argument(
        "--overrides",
        type=str,
        default=str(DEFAULT_HIGHLIGHT_OVERRIDES_PATH),
        help="人工覆寫 CSV 路徑",
    )
    parser.add_argument(
        "--report",
        type=str,
        default=str(DEFAULT_HIGHLIGHT_REPORT_PATH),
        help="配對報表 CSV 路徑",
    )
    args = parser.parse_args()
    match_and_store_highlights(
        db_path=args.db,
        cache_path=args.cache,
        overrides_path=args.overrides,
        report_path=args.report,
    )


if __name__ == "__main__":
    main()
