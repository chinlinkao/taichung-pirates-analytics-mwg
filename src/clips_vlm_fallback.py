"""軌道 C：Targeted VLM Fallback 與 OpenCV 局部微調模組 (src/clips_vlm_fallback.py)。

定位與觸發原則：
1. 僅針對「Scorebug 不可靠（is_interpolated=True 或樣本不足）且 ASR 語音未覆蓋」之盲區半局觸發，
   已由 Scorebug 或 Whisper ASR 精準定位之半局 100% 略過。
2. 兩階段九宮格抽幀（10s 粗掃 ＋ 針對緊鄰事件 3s 細掃）連同官網逐打席文字送交 Gemini Vision，
   產出各事件與半局時間區間，並搭配 OpenCV 本壘／內野局部動態 ±2~5 秒微調。
3. 結果寫入受 .gitignore 保護之 data/vlm_cache/{video_id}.json 快取；未設定 GEMINI_API_KEY 時
   仍可套用既有快取，對無快取新盲區則安全略過不中斷主流程（或於 --vlm-mode cv_only 走本機 CV）。
"""

from __future__ import annotations

import base64
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Optional

import cv2
import numpy as np

from src.clips_scorebug import (
    PRE_ROLL_FIELD_SEC,
    PRE_ROLL_PA_SEC,
    PRE_ROLL_PITCH_SEC,
    TMP_MEDIA_DIR,
    get_tmp_media_dir,
)

def _resolve_env_model(env_var: str, default: str) -> str:
    """從環境變數解析模型名稱；若未設定或為空白字串則退回預設值。"""
    return (os.getenv(env_var) or "").strip() or default


DEFAULT_VLM_CACHE_DIR = Path("data/vlm_cache")
DEFAULT_VLM_MODEL = _resolve_env_model("GEMINI_VLM_MODEL", "gemini-3.8-flash")
STRONG_VLM_MODEL = _resolve_env_model("GEMINI_STRONG_VLM_MODEL", "gemini-4-hydrogen")
VLM_FALLBACK_CHAIN: list[str] = [
    "gemini-3.8-flash",
    "gemini-4-hydrogen",
    "gemini-3.5-flash-lite",
]
# 向後相容舊常數名稱
FALLBACK_VLM_MODELS: tuple[str, ...] = tuple(VLM_FALLBACK_CHAIN)
VLM_MAX_RETRIES_PER_MODEL = 1
VLM_BACKOFF_BASE_SEC = 2.0
VLM_BACKOFF_MAX_SEC = 30.0
PROMPT_VERSION = "v3"
RELIABLE_SB_MIN_SAMPLES = 10
MAX_WINDOW_SHEETS = 12
MAX_WINDOW_SPAN_SEC = 1080

PROTECTED_ALIGN_METHODS: frozenset[str] = frozenset(
    {
        "gemini_manifest",
        "dual_track",
        "dual_track_bracket",
        "scorebug_anchor",
        "scorebug_half_start",
        "scorebug_reliever_entry",
        "pre_broadcast",
        "manual",
        "manual_override",
    }
)
WHISPER_HALLUCINATION_MARKERS: tuple[str, ...] = (
    "常見詞彙",
    "常見針對",
    "常見職業",
    "常見職員",
)

# 局部 OpenCV 微調預設 ROI（與主鏡頭本壘構圖相容）
_ROI_DIRT_REF = (0.35, 0.72, 0.55, 0.88)
_ROI_LEFT_OCC = (0.00, 0.25, 0.35, 0.70)
_ROI_BATTER_UPPER = (0.58, 0.48, 0.72, 0.60)
_ROI_INFIELD = (0.14, 0.47, 0.62, 0.63)


def _fmt_mmss(sec: int) -> str:
    s = max(0, int(sec))
    h, rem = divmod(s, 3600)
    m, ss = divmod(rem, 60)
    if h > 0:
        return f"{h:d}:{m:02d}:{ss:02d}"
    return f"{m:02d}:{ss:02d}"


def _load_gemini_api_key(env_path: Path = Path(".env")) -> Optional[str]:
    """由環境變數（GEMINI_API_KEY / GOOGLE_API_KEY）或本地 .env 讀取金鑰；未設定時回傳 None。"""
    for env_var in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        val = os.environ.get(env_var, "").strip()
        if val:
            return val

    repo_env = Path(__file__).resolve().parent.parent / ".env"
    candidates: list[Path] = [env_path]
    if env_path == Path(".env") and repo_env.resolve() != env_path.resolve():
        candidates.append(repo_env)

    for cand_path in candidates:
        if not cand_path.exists():
            continue
        parsed: dict[str, str] = {}
        for raw_line in cand_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            cleaned = v.strip().strip('"').strip("'").strip()
            if cleaned:
                parsed[k.strip()] = cleaned
        for key_name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
            if key_name in parsed:
                return parsed[key_name]
    return None


def _rect_px(norm_rect: tuple[float, float, float, float], w: int, h: int) -> tuple[int, int, int, int]:
    x1, y1, x2, y2 = norm_rect
    return (
        max(0, int(round(x1 * w))),
        max(0, int(round(y1 * h))),
        min(w, int(round(x2 * w))),
        min(h, int(round(y2 * h))),
    )


def _load_scorebug_segments_map(
    conn: Optional[sqlite3.Connection],
    video_ids: set[str],
) -> dict[tuple[str, str], dict[str, Any]]:
    """讀取 video_scorebug_segments 作為半局可靠度判斷依據。"""
    if conn is None or not video_ids:
        return {}
    placeholders = ",".join("?" for _ in video_ids)
    try:
        rows = conn.execute(
            f"""
            SELECT video_id, inning, half_side, start_sec, end_sec, sample_count, is_interpolated
            FROM video_scorebug_segments
            WHERE video_id IN ({placeholders})
            """,
            tuple(sorted(video_ids)),
        ).fetchall()
    except sqlite3.Error:
        return {}

    res: dict[tuple[str, str], dict[str, Any]] = {}
    for r in rows:
        vid = str(r[0])
        inn = int(r[1])
        hs = str(r[2])
        hlabel = f"{inn}局{'上' if hs == 'TOP' else '下'}"
        res[(vid, hlabel)] = {
            "video_id": vid,
            "inning": inn,
            "half_side": hs,
            "half_label": hlabel,
            "start_sec": int(r[3]),
            "end_sec": int(r[4]),
            "sample_count": int(r[5]),
            "is_interpolated": bool(r[6]),
        }
    return res


def _is_reliable_sb(seg: Optional[dict[str, Any]]) -> bool:
    """判斷 video_scorebug_segments 半局紀錄是否具備可靠邊界。"""
    return (
        seg is not None
        and (not bool(seg.get("is_interpolated")))
        and int(seg.get("sample_count") or 0) >= RELIABLE_SB_MIN_SAMPLES
    )


def _split_oversized_no_sb_window(
    vid: str,
    win_start: int,
    win_end: int,
    prev_anchor: Optional[int],
    next_anchor: Optional[int],
    group_halves: list[dict[str, Any]],
    dur: int,
) -> list[dict[str, Any]]:
    """將超過 MAX_WINDOW_SPAN_SEC 的多半局 no_sb 盲區視窗拆分為多個 ≤12 張圖之子視窗。"""
    span = win_end - win_start
    if span <= MAX_WINDOW_SPAN_SEC or len(group_halves) <= 1:
        prot_anchors: list[dict[str, Any]] = []
        for h in group_halves:
            prot_anchors.extend(h.get("prot_anchors", []))
        return [
            {
                "video_id": vid,
                "win_start": int(win_start),
                "win_end": int(win_end),
                "prev_anchor_sec": prev_anchor,
                "next_anchor_sec": next_anchor,
                "halves": group_halves,
                "half_labels": [h["half_label"] for h in group_halves],
                "sb_bounds_by_half": {
                    h["half_label"]: (int(h["start_sec"]), int(h["end_sec"]))
                    for h in group_halves
                    if h.get("has_reliable_sb")
                },
                "known_anchors": prot_anchors,
                "blind_kind": "no_sb",
            }
        ]

    num_chunks = min(len(group_halves), max(2, math.ceil(span / MAX_WINDOW_SPAN_SEC)))
    weights = [
        max(1, sum(1 for e in h.get("events", []) if e.get("is_plate_appearance", True)) or len(h.get("events", [])))
        for h in group_halves
    ]
    total_w = max(1, sum(weights))

    # 依權重將 group_halves 切分為 num_chunks 個連續非空群組
    chunks: list[list[dict[str, Any]]] = []
    idx = 0
    cum_w = 0
    for c_i in range(num_chunks):
        rem_chunks = num_chunks - c_i
        if rem_chunks == 1:
            chunks.append(group_halves[idx:])
            break
        target_cum = (total_w * (c_i + 1)) / num_chunks
        sub: list[dict[str, Any]] = []
        while idx < len(group_halves) - (rem_chunks - 1):
            sub.append(group_halves[idx])
            cum_w += weights[idx]
            idx += 1
            if cum_w >= target_cum:
                break
        chunks.append(sub)

    chunk_weights = [
        max(1, sum(max(1, len(h.get("events", []))) for h in ch))
        for ch in chunks
    ]
    sum_cw = max(1, sum(chunk_weights))

    sub_windows: list[dict[str, Any]] = []
    cur_t = float(win_start)
    for c_i, ch in enumerate(chunks):
        ch_span = span * (chunk_weights[c_i] / sum_cw)
        raw_s = win_start if c_i == 0 else max(win_start, int(round(cur_t)) - 15)
        raw_e = win_end if c_i == len(chunks) - 1 else min(win_end, int(round(cur_t + ch_span)) + 15)
        if dur > 0:
            raw_e = min(dur, raw_e)
        raw_e = max(raw_s + 30, raw_e)

        prot_anchors = []
        for h in ch:
            prot_anchors.extend(h.get("prot_anchors", []))
        sub_windows.append(
            {
                "video_id": vid,
                "win_start": int(raw_s),
                "win_end": int(raw_e),
                "prev_anchor_sec": prev_anchor if c_i == 0 else None,
                "next_anchor_sec": next_anchor if c_i == len(chunks) - 1 else None,
                "halves": ch,
                "half_labels": [h["half_label"] for h in ch],
                "sb_bounds_by_half": {},
                "known_anchors": prot_anchors,
                "blind_kind": "no_sb",
            }
        )
        cur_t += ch_span

    return sub_windows


