#!/usr/bin/env python3
"""
Stage 1.6: Strict semantic, baserunning-shift, chronological non-PA ordering,
silent-inning/silent-gap, same-batter/inter-PA-gap, scoring-timestamp,
Stage-1 swing-anchor preservation, unanchored-swing zoom, dropped-anchor
720p wide-infield zoom, far-field 720p/1080p upper-half (2B/3B + outfield)
zoom @ 2fps, bidirectional scoring-slot-shift & Action-Truth reconciliation
between Stage 1 detected PAs and an official play-by-play JSON record (from
`parse_myscore_pbp.py` or a plain PA list).

Checks ALL SIXTEEN Hard Gates per half-inning (plus automatic 720p/1080p
far-field upper-half zoom for outfield & multi-runner plays):
  1. Per-half-inning PA count parity (`count_mismatch`)
  2. Strict per-PA semantic category parity (`semantic_mismatch`): separates
     extra-base hits (`xbh`) from singles (`single`) and errors (`error`).
  3. Dropped gaps >= 8s overlapping silent audio segments (`silent_dropped_gap`)
  4. Silent-inning unverified check (`silent_inning_unverified`): even when
     Stage 0 bridged 100% of a muted segment (0 dropped gaps), any unverified
     half-inning overlapping `silent_segments` is flagged for pure physical
     visual verification (scorebug prohibited).
  5. Baserunning-out shift risk (`baserunning_shift_risk`): scans BOTH formal
     PA summaries AND `non_pa_events_by_inning[inn]` (from `parse_myscore_pbp.py`)
     so caught stealing / pickoff / home-plate tag-outs ALWAYS trigger audit.
  6. Mandatory visual verification evidence (`missing_audit_evidence`).
  7. Action-Truth Gate (`action_truth_violation`) & self-contradictory evidence
     red flags (`evidence_contradiction`, e.g. '未見', '同一名打者', '球僮',
     '同一打者回來', '撿球棒退場', '彎腰撿棒', '找不到').
  8. Same-batter duplicate PA gate (`duplicate_same_batter_pa`): consecutive
     PAs in the same half-inning cannot share `batter_enter_sec` within <=3s.
  9. Unexplained long inter-PA gap (`unexplained_inter_pa_gap`): flags gaps
     >120s between consecutive PAs inside a half-inning without an intervening
     non-PA anchor or explicit explanation (pitching change/pause/long count).
 10. Scoring-play timestamp gate (`missing_scoring_timestamp`): verified PAs
     with official `has_scoring_play=true` MUST specify a numeric
     `runner_scored_sec` inside `[clip_start_sec, clip_end_sec + 0.5]`.
 11. Chronological non-PA event interleaving gate (`non_pa_order_violation`):
     when `chronological_events_by_inning` includes baserunning outs, verified
     manifests must anchor those non-PA events (`non_pa_event_anchors[inn]`)
     and satisfy `prev_PA.clip_end_sec - 2.0 <= anchor.start_sec` and
     `anchor.end_sec <= next_PA.clip_start_sec + 2.0`.
 12. Single-PA clip duration cap (`clip_duration_exceeded`): blocks clips >20s
     (non-scoring) or >26s (scoring) so multi-pitch at-bats never leak in.
 13. Swing-flip & unanchored-swing 720p zoom gate (`swing_flip_requires_zoom`
     & `unanchored_swing_requires_zoom`): blocks BOTH silent
     `batter_swung: false -> true` flips AND any swing-required PA whose
     `clip_start_sec` is not within +/-8s of a Stage 1 `batter_swung=true`
     anchor unless verified via a mid-clip 720p 12-frame `0.5s` zoom sheet
     (`zoom_verified: true`).
 14. Stage-1 swing-anchor preservation gate (`dropped_stage1_swing_anchor`):
     prevents Stage 1.6 audits from silently discarding Stage 1 `batter_swung=true`
     candidates without documenting them in `dropped_stage1_anchors_explained[inn]`.
 15. Dropped Stage-1 swing-anchor 720p wide-infield zoom gate
     (`dropped_anchor_requires_zoom`): blocks dropping any Stage 1
     `batter_swung=true` anchor unless a 12-frame 1.0s 720p wide-infield +
     home-plate grid (`zoom_drop_<inn>_<sec>s.jpg`) is visually verified with
     `zoom_verified: true` AND `batter_ran_to_first: false` (forbidding
     same-handed bat-pickup illusions from discarding live hits).
 16. Bidirectional scoring-slot-shift gate (`scoring_slot_shift`): in silent or
     baserunning-out half-innings, every verified clip must explicitly record
     `runner_crossed_home_plate` (`true`/`false`), and it MUST match official
     `has_scoring_play` (preventing a real scoring runner from being
     rationalized as a bat boy on a non-scoring PA slot).
"""

from __future__ import annotations

import argparse
import json
import subprocess
from collections import defaultdict
from pathlib import Path

import cv2
import numpy as np

from config import DEFAULT_ROIS, normalize_inning_label
from stage15_validate_and_contact_sheet import _audit_and_report


BASERUNNING_OUT_KEYWORDS = (
    "盜壘失敗", "盜二壘失敗", "盜三壘失敗",
    "牽制", "遭牽制", "觸殺出局", "提早離壘", "夾殺", "在本壘遭到",
)
SWING_REQUIRED_CATS = {"xbh", "single", "error", "out_in_play"}
NON_SWING_RED_FLAGS = ("未揮棒", "沒揮棒", "沒有揮棒", "純暴投", "未出棒")
EVIDENCE_CONTRADICTION_FLAGS = (
    "未見", "同一名打者", "找不到", "未拍攝到", "沒有畫面", "無法確認",
    "球僮", "同一打者回來", "回來繼續打", "撿棒重打", "撿完棒回來",
    "撿球棒退場", "撿棒退場", "彎腰撿棒出局",
)
DROP_REASON_RED_FLAGS = (
    "撿球棒", "撿棒", "球僮", "同一名打者", "同一打者回來", "回來繼續打", "撿棒重打",
)
GAP_EXPLANATION_CUES = (
    "換投", "暫停", "滿球數", "界外球", "球數", "纏鬥", "盜壘", "暴投", "牽制", "傷停",
)
OUTFIELD_EVENT_TYPES = {"hit_extra_base", "home_run", "out_fly_or_line", "hit_single", "needs_review"}


def normalize_detected_cat(event_type: str) -> str:
    et = (event_type or "").lower()
    if et in ("hit_extra_base", "home_run"):
        return "xbh"
    if et == "hit_single":
        return "single"
    if et == "reached_on_error":
        return "error"
    if et in ("walk_or_hbp",):
        return "walk_hbp"
    if et in ("strikeout_swinging", "strikeout_looking"):
        return "strikeout"
    if et in ("out_grounder", "out_fly_or_line", "sacrifice"):
        return "out_in_play"
    if et == "needs_review":
        return "needs_review"
    return "other"


def normalize_official_cat(result_zh: str) -> str:
    r = (result_zh or "").strip()
    if any(k in r for k in ("二壘安打", "三壘安打", "全壘打", "長打")):
        return "xbh"
    if "安打" in r:
        return "single"
    if "失誤" in r:
        return "error"
    if "保送" in r or "觸身" in r or "四壞" in r:
        return "walk_hbp"
    if "三振" in r:
        return "strikeout"
    if any(k in r for k in ("滾地", "飛球", "平飛", "野手選擇", "犧牲", "出局", "雙殺")):
        return "out_in_play"
    return "other"


