"""Gemini 逐打席精華紀錄檔 (`pa_clips_manifest.json`) 批次校準匯入工具 (src/import_gemini_manifest.py)。

職責：
- 讀取一份或多份 Gemini Skill (`baseball-pa-highlight-clipper-gemini-vm`) 產出之 `pa_clips_manifest.json`。
- 依 YouTube `video_id` 對應至本地 SQLite (`data/pirates.db`) `match_videos` 與 `match_events`，
  支援新版（含 `official_batter` 序列 DP 對齊）與舊版（同半局同打席數順序對齊）格式，並支援 `non_pa_event_anchors`。
- 採「只修偏差、不退化」防呆原則：僅校準明顯偏晚／偏早之打擊與守備片段，不覆寫投球片段與既有純人工覆寫。
- 預設採乾跑預覽模式 (`--dry-run`)；傳入 `--apply` 時冪等合併寫入 `data/player_clip_overrides.csv` (`utf-8-sig`)，
  直接更新 `player_video_clips`（標記 `manual_override` / `high`），並同步匯出 `player-clips.json` 與對應 Gameday 網頁。
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sqlite3
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.db import DEFAULT_DB_PATH, get_db_connection
from src.export_clips_json import DEFAULT_CLIPS_OUTPUT_PATH, export_clips_json, fmt_mmss
from src.export_pbp_review import DEFAULT_AUDIT_DIR, DEFAULT_GAMEDAY_DIR, generate_pbp_review

DEFAULT_OVERRIDES_CSV = Path("data/player_clip_overrides.csv")
GEMINI_NOTE_PREFIX = "[gemini_manifest]"

_YOUTUBE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_HALF_ZH_RE = re.compile(r"^(\d+)\s*局?\s*([上下])$")
_HALF_EN_RE = re.compile(r"^(\d+)\s*(TOP|BOT|T|B)$", re.IGNORECASE)

OVERRIDES_FIELDNAMES = [
    "match_id",
    "player_uid",
    "clip_type",
    "inning",
    "half_side",
    "event_index",
    "video_id",
    "start_sec",
    "note",
]


def ensure_overrides_template(csv_path: Path = DEFAULT_OVERRIDES_CSV) -> None:
    """若人工微調覆寫表尚不存在，建立含 UTF-8 BOM 之空範本。"""
    if csv_path.exists():
        return
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with open(csv_path, mode="w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(OVERRIDES_FIELDNAMES)


@dataclass
class CalibrationCandidate:
    """單筆影片片段校準評估與提案結果。"""

    match_id: int
    player_uid: str
    clip_type: str
    inning: int
    half_side: str
    event_index: int
    video_id: str
    current_sec: int
    target_sec: int
    align_method: str
    confidence: str
    anchor_id: str
    anchor_start_sec: float
    anchor_end_sec: float
    action: str  # "update" | "keep" | "skip_pitching" | "skip_manual"
    reason: str
    note: str
    manifest_path: str

    @property
    def key(self) -> tuple[int, str, str, int, str, int]:
        return (
            self.match_id,
            self.player_uid,
            self.clip_type,
            self.inning,
            self.half_side,
            self.event_index,
        )


@dataclass
class MatchCalibrationSummary:
    """單場比賽校準彙總結果。"""

    match_id: int
    video_id: str
    manifest_path: str
    away_team: str
    home_team: str
    match_date_iso: str
    total_db_clips: int = 0
    matched_events: int = 0
    updates: list[CalibrationCandidate] = field(default_factory=list)
    kept_accurate: int = 0
    skipped_pitching: int = 0
    skipped_manual: int = 0
    warnings: list[str] = field(default_factory=list)
    all_candidates: list[CalibrationCandidate] = field(default_factory=list)


def _is_cached_manifest_json(path: Path) -> bool:
    """判斷是否為 `{11碼video_id}.json` 快取格式（略過索引與暫存檔）。"""
    name = path.name
    if name.startswith(".") or ".tmp" in name or name == "manifest_index.json":
        return False
    return path.suffix.lower() == ".json" and bool(_YOUTUBE_ID_RE.match(path.stem))


def discover_manifest_paths(
    raw_paths: list[str | Path],
    *,
    allow_empty: bool = False,
) -> list[Path]:
    """展開輸入檔案或資料夾，遞迴尋找所有 `pa_clips_manifest.json` 與 `{video_id}.json` 快取檔。"""
    found: dict[Path, Path] = {}
    for raw in raw_paths:
        p = Path(raw)
        if not p.exists():
            if allow_empty:
                continue
            raise FileNotFoundError(f"找不到指定的檔案或資料夾：{p}")
        if p.is_file():
            resolved = p.resolve()
            found[resolved] = p
        elif p.is_dir():
            for child in sorted(p.rglob("*.json")):
                if not child.is_file():
                    continue
                if child.name == "pa_clips_manifest.json" or _is_cached_manifest_json(child):
                    resolved = child.resolve()
                    found[resolved] = child
    return sorted(found.values(), key=lambda x: str(x))


def extract_youtube_video_id(source: str) -> Optional[str]:
    """從 YouTube 網址或純 ID 字串萃取 11 碼 video_id。"""
    raw = (source or "").strip()
    if not raw:
        return None
    if _YOUTUBE_ID_RE.match(raw):
        return raw

    parsed = urlparse(raw)
    host = parsed.netloc.lower()
    path_parts = [part for part in parsed.path.split("/") if part]

    if "youtu.be" in host and path_parts:
        candidate = path_parts[0]
        return candidate if _YOUTUBE_ID_RE.match(candidate) else None

    if "youtube.com" in host or "youtube-nocookie.com" in host:
        qs = parse_qs(parsed.query)
        if "v" in qs and qs["v"]:
            candidate = qs["v"][0].strip()
            if _YOUTUBE_ID_RE.match(candidate):
                return candidate
        if len(path_parts) >= 2 and path_parts[0] in ("live", "shorts", "embed", "v"):
            candidate = path_parts[1]
            if _YOUTUBE_ID_RE.match(candidate):
                return candidate

    return None


def normalize_half_label(label: str) -> Optional[tuple[int, str]]:
    """將 '1上'、'1局上'、'1T'、'1下'、'1局下'、'1B' 等格式正規化為 (inning, 'TOP'|'BOT')。"""
    text = (label or "").strip()
    if not text:
        return None
    m_zh = _HALF_ZH_RE.match(text)
    if m_zh:
        return int(m_zh.group(1)), "TOP" if m_zh.group(2) == "上" else "BOT"
    m_en = _HALF_EN_RE.match(text)
    if m_en:
        side_raw = m_en.group(2).upper()
        return int(m_en.group(1)), "TOP" if side_raw in ("TOP", "T") else "BOT"
    return None


def _align_pa_sequence_with_batters(
    m_clips: list[dict[str, Any]],
    db_pas: list[dict[str, Any]],
) -> list[tuple[int, int]]:
    """依保留順序 DP 對齊含 official_batter 之 manifest 打席與資料庫 pa 事件，回傳 (m_idx, db_idx) 配對清單。"""
    n, m = len(m_clips), len(db_pas)
    if n == 0 or m == 0:
        return []

    m_names = [str(c.get("official_batter") or "").strip() for c in m_clips]
    d_names = [str(e.get("batter_name") or "").strip() for e in db_pas]

    # 快速路徑：長度一致且姓名逐一吻合
    if n == m and all(mn and mn == dn for mn, dn in zip(m_names, d_names)):
        return [(i, i) for i in range(n)]

    # LCS DP：僅在姓名非空且相等時給分；分數相等時優先保留對角線匹配
    dp: list[list[int]] = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        for j in range(m - 1, -1, -1):
            best = max(dp[i + 1][j], dp[i][j + 1])
            if m_names[i] and m_names[i] == d_names[j]:
                diag = 1 + dp[i + 1][j + 1]
                if diag >= best:
                    best = diag
            dp[i][j] = best

    pairs: list[tuple[int, int]] = []
    i, j = 0, 0
    while i < n and j < m:
        if m_names[i] and m_names[i] == d_names[j] and dp[i][j] == 1 + dp[i + 1][j + 1]:
            pairs.append((i, j))
            i += 1
            j += 1
        elif dp[i + 1][j] >= dp[i][j + 1]:
            i += 1
        else:
            j += 1
    return pairs


def _match_non_pa_event(
    anchor_text: str,
    half_events: list[dict[str, Any]],
    used_event_indices: set[int],
) -> Optional[dict[str, Any]]:
    """在同半局 match_events 中尋找與 non_pa_event_anchors 文字相符的未配對事件。"""
    norm_anchor = re.sub(r"\s+", "", anchor_text or "")
    if not norm_anchor:
        return None

    # 優先比對非 pa 事件（runner / sub / other），最後才回退全部事件
    ordered_candidates = [e for e in half_events if e["event_type"] != "pa"] + [
        e for e in half_events if e["event_type"] == "pa"
    ]
    for ev in ordered_candidates:
        ev_idx = int(ev["event_index"])
        if ev_idx in used_event_indices:
            continue
        norm_ev = re.sub(r"\s+", "", str(ev.get("event_text") or ""))
        if not norm_ev:
            continue
        if norm_anchor == norm_ev or norm_anchor in norm_ev or norm_ev in norm_anchor:
            return ev
    return None


def _load_existing_overrides(
    csv_path: Path,
) -> tuple[list[str], dict[tuple[int, str, str, int, str, int], dict[str, str]]]:
    """讀取既有 player_clip_overrides.csv（若不存在則回傳空集合）。"""
    if not csv_path.exists():
        return list(OVERRIDES_FIELDNAMES), {}

    rows_by_key: dict[tuple[int, str, str, int, str, int], dict[str, str]] = {}
    with open(csv_path, mode="r", newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        fieldnames = list(reader.fieldnames or OVERRIDES_FIELDNAMES)
        for row in reader:
            if not (row.get("match_id") and row.get("player_uid") and row.get("start_sec")):
                continue
            try:
                key = (
                    int(row["match_id"]),
                    str(row["player_uid"]).strip(),
                    str(row["clip_type"]).strip(),
                    int(row["inning"]),
                    str(row["half_side"]).strip().upper(),
                    int(row["event_index"]),
                )
            except ValueError:
                continue
            rows_by_key[key] = {
                "match_id": str(key[0]),
                "player_uid": key[1],
                "clip_type": key[2],
                "inning": str(key[3]),
                "half_side": key[4],
                "event_index": str(key[5]),
                "video_id": str(row.get("video_id") or "").strip(),
                "start_sec": str(max(0, int(row["start_sec"]))),
                "note": str(row.get("note") or "").strip(),
            }
    return fieldnames, rows_by_key


def _is_pure_manual_override(existing_row: Optional[dict[str, str]]) -> bool:
    """判斷既有的覆寫列是否屬於純人工微調（非本腳本自動產生）。"""
    if existing_row is None:
        return False
    note = str(existing_row.get("note") or "").strip()
    return not note.startswith(GEMINI_NOTE_PREFIX)


def _evaluate_clip_calibration(
    *,
    match_id: int,
    video_id: str,
    clip_row: dict[str, Any],
    anchor_id: str,
    anchor_start_sec: float,
    anchor_end_sec: float,
    batter_enter_sec: Optional[float],
    prev_clip_end_sec: Optional[float],
    manifest_path: str,
    existing_override: Optional[dict[str, str]],
    overwrite_manual: bool,
    mode: str,
    batting_pre_roll: int,
    fielding_pre_roll: int,
    batting_late_margin: float,
    batting_early_margin: float,
    fielding_late_guard: float,
    fielding_early_max: float,
    min_delta_sec: int,
) -> CalibrationCandidate:
    """依據校準模式與防退化條件評估單筆片段是否需要更新。"""
    ctype = str(clip_row["clip_type"])
    cur_sec = int(clip_row["start_sec"])
    inning = int(clip_row["inning"])
    half_side = str(clip_row["half_side"])
    event_index = int(clip_row["event_index"])
    player_uid = str(clip_row["player_uid"])
    align_method = str(clip_row["align_method"])
    confidence = str(clip_row["confidence"])

    if ctype == "pitching":
        return CalibrationCandidate(
            match_id=match_id,
            player_uid=player_uid,
            clip_type=ctype,
            inning=inning,
            half_side=half_side,
            event_index=event_index,
            video_id=video_id,
            current_sec=cur_sec,
            target_sec=cur_sec,
            align_method=align_method,
            confidence=confidence,
            anchor_id=anchor_id,
            anchor_start_sec=anchor_start_sec,
            anchor_end_sec=anchor_end_sec,
            action="skip_pitching",
            reason="skip_pitching",
            note="",
            manifest_path=manifest_path,
        )

    if not overwrite_manual and _is_pure_manual_override(existing_override):
        return CalibrationCandidate(
            match_id=match_id,
            player_uid=player_uid,
            clip_type=ctype,
            inning=inning,
            half_side=half_side,
            event_index=event_index,
            video_id=video_id,
            current_sec=cur_sec,
            target_sec=cur_sec,
            align_method=align_method,
            confidence=confidence,
            anchor_id=anchor_id,
            anchor_start_sec=anchor_start_sec,
            anchor_end_sec=anchor_end_sec,
            action="skip_manual",
            reason="existing_manual_override",
            note="",
            manifest_path=manifest_path,
        )

    if ctype == "batting":
        if batter_enter_sec is not None:
            target_sec = max(0, int(round(batter_enter_sec)))
        else:
            target_sec = max(0, int(round(anchor_start_sec)) - batting_pre_roll)
    else:
        target_sec = max(0, int(round(anchor_start_sec)) - fielding_pre_roll)

    triggered_reason: Optional[str] = None
    if mode == "all":
        if abs(target_sec - cur_sec) >= min_delta_sec:
            triggered_reason = "sync_all"
    else:
        if ctype == "batting":
            if cur_sec > anchor_start_sec + batting_late_margin:
                triggered_reason = "too_late"
            elif prev_clip_end_sec is not None and cur_sec < prev_clip_end_sec - batting_early_margin:
                triggered_reason = "too_early"
        elif ctype == "fielding":
            if cur_sec > anchor_start_sec - fielding_late_guard:
                triggered_reason = "too_late"
            elif cur_sec < anchor_start_sec - fielding_early_max:
                triggered_reason = "too_early"

    if triggered_reason is not None and abs(target_sec - cur_sec) >= min_delta_sec:
        note = (
            f"{GEMINI_NOTE_PREFIX} {anchor_id} {triggered_reason}"
            f"(原{cur_sec}s->{target_sec}s; clip={anchor_start_sec:.1f}-{anchor_end_sec:.1f}s)"
        )
        return CalibrationCandidate(
            match_id=match_id,
            player_uid=player_uid,
            clip_type=ctype,
            inning=inning,
            half_side=half_side,
            event_index=event_index,
            video_id=video_id,
            current_sec=cur_sec,
            target_sec=target_sec,
            align_method=align_method,
            confidence=confidence,
            anchor_id=anchor_id,
            anchor_start_sec=anchor_start_sec,
            anchor_end_sec=anchor_end_sec,
            action="update",
            reason=triggered_reason,
            note=note,
            manifest_path=manifest_path,
        )

    return CalibrationCandidate(
        match_id=match_id,
        player_uid=player_uid,
        clip_type=ctype,
        inning=inning,
        half_side=half_side,
        event_index=event_index,
        video_id=video_id,
        current_sec=cur_sec,
        target_sec=target_sec,
        align_method=align_method,
        confidence=confidence,
        anchor_id=anchor_id,
        anchor_start_sec=anchor_start_sec,
        anchor_end_sec=anchor_end_sec,
        action="keep",
        reason="accurate",
        note="",
        manifest_path=manifest_path,
    )


def evaluate_manifest_file(
    conn: sqlite3.Connection,
    manifest_path: Path,
    *,
    match_id_filter: Optional[set[int]] = None,
    existing_overrides: Optional[dict[tuple[int, str, str, int, str, int], dict[str, str]]] = None,
    overwrite_manual: bool = False,
    mode: str = "calibrate",
    batting_pre_roll: int = 5,
    fielding_pre_roll: int = 5,
    batting_late_margin: float = 2.0,
    batting_early_margin: float = 15.0,
    fielding_late_guard: float = 2.0,
    fielding_early_max: float = 60.0,
    min_delta_sec: int = 3,
) -> list[MatchCalibrationSummary]:
    """解析單份 `pa_clips_manifest.json` 並產出對應場次之校準評估結果。"""
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    source = str(payload.get("source") or "")
    video_id = extract_youtube_video_id(source)
    if not video_id:
        raise ValueError(f"{manifest_path} 無法解析有效的 YouTube video_id（source={source!r}）")

    match_rows = conn.execute(
        """
        SELECT mv.match_id, m.away_team, m.home_team, m.match_date_iso
        FROM match_videos mv
        JOIN matches m ON m.id = mv.match_id
        WHERE mv.video_id = ?
        ORDER BY mv.match_id ASC
        """,
        (video_id,),
    ).fetchall()

    if match_id_filter is not None:
        match_rows = [r for r in match_rows if int(r["match_id"]) in match_id_filter]

    if not match_rows:
        return [
            MatchCalibrationSummary(
                match_id=-1,
                video_id=video_id,
                manifest_path=str(manifest_path),
                away_team="",
                home_team="",
                match_date_iso="",
                warnings=[f"資料庫 match_videos 找不到 video_id={video_id} 的對應場次"],
            )
        ]

    overrides_map = existing_overrides or {}
    summaries: list[MatchCalibrationSummary] = []

    # 依半局分組 manifest PA 片段
    manifest_by_half: dict[tuple[int, str], list[dict[str, Any]]] = {}
    bad_half_labels: list[str] = []
    for mc in payload.get("clips") or []:
        hl = str(mc.get("inning_half_guess") or "")
        norm_h = normalize_half_label(hl)
        if norm_h is None:
            bad_half_labels.append(hl)
            continue
        manifest_by_half.setdefault(norm_h, []).append(mc)

    non_pa_anchors = payload.get("non_pa_event_anchors") or {}

    for mr in match_rows:
        mid = int(mr["match_id"])
        summary = MatchCalibrationSummary(
            match_id=mid,
            video_id=video_id,
            manifest_path=str(manifest_path),
            away_team=str(mr["away_team"]),
            home_team=str(mr["home_team"]),
            match_date_iso=str(mr["match_date_iso"] or ""),
        )
        for bad_hl in bad_half_labels:
            summary.warnings.append(f"無法解析半局標籤：{bad_hl!r}")

        db_events = [
            dict(r)
            for r in conn.execute(
                """
                SELECT inning, half_side, event_index, event_type, batter_name, event_text
                FROM match_events
                WHERE match_id = ?
                ORDER BY inning ASC, CASE WHEN half_side = 'TOP' THEN 0 ELSE 1 END ASC, event_index ASC
                """,
                (mid,),
            ).fetchall()
        ]
        db_clips = [
            dict(r)
            for r in conn.execute(
                """
                SELECT match_id, player_uid, video_id, clip_type, inning, half_side,
                       event_index, start_sec, align_method, confidence
                FROM player_video_clips
                WHERE match_id = ? AND video_id = ?
                ORDER BY inning ASC, CASE WHEN half_side = 'TOP' THEN 0 ELSE 1 END ASC,
                         event_index ASC, clip_type ASC, player_uid ASC
                """,
                (mid, video_id),
            ).fetchall()
        ]
        summary.total_db_clips = len(db_clips)

        clips_by_ev: dict[tuple[int, str, int], list[dict[str, Any]]] = {}
        for cl in db_clips:
            clips_by_ev.setdefault(
                (int(cl["inning"]), str(cl["half_side"]), int(cl["event_index"])),
                [],
            ).append(cl)

        events_by_half: dict[tuple[int, str], list[dict[str, Any]]] = {}
        pas_by_half: dict[tuple[int, str], list[dict[str, Any]]] = {}
        for ev in db_events:
            hkey = (int(ev["inning"]), str(ev["half_side"]))
            events_by_half.setdefault(hkey, []).append(ev)
            if ev["event_type"] == "pa":
                pas_by_half.setdefault(hkey, []).append(ev)

        evaluated_keys: set[tuple[int, str, str, int, str, int]] = set()

        def _record_candidate(cand: CalibrationCandidate) -> None:
            evaluated_keys.add(cand.key)
            summary.all_candidates.append(cand)
            if cand.action == "update":
                summary.updates.append(cand)
            elif cand.action == "keep":
                summary.kept_accurate += 1
            elif cand.action == "skip_pitching":
                summary.skipped_pitching += 1
            elif cand.action == "skip_manual":
                summary.skipped_manual += 1

        # 1. 對齊 PA 打席事件
        for hkey in sorted(manifest_by_half.keys(), key=lambda x: (x[0], 0 if x[1] == "TOP" else 1)):
            m_list = manifest_by_half[hkey]
            d_list = pas_by_half.get(hkey, [])
            half_zh = f"{hkey[0]}{'上' if hkey[1] == 'TOP' else '下'}"
            has_official_batter = any(str(c.get("official_batter") or "").strip() for c in m_list)

            if has_official_batter:
                pairs = _align_pa_sequence_with_batters(m_list, d_list)
                if len(pairs) < max(len(m_list), len(d_list)):
                    summary.warnings.append(
                        f"[PARTIAL_HALF] {half_zh}: manifest={len(m_list)} 筆, DB_PA={len(d_list)} 筆, DP 配對={len(pairs)} 筆"
                    )
            else:
                if len(m_list) != len(d_list):
                    summary.warnings.append(
                        f"[SKIP_HALF] {half_zh}: 舊版 manifest 無 official_batter 且數量不符 (manifest={len(m_list)} vs DB_PA={len(d_list)})"
                    )
                    continue
                pairs = [(i, i) for i in range(len(m_list))]

            for m_idx, d_idx in pairs:
                mc = m_list[m_idx]
                de = d_list[d_idx]
                summary.matched_events += 1
                prev_end = (
                    float(m_list[m_idx - 1]["clip_end_sec"])
                    if m_idx > 0 and m_list[m_idx - 1].get("clip_end_sec") is not None
                    else None
                )
                cstart = float(mc["clip_start_sec"])
                cend = float(mc.get("clip_end_sec") if mc.get("clip_end_sec") is not None else cstart)
                enter = float(mc["batter_enter_sec"]) if mc.get("batter_enter_sec") is not None else None
                anchor_id = str(mc.get("pa_id") or f"PA_{mc.get('pa_index', m_idx + 1)}")
                ev_idx = int(de["event_index"])

                for cl in clips_by_ev.get((hkey[0], hkey[1], ev_idx), []):
                    ckey = (
                        mid,
                        str(cl["player_uid"]),
                        str(cl["clip_type"]),
                        hkey[0],
                        hkey[1],
                        ev_idx,
                    )
                    if ckey in evaluated_keys:
                        continue
                    cand = _evaluate_clip_calibration(
                        match_id=mid,
                        video_id=video_id,
                        clip_row=cl,
                        anchor_id=anchor_id,
                        anchor_start_sec=cstart,
                        anchor_end_sec=cend,
                        batter_enter_sec=enter,
                        prev_clip_end_sec=prev_end,
                        manifest_path=str(manifest_path),
                        existing_override=overrides_map.get(ckey),
                        overwrite_manual=overwrite_manual,
                        mode=mode,
                        batting_pre_roll=batting_pre_roll,
                        fielding_pre_roll=fielding_pre_roll,
                        batting_late_margin=batting_late_margin,
                        batting_early_margin=batting_early_margin,
                        fielding_late_guard=fielding_late_guard,
                        fielding_early_max=fielding_early_max,
                        min_delta_sec=min_delta_sec,
                    )
                    _record_candidate(cand)

        # 2. 對齊非 PA 事件錨點（例如本壘觸殺／盜壘夾殺／牽制出局）
        if isinstance(non_pa_anchors, dict):
            used_non_pa_ev: dict[tuple[int, str], set[int]] = {}
            for hl_str, items in non_pa_anchors.items():
                hkey = normalize_half_label(str(hl_str))
                if hkey is None or not isinstance(items, list):
                    continue
                half_evs = events_by_half.get(hkey, [])
                used_set = used_non_pa_ev.setdefault(hkey, set())
                for idx_np, it in enumerate(items, 1):
                    if not isinstance(it, dict) or it.get("start_sec") is None:
                        continue
                    matched_ev = _match_non_pa_event(str(it.get("text") or ""), half_evs, used_set)
                    if matched_ev is None:
                        continue
                    ev_idx = int(matched_ev["event_index"])
                    used_set.add(ev_idx)
                    summary.matched_events += 1
                    ssec = float(it["start_sec"])
                    esec = float(it.get("end_sec") if it.get("end_sec") is not None else ssec)
                    anchor_id = f"non_pa_{hkey[0]}{'T' if hkey[1] == 'TOP' else 'B'}_{idx_np}"

                    for cl in clips_by_ev.get((hkey[0], hkey[1], ev_idx), []):
                        ckey = (
                            mid,
                            str(cl["player_uid"]),
                            str(cl["clip_type"]),
                            hkey[0],
                            hkey[1],
                            ev_idx,
                        )
                        if ckey in evaluated_keys:
                            continue
                        cand = _evaluate_clip_calibration(
                            match_id=mid,
                            video_id=video_id,
                            clip_row=cl,
                            anchor_id=anchor_id,
                            anchor_start_sec=ssec,
                            anchor_end_sec=esec,
                            batter_enter_sec=None,
                            prev_clip_end_sec=None,
                            manifest_path=str(manifest_path),
                            existing_override=overrides_map.get(ckey),
                            overwrite_manual=overwrite_manual,
                            mode=mode,
                            batting_pre_roll=batting_pre_roll,
                            fielding_pre_roll=fielding_pre_roll,
                            batting_late_margin=batting_late_margin,
                            batting_early_margin=batting_early_margin,
                            fielding_late_guard=fielding_late_guard,
                            fielding_early_max=fielding_early_max,
                            min_delta_sec=min_delta_sec,
                        )
                        _record_candidate(cand)

        summaries.append(summary)

    return summaries


def merge_overrides_csv(
    updates: list[CalibrationCandidate],
    csv_path: Path = DEFAULT_OVERRIDES_CSV,
) -> tuple[int, int]:
    """冪等合併校準結果至 player_clip_overrides.csv (utf-8-sig)，回傳 (新增筆數, 更新筆數)。"""
    ensure_overrides_template(csv_path)
    fieldnames, rows_by_key = _load_existing_overrides(csv_path)
    for col in OVERRIDES_FIELDNAMES:
        if col not in fieldnames:
            fieldnames.append(col)

    added = 0
    replaced = 0
    for upd in updates:
        k = upd.key
        new_row = {
            "match_id": str(upd.match_id),
            "player_uid": upd.player_uid,
            "clip_type": upd.clip_type,
            "inning": str(upd.inning),
            "half_side": upd.half_side,
            "event_index": str(upd.event_index),
            "video_id": upd.video_id,
            "start_sec": str(upd.target_sec),
            "note": upd.note,
        }
        if k in rows_by_key:
            replaced += 1
        else:
            added += 1
        rows_by_key[k] = new_row

    sorted_items = sorted(
        rows_by_key.items(),
        key=lambda item: (
            item[0][0],
            item[0][3],
            0 if item[0][4] == "TOP" else 1,
            item[0][5],
            item[0][2],
            item[0][1],
        ),
    )

    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with open(csv_path, mode="w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for _, row in sorted_items:
            writer.writerow({col: row.get(col, "") for col in fieldnames})

    return added, replaced


def apply_updates_to_db(
    conn: sqlite3.Connection,
    updates: list[CalibrationCandidate],
) -> int:
    """在交易中精準更新資料庫 player_video_clips 對應列的秒數與來源標記。"""
    if not updates:
        return 0
    updated_rows = 0
    with conn:
        for upd in updates:
            cur = conn.execute(
                """
                UPDATE player_video_clips
                SET start_sec = ?,
                    align_method = 'manual_override',
                    confidence = 'high'
                WHERE match_id = ?
                  AND player_uid = ?
                  AND clip_type = ?
                  AND inning = ?
                  AND half_side = ?
                  AND event_index = ?
                """,
                (
                    int(upd.target_sec),
                    int(upd.match_id),
                    upd.player_uid,
                    upd.clip_type,
                    int(upd.inning),
                    upd.half_side,
                    int(upd.event_index),
                ),
            )
            updated_rows += cur.rowcount
    return updated_rows


def write_report_csv(
    summaries: list[MatchCalibrationSummary],
    report_csv_path: Path,
) -> int:
    """將完整校準評估報告匯出為 UTF-8 BOM CSV。"""
    report_csv_path.parent.mkdir(parents=True, exist_ok=True)
    cols = [
        "match_id",
        "video_id",
        "anchor_id",
        "inning",
        "half_side",
        "event_index",
        "clip_type",
        "player_uid",
        "action",
        "reason",
        "current_sec",
        "target_sec",
        "delta_sec",
        "align_method",
        "confidence",
        "anchor_start_sec",
        "anchor_end_sec",
        "note",
        "manifest_path",
    ]
    count = 0
    with open(report_csv_path, mode="w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=cols)
        writer.writeheader()
        for s in summaries:
            for c in s.all_candidates:
                writer.writerow(
                    {
                        "match_id": c.match_id,
                        "video_id": c.video_id,
                        "anchor_id": c.anchor_id,
                        "inning": c.inning,
                        "half_side": c.half_side,
                        "event_index": c.event_index,
                        "clip_type": c.clip_type,
                        "player_uid": c.player_uid,
                        "action": c.action,
                        "reason": c.reason,
                        "current_sec": c.current_sec,
                        "target_sec": c.target_sec,
                        "delta_sec": c.target_sec - c.current_sec,
                        "align_method": c.align_method,
                        "confidence": c.confidence,
                        "anchor_start_sec": c.anchor_start_sec,
                        "anchor_end_sec": c.anchor_end_sec,
                        "note": c.note,
                        "manifest_path": c.manifest_path,
                    }
                )
                count += 1
    return count


def print_calibration_report(summaries: list[MatchCalibrationSummary], *, apply: bool) -> None:
    """輸出繁體中文校準預覽／執行報告。"""
    mode_tag = "實際套用 (--apply)" if apply else "乾跑預覽 (--dry-run，未寫入檔案)"
    print("=" * 72)
    print(f"【Gemini Manifest 影片秒數校準報告】模式：{mode_tag}")
    print("=" * 72)

    for s in summaries:
        if s.match_id < 0:
            print(f"\n[未對應] video_id={s.video_id} | {s.manifest_path}")
            for w in s.warnings:
                print(f"  ⚠ {w}")
            continue

        print(
            f"\n[match_id={s.match_id}] {s.match_date_iso} {s.away_team} vs {s.home_team} "
            f"(video_id={s.video_id})"
        )
        print(
            f"  資料庫總片段={s.total_db_clips} | 已配對事件={s.matched_events} | "
            f"預計校準={len(s.updates)} | 已精準維持={s.kept_accurate} | "
            f"跳過投球={s.skipped_pitching} | 跳過純人工={s.skipped_manual}"
        )
        for w in s.warnings:
            print(f"  ⚠ {w}")

        if not s.updates:
            print("  ✓ 無須調整的片段。")
            continue

        for u in s.updates:
            half_zh = f"{u.inning}局{'上' if u.half_side == 'TOP' else '下'}"
            delta = u.target_sec - u.current_sec
            print(
                f"  - {half_zh} #{u.event_index:02d} [{u.clip_type:8s}] {u.player_uid} | "
                f"{u.current_sec:4d}s ({fmt_mmss(u.current_sec)}) -> "
                f"{u.target_sec:4d}s ({fmt_mmss(u.target_sec)}) "
                f"[Δ={delta:+d}s, {u.reason}, 原:{u.align_method}] | {u.anchor_id}"
            )


def run_import(
    paths: list[str | Path],
    *,
    db_path: Path | str = DEFAULT_DB_PATH,
    overrides_csv: Path = DEFAULT_OVERRIDES_CSV,
    json_output: Path = DEFAULT_CLIPS_OUTPUT_PATH,
    gameday_dir: Path = DEFAULT_GAMEDAY_DIR,
    audit_dir: Path = DEFAULT_AUDIT_DIR,
    match_ids: Optional[list[int]] = None,
    mode: str = "calibrate",
    apply: bool = False,
    no_export: bool = False,
    overwrite_manual: bool = False,
    batting_pre_roll: int = 5,
    fielding_pre_roll: int = 5,
    batting_late_margin: float = 2.0,
    batting_early_margin: float = 15.0,
    fielding_late_guard: float = 2.0,
    fielding_early_max: float = 60.0,
    min_delta_sec: int = 3,
    report_csv: Optional[Path] = None,
    allow_empty: bool = False,
    continue_on_error: bool = False,
) -> list[MatchCalibrationSummary]:
    """執行 manifest 掃描、評估，並在 apply=True 時更新覆寫表、資料庫與靜態輸出。"""
    manifest_paths = discover_manifest_paths(paths, allow_empty=allow_empty)
    if not manifest_paths:
        if allow_empty:
            print("[INFO] 指定路徑下尚未發現任何 manifest 檔案，略過校準。")
            return []
        raise FileNotFoundError("指定路徑下找不到任何 pa_clips_manifest.json 檔案。")

    match_filter = set(match_ids) if match_ids else None
    _, existing_overrides = _load_existing_overrides(overrides_csv)

    conn = get_db_connection(db_path)
    try:
        summaries: list[MatchCalibrationSummary] = []
        for mp in manifest_paths:
            try:
                summaries.extend(
                    evaluate_manifest_file(
                        conn,
                        mp,
                        match_id_filter=match_filter,
                        existing_overrides=existing_overrides,
                        overwrite_manual=overwrite_manual,
                        mode=mode,
                        batting_pre_roll=batting_pre_roll,
                        fielding_pre_roll=fielding_pre_roll,
                        batting_late_margin=batting_late_margin,
                        batting_early_margin=batting_early_margin,
                        fielding_late_guard=fielding_late_guard,
                        fielding_early_max=fielding_early_max,
                        min_delta_sec=min_delta_sec,
                    )
                )
            except (json.JSONDecodeError, ValueError, OSError) as err:
                if not (continue_on_error or allow_empty):
                    raise
                print(f"[WARN] 略過異常 manifest 檔案 {mp}：{err}")
                summaries.append(
                    MatchCalibrationSummary(
                        match_id=-1,
                        video_id="",
                        manifest_path=str(mp),
                        away_team="",
                        home_team="",
                        match_date_iso="",
                        warnings=[f"讀取或解析 manifest 失敗：{err}"],
                    )
                )

        print_calibration_report(summaries, apply=apply)

        if report_csv is not None:
            cnt = write_report_csv(summaries, report_csv)
            print(f"\n已匯出校準比對報告 CSV（{cnt} 筆）：{report_csv}")

        if apply:
            all_updates = [u for s in summaries if s.match_id > 0 for u in s.updates]
            if all_updates:
                added, replaced = merge_overrides_csv(all_updates, csv_path=overrides_csv)
                db_updated = apply_updates_to_db(conn, all_updates)
                print(
                    f"\n[套用完成] 覆寫表 {overrides_csv}（新增 {added} 筆、更新 {replaced} 筆），"
                    f"資料庫 player_video_clips 更新 {db_updated} 筆。"
                )

                if not no_export:
                    touched_mids = sorted({u.match_id for u in all_updates})
                    export_clips_json(
                        db_path=Path(db_path),
                        output_path=json_output,
                        gameday_dir=gameday_dir,
                    )
                    for mid in touched_mids:
                        html_path, audit_path, report = generate_pbp_review(
                            db_path=Path(db_path),
                            match_id=mid,
                            html_output_dir=gameday_dir,
                            audit_output_dir=audit_dir,
                        )
                        print(
                            f"  - 已同步 Gameday [match_id={mid}]：{html_path} "
                            f"(審核摘要={report.summary_counts}; JSON={audit_path})"
                        )
            else:
                print("\n[套用完成] 無任何需要更新的片段，未變動覆寫表與資料庫。")
    finally:
        conn.close()

    return summaries


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Gemini pa_clips_manifest.json 批次校準匯入工具（預設乾跑預覽，加 --apply 才寫入）"
    )
    parser.add_argument(
        "paths",
        nargs="+",
        help="pa_clips_manifest.json 檔案路徑或包含該檔之資料夾（支援多個路徑與遞迴搜尋）",
    )
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH, help="SQLite 資料庫路徑")
    parser.add_argument(
        "--overrides-csv",
        type=Path,
        default=DEFAULT_OVERRIDES_CSV,
        help="人工微調覆寫表 CSV 路徑",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_CLIPS_OUTPUT_PATH,
        help="靜態 player-clips.json 輸出路徑",
    )
    parser.add_argument(
        "--gameday-dir",
        type=Path,
        default=DEFAULT_GAMEDAY_DIR,
        help="Gameday HTML 輸出資料夾",
    )
    parser.add_argument(
        "--audit-dir",
        type=Path,
        default=DEFAULT_AUDIT_DIR,
        help="Gameday 審核報告 JSON 輸出資料夾",
    )
    parser.add_argument("--match-ids", type=str, help="僅處理指定 match_id 清單（逗號分隔）")
    parser.add_argument(
        "--mode",
        choices=["calibrate", "all"],
        default="calibrate",
        help="校準模式：calibrate（預設，只修偏晚/偏早防退化）或 all（全量對齊差異 >= min-delta）",
    )
    parser.add_argument("--apply", action="store_true", help="實際寫入覆寫表、更新資料庫並匯出靜態檔案")
    parser.add_argument("--no-export", action="store_true", help="搭配 --apply 使用，僅寫入 CSV 與 DB，不重新匯出 JSON/Gameday")
    parser.add_argument("--overwrite-manual", action="store_true", help="允許覆蓋既有純人工（非 [gemini_manifest]）覆寫列")
    parser.add_argument("--batting-pre-roll", type=int, default=5, help="打擊無進場秒數時，相對決勝球往前預留秒數 (預設 5)")
    parser.add_argument("--fielding-pre-roll", type=int, default=5, help="守備相對決勝球／事件起點往前預留秒數 (預設 5)")
    parser.add_argument("--batting-late-margin", type=float, default=2.0, help="打擊判定偏晚寬容秒數 (預設 2.0)")
    parser.add_argument("--batting-early-margin", type=float, default=15.0, help="打擊判定早於前打席結束之寬容秒數 (預設 15.0)")
    parser.add_argument("--fielding-late-guard", type=float, default=2.0, help="守備須早於事件起點之秒數門檻 (預設 2.0)")
    parser.add_argument("--fielding-early-max", type=float, default=60.0, help="守備允許早於事件起點之最大秒數 (預設 60.0)")
    parser.add_argument("--min-delta-sec", type=int, default=3, help="最小更新差距秒數門檻 (預設 3)")
    parser.add_argument("--report-csv", type=Path, help="匯出完整比對報告至指定 CSV 路徑 (utf-8-sig)")
    parser.add_argument(
        "--allow-empty",
        action="store_true",
        help="找不到任何 manifest 檔案或資料夾不存在時安全結束（並容錯單檔異常）",
    )
    parser.add_argument(
        "--continue-on-error",
        action="store_true",
        help="批次執行時若單檔 JSON 損毀或缺少 source，印出警告並繼續處理其餘檔案",
    )
    return parser


def main() -> None:
    parser = build_arg_parser()
    args = parser.parse_args()
    parsed_mids = (
        [int(x.strip()) for x in args.match_ids.split(",") if x.strip()]
        if args.match_ids
        else None
    )
    run_import(
        args.paths,
        db_path=args.db,
        overrides_csv=args.overrides_csv,
        json_output=args.output,
        gameday_dir=args.gameday_dir,
        audit_dir=args.audit_dir,
        match_ids=parsed_mids,
        mode=args.mode,
        apply=args.apply,
        no_export=args.no_export,
        overwrite_manual=args.overwrite_manual,
        batting_pre_roll=args.batting_pre_roll,
        fielding_pre_roll=args.fielding_pre_roll,
        batting_late_margin=args.batting_late_margin,
        batting_early_margin=args.batting_early_margin,
        fielding_late_guard=args.fielding_late_guard,
        fielding_early_max=args.fielding_early_max,
        min_delta_sec=args.min_delta_sec,
        report_csv=args.report_csv,
        allow_empty=args.allow_empty,
        continue_on_error=args.continue_on_error or args.allow_empty,
    )


if __name__ == "__main__":
    main()