def detect_blind_windows(
    game: dict[str, Any],
    clips: list[dict[str, Any]],
    conn: Optional[sqlite3.Connection] = None,
) -> list[dict[str, Any]]:
    """識別盲區半局：有可靠 Scorebug 者獨立鎖定切分，僅真正無 Scorebug 且缺 ASR 者才合併並上限切分。"""
    videos = game.get("youtube_videos", [])
    if not videos:
        return []
    duration_by_vid = {str(v["video_id"]): int(v.get("duration_sec") or 0) for v in videos}
    default_vid = str(videos[0]["video_id"])
    seg_map = _load_scorebug_segments_map(conn, set(duration_by_vid.keys()))

    half_statuses: list[dict[str, Any]] = []
    for idx_hi, hi in enumerate(game.get("half_innings", [])):
        hlabel = str(hi["half_label"])
        h_clips = [c for c in clips if c.get("half_label") == hlabel]

        vid = str(h_clips[0]["video_id"]) if h_clips else None
        seg = None
        if vid is not None:
            seg = seg_map.get((vid, hlabel))
        else:
            for cand_vid in duration_by_vid:
                if (cand_vid, hlabel) in seg_map:
                    vid = cand_vid
                    seg = seg_map[(cand_vid, hlabel)]
                    break
        if vid is None:
            vid = default_vid

        if seg is not None:
            h_start = int(seg["start_sec"])
            h_end = int(seg["end_sec"])
            sample_count = int(seg["sample_count"])
            is_interp = bool(seg["is_interpolated"])
        elif h_clips:
            h_start = int(h_clips[0].get("half_start_sec") or 0)
            h_end = int(h_clips[0].get("half_end_sec") or h_start + 60)
            sample_count = 0 if any(c.get("align_method") in ("bracket_interp", "asr_half_interp", "scorebug_half_interp") for c in h_clips) else RELIABLE_SB_MIN_SAMPLES
            is_interp = any(c.get("align_method") in ("bracket_interp", "asr_half_interp", "scorebug_half_interp") for c in h_clips)
        else:
            continue

        has_reliable_sb = (not is_interp) and (sample_count >= RELIABLE_SB_MIN_SAMPLES)

        pa_clips = [c for c in h_clips if c.get("clip_type") == "batting"]
        if pa_clips:
            dual_ratio = (
                sum(
                    1
                    for c in pa_clips
                    if c.get("align_method") in ("gemini_manifest", "dual_track", "dual_track_bracket")
                )
                / len(pa_clips)
            )
        elif h_clips:
            dual_ratio = (
                sum(
                    1
                    for c in h_clips
                    if c.get("align_method") in ("gemini_manifest", "dual_track", "dual_track_bracket")
                )
                / len(h_clips)
            )
        else:
            dual_ratio = 0.0

        unprotected_low_count = sum(
            1
            for c in h_clips
            if c.get("align_method") not in PROTECTED_ALIGN_METHODS and c.get("confidence") == "low"
        )

        if (not has_reliable_sb) and (dual_ratio < 0.5) and ((not h_clips) or (unprotected_low_count > 0)):
            blind_kind: Optional[str] = "no_sb"
        elif (
            has_reliable_sb
            and (dual_ratio < 0.5)
            and (unprotected_low_count > 0)
            and (unprotected_low_count / max(1, len(h_clips)) > 0.5)
        ):
            blind_kind = "sb_bounded"
        else:
            blind_kind = None

        seen_anchor: set[tuple[str, int, int, str]] = set()
        prot_anchors: list[dict[str, Any]] = []
        for c in sorted(h_clips, key=lambda x: int(x.get("event_index") or 0)):
            am = str(c.get("align_method") or "")
            if am in PROTECTED_ALIGN_METHODS and c.get("start_sec") is not None:
                ak = (hlabel, int(c.get("event_index") or 0), int(c["start_sec"]), am)
                if ak not in seen_anchor:
                    seen_anchor.add(ak)
                    prot_anchors.append(
                        {
                            "half_label": hlabel,
                            "event_index": ak[1],
                            "start_sec": ak[2],
                            "align_method": am,
                        }
                    )

        dual_track_secs = [
            int(c["start_sec"])
            for c in h_clips
            if c.get("align_method") in ("gemini_manifest", "dual_track", "dual_track_bracket")
            and c.get("start_sec") is not None
        ]

        half_statuses.append(
            {
                "idx": idx_hi,
                "half_label": hlabel,
                "inning": int(hi["inning"]),
                "half_side": str(hi["half_side"]),
                "video_id": vid,
                "start_sec": h_start,
                "end_sec": h_end,
                "sample_count": sample_count,
                "is_interpolated": is_interp,
                "has_reliable_sb": has_reliable_sb,
                "blind_kind": blind_kind,
                "is_blind": blind_kind is not None,
                "events": hi.get("events", []),
                "prot_anchors": prot_anchors,
                "dual_track_secs": dual_track_secs,
            }
        )

    windows: list[dict[str, Any]] = []
    i = 0
    total_h = len(half_statuses)
    while i < total_h:
        cur = half_statuses[i]
        if not cur["is_blind"]:
            i += 1
            continue
        vid = cur["video_id"]
        dur = duration_by_vid.get(vid, 0)

        # sb_bounded：有可靠 Scorebug 邊界者強制單半局切窗，絕不與鄰局合併
        if cur["blind_kind"] == "sb_bounded":
            win_start = max(0, int(cur["start_sec"]) - 15)
            win_end = int(cur["end_sec"]) + 15
            prot_secs = [a["start_sec"] for a in cur["prot_anchors"]]
            if prot_secs and max(prot_secs) > win_end - 45:
                next_rel_start: Optional[int] = None
                for k in range(i + 1, total_h):
                    if half_statuses[k]["video_id"] == vid and half_statuses[k]["has_reliable_sb"]:
                        next_rel_start = int(half_statuses[k]["start_sec"])
                        break
                ext_end = max(win_end, max(prot_secs) + 90)
                if next_rel_start is not None:
                    ext_end = min(ext_end, next_rel_start + 15)
                win_end = ext_end

            if dur > 0:
                win_end = min(dur, win_end)
            win_end = max(win_start + 30, win_end)

            prev_anchor = None
            for k in range(i - 1, -1, -1):
                if half_statuses[k]["video_id"] == vid and half_statuses[k]["has_reliable_sb"]:
                    prev_anchor = int(half_statuses[k]["end_sec"])
                    break
            next_anchor = None
            for k in range(i + 1, total_h):
                if half_statuses[k]["video_id"] == vid and half_statuses[k]["has_reliable_sb"]:
                    next_anchor = int(half_statuses[k]["start_sec"])
                    break

            windows.append(
                {
                    "video_id": vid,
                    "win_start": int(win_start),
                    "win_end": int(win_end),
                    "prev_anchor_sec": prev_anchor,
                    "next_anchor_sec": next_anchor,
                    "halves": [cur],
                    "half_labels": [cur["half_label"]],
                    "sb_bounds_by_half": {cur["half_label"]: (int(cur["start_sec"]), int(cur["end_sec"]))},
                    "known_anchors": list(cur["prot_anchors"]),
                    "blind_kind": "sb_bounded",
                }
            )
            i += 1
            continue

        # no_sb：僅合併相鄰同樣無可靠 Scorebug 之半局
        j = i
        while j < total_h and half_statuses[j]["blind_kind"] == "no_sb" and half_statuses[j]["video_id"] == vid:
            j += 1

        group_halves = half_statuses[i:j]

        # 下界：僅信任非插值／可靠的前置半局
        if i == 0 or half_statuses[i - 1]["video_id"] != vid:
            win_start = 0
            prev_anchor = None
        else:
            prev_anchor = None
            for k in range(i - 1, -1, -1):
                if half_statuses[k]["video_id"] != vid:
                    break
                if half_statuses[k]["has_reliable_sb"] or (not half_statuses[k]["is_interpolated"]):
                    prev_anchor = int(half_statuses[k]["end_sec"])
                    break
            if prev_anchor is None:
                prev_anchor = int(half_statuses[i - 1]["end_sec"])
            win_start = max(0, prev_anchor - 10)

        # 上界：嚴禁以插值鄰局截斷，優先尋找下一個可靠 Scorebug 半局起點
        next_anchor = None
        next_rel_idx: Optional[int] = None
        for k in range(j, total_h):
            if half_statuses[k]["video_id"] != vid:
                break
            if half_statuses[k]["has_reliable_sb"]:
                next_rel_idx = k
                next_anchor = int(half_statuses[k]["start_sec"])
                break

        if next_anchor is not None:
            win_end = next_anchor + 15
        else:
            raw_end = int(group_halves[-1]["end_sec"]) + 30
            win_end = dur if dur > raw_end else raw_end

        # 若後續存在非盲區插值半局且含有 dual_track 錨點，可做上界參考
        search_end = next_rel_idx if next_rel_idx is not None else total_h
        mid_dt_secs: list[int] = []
        for k in range(j, search_end):
            if half_statuses[k]["video_id"] != vid:
                break
            mid_dt_secs.extend(half_statuses[k]["dual_track_secs"])
        if mid_dt_secs:
            win_end = min(win_end, min(mid_dt_secs) + 15)

        group_prot_secs = [a["start_sec"] for h in group_halves for a in h["prot_anchors"]]
        if group_prot_secs:
            win_end = max(win_end, max(group_prot_secs) + 60)

        if dur > 0:
            win_end = min(dur, win_end)
        win_end = max(win_start + 30, win_end)

        windows.extend(
            _split_oversized_no_sb_window(
                vid=vid,
                win_start=win_start,
                win_end=win_end,
                prev_anchor=prev_anchor,
                next_anchor=next_anchor,
                group_halves=group_halves,
                dur=dur,
            )
        )
        i = j

    return windows