def categories_compatible(det_cat: str, off_cat: str) -> bool:
    if det_cat == off_cat:
        return True
    # Only soft-allow infield single <-> reached_on_error; NEVER xbh <-> error or xbh <-> single!
    if {det_cat, off_cat} == {"single", "error"}:
        return True
    return False


def _resolve_audit_video_source(work_dir: Path, prefer_hq: bool = False) -> Path | None:
    if prefer_hq:
        for cand in ("raw_hq.mp4", "raw_1080p60.mp4"):
            p = work_dir / cand
            if p.exists():
                return p
    p360 = work_dir / "raw_360p.mp4"
    return p360 if p360.exists() else None


def _cut_audit_segments(
    raw_vid: Path,
    raw_aud: Path,
    audit_dir: Path,
    safe_inn: str,
    start_sec: float,
    end_sec: float,
    max_seg_sec: float = 150.0,
    overlap_sec: float = 15.0,
) -> list[str]:
    """Cut full-continuity 640x360 12fps audit clip(s), splitting >2.5m innings with 15s overlap for dense VLM sampling."""
    audit_dir.mkdir(parents=True, exist_ok=True)
    spans: list[tuple[float, float]] = []
    if end_sec - start_sec <= max_seg_sec:
        spans.append((start_sec, end_sec))
    else:
        cur = start_sec
        while cur < end_sec:
            nxt = min(end_sec, cur + max_seg_sec)
            spans.append((cur, nxt))
            if nxt >= end_sec:
                break
            cur = max(cur + 1.0, nxt - overlap_sec)

    paths: list[str] = []
    for idx, (s, e) in enumerate(spans, 1):
        suffix = f"_part{idx}" if len(spans) > 1 else ""
        out_clip = audit_dir / f"audit_{safe_inn}{suffix}.mp4"
        dur = e - s
        subprocess.run([
            "ffmpeg", "-y", "-v", "error",
            "-ss", f"{s:.3f}", "-t", f"{dur:.3f}", "-i", str(raw_vid),
            "-ss", f"{s:.3f}", "-t", f"{dur:.3f}", "-i", str(raw_aud),
            "-map", "0:v:0", "-map", "1:a:0",
            "-vf", f"scale=640:360,fps=12,drawtext=text='%{{pts\\:hms\\:{int(s)}}}':x=10:y=10:fontsize=22:fontcolor=yellow:box=1:boxcolor=black@0.75",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "26",
            "-c:a", "aac", "-b:a", "64k", "-ac", "1",
            "-shortest", str(out_clip),
        ], check=True)
        paths.append(str(out_clip))
    return paths


def _generate_zoom_crop_sheets(
    hq_vid: Path,
    audit_dir: Path,
    safe_inn: str,
    det_list: list[dict],
) -> list[str]:
    """
    Generate 12-frame (3x4) 0.5s-interval (2.0 fps) zoomed home-plate crop contact sheets
    (from 720p/1080p HQ) aligned to the pitch-delivery & bat-contact middle window
    ([clip_start + 1.5s, clip_start + 7.0s], clamped within the clip) so audits
    capture swing/contact, immediate pitch outcome, and batter handedness clearly.
    """
    if not det_list or not hq_vid.exists():
        return []
    audit_dir.mkdir(parents=True, exist_ok=True)
    cap = cv2.VideoCapture(str(hq_vid))
    w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    if w <= 0 or h <= 0:
        cap.release()
        return []

    x1, y1, x2, y2 = int(0.18 * w), int(0.32 * h), int(0.92 * w), int(0.95 * h)
    tw, th = 360, 190
    out_paths: list[str] = []

    for c in det_list:
        pa_id = c.get("pa_id", "PA")
        cs = float(c.get("clip_start_sec", 0.0))
        ce = float(c.get("clip_end_sec", cs + 10.0))
        dur = max(4.0, ce - cs)
        t0 = cs + min(1.5, max(0.5, dur * 0.15))
        if t0 + 5.5 > ce:
            t0 = max(cs, ce - 5.5)

        tiles = []
        for i in range(12):
            t = t0 + 0.5 * i
            cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000.0)
            ret, frame = cap.read()
            if not ret:
                frame = np.zeros((h, w, 3), dtype=np.uint8)
            crop = frame[y1:y2, x1:x2]
            tile = cv2.resize(crop, (tw, th))
            if i == 0:
                cv2.rectangle(tile, (0, 0), (225, 24), (0, 0, 0), -1)
                cv2.putText(
                    tile,
                    f"{pa_id} {int(t // 60):02d}:{t % 60:04.1f}",
                    (5, 18),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.58,
                    (0, 255, 255),
                    2,
                )
            else:
                cv2.rectangle(tile, (0, 0), (120, 24), (0, 0, 0), -1)
                cv2.putText(
                    tile,
                    f"{int(t // 60):02d}:{t % 60:04.1f}",
                    (5, 18),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.6,
                    (0, 255, 255),
                    2,
                )
            tiles.append(tile)
        grid = np.vstack([
            np.hstack(tiles[0:4]),
            np.hstack(tiles[4:8]),
            np.hstack(tiles[8:12]),
        ])
        out_img = audit_dir / f"zoom_{safe_inn}_{pa_id}.jpg"
        cv2.imwrite(str(out_img), grid, [cv2.IMWRITE_JPEG_QUALITY, 88])
        out_paths.append(str(out_img))

    cap.release()
    return out_paths


def _generate_far_field_zoom_sheets(
    hq_vid: Path,
    audit_dir: Path,
    safe_inn: str,
    det_list: list[dict],
) -> list[str]:
    """
    Generate 2.0 fps (0.5s step) upper-half far-field (2B/3B + outfield) 720p/1080p
    zoom sheets across 12s (two 3x4 sheets per play) for outfield hits, multi-runner
    plays, scoring plays, or `needs_review` blind-spot clips so ball landing points,
    outfielder reactions, and 2B/3B tags can be visually verified instead of guessed.
    """
    if not det_list or not hq_vid.exists():
        return []
    targets = []
    for c in det_list:
        et = str(c.get("event_type", "")).lower()
        runners = str(c.get("pre_pitch_bases") or c.get("runners_on_base") or "")
        has_runners = bool(runners) and ("無人" not in runners and "壘空" not in runners)
        if et in OUTFIELD_EVENT_TYPES or has_runners or c.get("has_scoring_play") or c.get("review_status") == "needs_review":
            targets.append(c)
    if not targets:
        return []

    audit_dir.mkdir(parents=True, exist_ok=True)
    cap = cv2.VideoCapture(str(hq_vid))
    w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    if w <= 0 or h <= 0:
        cap.release()
        return []

    rx1, ry1, rx2, ry2 = DEFAULT_ROIS["far_field_upper"]
    x1, y1, x2, y2 = int(rx1 * w), int(ry1 * h), int(rx2 * w), int(ry2 * h)
    tw, th = 420, 200
    out_paths: list[str] = []

    for c in targets:
        pa_id = c.get("pa_id", "PA")
        t0 = max(0.0, float(c.get("clip_start_sec", 0.0)))
        for part_idx in (0, 1):
            tiles = []
            for i in range(12):
                t = t0 + 0.5 * (part_idx * 12 + i)
                cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000.0)
                ret, frame = cap.read()
                if not ret:
                    frame = np.zeros((h, w, 3), dtype=np.uint8)
                crop = frame[y1:y2, x1:x2]
                tile = cv2.resize(crop, (tw, th))
                lbl = f"FAR {pa_id} {int(t // 60):02d}:{t % 60:04.1f}" if i == 0 else f"{int(t // 60):02d}:{t % 60:04.1f}"
                box_w = 240 if i == 0 else 120
                cv2.rectangle(tile, (0, 0), (box_w, 24), (0, 0, 0), -1)
                cv2.putText(
                    tile,
                    lbl,
                    (5, 18),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.56,
                    (0, 255, 255),
                    2,
                )
                tiles.append(tile)
            grid = np.vstack([
                np.hstack(tiles[0:3]),
                np.hstack(tiles[3:6]),
                np.hstack(tiles[6:9]),
                np.hstack(tiles[9:12]),
            ])
            out_img = audit_dir / f"farfield_{safe_inn}_{pa_id}_p{part_idx + 1}.jpg"
            cv2.imwrite(str(out_img), grid, [cv2.IMWRITE_JPEG_QUALITY, 88])
            out_paths.append(str(out_img))

    cap.release()
    return out_paths