def build_contact_sheets(
    video_path: Path,
    timestamps: list[int],
    out_dir: Path,
    prefix: str,
    tile_w: int = 426,
    tile_h: int = 240,
) -> list[dict[str, Any]]:
    """將指定時間戳記抽幀並拼接為 3x3 九宮格 JPEG（含 MM:SS (XXXs) 高對比標籤）。"""
    if not timestamps:
        return []
    out_dir.mkdir(parents=True, exist_ok=True)
    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        raise RuntimeError(f"無法開啟影片檔：{video_path}")

    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    duration = (total_frames / fps) if (total_frames > 0 and fps > 0) else 0.0

    # 若為裁切過之區段檔，嘗試由檔名判定起始時間偏移；若為完整檔則偏移為 0
    offset_sec = 0
    m_off = re.search(r"_sec_(\d+)_(\d+)\.mp4$", video_path.name)
    if m_off:
        offset_sec = int(m_off.group(1))

    sheets: list[dict[str, Any]] = []
    try:
        for chunk_idx in range(0, len(timestamps), 9):
            chunk_ts = timestamps[chunk_idx : chunk_idx + 9]
            tiles: list[np.ndarray] = []
            for cell_idx, t in enumerate(chunk_ts, start=1):
                rel_t = max(0.0, float(t - offset_sec))
                if duration > 0:
                    rel_t = min(max(0.0, duration - 0.1), rel_t)
                cap.set(cv2.CAP_PROP_POS_FRAMES, int(round(rel_t * fps)))
                ok, frame = cap.read()
                if not ok or frame is None:
                    tile = np.zeros((tile_h, tile_w, 3), dtype=np.uint8)
                else:
                    tile = cv2.resize(frame, (tile_w, tile_h))

                label = f"#{cell_idx} | {t}s ({_fmt_mmss(t)})"
                font_scale = 0.58 if tile_w >= 300 else max(0.35, tile_w / 520.0)
                thickness = 2 if tile_w >= 260 else 1
                (txt_w, txt_h), baseline = cv2.getTextSize(
                    label, cv2.FONT_HERSHEY_SIMPLEX, font_scale, thickness
                )
                if txt_w > tile_w - 14 and txt_w > 0:
                    font_scale = max(0.28, font_scale * ((tile_w - 14) / txt_w))
                    (txt_w, txt_h), baseline = cv2.getTextSize(
                        label, cv2.FONT_HERSHEY_SIMPLEX, font_scale, thickness
                    )

                pad_x = 6
                pad_y = 5
                box_x1 = 3
                box_y1 = 3
                box_x2 = min(tile_w - 2, max(box_x1 + 10, box_x1 + txt_w + pad_x * 2))
                box_y2 = min(tile_h - 2, max(box_y1 + 10, box_y1 + txt_h + baseline + pad_y * 2))

                cv2.rectangle(tile, (box_x1, box_y1), (box_x2, box_y2), (0, 0, 0), -1)
                cv2.rectangle(tile, (box_x1, box_y1), (box_x2, box_y2), (0, 255, 255), 1)
                text_x = min(tile_w - 4, box_x1 + pad_x)
                text_y = min(tile_h - 3, box_y1 + pad_y + txt_h)
                cv2.putText(
                    tile,
                    label,
                    (text_x, text_y),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    font_scale,
                    (0, 255, 255),
                    thickness,
                    cv2.LINE_AA,
                )
                tiles.append(tile)

            while len(tiles) < 9:
                tiles.append(np.zeros((tile_h, tile_w, 3), dtype=np.uint8))

            rows = [np.hstack(tiles[r : r + 3]) for r in range(0, 9, 3)]
            grid = np.vstack(rows)
            grid_h, grid_w = grid.shape[:2]
            for line_y in (tile_h, tile_h * 2):
                if 0 < line_y < grid_h:
                    cv2.line(grid, (0, line_y), (grid_w - 1, line_y), (0, 255, 255), 3)
            for line_x in (tile_w, tile_w * 2):
                if 0 < line_x < grid_w:
                    cv2.line(grid, (line_x, 0), (line_x, grid_h - 1), (0, 255, 255), 3)

            out_path = out_dir / f"{prefix}_{chunk_idx // 9 + 1:02d}.jpg"
            cv2.imwrite(str(out_path), grid, [cv2.IMWRITE_JPEG_QUALITY, 88])
            sheets.append({"path": out_path, "timestamps": list(chunk_ts)})
    finally:
        cap.release()

    return sheets


def compute_grid_hit_rate(
    events: list[dict[str, Any]],
    sample_timestamps: list[int],
) -> float:
    """計算 VLM 已定位事件中，start_sec 落在任一抽幀時間點 ±1 秒內的比例。"""
    matched_starts = [
        int(e["start_sec"])
        for e in events
        if e.get("matched_by_vlm") and e.get("start_sec") is not None
    ]
    if not matched_starts or not sample_timestamps:
        return 1.0
    ts_set = {int(t) for t in sample_timestamps}
    hits = sum(1 for st in matched_starts if any((st + d) in ts_set for d in (-1, 0, 1)))
    return hits / len(matched_starts)


def _mark_piled_events(events: list[dict[str, Any]]) -> None:
    """標記多個不同已定位事件擠在同一秒的堆疊現象 (is_piled)。"""
    counts = Counter(
        int(e["start_sec"])
        for e in events
        if e.get("matched_by_vlm") and e.get("start_sec") is not None
    )
    for e in events:
        if e.get("matched_by_vlm") and e.get("start_sec") is not None:
            e["is_piled"] = counts[int(e["start_sec"])] >= 2
        else:
            e["is_piled"] = False


def parse_vlm_response_json(
    raw_text: str,
    win_start: int,
    win_end: int,
    expected_events: list[dict[str, Any]],
) -> dict[str, Any]:
    """解析 VLM 回傳之 JSON（缺漏事件保留為 None 不填補堆疊、範圍夾緊與單調遞增防呆）。"""
    text = (raw_text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    m_obj = re.search(r"\{.*\}", text, flags=re.DOTALL)
    if m_obj:
        text = m_obj.group(0)

    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("VLM 回應根節點必須為 JSON Object")

    def _clamp(val: Any, fallback: int) -> int:
        try:
            v = int(round(float(val)))
        except (TypeError, ValueError):
            return fallback
        return max(win_start, min(win_end, v))

    game_start_sec = _clamp(data.get("game_start_sec"), win_start) if data.get("game_start_sec") is not None else None

    half_bounds: dict[str, dict[str, int]] = {}
    for hb in data.get("half_boundaries", []) or []:
        if not isinstance(hb, dict) or not hb.get("half_label"):
            continue
        hl = str(hb["half_label"]).strip()
        hs = _clamp(hb.get("start_sec"), win_start)
        he = _clamp(hb.get("end_sec"), win_end)
        if he < hs:
            he = min(win_end, hs + 20)
        half_bounds[hl] = {"start_sec": hs, "end_sec": he}

    raw_by_key: dict[tuple[str, int], dict[str, Any]] = {}
    for ev in data.get("events", []) or []:
        if not isinstance(ev, dict):
            continue
        hl = str(ev.get("half_label") or "").strip()
        try:
            ev_idx = int(ev["event_index"])
        except (KeyError, TypeError, ValueError):
            continue
        raw_by_key[(hl, ev_idx)] = ev

    normalized_events: list[dict[str, Any]] = []
    prev_t = win_start
    for exp in expected_events:
        key = (str(exp["half_label"]), int(exp["event_index"]))
        raw_ev = raw_by_key.get(key)
        hb = half_bounds.get(key[0])
        low_b = hb["start_sec"] if hb else win_start
        high_b = hb["end_sec"] if hb else win_end

        if raw_ev is not None and raw_ev.get("start_sec") is not None:
            st = _clamp(raw_ev.get("start_sec"), max(prev_t, low_b))
            st = max(prev_t, st)
            en = _clamp(raw_ev.get("end_sec"), min(high_b, st + 15))
            en = max(st, en)
            needs_fine = bool(raw_ev.get("needs_fine_scan", False))
            cue = str(raw_ev.get("visual_cue") or "").strip()
            has_match = True
            prev_t = st
        else:
            # 缺漏事件不以 prev_t 填補，保留為未定位以免多事件堆疊在同一秒
            st = None
            en = None
            needs_fine = False
            cue = ""
            has_match = False

        normalized_events.append(
            {
                "half_label": key[0],
                "event_index": key[1],
                "start_sec": st,
                "end_sec": en,
                "needs_fine_scan": needs_fine,
                "visual_cue": cue,
                "matched_by_vlm": has_match,
                "is_piled": False,
            }
        )

    _mark_piled_events(normalized_events)

    return {
        "game_start_sec": game_start_sec,
        "half_boundaries": half_bounds,
        "events": normalized_events,
    }


def _load_filtered_asr_cues(
    video_id: str,
    win_start: int,
    win_end: int,
    transcript_dir: Path = Path("data/transcripts"),
    max_lines: int = 14,
) -> list[str]:
    """載入視窗內並已過濾 Whisper initial_prompt 靜音幻覺的主播逐字稿關鍵句。"""
    tpath = transcript_dir / f"{video_id}.json"
    if not tpath.exists():
        return []
    try:
        doc = json.loads(tpath.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []

    keywords = ("局", "上半", "下半", "棒", "結束", "換投", "三振", "保送", "安打", "出局")
    candidates: list[tuple[int, str]] = []
    for seg in doc.get("segments", []) or []:
        try:
            st = int(round(float(seg.get("start", -1))))
        except (TypeError, ValueError):
            continue
        if not (win_start - 15 <= st <= win_end + 15):
            continue
        txt = str(seg.get("text") or "").strip()
        if not txt or len(txt) < 3:
            continue
        if any(marker in txt for marker in WHISPER_HALLUCINATION_MARKERS):
            continue
        if any(kw in txt for kw in keywords):
            candidates.append((st, txt))

    if not candidates:
        return []
    if len(candidates) > max_lines:
        step = (len(candidates) - 1) / max(1, max_lines - 1)
        picked = [candidates[int(round(i * step))] for i in range(max_lines)]
    else:
        picked = candidates

    return [f"- [{_fmt_mmss(st)} ({st}s)] {txt}" for st, txt in picked]


def _build_vlm_prompt(
    game: dict[str, Any],
    window: dict[str, Any],
    expected_events: list[dict[str, Any]],
    is_fine_pass: bool = False,
    transcript_dir: Path = Path("data/transcripts"),
) -> str:
    """組合交給 Gemini Vision 的繁體中文結構化定位 Prompt（無寫死範例秒數，附 SB/錨點/ASR 脈絡）。"""
    halves_desc = "、".join(h["half_label"] for h in window["halves"])
    prev_hint = (
        f"上一已知半局結束於約 {window['prev_anchor_sec']} 秒（{_fmt_mmss(window['prev_anchor_sec'])}）。"
        if window.get("prev_anchor_sec") is not None
        else (
            "此區段涵蓋影片開頭。注意：部分影片開播時比賽可能已進行中（未必有賽前熱身），"
            "請嚴格依據實際畫面判讀，切勿套用固定秒數；若有賽前列隊敬禮與捕手／投手熱身時間，請排除並找出第一位打者站進打擊區開打的秒數。"
        )
    )
    next_hint = (
        f"下一已知半局開始於約 {window['next_anchor_sec']} 秒（{_fmt_mmss(window['next_anchor_sec'])}）。"
        if window.get("next_anchor_sec") is not None
        else ""
    )

    extra_blocks: list[str] = []
    sb_bounds = window.get("sb_bounds_by_half") or {}
    if sb_bounds:
        sb_lines = [
            f"- {hl} 可靠記分板時間窗：{int(s)}s ~ {int(e)}s（{_fmt_mmss(int(s))} ~ {_fmt_mmss(int(e))}），該半局所有事件必須落於此區間內。"
            for hl, (s, e) in sb_bounds.items()
        ]
        extra_blocks.append("【已知 Scorebug 半局硬邊界】\n" + "\n".join(sb_lines))

    known_anchors = window.get("known_anchors") or []
    if known_anchors:
        anchor_lines = [
            f"- {a['half_label']} event_index={a['event_index']} 已鎖定於 {a['start_sec']}s（{_fmt_mmss(int(a['start_sec']))}，來源={a['align_method']}），前後事件須維持時序一致。"
            for a in known_anchors[:15]
        ]
        extra_blocks.append("【已知事件時間錨點（不可違反時序）】\n" + "\n".join(anchor_lines))

    vid = str(window.get("video_id") or "")
    if vid:
        asr_cues = _load_filtered_asr_cues(
            vid, int(window["win_start"]), int(window["win_end"]), transcript_dir=transcript_dir
        )
        if asr_cues:
            extra_blocks.append("【參考主播逐字稿關鍵句（已過濾雜訊）】\n" + "\n".join(asr_cues))

    extra_context = ("\n\n" + "\n\n".join(extra_blocks)) if extra_blocks else ""

    ev_lines = []
    for ev in expected_events:
        kind = "打席" if ev.get("is_plate_appearance") else "非打席異動"
        ev_lines.append(
            f"- [{ev['half_label']} event_index={ev['event_index']} | {kind}] {ev['event_text']}"
        )
    ev_block = "\n".join(ev_lines)

    pass_note = (
        "這是針對緊湊交錯事件的「3 秒高密度細掃 3×3 九宮格」（亮黃格線分隔），"
        "每格左上角皆烙印有 `#格號 | 秒數 (MM:SS)` 高對比標籤（例如 `#1 | 750s (12:30)`）。"
        "請直接讀取該格左上角烙印的格號與秒數回傳，切勿自行推算格子順序，並為下列目標事件精準校準秒數。"
        if is_fine_pass
        else "這是每 10 秒一格的「粗掃 3×3 九宮格」（亮黃格線分隔），"
        "每格左上角皆烙印有 `#格號 | 秒數 (MM:SS)` 高對比標籤（例如 `#1 | 750s (12:30)`）。"
        "請直接讀取該格左上角烙印的格號與秒數回傳，切勿自行推算格子順序。"
    )

    return (
        f"你是台灣少棒比賽轉播影像時間軸定位專家。本場對戰為「{game['away_team']}（先攻／上）vs {game['home_team']}（後攻／下）」。\n"
        f"{pass_note}\n"
        f"涵蓋半局：{halves_desc}（影片區間 {window['win_start']}s ~ {window['win_end']}s）。\n"
        f"{prev_hint}{next_hint}"
        f"{extra_context}\n\n"
        "請直接讀取每格左上角烙印之 `#格號 | 秒數` 標籤與畫面語意（打者站進左/右打擊區、揮棒跑壘、牽制、主審手勢、攻守交換跑離場內、以及左下角記分板若有顯示的局數/出局數），"
        "為以下官網事件依時序定位出對應秒數區間（僅填寫實際看得到對應畫面的事件，看不出者可略過切勿猜測擠在同一秒）：\n"
        f"{ev_block}\n\n"
        "請只輸出嚴格 JSON，欄位結構如下（請以畫面實際整數秒數取代 <int_sec> 佔位符）：\n"
        "{\n"
        '  "game_start_sec": "<int_sec_or_null>",\n'
        '  "half_boundaries": [\n'
        '    {"half_label": "<half_label>", "start_sec": "<int_sec>", "end_sec": "<int_sec>"}\n'
        "  ],\n"
        '  "events": [\n'
        '    {"half_label": "<half_label>", "event_index": 2, "start_sec": "<int_sec>", "end_sec": "<int_sec>", "needs_fine_scan": false, "visual_cue": "簡短描述畫面"}\n'
        "  ]\n"
        "}\n"
        "規則：所有 start_sec 必須單調遞增且落在區間與可靠 Scorebug 邊界內；請直接讀取該格左上角烙印的格號與秒數回傳，切勿自行推算格子順序；若兩事件交替緊湊不易區分，請將 needs_fine_scan 設為 true。"
    )


def call_vlm_on_sheets(
    sheet_paths: list[Path],
    prompt_text: str,
    model_name: str = DEFAULT_VLM_MODEL,
    api_key: Optional[str] = None,
) -> tuple[str, str]:
    """呼叫 Gemini Interactions API（含 404 自動備援與 503/429 跨算力池快速切換），回傳 (回應文字, 實際使用模型)。"""
    from google import genai

    key = api_key or _load_gemini_api_key()
    if not key:
        raise RuntimeError("未設定 GEMINI_API_KEY")

    client = genai.Client(api_key=key)
    input_parts: list[dict[str, Any]] = [{"type": "text", "text": prompt_text}]
    for p in sheet_paths:
        input_parts.append(
            {
                "type": "image",
                "data": base64.b64encode(p.read_bytes()).decode("ascii"),
                "mime_type": "image/jpeg",
            }
        )

    candidates: list[str] = [model_name]
    for fb in VLM_FALLBACK_CHAIN:
        if fb not in candidates:
            candidates.append(fb)

    last_exc: Optional[Exception] = None
    transient_retry_count = 0
    for cand in candidates:
        for attempt in range(VLM_MAX_RETRIES_PER_MODEL + 1):
            try:
                interaction = client.interactions.create(
                    model=cand,
                    input=input_parts,
                    response_format=[{"type": "text", "mime_type": "application/json"}],
                    store=False,
                )
                txt = getattr(interaction, "output_text", None) or ""
                if txt.strip():
                    if cand != model_name:
                        print(f"    -> [VLM] 模型 {model_name} 不可用，已自動切換為 {cand}", flush=True)
                    return txt, cand
                break
            except Exception as exc:
                last_exc = exc
                status_code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
                msg = str(exc).lower()
                is_model_missing = status_code == 404 or any(
                    tok in msg for tok in ("404", "not_found", "not found", "unsupported", "invalid argument")
                )
                if is_model_missing:
                    break
                is_transient = status_code in (429, 503) or any(
                    tok in msg
                    for tok in (
                        "429",
                        "resource_exhausted",
                        "resource exhausted",
                        "503",
                        "service_unavailable",
                        "service unavailable",
                        "unavailable",
                        "overloaded",
                        "rate limit",
                    )
                )
                if is_transient:
                    if attempt < VLM_MAX_RETRIES_PER_MODEL:
                        wait_s = min(
                            VLM_BACKOFF_MAX_SEC,
                            VLM_BACKOFF_BASE_SEC * (2 ** transient_retry_count),
                        )
                        transient_retry_count += 1
                        print(
                            f"    -> [VLM] 遭遇 503/429 暫時性限流或過載 ({cand})，{wait_s:.0f} 秒後重試 ({attempt + 1}/{VLM_MAX_RETRIES_PER_MODEL})...",
                            flush=True,
                        )
                        time.sleep(wait_s)
                        continue
                    print(
                        f"    -> [VLM] {cand} 重試仍遇 503/429，立即切換至下一算力池模型...",
                        flush=True,
                    )
                    break
                raise

    raise RuntimeError(f"所有候選 VLM 模型皆呼叫失敗 ({candidates}): {last_exc}")


def refine_event_sec_with_opencv(
    video_path: Path,
    est_sec: int,
    win_bounds: tuple[int, int],
    is_pitching: bool = False,
) -> tuple[int, bool]:
    """在 [est_sec - 12, est_sec + 12] 內執行抗雲影 OpenCV 局部微調（偏移上限 ±5s）。"""
    w_start, w_end = int(win_bounds[0]), int(win_bounds[1])
    scan_s = max(w_start, int(est_sec) - 12)
    scan_e = min(w_end, int(est_sec) + 12)
    if scan_e - scan_s < 4 or not video_path.exists():
        return int(est_sec), False

    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        return int(est_sec), False

    offset_sec = 0
    m_off = re.search(r"_sec_(\d+)_(\d+)\.mp4$", video_path.name)
    if m_off:
        offset_sec = int(m_off.group(1))

    try:
        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        if w <= 0 or h <= 0 or total_frames <= 0:
            return int(est_sec), False

        # 取局部窗內抽樣影格建立參考背景
        frames: list[tuple[float, np.ndarray]] = []
        t = float(scan_s)
        while t <= scan_e + 1e-6:
            rel_t = max(0.0, t - offset_sec)
            idx = min(total_frames - 1, int(round(rel_t * fps)))
            cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
            ok, fr = cap.read()
            if ok and fr is not None:
                frames.append((t, fr))
            t += 0.5
        if len(frames) < 6:
            return int(est_sec), False

        med = np.median(np.stack([fr for _, fr in frames], axis=0), axis=0).astype(np.uint8)
        dx1, dy1, dx2, dy2 = _rect_px(_ROI_DIRT_REF, w, h)
        ox1, oy1, ox2, oy2 = _rect_px(_ROI_LEFT_OCC, w, h)
        bx1, by1, bx2, by2 = _rect_px(_ROI_BATTER_UPPER, w, h)
        ix1, iy1, ix2, iy2 = _rect_px(_ROI_INFIELD, w, h)

        bg_dirt = np.mean(med[dy1:dy2, dx1:dx2].astype(np.float32), axis=(0, 1)) + 1e-3

        occ_cnt = 0
        cand_scores: list[tuple[float, float]] = []
        prev_inf: Optional[np.ndarray] = None

        for cur_t, fr in frames:
            cur_dirt = np.mean(fr[dy1:dy2, dx1:dx2].astype(np.float32), axis=(0, 1)) + 1e-3
            gain = np.clip(bg_dirt / cur_dirt, 0.65, 1.55)
            fr_norm = np.clip(fr.astype(np.float32) * gain, 0, 255).astype(np.uint8)
            fg = np.max(cv2.absdiff(fr_norm, med), axis=2) > 30

            left_occ = float(np.mean(fg[oy1:oy2, ox1:ox2]))
            if left_occ > 0.25:
                occ_cnt += 1

            inf_gray = cv2.cvtColor(fr_norm[iy1:iy2, ix1:ix2], cv2.COLOR_BGR2GRAY).astype(np.float32)
            inf_mot = float(np.mean(np.abs(inf_gray - prev_inf))) if prev_inf is not None else 0.0
            prev_inf = inf_gray
            bat_fg = float(np.mean(fg[by1:by2, bx1:bx2]))

            if abs(cur_t - est_sec) <= 5.0 and left_occ <= 0.25:
                score = inf_mot if is_pitching else (bat_fg * 20.0 + inf_mot * 0.4)
                cand_scores.append((cur_t, score))

        if occ_cnt / len(frames) > 0.40 or not cand_scores:
            return int(est_sec), False

        # 取局部最佳點並約束偏移在 ±5s 內
        best_t, best_score = max(cand_scores, key=lambda x: x[1])
        if best_score < 2.0:
            return int(est_sec), False
        refined = int(round(best_t))
        refined = max(int(est_sec) - 5, min(int(est_sec) + 5, refined))
        refined = max(w_start, min(w_end, refined))
        return refined, (refined != int(est_sec))
    finally:
        cap.release()


def _download_blind_section(
    video_id: str,
    win_start: int,
    win_end: int,
    tmp_dir: Optional[Path] = None,
) -> Path:
    """取得涵蓋盲區之本地影片檔：優先讀取預載快取，否則多線程下載整支 360p 暫存檔或區段下載。"""
    from src.clips_scorebug import _get_yt_cookies_args, find_cached_video

    tmp_dir = Path(tmp_dir) if tmp_dir is not None else get_tmp_media_dir()

    cached = find_cached_video(video_id)
    if cached is not None:
        print(f"    -> [Cache] {video_id} 命中預載影片 ({cached})，略過 yt-dlp 下載", flush=True)
        return cached

    tmp_dir.mkdir(parents=True, exist_ok=True)
    full_tmp = tmp_dir / f"{video_id}.mp4"
    if full_tmp.exists() and full_tmp.stat().st_size > 100_000:
        return full_tmp

    if win_end <= 900:
        poc_clip = Path("data/tmp_poc_videos") / f"{video_id}_0_900.mp4"
        if poc_clip.exists() and poc_clip.stat().st_size > 100_000:
            return poc_clip

    sec_path = tmp_dir / f"{video_id}_sec_{win_start}_{win_end}.mp4"
    if sec_path.exists() and sec_path.stat().st_size > 50_000:
        return sec_path

    url = f"https://www.youtube.com/watch?v={video_id}"
    fmt = (
        "bestvideo[height<=360][vcodec^=avc1][ext=mp4]/best[height<=360][ext=mp4]/"
        "bestvideo[height<=360][ext=mp4]/bestvideo[height<=480][ext=mp4]/best[height<=480]"
    )
    cookies_args = _get_yt_cookies_args()

    # 優先使用 --concurrent-fragments 8 多線程整檔下載 360p（通常 15~30s 即可完成，且同片多盲區共用）
    full_cmd = [
        sys.executable,
        "-m",
        "yt_dlp",
        "-f",
        fmt,
        "--concurrent-fragments",
        "8",
        "--no-part",
        "--quiet",
        *cookies_args,
        "-o",
        str(full_tmp),
        url,
    ]
    res_full = subprocess.run(full_cmd, capture_output=True, text=True)
    if res_full.returncode == 0 and full_tmp.exists() and full_tmp.stat().st_size > 100_000:
        return full_tmp
    full_tmp.unlink(missing_ok=True)

    # 備援：退回 --download-sections 單段下載
    section_arg = f"*{_fmt_mmss(win_start)}-{_fmt_mmss(win_end)}"
    sec_cmd = [
        sys.executable,
        "-m",
        "yt_dlp",
        "-f",
        fmt,
        "--download-sections",
        section_arg,
        "--force-keyframes-at-cuts",
        "--no-part",
        "--quiet",
        *cookies_args,
        "-o",
        str(sec_path),
        url,
    ]
    subprocess.run(sec_cmd, check=True)
    return sec_path


def _clip_order_key(inning: int, half_side: str, event_index: int) -> tuple[int, int, int]:
    return (int(inning), 0 if str(half_side) == "TOP" else 1, int(event_index))


def _apply_vlm_alignment_to_clips(
    clips: list[dict[str, Any]],
    vid: str,
    vlm_result: dict[str, Any],
    use_opencv_refine: bool,
    window_half_labels: Optional[set[str]] = None,
    seg_map: Optional[dict[tuple[str, str], dict[str, Any]]] = None,
) -> int:
    """將 VLM 時間軸套用至單場片段清單（含保護清單、視窗白名單、SB 邊界與錨點單調性 5 道閘門）。"""
    ev_map: dict[tuple[str, int], dict[str, Any]] = {
        (str(e["half_label"]), int(e["event_index"])): e
        for e in vlm_result.get("events", [])
    }
    hb_map: dict[str, dict[str, int]] = vlm_result.get("half_boundaries", {})
    coarse_hit_rate = float(vlm_result.get("coarse_grid_hit_rate", 1.0))
    vlm_events = vlm_result.get("events", [])
    total_vlm_evs = len(vlm_events)
    matched_vlm_evs = sum(
        1 for e in vlm_events if e.get("matched_by_vlm") and e.get("start_sec") is not None
    )
    matched_ratio = matched_vlm_evs / max(1, total_vlm_evs)
    is_low_quality_window = (coarse_hit_rate < 0.35) or (total_vlm_evs >= 4 and matched_ratio < 0.30)

    # 預先整理該影片在同場次所有不可覆寫之既定錨點
    protected_anchors: list[tuple[tuple[int, int, int], int]] = []
    for ac in clips:
        if ac.get("video_id") != vid:
            continue
        if ac.get("align_method") in PROTECTED_ALIGN_METHODS and ac.get("start_sec") is not None:
            ak = _clip_order_key(int(ac["inning"]), str(ac["half_side"]), int(ac["event_index"]))
            protected_anchors.append((ak, int(ac["start_sec"])))

    vid_reliable_sbs: list[tuple[str, int, int]] = []
    if seg_map:
        for (s_vid, s_hl), seg in seg_map.items():
            if s_vid == vid and _is_reliable_sb(seg):
                vid_reliable_sbs.append((s_hl, int(seg["start_sec"]), int(seg["end_sec"])))

    def _passes_post_guards(c: dict[str, Any], hl: str, ev_idx: int, base_sec: int) -> bool:
        # 閘門 2：若本半局有可靠 Scorebug，禁止落在半局外 ±25s；首位投手與起點誤差不得逾 30s
        if seg_map is not None:
            own_seg = seg_map.get((vid, hl))
            if _is_reliable_sb(own_seg):
                sb_s = int(own_seg["start_sec"])
                sb_e = int(own_seg["end_sec"])
                if base_sec < sb_s - 25 or base_sec > sb_e + 25:
                    return False
                if c.get("clip_type") == "pitching" and ev_idx <= 1 and abs(base_sec - sb_s) > 30:
                    return False

        # 閘門 3：禁止落入同影片其他半局之可靠 Scorebug 區間內
        for other_hl, o_s, o_e in vid_reliable_sbs:
            if other_hl == hl:
                continue
            if o_s + 20 <= base_sec <= o_e - 20:
                return False

        # 閘門 4：不得與同場既定保護錨點發生時序倒置
        ck = _clip_order_key(int(c["inning"]), str(c["half_side"]), ev_idx)
        for ak, a_sec in protected_anchors:
            if ak < ck and base_sec < a_sec - 15:
                return False
            if ak > ck and base_sec > a_sec + 15:
                return False

        # 閘門 5a：原為高信心片段且偏移超過 60s 時拒絕覆寫防退化
        orig_start = c.get("start_sec")
        if c.get("confidence") == "high" and orig_start is not None:
            if abs(base_sec - int(orig_start)) > 60:
                return False

        return True

    upgraded = 0
    for c in clips:
        if c.get("video_id") != vid:
            continue
        # 閘門 0：保護既有高可信方法 + 嚴格限定寫入當前視窗白名單半局
        if c.get("align_method") in PROTECTED_ALIGN_METHODS:
            continue
        hl = str(c["half_label"])
        if window_half_labels is not None and hl not in window_half_labels:
            continue

        ev_idx = int(c["event_index"])
        hb = hb_map.get(hl)
        ev_res = ev_map.get((hl, ev_idx))

        if ev_res is not None:
            # 閘門 1：VLM 未回傳之事件（matched_by_vlm=False 或 start_sec=None）保留原值
            if (not ev_res.get("matched_by_vlm")) or ev_res.get("start_sec") is None:
                continue

            raw_start = int(ev_res["start_sec"])
            raw_end = int(ev_res.get("end_sec") or raw_start + 12)
            refined_sec = ev_res.get("opencv_refined_sec")

            if c.get("clip_type") == "fielding":
                base_sec = refined_sec if (use_opencv_refine and refined_sec is not None) else max(0, raw_end - PRE_ROLL_FIELD_SEC)
                base_sec = max(base_sec, max(0, raw_start - 4))
            elif c.get("clip_type") == "pitching" and ev_idx <= 1:
                h_st = hb["start_sec"] if hb else raw_start
                base_sec = max(0, int(h_st) - PRE_ROLL_PITCH_SEC)
            else:
                # 若 VLM 已回傳打者進場起點，僅微留 2 秒緩衝避免過度倒退至上一棒
                if use_opencv_refine and refined_sec is not None:
                    base_sec = max(0, int(refined_sec) - 2)
                else:
                    base_sec = max(0, raw_start - min(2, PRE_ROLL_PA_SEC))

            base_sec = int(base_sec)
            # 閘門 5b：VLM 低品質視窗熔斷（低吻合率或極低匹配覆蓋率時，拒絕覆蓋既有 medium/high 片段，且最高僅給 medium）
            if is_low_quality_window and c.get("confidence") in ("high", "medium"):
                continue
            if not _passes_post_guards(c, hl, ev_idx, base_sec):
                continue

            if hb:
                c["half_start_sec"] = int(hb["start_sec"])
                c["half_end_sec"] = int(hb["end_sec"])
            c["start_sec"] = base_sec
            was_refined = bool(use_opencv_refine and ev_res.get("opencv_refined"))
            c["align_method"] = "vlm_cv_refined" if was_refined else "vlm_fallback"
            is_high = (
                (not is_low_quality_window)
                and bool(ev_res.get("matched_by_vlm"))
                and (not bool(ev_res.get("is_piled")))
                and (coarse_hit_rate >= 0.5)
            )
            c["confidence"] = "high" if is_high else "medium"
            upgraded += 1
        elif c.get("clip_type") == "pitching" and ev_idx <= 1 and hb:
            if is_low_quality_window and c.get("confidence") in ("high", "medium"):
                continue
            base_sec = max(0, int(hb["start_sec"]) - PRE_ROLL_PITCH_SEC)
            if not _passes_post_guards(c, hl, ev_idx, base_sec):
                continue
            c["half_start_sec"] = int(hb["start_sec"])
            c["half_end_sec"] = int(hb["end_sec"])
            c["start_sec"] = int(base_sec)
            c["align_method"] = "vlm_fallback"
            c["confidence"] = "medium"
            upgraded += 1

    return upgraded


def estimate_blind_window_cv_only(
    window: dict[str, Any],
    video_path: Path,
) -> dict[str, Any]:
    """純本機 OpenCV 備援估測（無 API Key 且 --vlm-mode cv_only 時使用）。"""
    win_start = int(window["win_start"])
    win_end = int(window["win_end"])
    halves = window["halves"]
    total_pas = max(1, sum(sum(1 for e in h["events"] if e.get("is_plate_appearance")) for h in halves))

    cur_t = float(win_start)
    span = max(30.0, float(win_end - win_start))
    half_bounds: dict[str, dict[str, int]] = {}
    events_out: list[dict[str, Any]] = []

    for h in halves:
        h_ev = h["events"]
        h_pas = max(1, sum(1 for e in h_ev if e.get("is_plate_appearance")))
        h_dur = span * (h_pas / total_pas)
        h_s = int(round(cur_t))
        h_e = int(round(min(win_end, cur_t + h_dur)))
        half_bounds[h["half_label"]] = {"start_sec": h_s, "end_sec": h_e}

        ev_cnt = max(1, len(h_ev))
        for idx_e, ev in enumerate(h_ev):
            est = int(round(h_s + (h_e - h_s) * (idx_e / ev_cnt)))
            ref_t, _ = refine_event_sec_with_opencv(
                video_path, est, (h_s, h_e), is_pitching=(not ev.get("is_plate_appearance"))
            )
            events_out.append(
                {
                    "half_label": h["half_label"],
                    "event_index": int(ev["event_index"]),
                    "start_sec": ref_t,
                    "end_sec": min(h_e, ref_t + 15),
                    "needs_fine_scan": False,
                    "visual_cue": "cv_only",
                    "matched_by_vlm": False,
                    "opencv_refined": True,
                    "opencv_refined_sec": ref_t,
                }
            )
        cur_t += h_dur

    return {"game_start_sec": win_start, "half_boundaries": half_bounds, "events": events_out}


def _build_fine_clusters(
    events: list[dict[str, Any]],
    win_start: int,
    win_end: int,
    max_clusters: int = 4,
) -> list[dict[str, Any]]:
    """將需要細掃或相鄰緊湊 (< 35s) 之已定位事件聚類為局部時間區段，避免全域覆寫。"""
    matched_indices = [
        idx
        for idx, e in enumerate(events)
        if e.get("matched_by_vlm") and e.get("start_sec") is not None
    ]
    target_indices: set[int] = set()
    for pos, idx in enumerate(matched_indices):
        ev = events[idx]
        gap_prev = (
            int(ev["start_sec"]) - int(events[matched_indices[pos - 1]]["start_sec"])
            if pos > 0
            else 999
        )
        if ev.get("needs_fine_scan") or gap_prev < 35:
            target_indices.add(idx)
            if gap_prev < 35 and pos > 0:
                target_indices.add(matched_indices[pos - 1])

    if not target_indices:
        return []

    raw_items: list[tuple[int, int, int]] = []
    for idx in sorted(target_indices):
        ev = events[idx]
        st = int(ev["start_sec"])
        en = int(ev.get("end_sec") or st + 15)
        raw_items.append((idx, max(win_start, st - 15), min(win_end, max(st + 15, en + 15))))

    clusters: list[dict[str, Any]] = []
    for idx, f_s, f_e in raw_items:
        if not clusters or f_s > clusters[-1]["end"] + 25:
            clusters.append({"start": f_s, "end": f_e, "indices": [idx]})
        else:
            clusters[-1]["end"] = max(clusters[-1]["end"], f_e)
            clusters[-1]["indices"].append(idx)

    return clusters[:max_clusters]


def _merge_fine_cluster_results(
    coarse_events: list[dict[str, Any]],
    fine_events: list[dict[str, Any]],
    cluster_min: int,
    cluster_max: int,
) -> None:
    """僅將細掃群組內合理且維持單調性之事件合併回原粗掃事件清單，保留其餘未掃事件。"""
    key_to_pos: dict[tuple[str, int], int] = {
        (str(e["half_label"]), int(e["event_index"])): i
        for i, e in enumerate(coarse_events)
    }
    cluster_positions = {
        key_to_pos[(str(fe["half_label"]), int(fe["event_index"]))]
        for fe in fine_events
        if (str(fe["half_label"]), int(fe["event_index"])) in key_to_pos
    }

    for fe in fine_events:
        if (not fe.get("matched_by_vlm")) or fe.get("start_sec") is None:
            continue
        k = (str(fe["half_label"]), int(fe["event_index"]))
        pos = key_to_pos.get(k)
        if pos is None:
            continue
        new_st = int(fe["start_sec"])
        if not (cluster_min <= new_st <= cluster_max):
            continue

        # 檢查與前後已定位事件之單調性（不與群組外已定位事件交叉）
        prev_st = None
        for p in range(pos - 1, -1, -1):
            if p not in cluster_positions and coarse_events[p].get("matched_by_vlm") and coarse_events[p].get("start_sec") is not None:
                prev_st = int(coarse_events[p]["start_sec"])
                break
        next_st = None
        for p in range(pos + 1, len(coarse_events)):
            if p not in cluster_positions and coarse_events[p].get("matched_by_vlm") and coarse_events[p].get("start_sec") is not None:
                next_st = int(coarse_events[p]["start_sec"])
                break

        # 也需滿足與群組內已合併之前一事件遞增
        for p in range(pos - 1, -1, -1):
            if p in cluster_positions and coarse_events[p].get("matched_by_vlm") and coarse_events[p].get("start_sec") is not None:
                c_prev = int(coarse_events[p]["start_sec"])
                prev_st = max(prev_st, c_prev) if prev_st is not None else c_prev
                break

        if prev_st is not None and new_st < prev_st:
            continue
        if next_st is not None and new_st > next_st:
            continue

        coarse_events[pos]["start_sec"] = new_st
        coarse_events[pos]["end_sec"] = int(fe.get("end_sec") or new_st + 12)
        coarse_events[pos]["matched_by_vlm"] = True
        if fe.get("visual_cue"):
            coarse_events[pos]["visual_cue"] = fe["visual_cue"]

    _mark_piled_events(coarse_events)


def refine_clips_with_vlm_fallback(
    games: list[dict[str, Any]],
    clips_by_match: dict[int, list[dict[str, Any]]],
    conn: Optional[sqlite3.Connection],
    vlm_mode: str = "blind_only",
    model_name: str = DEFAULT_VLM_MODEL,
    use_opencv_refine: bool = True,
    align_only: bool = False,
    cache_dir: Path = DEFAULT_VLM_CACHE_DIR,
    tmp_dir: Optional[Path] = None,
    vlm_caller: Optional[Callable[[list[Path], str, str, Optional[str]], tuple[str, str]]] = None,
) -> dict[str, int]:
    """軌道 C 主入口：僅對盲區觸發 VLM 九宮格定位、局部細掃合併與 OpenCV 微調。"""
    if vlm_mode == "off":
        return {"blind_windows": 0, "vlm_calls": 0, "cache_hits": 0, "clips_upgraded": 0}

    tmp_dir = Path(tmp_dir) if tmp_dir is not None else get_tmp_media_dir()
    cache_dir.mkdir(parents=True, exist_ok=True)
    api_key = _load_gemini_api_key()
    caller = vlm_caller or call_vlm_on_sheets

    all_vids = {
        str(v["video_id"])
        for g in games
        for v in g.get("youtube_videos", [])
    }
    seg_map = _load_scorebug_segments_map(conn, all_vids)

    stats = {"blind_windows": 0, "vlm_calls": 0, "cache_hits": 0, "clips_upgraded": 0}

    for idx_g, g in enumerate(games):
        mid = int(g["match_id"])
        m_clips = clips_by_match.get(mid, [])
        if not m_clips:
            continue

        windows = detect_blind_windows(g, m_clips, conn=conn)
        if not windows:
            continue
        stats["blind_windows"] += len(windows)
        future_vids = {
            str(v["video_id"])
            for fg in games[idx_g + 1 :]
            for v in fg.get("youtube_videos", [])
        }
        processed_vids_in_game: set[str] = set()

        for w_idx, win in enumerate(windows):
            vid = str(win["video_id"])
            processed_vids_in_game.add(vid)
            win_key = f"{win['win_start']}_{win['win_end']}_{PROMPT_VERSION}"
            legacy_v2_key = f"{win['win_start']}_{win['win_end']}_v2"
            cache_path = cache_dir / f"{vid}.json"
            cached_doc: dict[str, Any] = {}
            if cache_path.exists():
                try:
                    cached_doc = json.loads(cache_path.read_text(encoding="utf-8"))
                except json.JSONDecodeError:
                    cached_doc = {}

            windows_cache = cached_doc.setdefault("windows", {})
            vlm_result: Optional[dict[str, Any]] = None

            if vlm_mode != "force" and win_key in windows_cache:
                vlm_result = windows_cache[win_key]
                stats["cache_hits"] += 1
                print(f"  [VLM 快取命中] {vid} 盲區 {win['win_start']}s~{win['win_end']}s，直接套用快取", flush=True)
            elif vlm_mode not in ("force", "upgrade_v3") and legacy_v2_key in windows_cache:
                vlm_result = windows_cache[legacy_v2_key]
                stats["cache_hits"] += 1
                print(f"  [VLM 快取命中(v2相容)] {vid} 盲區 {win['win_start']}s~{win['win_end']}s，直接套用既有快取", flush=True)
            elif vlm_mode == "cv_only":
                if align_only and not (Path("data/tmp_poc_videos") / f"{vid}_0_900.mp4").exists() and not (tmp_dir / f"{vid}.mp4").exists():
                    continue
                sec_video = _download_blind_section(vid, win["win_start"], win["win_end"], tmp_dir=tmp_dir)
                vlm_result = estimate_blind_window_cv_only(win, sec_video)
            else:
                if align_only:
                    continue
                if vlm_mode == "upgrade_v3" and legacy_v2_key in windows_cache:
                    print(
                        f"  [VLM 升級 v3] {vid} 盲區 {win['win_start']}s~{win['win_end']}s 略過舊版 v2 快取，重新以 {PROMPT_VERSION} 判讀...",
                        flush=True,
                    )
                if vlm_caller is None:
                    if not api_key:
                        print(f"  [VLM] 未設定 GEMINI_API_KEY，略過新盲區 API 定位 ({vid} {win['win_start']}s~{win['win_end']}s)", flush=True)
                        continue
                    try:
                        import google.genai  # noqa: F401
                    except ImportError:
                        print("  [VLM] 尚未安裝 google-genai，略過新盲區 API 定位", flush=True)
                        continue

                expected_events: list[dict[str, Any]] = []
                for h in win["halves"]:
                    for ev in h["events"]:
                        expected_events.append(
                            {
                                "half_label": h["half_label"],
                                "event_index": int(ev["event_index"]),
                                "is_plate_appearance": bool(ev.get("is_plate_appearance", True)),
                                "event_text": str(ev.get("text") or ev.get("event_text") or ""),
                            }
                        )

                sec_video = _download_blind_section(vid, win["win_start"], win["win_end"], tmp_dir=tmp_dir)
                sheet_dir = tmp_dir / f"vlm_sheets_{vid}_{w_idx}"
                coarse_ts = list(range(win["win_start"], win["win_end"] + 1, 10))
                coarse_sheets = build_contact_sheets(sec_video, coarse_ts, sheet_dir, prefix="coarse")
                coarse_prompt = _build_vlm_prompt(g, win, expected_events, is_fine_pass=False)

                raw_resp, actual_model = caller(
                    [s["path"] for s in coarse_sheets],
                    coarse_prompt,
                    model_name,
                    api_key,
                )
                stats["vlm_calls"] += 1
                vlm_result = parse_vlm_response_json(raw_resp, win["win_start"], win["win_end"], expected_events)

                coarse_hit_rate = compute_grid_hit_rate(vlm_result.get("events", []), coarse_ts)
                matched_cnt = sum(1 for e in vlm_result.get("events", []) if e.get("matched_by_vlm"))
                unmatched_ratio = (len(expected_events) - matched_cnt) / max(1, len(expected_events))
                escalated = False

                # P2 自動升階：取樣點吻合率低或大量缺漏時，升階至 STRONG_VLM_MODEL 重跑粗掃
                if (
                    len(expected_events) >= 3
                    and (coarse_hit_rate < 0.50 or unmatched_ratio > 0.35)
                    and actual_model == DEFAULT_VLM_MODEL
                    and STRONG_VLM_MODEL != actual_model
                ):
                    try:
                        esc_resp, esc_model = caller(
                            [s["path"] for s in coarse_sheets],
                            coarse_prompt,
                            STRONG_VLM_MODEL,
                            api_key,
                        )
                        stats["vlm_calls"] += 1
                        esc_res = parse_vlm_response_json(esc_resp, win["win_start"], win["win_end"], expected_events)
                        esc_matched = sum(1 for e in esc_res.get("events", []) if e.get("matched_by_vlm"))
                        esc_hit = compute_grid_hit_rate(esc_res.get("events", []), coarse_ts)
                        if (esc_matched > matched_cnt) or (esc_matched == matched_cnt and esc_hit > coarse_hit_rate):
                            vlm_result = esc_res
                            actual_model = esc_model
                            coarse_hit_rate = esc_hit
                            escalated = True
                    except Exception as exc:
                        print(f"    -> [VLM] 升階模型 {STRONG_VLM_MODEL} 失敗，沿用初次結果 ({exc})", flush=True)

                # R1 修正：針對緊湊群組局部 3s 細掃，僅合併群組事件，絕不全域覆寫粗掃結果
                exp_by_key = {(str(e["half_label"]), int(e["event_index"])): e for e in expected_events}
                fine_clusters = _build_fine_clusters(vlm_result.get("events", []), win["win_start"], win["win_end"])
                fine_ranges: list[list[int]] = []

                for c_idx, cl in enumerate(fine_clusters):
                    c_min, c_max = int(cl["start"]), int(cl["end"])
                    fine_ranges.append([c_min, c_max])
                    cluster_expected = []
                    for ev_pos in cl["indices"]:
                        ce = vlm_result["events"][ev_pos]
                        ek = (str(ce["half_label"]), int(ce["event_index"]))
                        if ek in exp_by_key:
                            cluster_expected.append(exp_by_key[ek])
                    if not cluster_expected:
                        continue

                    ts_all = list(range(c_min, c_max + 1, 3))
                    for b_idx in range(0, len(ts_all), 27):
                        sub_ts = ts_all[b_idx : b_idx + 27]
                        if not sub_ts:
                            continue
                        sub_min, sub_max = int(sub_ts[0]), int(sub_ts[-1])
                        sub_halves = [
                            h for h in win["halves"] if any(e["half_label"] == h["half_label"] for e in cluster_expected)
                        ] or win["halves"]
                        cluster_win = {
                            "video_id": vid,
                            "win_start": sub_min,
                            "win_end": sub_max,
                            "prev_anchor_sec": sub_min,
                            "next_anchor_sec": sub_max,
                            "halves": sub_halves,
                            "sb_bounds_by_half": win.get("sb_bounds_by_half", {}),
                            "known_anchors": [
                                a
                                for a in (win.get("known_anchors") or [])
                                if sub_min <= int(a["start_sec"]) <= sub_max
                            ],
                        }
                        fine_sheets = build_contact_sheets(
                            sec_video, sub_ts, sheet_dir, prefix=f"fine_{c_idx}_{b_idx // 27}"
                        )
                        fine_prompt = _build_vlm_prompt(g, cluster_win, cluster_expected, is_fine_pass=True)
                        raw_fine, actual_model = caller(
                            [s["path"] for s in fine_sheets],
                            fine_prompt,
                            actual_model,
                            api_key,
                        )
                        stats["vlm_calls"] += 1
                        fine_parsed = parse_vlm_response_json(raw_fine, sub_min, sub_max, cluster_expected)
                        _merge_fine_cluster_results(
                            vlm_result["events"], fine_parsed.get("events", []), sub_min, sub_max
                        )

                # OpenCV ±2~5s 局部微調（跳過未定位事件）
                if use_opencv_refine and sec_video.exists():
                    for ev_r in vlm_result.get("events", []):
                        if (not ev_r.get("matched_by_vlm")) or ev_r.get("start_sec") is None:
                            ev_r["opencv_refined"] = False
                            ev_r["opencv_refined_sec"] = None
                            continue
                        hb = vlm_result.get("half_boundaries", {}).get(ev_r["half_label"])
                        bounds = (
                            (int(hb["start_sec"]), int(hb["end_sec"]))
                            if hb
                            else (win["win_start"], win["win_end"])
                        )
                        ref_sec, did_refine = refine_event_sec_with_opencv(
                            sec_video, int(ev_r["start_sec"]), bounds
                        )
                        ev_r["opencv_refined"] = did_refine
                        ev_r["opencv_refined_sec"] = ref_sec

                vlm_result["prompt_version"] = PROMPT_VERSION
                vlm_result["model"] = actual_model
                vlm_result["actual_model"] = actual_model
                vlm_result["pass_type"] = "coarse_and_fine" if fine_ranges else "coarse_only"
                vlm_result["fine_ranges"] = fine_ranges
                vlm_result["coarse_grid_hit_rate"] = round(coarse_hit_rate, 3)
                vlm_result["escalated_model"] = escalated
                windows_cache[win_key] = vlm_result
                cached_doc["video_id"] = vid
                cache_path.write_text(
                    json.dumps(cached_doc, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
                print(
                    f"  [VLM 完成] {vid} 盲區 {win['win_start']}s~{win['win_end']}s "
                    f"(模型={actual_model}，吻合率={coarse_hit_rate:.2f}，已寫入快取)",
                    flush=True,
                )

            if vlm_result is not None:
                up = _apply_vlm_alignment_to_clips(
                    m_clips,
                    vid=vid,
                    vlm_result=vlm_result,
                    use_opencv_refine=use_opencv_refine,
                    window_half_labels=set(win.get("half_labels") or [h["half_label"] for h in win["halves"]]),
                    seg_map=seg_map,
                )
                stats["clips_upgraded"] += up

        # 本場次處理完畢後，立即清理不再被後續場次使用的影片與九宮格暫存
        for vid_done in processed_vids_in_game:
            if vid_done not in future_vids:
                (tmp_dir / f"{vid_done}.mp4").unlink(missing_ok=True)
                for sec_f in tmp_dir.glob(f"{vid_done}_sec_*.mp4"):
                    sec_f.unlink(missing_ok=True)
            for s_dir in tmp_dir.glob(f"vlm_sheets_{vid_done}_*"):
                shutil.rmtree(s_dir, ignore_errors=True)

    return stats