def _generate_dropped_anchor_zoom_sheets(
    hq_vid: Path,
    audit_dir: Path,
    safe_inn: str,
    dropped_anchors: list[dict],
) -> list[str]:
    """
    Generate 12-frame (3x4) 1.0s-interval wide-infield + home-plate 720p/1080p
    grids ([anchor_sec, anchor_sec + 11.0s]) for every uncovered/dropped Stage 1
    swing anchor so audits can clearly verify whether the batter dropped the bat
    and sprinted toward 1st base (live PA) and whether an on-deck teammate picked
    up the bat (batter transition).
    """
    if not dropped_anchors or not hq_vid.exists():
        return []
    audit_dir.mkdir(parents=True, exist_ok=True)
    cap = cv2.VideoCapture(str(hq_vid))
    w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    if w <= 0 or h <= 0:
        cap.release()
        return []

    # Wide crop covering home plate, 1st-base running lane, and on-deck area
    x1, y1, x2, y2 = int(0.04 * w), int(0.24 * h), int(0.98 * w), int(0.98 * h)
    tw, th = 360, 200
    out_paths: list[str] = []

    for a in dropped_anchors:
        t0 = max(0.0, float(a["raw_start_sec"]))
        tiles = []
        for i in range(12):
            t = t0 + 1.0 * i
            cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000.0)
            ret, frame = cap.read()
            if not ret:
                frame = np.zeros((h, w, 3), dtype=np.uint8)
            crop = frame[y1:y2, x1:x2]
            tile = cv2.resize(crop, (tw, th))
            label = f"DROP? {int(t // 60):02d}:{t % 60:04.1f}" if i == 0 else f"{int(t // 60):02d}:{t % 60:04.1f}"
            box_w = 215 if i == 0 else 120
            cv2.rectangle(tile, (0, 0), (box_w, 24), (0, 0, 0), -1)
            cv2.putText(
                tile,
                label,
                (5, 18),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.56,
                (0, 200, 255),
                2,
            )
            tiles.append(tile)
        grid = np.vstack([
            np.hstack(tiles[0:4]),
            np.hstack(tiles[4:8]),
            np.hstack(tiles[8:12]),
        ])
        out_img = audit_dir / f"zoom_drop_{safe_inn}_{int(round(t0))}s.jpg"
        cv2.imwrite(str(out_img), grid, [cv2.IMWRITE_JPEG_QUALITY, 88])
        out_paths.append(str(out_img))

    cap.release()
    return out_paths


def _has_stage1_chunks(work_dir: Path | None) -> bool:
    return bool(work_dir and work_dir.exists() and list(work_dir.glob("stage1_chunk_*.json")))


def _load_stage1_non_swing_times(work_dir: Path | None) -> list[dict]:
    """Collect all Stage 1 events originally tagged batter_swung=False to guard against silent flips."""
    if not work_dir or not work_dir.exists():
        return []
    out: list[dict] = []
    for p in sorted(work_dir.glob("stage1_chunk_*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        for e in data.get("events", []):
            if e.get("batter_swung") is False:
                rs = e.get("raw_start_sec")
                if rs is not None:
                    try:
                        out.append({
                            "raw_start_sec": float(rs),
                            "summary_zh": str(e.get("summary_zh", "")),
                            "source": p.name,
                        })
                    except (TypeError, ValueError):
                        pass
    return out


def _load_stage1_swing_anchors(work_dir: Path | None) -> list[dict]:
    """Collect all Stage 1 events originally tagged batter_swung=True as must-verify anchors."""
    if not work_dir or not work_dir.exists():
        return []
    out: list[dict] = []
    for p in sorted(work_dir.glob("stage1_chunk_*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        for e in data.get("events", []):
            if not e.get("is_pa_terminal_event", True):
                continue
            if e.get("batter_swung") is True:
                rs = e.get("raw_start_sec")
                re_sec = e.get("raw_end_sec")
                if rs is not None:
                    try:
                        rs_f = float(rs)
                        re_f = float(re_sec) if re_sec is not None else round(rs_f + 10.0, 1)
                        out.append({
                            "raw_start_sec": round(rs_f, 1),
                            "raw_end_sec": round(re_f, 1),
                            "event_type": str(e.get("event_type", "")),
                            "inning_half_guess": normalize_inning_label(e.get("inning_half_guess", "")),
                            "summary_zh": str(e.get("summary_zh", "")),
                            "source": p.name,
                        })
                    except (TypeError, ValueError):
                        pass
    out.sort(key=lambda x: x["raw_start_sec"])
    # Deduplicate overlapping Stage 1 anchors within 8s across chunk boundaries
    deduped: list[dict] = []
    for a in out:
        if deduped and abs(a["raw_start_sec"] - deduped[-1]["raw_start_sec"]) <= 8.0:
            continue
        deduped.append(a)
    return deduped


def _matches_stage1_anchor(clip: dict, anchor: dict, tol_sec: float) -> bool:
    """檢查片段是否對齊真實 Stage 1 揮棒錨點（含防偽造之 Stage 1.5 砍頭原始起點驗證）。"""
    cs_f = float(clip.get("clip_start_sec", 0.0))
    a_start = float(anchor["raw_start_sec"])
    a_end = float(anchor.get("raw_end_sec", a_start + 10.0))
    if abs(a_start - cs_f) <= tol_sec:
        return True
    trimmed_orig = clip.get("stage1_raw_start_sec")
    if trimmed_orig is not None:
        try:
            orig_f = float(trimmed_orig)
        except (TypeError, ValueError):
            return False
        if abs(orig_f - a_start) <= 2.0 and (a_start - 4.0 <= cs_f <= a_end + 4.0):
            return True
    return False


def _find_silent_dropped_gaps(proxy_map: dict, sp_s: float, sp_e: float, min_gap_sec: float = 8.0) -> list[dict]:
    silent_segs = proxy_map.get("silent_segments", [])
    if not silent_segs:
        return []
    all_wins = [w for ch in proxy_map.get("chunks", []) for w in ch.get("windows", [])]
    hits = []
    for i in range(len(all_wins) - 1):
        gs = float(all_wins[i]["raw_end"])
        ge = float(all_wins[i + 1]["raw_start"])
        if ge - gs < min_gap_sec:
            continue
        if gs < sp_s - 15 or ge > sp_e + 15:
            continue
        if any(not (ge <= ss["start_sec"] or gs >= ss["end_sec"]) for ss in silent_segs):
            hits.append({"gap_start_sec": round(gs, 1), "gap_end_sec": round(ge, 1), "duration_sec": round(ge - gs, 1)})
    return hits


def _overlaps_silent_segment(proxy_map: dict, sp_s: float, sp_e: float) -> list[dict]:
    silent_segs = proxy_map.get("silent_segments", [])
    return [
        ss for ss in silent_segs
        if not (sp_e <= float(ss["start_sec"]) or sp_s >= float(ss["end_sec"]))
    ]


def _compute_half_inning_bounds(
    inn_idx: int,
    ordered_innings: list[str],
    det_by_inn: dict[str, list[dict]],
    raw_duration: float,
) -> tuple[float, float]:
    inn = ordered_innings[inn_idx]
    det_list = det_by_inn.get(inn, [])

    prev_end = None
    for j in range(inn_idx - 1, -1, -1):
        prev_list = det_by_inn.get(ordered_innings[j], [])
        if prev_list:
            prev_end = max(float(c["clip_end_sec"]) for c in prev_list)
            break

    next_start = None
    for j in range(inn_idx + 1, len(ordered_innings)):
        next_list = det_by_inn.get(ordered_innings[j], [])
        if next_list:
            next_start = min(float(c["clip_start_sec"]) for c in next_list)
            break

    if det_list:
        det_min = min(float(c["clip_start_sec"]) for c in det_list)
        det_max = max(float(c["clip_end_sec"]) for c in det_list)
        start_sec = max(0.0, prev_end) if prev_end is not None else (0.0 if inn_idx == 0 else max(0.0, det_min - 90.0))
        start_sec = min(start_sec, max(0.0, det_min - 25.0))
        end_sec = next_start if next_start is not None else min(raw_duration, det_max + 150.0)
        end_sec = max(end_sec, min(raw_duration, det_max + 25.0))
    else:
        start_sec = max(0.0, prev_end) if prev_end is not None else 0.0
        end_sec = next_start if next_start is not None else min(raw_duration, start_sec + 420.0)

    return round(start_sec, 1), round(min(raw_duration, end_sec), 1)


def main() -> None:
    p = argparse.ArgumentParser(
        description="Stage 1.6: Strict 16-gate semantic, baserunning-shift, chronological non-PA order, silent-inning, Stage-1 swing-anchor, dropped-anchor zoom, far-field upper-half zoom, scoring-slot-shift & Action-Truth audit"
    )
    p.add_argument("--manifest", type=Path, required=True, help="Path to pa_clips_manifest.json")
    p.add_argument("--official-json", type=Path, required=True, help="Path to official PAs JSON (plain list or parse_myscore_pbp output)")
    p.add_argument("--out-report", type=Path, required=True, help="Output JSON conflict report path")
    p.add_argument("--work-dir", type=Path, default=None, help="Working directory with proxy_map.json, raw_360p.mp4, raw_hq.mp4, raw_audio.m4a")
    p.add_argument("--cut-audit-clips", action="store_true", help="Automatically cut half-inning boundary audit MP4s, 720p home-plate zoom crops, and 720p/1080p far-field upper-half zooms for conflicted half-innings")
    p.add_argument("--max-inter-pa-gap", type=float, default=120.0, help="Max unexplained gap in seconds between consecutive PAs in a half-inning (default 120s)")
    p.add_argument("--max-seg-sec", type=float, default=150.0, help="Max audit video segment duration in seconds (default 150s for dense multimodal frame sampling)")
    p.add_argument("--max-clip-sec", type=float, default=20.0, help="Max allowed non-scoring single-PA clip duration in seconds (default 20s)")
    p.add_argument("--max-scoring-clip-sec", type=float, default=26.0, help="Max allowed scoring single-PA clip duration in seconds (default 26s)")
    p.add_argument("--allow-partial", action="store_true", help="Explicitly approved partial-source mode for truncated/blackout videos; requires manifest['missing_official_pas_by_inning'] with 1-based missing_indices and non-empty reason")
    args = p.parse_args()

    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    allow_partial_mode = bool(args.allow_partial) or bool(manifest.get("allow_partial", False))
    raw_official = json.loads(args.official_json.read_text(encoding="utf-8"))
    non_pa_events_by_inning: dict[str, list[str]] = {}
    chronological_events_by_inning: dict[str, list[dict]] = {}
    if isinstance(raw_official, dict):
        official = raw_official.get("pas", raw_official.get("events", []))
        for k, v in (raw_official.get("non_pa_events_by_inning") or {}).items():
            non_pa_events_by_inning[normalize_inning_label(k)] = list(v or [])
        for k, v in (raw_official.get("chronological_events_by_inning") or {}).items():
            chronological_events_by_inning[normalize_inning_label(k)] = list(v or [])
    else:
        official = raw_official

    non_pa_anchors_by_inning: dict[str, list[dict]] = {}
    for k, v in (manifest.get("non_pa_event_anchors") or {}).items():
        non_pa_anchors_by_inning[normalize_inning_label(k)] = list(v or [])

    dropped_anchors_explained: dict[str, list[dict]] = {}
    for k, v in (manifest.get("dropped_stage1_anchors_explained") or {}).items():
        dropped_anchors_explained[normalize_inning_label(k)] = list(v or [])

    raw_missing_map = manifest.get("missing_official_pas_by_inning") or {}
    raw_missing_by_inning: dict[str, object] = {}
    if isinstance(raw_missing_map, dict):
        for k, v in raw_missing_map.items():
            raw_missing_by_inning[normalize_inning_label(k)] = v

    proxy_map = {}
    if args.work_dir and (args.work_dir / "proxy_map.json").exists():
        proxy_map = json.loads((args.work_dir / "proxy_map.json").read_text(encoding="utf-8"))
    raw_duration = float(proxy_map.get("raw_duration_sec") or manifest.get("raw_duration_sec") or 99999.0)
    has_s1_chunks = _has_stage1_chunks(args.work_dir)
    stage1_non_swings = _load_stage1_non_swing_times(args.work_dir)
    stage1_swing_anchors = _load_stage1_swing_anchors(args.work_dir)

    det_by_inn: dict[str, list[dict]] = defaultdict(list)
    for c in manifest.get("clips", []):
        det_by_inn[normalize_inning_label(c.get("inning_half_guess", ""))].append(c)

    off_by_inn: dict[str, list[dict]] = defaultdict(list)
    ordered_innings: list[str] = []
    for o in official:
        inn = normalize_inning_label(o.get("inning_half", ""))
        if inn not in ordered_innings:
            ordered_innings.append(inn)
        off_by_inn[inn].append(o)

    normalized_missing_map: dict[str, dict] = {}
    total_documented_missing = 0

    report = {
        "total_detected": len(manifest.get("clips", [])),
        "total_official": len(official),
        "allow_partial": allow_partial_mode,
        "documented_missing_official_count": 0,
        "expected_captured_official": len(official),
        "conflicted_innings": [],
        "unresolved_innings": [],
        "required_audit_clips": [],
        "required_zoom_crops": [],
        "required_far_field_zooms": [],
        "clean_innings": [],
    }

    for inn_idx, inn in enumerate(ordered_innings):
        det_list = det_by_inn.get(inn, [])
        raw_off_list = off_by_inn.get(inn, [])
        off_list = raw_off_list
        missing_set: set[int] = set()
        non_pa_lines = non_pa_events_by_inning.get(inn, [])
        chrono_events = chronological_events_by_inning.get(inn, [])
        anchors = non_pa_anchors_by_inning.get(inn, [])
        explained_drops = dropped_anchors_explained.get(inn, [])
        issues = []

        if allow_partial_mode and inn in raw_missing_by_inning:
            decl = raw_missing_by_inning[inn]
            decl_indices: list[int] = []
            decl_reason = ""
            decl_valid = True
            if isinstance(decl, dict):
                decl_reason = str(decl.get("reason") or "").strip()
                raw_idxs = decl.get("missing_indices")
                if isinstance(raw_idxs, list) and raw_idxs:
                    for x in raw_idxs:
                        if isinstance(x, bool) or not isinstance(x, int) or x < 1 or x > len(raw_off_list):
                            decl_valid = False
                            break
                        decl_indices.append(x)
                else:
                    decl_valid = False
                if not decl_reason:
                    decl_valid = False
            elif isinstance(decl, list) and decl:
                reasons: list[str] = []
                for item in decl:
                    if not isinstance(item, dict):
                        decl_valid = False
                        break
                    x = item.get("pa_index_in_inning")
                    r_txt = str(item.get("reason") or "").strip()
                    if isinstance(x, bool) or not isinstance(x, int) or x < 1 or x > len(raw_off_list) or not r_txt:
                        decl_valid = False
                        break
                    decl_indices.append(x)
                    if r_txt not in reasons:
                        reasons.append(r_txt)
                decl_reason = "；".join(reasons)
            else:
                decl_valid = False

            if not decl_valid:
                issues.append({
                    "type": "invalid_partial_declaration",
                    "inning_half": inn,
                    "declaration": decl,
                    "message": f"{inn} 的 missing_official_pas_by_inning 宣告格式不合法（須含非空 reason 與位於 1..{len(raw_off_list)} 的 1-based missing_indices）。",
                })
            else:
                missing_set = set(decl_indices)
                sorted_missing = sorted(missing_set)
                normalized_missing_map[inn] = {
                    "missing_indices": sorted_missing,
                    "reason": decl_reason,
                }
                total_documented_missing += len(sorted_missing)
                off_list = [o for i_1b, o in enumerate(raw_off_list, 1) if i_1b not in missing_set]

        # Entire half-inning documented as missing in source (e.g., tail-truncated 4下)
        if allow_partial_mode and missing_set and len(off_list) == 0 and len(det_list) == 0 and not issues:
            report["clean_innings"].append(inn)
            continue

        start_sec, end_sec = _compute_half_inning_bounds(inn_idx, ordered_innings, det_by_inn, raw_duration)
        inn_s1_anchors = [
            a for a in stage1_swing_anchors
            if (start_sec - 5.0 <= a["raw_start_sec"] <= end_sec + 5.0)
            and (not a["inning_half_guess"] or a["inning_half_guess"] == inn or (start_sec + 10.0 <= a["raw_start_sec"] <= end_sec - 10.0))
        ]

        silent_overlaps = _overlaps_silent_segment(proxy_map, start_sec, end_sec) if proxy_map else []
        is_silent_inning = bool(silent_overlaps) or bool(proxy_map.get("pure_visual_mode", False))

        all_verified = bool(det_list) and all(
            bool(c.get("audit_verified", False)) and bool(str(c.get("audit_evidence", "")).strip())
            for c in det_list
        )

        # 1. Check for rubber-stamped audit_verified without visual evidence or self-contradicting evidence
        for idx, d in enumerate(det_list):
            ev_text = str(d.get("audit_evidence", "")).strip()
            if d.get("audit_verified", False) and not ev_text:
                issues.append({
                    "type": "missing_audit_evidence",
                    "pa_index_in_inning": idx + 1,
                    "pa_id": d.get("pa_id"),
                    "message": "audit_verified=true 必須附上具體視覺佐證 audit_evidence（如四項客觀畫面事實：內外野手反應、打者過一壘軌跡、傳球與裁判手勢、退場球員身分）。",
                })
            if ev_text and any(cf in ev_text for cf in EVIDENCE_CONTRADICTION_FLAGS):
                issues.append({
                    "type": "evidence_contradiction",
                    "pa_index_in_inning": idx + 1,
                    "pa_id": d.get("pa_id"),
                    "audit_evidence": ev_text,
                    "message": f"{d.get('pa_id')} 的 audit_evidence 含有缺漏、球僮/撿棒誤認或同打者腦補字眼（未見/同一名打者/球僮/撿球棒退場/找不到等），代表覆核未找到真實畫面或發生槽位錯位，禁止放行！",
                })

        # 2. Half-inning PA count parity
        if len(det_list) != len(off_list):
            issues.append({
                "type": "count_mismatch",
                "detected_count": len(det_list),
                "official_count": len(off_list),
            })

        # 3. Same-batter duplicate PA Hard Gate & Unexplained inter-PA gap Hard Gate
        for idx in range(1, len(det_list)):
            prev_c, cur_c = det_list[idx - 1], det_list[idx]
            b_prev = prev_c.get("batter_enter_sec")
            b_cur = cur_c.get("batter_enter_sec")
            if b_prev is not None and b_cur is not None:
                try:
                    if abs(float(b_cur) - float(b_prev)) <= 3.0:
                        issues.append({
                            "type": "duplicate_same_batter_pa",
                            "pa_ids": [prev_c.get("pa_id"), cur_c.get("pa_id")],
                            "batter_enter_sec": float(b_cur),
                            "message": f"{inn} 相鄰兩打席 {prev_c.get('pa_id')} 與 {cur_c.get('pa_id')} 填報相同 batter_enter_sec ({b_cur}s)，疑似未回溯整局而把同一打者強拆為兩席！",
                        })
                except (TypeError, ValueError):
                    pass

            gap_sec = float(cur_c.get("clip_start_sec", 0.0)) - float(prev_c.get("clip_end_sec", 0.0))
            if gap_sec > args.max_inter_pa_gap:
                has_anchor_in_gap = any(
                    float(prev_c["clip_end_sec"]) - 5.0 <= float(a.get("start_sec", -1)) <= float(cur_c["clip_start_sec"]) + 5.0
                    for a in anchors
                    if a.get("start_sec") is not None
                )
                ev_cur = str(cur_c.get("audit_evidence", ""))
                ev_prev = str(prev_c.get("audit_evidence", ""))
                has_gap_note = any(cue in ev_cur or cue in ev_prev for cue in GAP_EXPLANATION_CUES)
                if not has_anchor_in_gap and not has_gap_note:
                    issues.append({
                        "type": "unexplained_inter_pa_gap",
                        "pa_ids": [prev_c.get("pa_id"), cur_c.get("pa_id")],
                        "gap_sec": round(gap_sec, 1),
                        "raw_range": [float(prev_c["clip_end_sec"]), float(cur_c["clip_start_sec"])],
                        "message": f"{inn} 在 {prev_c.get('pa_id')} 與 {cur_c.get('pa_id')} 之間出現長達 {gap_sec:.1f}s 空白且無跑壘事件或換投/長打席說明，極可能漏抓靜音保送或短打席，請保留 Stage 1 錨點並回查該區間！",
                    })

        # 4. Baserunning-out shift risk & Chronological non-PA interleaving Hard Gate
        has_baserunning_out = any(
            any(k in str(o.get("official_summary_zh", "")) for k in BASERUNNING_OUT_KEYWORDS)
            for o in off_list
        ) or any(
            any(k in str(line) for k in BASERUNNING_OUT_KEYWORDS)
            for line in non_pa_lines
        )
        if has_baserunning_out and not all_verified:
            issues.append({
                "type": "baserunning_shift_risk",
                "non_pa_events": non_pa_lines,
                "message": f"{inn} 官網紀錄含壘間跑壘出局（盜壘失敗/牽制/觸殺），必須以 Stage 1 揮棒錨點對照覆核先分離「打者揮棒擊球/保送」與「獨立跑壘事件」，並填報 non_pa_event_anchors 驗證時間序，避免非打席片段造成級聯錯位。",
            })

        chrono_out_events = [e for e in chrono_events if e.get("kind") == "non_pa" and e.get("is_baserunning_out")]
        if missing_set:
            # Skip baserunning out events falling strictly inside documented missing PA ranges;
            # remap remaining after_pa_index to effective_off_list positions.
            remapped_chrono_outs = []
            for ce in chrono_out_events:
                orig_after = int(ce.get("after_pa_index", 0))
                if orig_after in missing_set or (orig_after == 0 and 1 in missing_set):
                    continue
                eff_after = sum(1 for i_1b in range(1, orig_after + 1) if i_1b not in missing_set)
                ce_copy = dict(ce)
                ce_copy["after_pa_index"] = eff_after
                remapped_chrono_outs.append(ce_copy)
            chrono_out_events = remapped_chrono_outs
        if chrono_out_events and all_verified and len(det_list) == len(off_list):
            if not anchors:
                issues.append({
                    "type": "non_pa_order_violation",
                    "missing_events": [e["text"] for e in chrono_out_events],
                    "message": f"{inn} 含 {len(chrono_out_events)} 筆官網壘間跑壘出局事件，manifest 必須於 non_pa_event_anchors['{inn}'] 標記其實際發生秒數（start_sec/end_sec）以驗證與前後打席的時間先後順序。",
                })
            else:
                for ce in chrono_out_events:
                    after_idx = int(ce.get("after_pa_index", 0))
                    matched = None
                    for a in anchors:
                        if a.get("non_pa_index_in_inning") == ce.get("non_pa_index_in_inning"):
                            matched = a
                            break
                        if a.get("text") and (a["text"] in ce["text"] or ce["text"] in a["text"]):
                            matched = a
                            break
                    if not matched or matched.get("start_sec") is None or matched.get("end_sec") is None:
                        issues.append({
                            "type": "non_pa_order_violation",
                            "event": ce["text"],
                            "message": f"{inn} 缺少非打席跑壘出局事件「{ce['text']}」的起訖時間錨點（start_sec/end_sec）。",
                        })
                        continue
                    a_s = float(matched["start_sec"])
                    a_e = float(matched["end_sec"])
                    if after_idx >= 1 and after_idx <= len(det_list):
                        prev_pa = det_list[after_idx - 1]
                        if a_s < float(prev_pa["clip_end_sec"]) - 2.0:
                            issues.append({
                                "type": "non_pa_order_violation",
                                "event": ce["text"],
                                "anchor_start_sec": a_s,
                                "prev_pa_id": prev_pa.get("pa_id"),
                                "prev_pa_end_sec": float(prev_pa["clip_end_sec"]),
                                "message": f"{inn} 非打席事件「{ce['text']}」({a_s}s) 早於前序打席 {prev_pa.get('pa_id')} 結束({prev_pa['clip_end_sec']}s)，確認發生打席錯位！",
                            })
                    if after_idx < len(det_list):
                        next_pa = det_list[after_idx]
                        if a_e > float(next_pa["clip_start_sec"]) + 2.0:
                            issues.append({
                                "type": "non_pa_order_violation",
                                "event": ce["text"],
                                "anchor_end_sec": a_e,
                                "next_pa_id": next_pa.get("pa_id"),
                                "next_pa_start_sec": float(next_pa["clip_start_sec"]),
                                "message": f"{inn} 非打席事件「{ce['text']}」結束({a_e}s) 晚於後續打席 {next_pa.get('pa_id')} 開始({next_pa['clip_start_sec']}s)，確認發生打席錯位！",
                            })

        # 5. Per-PA semantic, Action-Truth, clip duration, swing-flip, unanchored-swing & bidirectional scoring verification
        for idx in range(min(len(det_list), len(off_list))):
            d = det_list[idx]
            o = off_list[idx]
            verified_with_evidence = bool(d.get("audit_verified", False)) and bool(str(d.get("audit_evidence", "")).strip())
            eff_event_type = d.get("event_type", "") if verified_with_evidence else (d.get("stage1_event_type") or d.get("event_type", ""))
            dc = normalize_detected_cat(eff_event_type)
            oc = normalize_official_cat(o.get("official_result_zh", ""))
            if not categories_compatible(dc, oc):
                issues.append({
                    "type": "semantic_mismatch",
                    "pa_index_in_inning": idx + 1,
                    "pa_id": d.get("pa_id"),
                    "raw_start_hms": d.get("raw_start_hms"),
                    "detected_event_type": eff_event_type,
                    "detected_cat": dc,
                    "official_batter": o.get("batter", ""),
                    "official_result_zh": o.get("official_result_zh", ""),
                    "official_cat": oc,
                })

            needs_swing = (oc in SWING_REQUIRED_CATS or "揮空三振" in str(o.get("official_result_zh", "")))
            if needs_swing:
                swung = d.get("batter_swung", None)
                ev_text = str(d.get("audit_evidence", ""))
                missing_verified_swing = bool(d.get("audit_verified", False)) and (swung is not True)
                if swung is False or missing_verified_swing or any(rf in ev_text for rf in NON_SWING_RED_FLAGS):
                    issues.append({
                        "type": "action_truth_violation",
                        "pa_index_in_inning": idx + 1,
                        "pa_id": d.get("pa_id"),
                        "raw_start_hms": d.get("raw_start_hms"),
                        "official_batter": o.get("batter", ""),
                        "official_result_zh": o.get("official_result_zh", ""),
                        "message": "官網結果需打者揮棒擊球或揮空，但片段未明確標記 batter_swung=true 或標記為未揮棒/純暴投；疑似非打席跑壘事件被硬湊進打席槽位！",
                    })

            # Hard Gate #12: Single-PA clip duration cap (blocks full multi-pitch at-bats)
            cs_f = float(d.get("clip_start_sec", 0.0))
            ce_f = float(d.get("clip_end_sec", 0.0))
            clip_dur = round(ce_f - cs_f, 1)
            off_has_scoring = bool(o.get("has_scoring_play", False))
            is_scoring_pa = off_has_scoring or bool(d.get("has_scoring_play", False))
            max_allowed = args.max_scoring_clip_sec if is_scoring_pa else args.max_clip_sec
            if clip_dur > max_allowed:
                issues.append({
                    "type": "clip_duration_exceeded",
                    "pa_index_in_inning": idx + 1,
                    "pa_id": d.get("pa_id"),
                    "duration_sec": clip_dur,
                    "max_allowed_sec": max_allowed,
                    "raw_start_hms": d.get("raw_start_hms"),
                    "message": f"{d.get('pa_id')} 片段長達 {clip_dur:.1f}s（上限 {max_allowed:.0f}s），疑似誤收整段多球打席而非最後一球終結結果，請縮短至終結球投出前 1 秒起算！",
                })

            # Hard Gate #13A: Block silent Stage-1 batter_swung False -> True flip without mid-clip 720p zoom verification
            stage1_was_non_swing = (d.get("stage1_batter_swung") is False)
            matched_s1_ns = None
            if not stage1_was_non_swing and stage1_non_swings:
                for ns in stage1_non_swings:
                    if abs(ns["raw_start_sec"] - cs_f) <= 6.0:
                        stage1_was_non_swing = True
                        matched_s1_ns = ns
                        break
            if stage1_was_non_swing and d.get("batter_swung") is True and not bool(d.get("zoom_verified", False)):
                src_hint = f"（Stage 1 原標為未揮棒：{matched_s1_ns['summary_zh']}）" if matched_s1_ns else "（stage1_batter_swung=false）"
                issues.append({
                    "type": "swing_flip_requires_zoom",
                    "pa_index_in_inning": idx + 1,
                    "pa_id": d.get("pa_id"),
                    "raw_start_hms": d.get("raw_start_hms"),
                    "message": f"{d.get('pa_id')} 將 Stage 1 的未揮棒事件翻轉為 batter_swung=true {src_hint}，必須先以投球/擊球中段 720p 12 格放大圖（zoom_*.jpg）人工檢視確認有實體揮棒且左右打一致，並標記 zoom_verified=true！",
                })

            # Hard Gate #13B: Unanchored newly invented swing timestamp MUST pass 720p mid-clip zoom verification
            if (
                has_s1_chunks
                and needs_swing
                and d.get("batter_swung") is True
                and verified_with_evidence
                and not bool(d.get("zoom_verified", False))
            ):
                near_s1_swing = any(_matches_stage1_anchor(d, a, tol_sec=8.0) for a in stage1_swing_anchors)
                if not near_s1_swing:
                    issues.append({
                        "type": "unanchored_swing_requires_zoom",
                        "pa_index_in_inning": idx + 1,
                        "pa_id": d.get("pa_id"),
                        "clip_start_sec": cs_f,
                        "raw_start_hms": d.get("raw_start_hms"),
                        "official_batter": o.get("batter", ""),
                        "official_result_zh": o.get("official_result_zh", ""),
                        "message": f"{d.get('pa_id')} ({d.get('raw_start_hms')}) 為 Stage 1.6 新填入的揮棒時間點（不在任何 Stage 1 揮棒錨點 ±8s 內），極易誤抓無揮棒暴投或錯位片段；必須檢視 720p 12 格放大圖（zoom_*.jpg）確認有實體揮棒後再標記 zoom_verified=true！",
                    })

            # Hard Gate #10: Scoring-play timestamp Hard Gate
            if off_has_scoring and verified_with_evidence:
                rsc = d.get("runner_scored_sec")
                valid_rsc = False
                if rsc is not None:
                    try:
                        rsc_f = float(rsc)
                        if cs_f <= rsc_f <= ce_f + 0.5:
                            valid_rsc = True
                    except (TypeError, ValueError):
                        valid_rsc = False
                if not valid_rsc:
                    issues.append({
                        "type": "missing_scoring_timestamp",
                        "pa_index_in_inning": idx + 1,
                        "pa_id": d.get("pa_id"),
                        "runner_scored_sec": rsc,
                        "clip_range": [cs_f, ce_f],
                        "official_batter": o.get("batter", ""),
                        "message": f"{d.get('pa_id')} 官網標註含得分（has_scoring_play=true），但未提供落在片段內的 runner_scored_sec（目前={rsc}），疑似未對準實際得分打席！",
                    })

            # Hard Gate #16: Bidirectional scoring-slot-shift check (catches real runners rationalized as bat boys on non-scoring slots)
            if verified_with_evidence:
                rchp = d.get("runner_crossed_home_plate", None)
                if (is_silent_inning or has_baserunning_out) and not isinstance(rchp, bool):
                    issues.append({
                        "type": "scoring_slot_shift",
                        "pa_index_in_inning": idx + 1,
                        "pa_id": d.get("pa_id"),
                        "official_has_scoring_play": off_has_scoring,
                        "message": f"{d.get('pa_id')} 落於靜音或含跑壘出局半局，必須明確填報 runner_crossed_home_plate (true/false) 以雙向核對得分槽位是否錯位！",
                    })
                elif isinstance(rchp, bool) and rchp != off_has_scoring:
                    issues.append({
                        "type": "scoring_slot_shift",
                        "pa_index_in_inning": idx + 1,
                        "pa_id": d.get("pa_id"),
                        "official_has_scoring_play": off_has_scoring,
                        "runner_crossed_home_plate": rchp,
                        "official_batter": o.get("batter", ""),
                        "official_result_zh": o.get("official_result_zh", ""),
                        "message": f"{d.get('pa_id')} 官網得分狀態 has_scoring_play={off_has_scoring} 與畫面跑者過本壘狀態 runner_crossed_home_plate={rchp} 矛盾，確認發生打席往後/往前錯位（禁止將得分跑者腦補為球僮）！",
                    })

        # Hard Gate #14 & #15: Stage-1 swing-anchor preservation + mandatory 720p wide-infield zoom for dropped anchors
        uncovered_s1_anchors: list[dict] = []
        if det_list and inn_s1_anchors:
            sp_s = min(float(c["clip_start_sec"]) for c in det_list)
            sp_e = max(float(c["clip_end_sec"]) for c in det_list)
            check_s = min(sp_s - 20.0, start_sec) if len(det_list) < len(off_list) else sp_s - 20.0
            check_e = max(sp_e + 20.0, end_sec) if len(det_list) < len(off_list) else sp_e + 20.0
            for a in inn_s1_anchors:
                a_t = float(a["raw_start_sec"])
                if not (check_s <= a_t <= check_e):
                    continue
                covered = any(
                    _matches_stage1_anchor(d, a, tol_sec=10.0)
                    or (float(d["clip_start_sec"]) - 4.0 <= a_t <= float(d["clip_end_sec"]) + 4.0)
                    for d in det_list
                )
                if covered:
                    continue
                uncovered_s1_anchors.append(a)
                if not all_verified:
                    continue

                matched_ex = None
                for ex in explained_drops:
                    if ex.get("raw_start_sec") is not None and abs(float(ex["raw_start_sec"]) - a_t) <= 8.0:
                        matched_ex = ex
                        break

                if not matched_ex or not str(matched_ex.get("reason", "")).strip():
                    issues.append({
                        "type": "dropped_stage1_swing_anchor",
                        "raw_start_sec": a["raw_start_sec"],
                        "stage1_event_type": a["event_type"],
                        "stage1_summary_zh": a["summary_zh"],
                        "message": f"{inn} 遺漏了 Stage 1 原先偵測到的揮棒錨點（{a['raw_start_sec']}s，{a['summary_zh']}），既未納入 manifest 亦未於 dropped_stage1_anchors_explained['{inn}'] 說明排除原因，禁止靜默丟棄！",
                    })
                else:
                    reason_txt = str(matched_ex.get("reason", "")).strip()
                    has_bad_drop_reason = any(rf in reason_txt for rf in DROP_REASON_RED_FLAGS)
                    zoom_ok = bool(matched_ex.get("zoom_verified", False))
                    ran_to_first = matched_ex.get("batter_ran_to_first", None)
                    if has_bad_drop_reason or not zoom_ok or (ran_to_first is not False):
                        issues.append({
                            "type": "dropped_anchor_requires_zoom",
                            "raw_start_sec": a["raw_start_sec"],
                            "stage1_summary_zh": a["summary_zh"],
                            "reason": reason_txt,
                            "zoom_verified": zoom_ok,
                            "batter_ran_to_first": ran_to_first,
                            "message": f"{inn} 欲剔除 Stage 1 揮棒錨點（{a['raw_start_sec']}s），必須檢視 720p 寬景格圖（zoom_drop_*.jpg）並同時確認 zoom_verified=true 與 batter_ran_to_first=false（若打者揮棒後棄棒跑向一壘，即為實戰擊球打席，嚴禁以撿球棒/同一打者為由剔除）！",
                        })

        if det_list and proxy_map and not all_verified:
            sp_s = min(float(c["clip_start_sec"]) for c in det_list)
            sp_e = max(float(c["clip_end_sec"]) for c in det_list)
            silent_gaps = _find_silent_dropped_gaps(proxy_map, sp_s, sp_e, min_gap_sec=8.0)
            if silent_gaps:
                issues.append({
                    "type": "silent_dropped_gap",
                    "gaps": silent_gaps,
                    "message": "靜音期間禁止以畫面記分板作為判斷依據，請保留 Stage 1 揮棒錨點並純以 Video Understanding 觀察到的場上實際動作判定。",
                })
            if silent_overlaps:
                issues.append({
                    "type": "silent_inning_unverified",
                    "silent_segments": silent_overlaps,
                    "message": f"{inn} 落於靜音區段內（即使 Stage 0 未丟棄秒數），直播計分板常嚴重延遲；必須以 Stage 1 揮棒錨點對照覆核純物理場上動作並標記 audit_verified=true。",
                })

        if issues:
            safe_inn = inn.replace("上", "T").replace("下", "B")
            needs_hq_zoom = (is_silent_inning and has_baserunning_out) or any(
                iss["type"] in (
                    "baserunning_shift_risk",
                    "action_truth_violation",
                    "non_pa_order_violation",
                    "swing_flip_requires_zoom",
                    "unanchored_swing_requires_zoom",
                    "dropped_stage1_swing_anchor",
                    "dropped_anchor_requires_zoom",
                    "scoring_slot_shift",
                    "semantic_mismatch",
                )
                for iss in issues
            )
            entry = {
                "inning_half": inn,
                "detected_count": len(det_list),
                "official_count": len(off_list),
                "suggested_audit_range_sec": [start_sec, end_sec],
                "stage1_swing_anchors": inn_s1_anchors,
                "issues": issues,
                "audit_clip_paths": [],
                "zoom_crop_paths": [],
                "far_field_zoom_paths": [],
            }
            if args.cut_audit_clips and args.work_dir and end_sec > start_sec:
                raw_vid = _resolve_audit_video_source(args.work_dir, prefer_hq=False)
                raw_aud = args.work_dir / "raw_audio.m4a"
                audit_dir = args.work_dir / "official_audit_clips"
                if raw_vid and raw_vid.exists() and raw_aud.exists():
                    clip_paths = _cut_audit_segments(
                        raw_vid=raw_vid,
                        raw_aud=raw_aud,
                        audit_dir=audit_dir,
                        safe_inn=safe_inn,
                        start_sec=start_sec,
                        end_sec=end_sec,
                        max_seg_sec=args.max_seg_sec,
                    )
                    entry["audit_clip_paths"] = clip_paths
                    report["required_audit_clips"].extend(clip_paths)
                if needs_hq_zoom:
                    hq_vid = _resolve_audit_video_source(args.work_dir, prefer_hq=True)
                    if hq_vid and hq_vid.exists():
                        zoom_paths = _generate_zoom_crop_sheets(
                            hq_vid=hq_vid,
                            audit_dir=audit_dir,
                            safe_inn=safe_inn,
                            det_list=det_list,
                        )
                        drop_zoom_paths = _generate_dropped_anchor_zoom_sheets(
                            hq_vid=hq_vid,
                            audit_dir=audit_dir,
                            safe_inn=safe_inn,
                            dropped_anchors=uncovered_s1_anchors,
                        )
                        far_zoom_paths = _generate_far_field_zoom_sheets(
                            hq_vid=hq_vid,
                            audit_dir=audit_dir,
                            safe_inn=safe_inn,
                            det_list=det_list,
                        )
                        all_zooms = zoom_paths + drop_zoom_paths
                        entry["zoom_crop_paths"] = all_zooms
                        entry["far_field_zoom_paths"] = far_zoom_paths
                        report["required_zoom_crops"].extend(all_zooms)
                        report["required_far_field_zooms"].extend(far_zoom_paths)

            report["conflicted_innings"].append(entry)
            report["unresolved_innings"].append(inn)
        else:
            report["clean_innings"].append(inn)

    report["documented_missing_official_count"] = total_documented_missing
    report["expected_captured_official"] = len(official) - total_documented_missing
    if allow_partial_mode:
        report["missing_official_pas_by_inning"] = normalized_missing_map

    args.out_report.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    if proxy_map and manifest.get("clips"):
        try:
            _audit_and_report(manifest["clips"], proxy_map, args.manifest.parent)
        except Exception as exc:
            print(f"[Stage 1.6] Warning: could not refresh pa_audit_report.json: {exc}")
    print(f"[Stage 1.6] Official audit complete: {len(report['clean_innings'])} clean, {len(report['conflicted_innings'])} conflicted.")
    for ci in report["conflicted_innings"]:
        print(f"  CONFLICT {ci['inning_half']}: {len(ci['issues'])} issue(s), range={ci['suggested_audit_range_sec']}, s1_swing_anchors={len(ci.get('stage1_swing_anchors', []))}")
        for iss in ci["issues"]:
            print(f"    - [{iss['type']}] {iss.get('message', iss)}")
    if report["required_audit_clips"]:
        print("[Stage 1.6] REQUIRED_AUDIT_CLIPS (must be resolved via Anchor-Preserving Guided Grounding video audit before Stage 2A):")
        for cp in report["required_audit_clips"]:
            print(f"  -> {cp}")
    if report["required_zoom_crops"]:
        print("[Stage 1.6] REQUIRED_ZOOM_CROPS (720p/1080p mid-clip & dropped-anchor wide-infield zoomed verification sheets):")
        for zp in report["required_zoom_crops"]:
            print(f"  -> {zp}")
    if report["required_far_field_zooms"]:
        print("[Stage 1.6] REQUIRED_FAR_FIELD_ZOOMS (720p/1080p upper-half 2B/3B + outfield 2.0fps zoom sheets):")
        for fz in report["required_far_field_zooms"]:
            print(f"  -> {fz}")


if __name__ == "__main__":
    main()
