"""球員影片集合雙軌定位整合管線 (src/clips_pipeline.py)。

流程：
1. 官網單場紀錄下載與解析入庫 (src/match_events.py)
2. 軌道 A：Scorebug 視覺狀態機掃描與初版對齊 (src/clips_scorebug.py)
3. 軌道 B：本機 faster-whisper 語音逐字稿轉錄與雙軌精修 (src/clips_asr.py)
4. 套用人工秒數覆寫表 data/player_clip_overrides.csv (utf-8-sig)
5. 冪等寫入 SQLite player_video_clips 並匯出 web/public/data/player-clips.json
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import shutil
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src.clips_manifest import (
    ALLOWED_MANIFEST_MODES,
    DEFAULT_MANIFEST_CACHE_DIR,
    DEFAULT_MANIFEST_MODE,
    align_game_from_manifests,
    check_game_manifest_eligibility,
    load_manifest_cache_by_video_id,
)

# 輕量 CI 環境（未安裝 cv2 / numpy / faster-whisper / pypinyin）安全匯入三軌模組
_DEFAULT_PROTECTED_ALIGN_METHODS: frozenset[str] = frozenset(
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


def _missing_heavy_dep(name: str) -> Any:
    def _raiser(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError(
            f"當前輕量執行環境缺少重型三軌依賴，無法呼叫 {name}（請使用 --manifest-mode only 或於完整環境執行）。"
        )

    return _raiser


try:
    from src.clips_asr import (
        DEFAULT_TRANSCRIPT_DIR,
        _get_whisper_model,
        _merge_windows,
        _resolve_whisper_config,
        _transcribe_audio_windows,
        _window_covered,
        compute_missing_windows,
        download_temp_audio,
        refine_clips_with_asr,
    )
except ImportError:  # pragma: no cover - 輕量 CI 安全退回
    DEFAULT_TRANSCRIPT_DIR = Path("data/transcripts")
    _get_whisper_model = _missing_heavy_dep("_get_whisper_model")
    _merge_windows = _missing_heavy_dep("_merge_windows")
    _resolve_whisper_config = _missing_heavy_dep("_resolve_whisper_config")
    _transcribe_audio_windows = _missing_heavy_dep("_transcribe_audio_windows")
    _window_covered = _missing_heavy_dep("_window_covered")
    compute_missing_windows = _missing_heavy_dep("compute_missing_windows")
    download_temp_audio = _missing_heavy_dep("download_temp_audio")
    refine_clips_with_asr = _missing_heavy_dep("refine_clips_with_asr")

try:
    from src.clips_scorebug import (
        PRE_ROLL_FIELD_SEC,
        PRE_ROLL_PITCH_SEC,
        TMP_MEDIA_DIR,
        align_game_all_players,
        ensure_scorebug_scans,
        get_tmp_media_dir,
    )
except ImportError:  # pragma: no cover - 輕量 CI 安全退回
    PRE_ROLL_FIELD_SEC = 12
    PRE_ROLL_PITCH_SEC = 5
    TMP_MEDIA_DIR = Path((os.getenv("CLIPS_TMP_MEDIA_DIR") or "").strip() or "data/tmp_clips_media")
    align_game_all_players = _missing_heavy_dep("align_game_all_players")
    ensure_scorebug_scans = _missing_heavy_dep("ensure_scorebug_scans")

    def get_tmp_media_dir() -> Path:
        override = (os.getenv("CLIPS_TMP_MEDIA_DIR") or "").strip()
        return Path(override) if override else TMP_MEDIA_DIR

try:
    from src.clips_vlm_fallback import (
        DEFAULT_VLM_MODEL,
        PROTECTED_ALIGN_METHODS,
        refine_clips_with_vlm_fallback,
    )
except ImportError:  # pragma: no cover - 輕量 CI 安全退回
    DEFAULT_VLM_MODEL = "gemini-3.8-flash"
    PROTECTED_ALIGN_METHODS = _DEFAULT_PROTECTED_ALIGN_METHODS
    refine_clips_with_vlm_fallback = _missing_heavy_dep("refine_clips_with_vlm_fallback")

_VLM_METHODS: frozenset[str] = frozenset({"vlm_fallback", "vlm_cv_refined"})
_MANUAL_ALIGN_METHODS: frozenset[str] = frozenset({"manual", "manual_override"})
_MANIFEST_METHODS: frozenset[str] = frozenset({"gemini_manifest", "gemini_manifest_interp"})
_GEMINI_AUTO_NOTE_PREFIX = "[gemini_manifest]"
from src.db import DEFAULT_DB_PATH, ensure_player_video_clips_schema, get_db_connection, init_db
from src.export_clips_json import DEFAULT_CLIPS_OUTPUT_PATH, export_clips_json
from src.match_events import fetch_and_parse_matches

DEFAULT_OVERRIDES_CSV = Path("data/player_clip_overrides.csv")
DEFAULT_SINCE_FALLBACK = "2026-10-01"


def ensure_overrides_template(csv_path: Path = DEFAULT_OVERRIDES_CSV) -> None:
    """若人工微調覆寫表尚不存在，建立含 UTF-8 BOM 之空範本。"""
    if csv_path.exists():
        return
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with open(csv_path, mode="w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(
            [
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
        )


def apply_manual_overrides(
    clips_by_match: dict[int, list[dict[str, Any]]],
    csv_path: Path = DEFAULT_OVERRIDES_CSV,
    skip_gemini_auto_match_ids: Optional[set[int]] = None,
) -> int:
    """套用人工微調覆寫秒數（Track M 場次會略過 `[gemini_manifest]` 舊自動列，但永遠保留純人工列）。"""
    if not csv_path.exists():
        return 0
    skip_auto_ids = skip_gemini_auto_match_ids or set()
    overrides: dict[tuple[int, str, str, int, str, int], dict[str, Any]] = {}
    with open(csv_path, mode="r", newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            if not (row.get("match_id") and row.get("player_uid") and row.get("start_sec")):
                continue
            try:
                mid = int(row["match_id"])
                note = str(row.get("note") or "").strip()
                if mid in skip_auto_ids and note.startswith(_GEMINI_AUTO_NOTE_PREFIX):
                    continue
                key = (
                    mid,
                    row["player_uid"].strip(),
                    row["clip_type"].strip(),
                    int(row["inning"]),
                    row["half_side"].strip().upper(),
                    int(row["event_index"]),
                )
                overrides[key] = {
                    "video_id": (row.get("video_id") or "").strip(),
                    "start_sec": max(0, int(row["start_sec"])),
                }
            except ValueError:
                continue

    if not overrides:
        return 0

    applied = 0
    for mid, clist in clips_by_match.items():
        for c in clist:
            k = (mid, c["player_uid"], c["clip_type"], c["inning"], c["half_side"], c["event_index"])
            if k in overrides:
                ov = overrides[k]
                if ov["video_id"]:
                    c["video_id"] = ov["video_id"]
                c["start_sec"] = ov["start_sec"]
                c["align_method"] = "manual_override"
                c["confidence"] = "high"
                applied += 1
    return applied


def _resolve_half_label(c: dict[str, Any]) -> str:
    hl = c.get("half_label")
    if hl:
        return str(hl)
    return f"{int(c['inning'])}局{'上' if str(c['half_side']) == 'TOP' else '下'}"


def _sync_derived_clips_from_batting(
    clips: list[dict[str, Any]],
    target_halves: Optional[set[tuple[str, str]]] = None,
) -> int:
    """依據更新後的打席（或人工守備錨點）時間軸，同步調整同半局非保護之守備與投球片段。"""
    updated = 0
    batting_by_vh: dict[tuple[str, str], list[dict[str, Any]]] = {}
    fielding_by_vh: dict[tuple[str, str], list[dict[str, Any]]] = {}
    pitching_by_vh: dict[tuple[str, str], list[dict[str, Any]]] = {}
    baserunning_by_vh: dict[tuple[str, str], list[dict[str, Any]]] = {}
    all_halves: set[tuple[str, str]] = set()

    for c in clips:
        vid = str(c.get("video_id") or "")
        if not vid:
            continue
        hl = _resolve_half_label(c)
        vh = (vid, hl)
        if target_halves is not None and vh not in target_halves:
            continue
        all_halves.add(vh)
        ctype = c.get("clip_type")
        if ctype == "batting":
            batting_by_vh.setdefault(vh, []).append(c)
        elif ctype == "fielding":
            fielding_by_vh.setdefault(vh, []).append(c)
        elif ctype == "pitching":
            pitching_by_vh.setdefault(vh, []).append(c)
        elif ctype == "baserunning":
            baserunning_by_vh.setdefault(vh, []).append(c)

    for vh in all_halves:
        b_list = sorted(batting_by_vh.get(vh, []), key=lambda x: int(x["event_index"]))
        f_list = sorted(fielding_by_vh.get(vh, []), key=lambda x: int(x["event_index"]))
        p_list = sorted(pitching_by_vh.get(vh, []), key=lambda x: int(x["event_index"]))
        br_list = sorted(baserunning_by_vh.get(vh, []), key=lambda x: int(x["event_index"]))

        if b_list:
            pa_windows: list[tuple[int, int, int, dict[str, Any]]] = []
            for idx_b, bc in enumerate(b_list):
                pa_s = int(bc["start_sec"])
                if idx_b + 1 < len(b_list):
                    pa_e = max(pa_s + 8, int(b_list[idx_b + 1]["start_sec"]))
                else:
                    he = bc.get("half_end_sec")
                    pa_e = max(pa_s + 15, int(he) if he is not None else pa_s + 30)
                pa_windows.append((int(bc["event_index"]), pa_s, pa_e, bc))

            pa_by_idx = {ev_i: (pa_s, pa_e, bc) for ev_i, pa_s, pa_e, bc in pa_windows}

            for fc in f_list:
                if fc.get("align_method") in PROTECTED_ALIGN_METHODS or fc.get("confidence") == "high":
                    continue
                ev_idx = int(fc["event_index"])
                new_sec: Optional[int] = None
                if ev_idx in pa_by_idx:
                    pa_s, pa_e, _ = pa_by_idx[ev_idx]
                    est = max(0, pa_e - PRE_ROLL_FIELD_SEC)
                    est = max(est, max(0, pa_s - 4))
                    new_sec = min(pa_e, est)
                else:
                    prev_pa = [pw for pw in pa_windows if pw[0] < ev_idx]
                    next_pa = [pw for pw in pa_windows if pw[0] > ev_idx]
                    if prev_pa and next_pa:
                        pe, ps, _, _ = prev_pa[-1]
                        ne, ns, _, _ = next_pa[0]
                        ratio = (ev_idx - pe) / max(1, ne - pe)
                        new_sec = max(0, int(round(ps + (ns - ps) * ratio)))
                    elif prev_pa:
                        _, ps, pe_sec, _ = prev_pa[-1]
                        new_sec = max(0, min(pe_sec, max(ps, pe_sec - PRE_ROLL_FIELD_SEC)))
                    elif next_pa:
                        _, ns, _, _ = next_pa[0]
                        new_sec = max(0, ns - PRE_ROLL_FIELD_SEC)

                if new_sec is not None and new_sec != int(fc["start_sec"]):
                    fc["start_sec"] = int(new_sec)
                    updated += 1

            for pc in p_list:
                if pc.get("align_method") in PROTECTED_ALIGN_METHODS or pc.get("confidence") == "high":
                    continue
                ev_idx = int(pc["event_index"])
                new_sec = None
                if ev_idx <= 1:
                    first_s = pa_windows[0][1]
                    first_is_manual = pa_windows[0][3].get("align_method") in _MANUAL_ALIGN_METHODS
                    if first_is_manual or int(pc["start_sec"]) > first_s:
                        new_sec = max(0, first_s - PRE_ROLL_PITCH_SEC)
                else:
                    if ev_idx in pa_by_idx:
                        new_sec = max(0, pa_by_idx[ev_idx][0] - 2)
                    else:
                        prev_pa = [pw for pw in pa_windows if pw[0] < ev_idx]
                        if prev_pa:
                            new_sec = max(0, prev_pa[-1][2] - 2)

                if new_sec is not None and new_sec != int(pc["start_sec"]):
                    pc["start_sec"] = int(new_sec)
                    updated += 1

            for brc in br_list:
                if brc.get("align_method") in PROTECTED_ALIGN_METHODS or brc.get("confidence") == "high":
                    continue
                ev_idx = int(brc["event_index"])
                new_sec = None
                if ev_idx in pa_by_idx:
                    pa_s, pa_e, _ = pa_by_idx[ev_idx]
                    new_sec = max(0, min(pa_e, max(pa_s, pa_e - 5)))
                else:
                    prev_pa = [pw for pw in pa_windows if pw[0] < ev_idx]
                    next_pa = [pw for pw in pa_windows if pw[0] > ev_idx]
                    if prev_pa and next_pa:
                        pe, ps, _, _ = prev_pa[-1]
                        ne, ns, _, _ = next_pa[0]
                        ratio = (ev_idx - pe) / max(1, ne - pe)
                        new_sec = max(0, int(round(ps + (ns - ps) * ratio)))
                    elif prev_pa:
                        _, ps, pe_sec, _ = prev_pa[-1]
                        new_sec = max(0, min(pe_sec, max(ps, pe_sec - 5)))
                    elif next_pa:
                        _, ns, _, _ = next_pa[0]
                        new_sec = max(0, ns - 5)

                if new_sec is not None and new_sec != int(brc["start_sec"]):
                    brc["start_sec"] = int(new_sec)
                    updated += 1

        elif any(fc.get("align_method") in _MANUAL_ALIGN_METHODS for fc in f_list):
            # 海盜守備半局（無我方打席）時，依人工守備錨點重插同半局其他守備與先發投球
            manual_f_pos = [
                pos for pos, fc in enumerate(f_list) if fc.get("align_method") in _MANUAL_ALIGN_METHODS
            ]
            hs = int(f_list[0].get("half_start_sec") or 0)
            he = int(f_list[0].get("half_end_sec") or 0)
            for pos, fc in enumerate(f_list):
                if fc.get("align_method") in PROTECTED_ALIGN_METHODS or fc.get("confidence") == "high":
                    continue
                left_m = [p for p in manual_f_pos if p < pos]
                right_m = [p for p in manual_f_pos if p > pos]
                if left_m and right_m:
                    lp, rp = left_m[-1], right_m[0]
                    ls = int(f_list[lp]["start_sec"])
                    rs = int(f_list[rp]["start_sec"])
                    new_sec = max(0, int(round(ls + (rs - ls) * ((pos - lp) / (rp - lp)))))
                elif right_m:
                    rp = right_m[0]
                    rs = int(f_list[rp]["start_sec"])
                    eff_hs = hs if hs <= rs - rp else max(0, rs - rp * 30)
                    new_sec = max(0, int(round(eff_hs + (rs - eff_hs) * (pos / rp))))
                else:
                    lp = left_m[-1]
                    ls = int(f_list[lp]["start_sec"])
                    rem = len(f_list) - lp
                    eff_he = he if he >= ls + rem else ls + rem * 35
                    new_sec = max(0, int(round(ls + (eff_he - ls) * ((pos - lp) / rem))))
                if new_sec != int(fc["start_sec"]):
                    fc["start_sec"] = new_sec
                    updated += 1

            first_f_sec = int(f_list[manual_f_pos[0]]["start_sec"])
            for pc in p_list:
                if pc.get("align_method") in PROTECTED_ALIGN_METHODS or pc.get("confidence") == "high":
                    continue
                if int(pc["event_index"]) <= 1 and int(pc["start_sec"]) > first_f_sec:
                    new_p_sec = max(0, first_f_sec - PRE_ROLL_PITCH_SEC)
                    if new_p_sec != int(pc["start_sec"]):
                        pc["start_sec"] = new_p_sec
                        updated += 1

    return updated


def propagate_manual_anchors(clips_by_match: dict[int, list[dict[str, Any]]]) -> int:
    """將人工覆寫錨點傳播至同半局未鎖定打席與衍生事件，維持單調遞增。"""
    updated = 0
    for clips in clips_by_match.values():
        batting_by_vh: dict[tuple[str, str], list[dict[str, Any]]] = {}
        manual_fielding_halves: set[tuple[str, str]] = set()

        for c in clips:
            vid = str(c.get("video_id") or "")
            if not vid:
                continue
            vh = (vid, _resolve_half_label(c))
            if c.get("clip_type") == "batting":
                batting_by_vh.setdefault(vh, []).append(c)
            elif c.get("clip_type") == "fielding" and c.get("align_method") in _MANUAL_ALIGN_METHODS:
                manual_fielding_halves.add(vh)

        updated_halves: set[tuple[str, str]] = set(manual_fielding_halves)

        for vh, b_list in batting_by_vh.items():
            if not any(c.get("align_method") in _MANUAL_ALIGN_METHODS for c in b_list):
                continue

            b_list.sort(key=lambda x: int(x["event_index"]))
            n = len(b_list)
            manual_pos = [
                pos for pos, c in enumerate(b_list) if c.get("align_method") in _MANUAL_ALIGN_METHODS
            ]

            # 建立合法錨點：所有人工錨點必選；非人工強錨點僅在不與人工錨點矛盾時採用
            anchor_positions: list[int] = list(manual_pos)
            for pos, c in enumerate(b_list):
                if pos in manual_pos:
                    continue
                if c.get("align_method") not in ("gemini_manifest", "dual_track", "scorebug_anchor"):
                    continue
                st = int(c["start_sec"])
                conflict = False
                for m_pos in manual_pos:
                    m_st = int(b_list[m_pos]["start_sec"])
                    if (pos < m_pos and st >= m_st) or (pos > m_pos and st <= m_st):
                        conflict = True
                        break
                if not conflict:
                    anchor_positions.append(pos)
            anchor_positions.sort()

            # 確保相鄰非人工強錨點之間也遞增（若衝突保留人工與較早錨點）
            filtered_anchors: list[int] = []
            for pos in anchor_positions:
                if pos in manual_pos or not filtered_anchors:
                    filtered_anchors.append(pos)
                    continue
                if int(b_list[pos]["start_sec"]) > int(b_list[filtered_anchors[-1]]["start_sec"]):
                    filtered_anchors.append(pos)
            anchor_positions = filtered_anchors

            hs = int(b_list[0].get("half_start_sec") or 0)
            he = int(b_list[0].get("half_end_sec") or 0)

            # 1) 兩錨點之間夾擠內插
            for a_i in range(len(anchor_positions) - 1):
                lp = anchor_positions[a_i]
                rp = anchor_positions[a_i + 1]
                if rp - lp <= 1:
                    continue
                sp = int(b_list[lp]["start_sec"])
                sq = int(b_list[rp]["start_sec"])
                span = sq - sp
                step_cnt = rp - lp
                upgrade_bracket = span >= 10 and (span / step_cnt) >= 28.0
                neighbor_has_manifest = (
                    b_list[lp].get("align_method") == "gemini_manifest"
                    or b_list[rp].get("align_method") == "gemini_manifest"
                )
                for mid in range(lp + 1, rp):
                    mc = b_list[mid]
                    if mc.get("align_method") in _MANUAL_ALIGN_METHODS or mc.get("confidence") == "high":
                        continue
                    new_sec = max(0, int(round(sp + span * ((mid - lp) / step_cnt))))
                    if int(mc["start_sec"]) != new_sec:
                        mc["start_sec"] = new_sec
                        updated += 1
                    if neighbor_has_manifest and mc.get("align_method") != "dual_track_bracket":
                        mc["align_method"] = "gemini_manifest_interp"
                        mc["confidence"] = "medium"
                    elif upgrade_bracket and mc.get("align_method") != "dual_track_bracket":
                        mc["align_method"] = "dual_track_bracket"
                        mc["confidence"] = "medium"
                    updated_halves.add(vh)

            # 2) 首錨點之前重插
            first_a = anchor_positions[0]
            if first_a > 0:
                first_sec = int(b_list[first_a]["start_sec"])
                eff_hs = hs if hs <= first_sec - first_a else max(0, first_sec - first_a * 30)
                for pos in range(first_a):
                    mc = b_list[pos]
                    if mc.get("align_method") in PROTECTED_ALIGN_METHODS or mc.get("confidence") == "high":
                        continue
                    new_sec = max(0, int(round(eff_hs + (first_sec - eff_hs) * (pos / first_a))))
                    new_sec = min(max(0, first_sec - (first_a - pos)), new_sec)
                    if int(mc["start_sec"]) != new_sec:
                        mc["start_sec"] = new_sec
                        updated += 1
                    updated_halves.add(vh)

            # 3) 末錨點之後重插
            last_a = anchor_positions[-1]
            if last_a < n - 1:
                last_sec = int(b_list[last_a]["start_sec"])
                rem = n - last_a
                eff_he = he if he >= last_sec + rem else last_sec + rem * 35
                for pos in range(last_a + 1, n):
                    mc = b_list[pos]
                    if mc.get("align_method") in PROTECTED_ALIGN_METHODS or mc.get("confidence") == "high":
                        continue
                    new_sec = max(last_sec + (pos - last_a), int(round(last_sec + (eff_he - last_sec) * ((pos - last_a) / rem))))
                    if int(mc["start_sec"]) != new_sec:
                        mc["start_sec"] = new_sec
                        updated += 1
                    updated_halves.add(vh)

            # 4) 嚴格單調微調（避免四捨五入撞秒）
            for pos in range(1, n):
                cur_c = b_list[pos]
                if cur_c.get("align_method") in _MANUAL_ALIGN_METHODS or cur_c.get("confidence") == "high":
                    continue
                prev_sec = int(b_list[pos - 1]["start_sec"])
                if int(cur_c["start_sec"]) <= prev_sec:
                    next_anchor_sec: Optional[int] = None
                    for ap in anchor_positions:
                        if ap > pos:
                            next_anchor_sec = int(b_list[ap]["start_sec"])
                            break
                    cand = prev_sec + 1
                    if next_anchor_sec is None or cand < next_anchor_sec:
                        cur_c["start_sec"] = cand
                        updated += 1

            updated_halves.add(vh)

        if updated_halves:
            updated += _sync_derived_clips_from_batting(clips, target_halves=updated_halves)

    return updated


_CONF_RANK: dict[str, int] = {"low": 0, "medium": 1, "high": 2}


def _clip_seq_key(c: dict[str, Any]) -> tuple[int, int, int]:
    return (int(c["inning"]), 0 if str(c["half_side"]) == "TOP" else 1, int(c["event_index"]))


def _sanitize_match_clips_monotonicity(clips: list[dict[str, Any]]) -> int:
    """淨化單場打席之全局時序單調性：剔除跨半局或 >30s 倒置的離群 dual_track 並重新夾擠內插。"""
    sanitized = 0
    sanitized_halves: set[tuple[str, str]] = set()
    batting_by_vid: dict[str, list[dict[str, Any]]] = {}
    for c in clips:
        if c.get("clip_type") == "batting" and c.get("video_id"):
            batting_by_vid.setdefault(str(c["video_id"]), []).append(c)

    for vid, b_list in batting_by_vid.items():
        b_list.sort(key=_clip_seq_key)
        n = len(b_list)
        if n < 2:
            continue

        outliers: set[int] = set()
        # 1. 半局邊界明顯越界檢查 (±45s) — 永不剔除人工覆寫錨點
        for idx, c in enumerate(b_list):
            if c.get("align_method") in _MANUAL_ALIGN_METHODS:
                continue
            if c.get("align_method") not in ("gemini_manifest", "dual_track", "dual_track_bracket"):
                continue
            hs = c.get("half_start_sec")
            he = c.get("half_end_sec")
            if hs is not None and he is not None and int(he) > int(hs):
                st = int(c["start_sec"])
                if st < int(hs) - 45 or st > int(he) + 45:
                    outliers.add(idx)

        # 2. 對人工錨點（權重 10000）、gemini_manifest（權重 150）與其餘 dual_track 錨點（權重 1）求加權最大時序一致子序列
        anchor_idxs = [
            idx
            for idx, c in enumerate(b_list)
            if idx not in outliers
            and (
                c.get("align_method") in _MANUAL_ALIGN_METHODS
                or c.get("align_method") in ("gemini_manifest", "dual_track")
            )
        ]
        manual_idxs = [idx for idx in anchor_idxs if b_list[idx].get("align_method") in _MANUAL_ALIGN_METHODS]
        if len(anchor_idxs) >= 2:
            m = len(anchor_idxs)
            weights = [
                10000
                if b_list[idx].get("align_method") in _MANUAL_ALIGN_METHODS
                else (150 if b_list[idx].get("align_method") == "gemini_manifest" else 1)
                for idx in anchor_idxs
            ]
            dp_score = list(weights)
            prev_i = [-1] * m
            for i in range(m):
                gi = anchor_idxs[i]
                si = int(b_list[gi]["start_sec"])
                is_man_i = b_list[gi].get("align_method") in _MANUAL_ALIGN_METHODS
                for p in range(i):
                    gp = anchor_idxs[p]
                    sp = int(b_list[gp]["start_sec"])
                    is_man_p = b_list[gp].get("align_method") in _MANUAL_ALIGN_METHODS
                    if is_man_i and is_man_p:
                        ok_order = si >= sp
                    elif is_man_i or is_man_p:
                        ok_order = si > sp
                    else:
                        ok_order = si >= sp - 15
                    if ok_order and dp_score[p] + weights[i] > dp_score[i]:
                        dp_score[i] = dp_score[p] + weights[i]
                        prev_i[i] = p
            best_i = max(range(m), key=lambda k: (dp_score[k], k))
            keep_anchor_pos: set[int] = set(manual_idxs)
            cur = best_i
            while cur != -1:
                keep_anchor_pos.add(anchor_idxs[cur])
                cur = prev_i[cur]

            # 若非人工 dual_track 與最長鏈發生 >30s 矛盾，或與任一人工錨點倒置，則剔除為離群點
            kept_sorted = sorted(keep_anchor_pos)
            for a_idx in anchor_idxs:
                if a_idx in keep_anchor_pos or a_idx in manual_idxs:
                    continue
                st = int(b_list[a_idx]["start_sec"])
                prev_k = [k for k in kept_sorted if k < a_idx]
                next_k = [k for k in kept_sorted if k > a_idx]
                bad_prev = prev_k and st < int(b_list[prev_k[-1]]["start_sec"]) - 30
                bad_next = next_k and st > int(b_list[next_k[0]]["start_sec"]) + 30
                bad_manual = any(
                    (m_idx < a_idx and st <= int(b_list[m_idx]["start_sec"]))
                    or (m_idx > a_idx and st >= int(b_list[m_idx]["start_sec"]))
                    for m_idx in manual_idxs
                )
                if bad_prev or bad_next or bad_manual:
                    outliers.add(a_idx)

        # 也檢查因先前半局邊界已被剔除或錯置之夾擠/內插點與有效錨點／人工錨點矛盾
        valid_anchors = {
            idx
            for idx, c in enumerate(b_list)
            if idx not in outliers
            and (
                c.get("align_method") in _MANUAL_ALIGN_METHODS
                or c.get("align_method") in ("gemini_manifest", "dual_track")
            )
        }
        for idx, c in enumerate(b_list):
            if idx in outliers or idx in valid_anchors:
                continue
            if c.get("align_method") in _MANUAL_ALIGN_METHODS:
                continue
            st = int(c["start_sec"])
            prev_va = [k for k in valid_anchors if k < idx]
            next_va = [k for k in valid_anchors if k > idx]
            bad_va = (prev_va and st < int(b_list[max(prev_va)]["start_sec"]) - 30) or (
                next_va and st > int(b_list[min(next_va)]["start_sec"]) + 30
            )
            bad_manual = any(
                (m_idx < idx and st <= int(b_list[m_idx]["start_sec"]))
                or (m_idx > idx and st >= int(b_list[m_idx]["start_sec"]))
                for m_idx in manual_idxs
            )
            if bad_va or bad_manual:
                outliers.add(idx)

        if not outliers:
            continue

        # 對所有 outliers 依同半局有效錨點／人工錨點／半局邊界重新內插
        by_half: dict[str, list[int]] = {}
        for idx, c in enumerate(b_list):
            hl = _resolve_half_label(c)
            by_half.setdefault(hl, []).append(idx)

        for hl, idxs in by_half.items():
            if not any(i in outliers for i in idxs):
                continue
            good_pos = [
                pos
                for pos, gi in enumerate(idxs)
                if gi not in outliers
                and (
                    b_list[gi].get("align_method") in _MANUAL_ALIGN_METHODS
                    or b_list[gi].get("align_method") in ("gemini_manifest", "dual_track")
                )
            ]
            has_manifest_good = any(
                b_list[idxs[gp]].get("align_method") == "gemini_manifest" for gp in good_pos
            )
            hs = int(b_list[idxs[0]].get("half_start_sec") or 0)
            he = int(b_list[idxs[0]].get("half_end_sec") or hs + 60)
            for pos, gi in enumerate(idxs):
                if gi not in outliers:
                    continue
                c = b_list[gi]
                left_g = [gp for gp in good_pos if gp < pos]
                right_g = [gp for gp in good_pos if gp > pos]
                if left_g and right_g:
                    lp, rp = left_g[-1], right_g[0]
                    ls = int(b_list[idxs[lp]]["start_sec"])
                    rs = int(b_list[idxs[rp]]["start_sec"])
                    if rs >= ls + 10:
                        c["start_sec"] = max(0, int(round(ls + (rs - ls) * ((pos - lp) / (rp - lp)))))
                        if (
                            b_list[idxs[lp]].get("align_method") == "gemini_manifest"
                            or b_list[idxs[rp]].get("align_method") == "gemini_manifest"
                        ):
                            c["align_method"] = "gemini_manifest_interp"
                        else:
                            c["align_method"] = "dual_track_bracket"
                        c["confidence"] = "medium"
                        sanitized += 1
                        sanitized_halves.add((vid, hl))
                        continue
                elif right_g:
                    rp = right_g[0]
                    rs = int(b_list[idxs[rp]]["start_sec"])
                    eff_hs = hs if hs <= rs - rp else max(0, rs - rp * 30)
                    c["start_sec"] = max(0, int(round(eff_hs + (rs - eff_hs) * (pos / rp))))
                    if has_manifest_good or b_list[idxs[rp]].get("align_method") == "gemini_manifest":
                        c["align_method"] = "gemini_manifest_interp"
                        c["confidence"] = "medium"
                    else:
                        c["align_method"] = "asr_half_interp" if hs > 0 or he > 60 else "bracket_interp"
                        c["confidence"] = "low"
                    sanitized += 1
                    sanitized_halves.add((vid, hl))
                    continue
                elif left_g:
                    lp = left_g[-1]
                    ls = int(b_list[idxs[lp]]["start_sec"])
                    rem = len(idxs) - lp
                    eff_he = he if he >= ls + rem else ls + rem * 35
                    c["start_sec"] = max(ls + (pos - lp), int(round(ls + (eff_he - ls) * ((pos - lp) / rem))))
                    if has_manifest_good or b_list[idxs[lp]].get("align_method") == "gemini_manifest":
                        c["align_method"] = "gemini_manifest_interp"
                        c["confidence"] = "medium"
                    else:
                        c["align_method"] = "asr_half_interp" if hs > 0 or he > 60 else "bracket_interp"
                        c["confidence"] = "low"
                    sanitized += 1
                    sanitized_halves.add((vid, hl))
                    continue
                # 退回半局線性分配
                span = max(30, he - hs)
                c["start_sec"] = max(0, int(round(hs + span * (pos / max(1, len(idxs))))))
                c["align_method"] = "asr_half_interp" if hs > 0 or he > 60 else "bracket_interp"
                c["confidence"] = "low"
                sanitized += 1
                sanitized_halves.add((vid, hl))

    if sanitized_halves:
        _sync_derived_clips_from_batting(clips, target_halves=sanitized_halves)

    # Stage 2：守備半局聯合單調性淨化（pitching + fielding 依 event_index 合併檢核）
    _DEFENSE_METHOD_WEIGHTS: dict[str, int] = {
        "manual": 10000,
        "manual_override": 10000,
        "gemini_manifest": 150,
        "dual_track": 100,
        "scorebug_half_start": 60,
        "scorebug_anchor": 60,
        "scorebug_bs_reset": 60,
        "vlm_cv_refined": 40,
        "vlm_fallback": 40,
        "gemini_manifest_interp": 35,
        "scorebug_reliever_entry": 20,
        "scorebug_anchor_interp": 20,
        "dual_track_bracket": 20,
    }
    def_by_vh: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for c in clips:
        if c.get("clip_type") in ("pitching", "fielding") and c.get("video_id"):
            vh = (str(c["video_id"]), _resolve_half_label(c))
            def_by_vh.setdefault(vh, []).append(c)

    for (vid, hl), d_clips in def_by_vh.items():
        by_ev: dict[int, list[dict[str, Any]]] = {}
        for c in d_clips:
            by_ev.setdefault(int(c["event_index"]), []).append(c)
        ev_keys = sorted(by_ev.keys())
        nodes: list[dict[str, Any]] = []
        for ev_idx in ev_keys:
            ev_cs = by_ev[ev_idx]
            rep = max(
                ev_cs,
                key=lambda x: (
                    _DEFENSE_METHOD_WEIGHTS.get(str(x.get("align_method") or ""), 5),
                    _CONF_RANK.get(str(x.get("confidence") or "low"), 0),
                ),
            )
            w = _DEFENSE_METHOD_WEIGHTS.get(str(rep.get("align_method") or ""), 5)
            nodes.append(
                {
                    "event_index": ev_idx,
                    "clips": ev_cs,
                    "start_sec": int(rep["start_sec"]),
                    "weight": w,
                    "is_manual": any(c.get("align_method") in _MANUAL_ALIGN_METHODS for c in ev_cs),
                    "has_pitching": any(c.get("clip_type") == "pitching" for c in ev_cs),
                }
            )

        m = len(nodes)
        if m >= 2:
            dp_s = [nd["weight"] for nd in nodes]
            prev_nd = [-1] * m
            for i in range(m):
                si = nodes[i]["start_sec"]
                is_man_i = nodes[i]["is_manual"]
                for p in range(i):
                    sp = nodes[p]["start_sec"]
                    is_man_p = nodes[p]["is_manual"]
                    if is_man_i and is_man_p:
                        ok_ord = si >= sp
                    elif is_man_i or is_man_p:
                        ok_ord = si > sp
                    else:
                        ok_ord = si >= sp - 10
                    if ok_ord and dp_s[p] + nodes[i]["weight"] > dp_s[i]:
                        dp_s[i] = dp_s[p] + nodes[i]["weight"]
                        prev_nd[i] = p

            best_i = max(range(m), key=lambda k: (dp_s[k], k))
            keep_pos: set[int] = {idx for idx, nd in enumerate(nodes) if nd["is_manual"]}
            cur = best_i
            while cur != -1:
                keep_pos.add(cur)
                cur = prev_nd[cur]

            kept_sorted = sorted(keep_pos)
            manual_pos = [idx for idx, nd in enumerate(nodes) if nd["is_manual"]]
            def_outliers: set[int] = set()
            for pos in range(m):
                if pos in keep_pos or nodes[pos]["is_manual"]:
                    continue
                st = nodes[pos]["start_sec"]
                prev_k = [k for k in kept_sorted if k < pos]
                next_k = [k for k in kept_sorted if k > pos]
                bad_prev = prev_k and st < nodes[prev_k[-1]]["start_sec"] - 25
                bad_next = next_k and st > nodes[next_k[0]]["start_sec"] + 25
                bad_manual = any(
                    (mp < pos and st <= nodes[mp]["start_sec"])
                    or (mp > pos and st >= nodes[mp]["start_sec"])
                    for mp in manual_pos
                )
                if bad_prev or bad_next or bad_manual:
                    def_outliers.add(pos)

            if def_outliers:
                good_pos = [pos for pos in range(m) if pos not in def_outliers]
                hs = int(d_clips[0].get("half_start_sec") or 0)
                he = int(d_clips[0].get("half_end_sec") or hs + 60)
                for pos in sorted(def_outliers):
                    nd = nodes[pos]
                    left_g = [gp for gp in good_pos if gp < pos]
                    right_g = [gp for gp in good_pos if gp > pos]
                    if left_g and right_g:
                        lp, rp = left_g[-1], right_g[0]
                        ls, rs = nodes[lp]["start_sec"], nodes[rp]["start_sec"]
                        new_sec = max(0, int(round(ls + (rs - ls) * ((pos - lp) / (rp - lp)))))
                    elif right_g:
                        rp = right_g[0]
                        rs = nodes[rp]["start_sec"]
                        eff_hs = hs if hs <= rs - rp else max(0, rs - rp * 30)
                        new_sec = max(0, int(round(eff_hs + (rs - eff_hs) * (pos / rp))))
                    elif left_g:
                        lp = left_g[-1]
                        ls = nodes[lp]["start_sec"]
                        rem = m - lp
                        eff_he = he if he >= ls + rem else ls + rem * 35
                        new_sec = max(ls + (pos - lp), int(round(ls + (eff_he - ls) * ((pos - lp) / rem))))
                    else:
                        span = max(30, he - hs)
                        new_sec = max(0, int(round(hs + span * (pos / max(1, m)))))

                    if nd["has_pitching"] and nd["event_index"] > 1 and pos > 0:
                        prev_sec = nodes[pos - 1]["start_sec"]
                        next_bound = nodes[right_g[0]]["start_sec"] - 5 if right_g else None
                        target_min = prev_sec + 25
                        if next_bound is None or target_min <= next_bound:
                            new_sec = max(new_sec, target_min)
                        elif prev_sec + 10 <= next_bound:
                            new_sec = max(new_sec, prev_sec + 10)

                    nd["start_sec"] = new_sec
                    for c in nd["clips"]:
                        if c.get("align_method") in _MANUAL_ALIGN_METHODS:
                            continue
                        c["start_sec"] = new_sec
                        if c.get("align_method") == "dual_track":
                            c["align_method"] = (
                                "scorebug_reliever_entry"
                                if c.get("clip_type") == "pitching"
                                else "scorebug_anchor_interp"
                            )
                            c["confidence"] = "medium"
                        sanitized += 1

        # Stage 3a：守備半局相鄰不同事件防堆疊微調
        for pos in range(1, m):
            nd = nodes[pos]
            if nd["is_manual"]:
                continue
            if nd["has_pitching"] and nd["event_index"] <= 1:
                continue
            if any(c.get("align_method") in ("gemini_manifest", "dual_track") for c in nd["clips"]):
                continue
            prev_sec = nodes[pos - 1]["start_sec"]
            cur_sec = nd["start_sec"]
            if cur_sec <= prev_sec or (cur_sec - prev_sec) < 8:
                next_sec = nodes[pos + 1]["start_sec"] if pos + 1 < m else None
                target = prev_sec + 8
                if next_sec is not None and target >= next_sec:
                    target = prev_sec + 1 if prev_sec + 1 < next_sec else cur_sec
                if target > cur_sec:
                    nd["start_sec"] = target
                    for c in nd["clips"]:
                        if c.get("align_method") not in _MANUAL_ALIGN_METHODS:
                            c["start_sec"] = target
                            sanitized += 1

    # Stage 3b：同半局相鄰打席防堆疊微調
    bat_by_vh: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for c in clips:
        if c.get("clip_type") == "batting" and c.get("video_id"):
            bat_by_vh.setdefault((str(c["video_id"]), _resolve_half_label(c)), []).append(c)
    for b_list in bat_by_vh.values():
        b_list.sort(key=lambda x: int(x["event_index"]))
        for pos in range(1, len(b_list)):
            cur_c = b_list[pos]
            if cur_c.get("align_method") in _MANUAL_ALIGN_METHODS or cur_c.get("align_method") in ("gemini_manifest", "dual_track"):
                continue
            prev_sec = int(b_list[pos - 1]["start_sec"])
            cur_sec = int(cur_c["start_sec"])
            if cur_sec <= prev_sec or (cur_sec - prev_sec) < 8:
                next_sec = int(b_list[pos + 1]["start_sec"]) if pos + 1 < len(b_list) else None
                target = prev_sec + 8
                if next_sec is not None and target >= next_sec:
                    target = prev_sec + 1 if prev_sec + 1 < next_sec else cur_sec
                if target > cur_sec:
                    cur_c["start_sec"] = target
                    sanitized += 1

    return sanitized


def store_player_clips_to_db(
    conn: sqlite3.Connection,
    clips_by_match: dict[int, list[dict[str, Any]]],
    preserve_higher_confidence: bool = True,
    allow_vlm_rollback: bool = False,
    preserved_halves_by_match: Optional[dict[int, set[tuple[int, str]]]] = None,
    manifest_match_ids: Optional[set[int]] = None,
) -> int:
    """將對齊結果冪等寫入 SQLite player_video_clips（保留既有高可信度，保護 skipped_halves 不誤刪，並允許 Track M 升級舊自動殘留列）。"""
    total = 0
    manifest_mids = manifest_match_ids or set()
    preserved_map = preserved_halves_by_match or {}
    ensure_player_video_clips_schema(conn)
    with conn:
        for match_id, clist in clips_by_match.items():
            mid = int(match_id)
            preserved_halves = preserved_map.get(mid, set())
            is_manifest_match = mid in manifest_mids
            existing_rows = conn.execute(
                """
                SELECT id, player_uid, clip_type, inning, half_side, event_index,
                       video_id, start_sec, align_method, confidence
                FROM player_video_clips
                WHERE match_id = ?
                """,
                (mid,),
            ).fetchall()

            existing_by_key = {
                (str(r[1]), str(r[2]), int(r[3]), str(r[4]), int(r[5])): (
                    str(r[6]),
                    int(r[7]),
                    str(r[8]),
                    str(r[9]),
                )
                for r in existing_rows
            }

            new_keys = {
                (
                    str(c["player_uid"]),
                    str(c["clip_type"]),
                    int(c["inning"]),
                    str(c["half_side"]),
                    int(c["event_index"]),
                )
                for c in clist
            }

            # P0-1 防誤刪：位於 skipped_halves（preserved_halves）內的既有 DB 紀錄嚴禁列入 stale_ids 刪除
            stale_ids = [
                (int(r[0]),)
                for r in existing_rows
                if (str(r[1]), str(r[2]), int(r[3]), str(r[4]), int(r[5])) not in new_keys
                and (int(r[3]), str(r[4]).upper()) not in preserved_halves
            ]
            if stale_ids:
                conn.executemany(
                    "DELETE FROM player_video_clips WHERE id = ?",
                    stale_ids,
                )

            resolved: list[dict[str, Any]] = []
            for c in clist:
                k = (
                    str(c["player_uid"]),
                    str(c["clip_type"]),
                    int(c["inning"]),
                    str(c["half_side"]),
                    int(c["event_index"]),
                )
                orig_tuple = (
                    str(c["video_id"]),
                    int(c["start_sec"]),
                    str(c["align_method"]),
                    str(c["confidence"]),
                )
                vid, start_sec, align_method, conf = orig_tuple
                used_old = False

                if align_method not in ("manual", "manual_override"):
                    old = existing_by_key.get(k)
                    if old is not None and old[0] == vid:
                        hs = c.get("half_start_sec")
                        he = c.get("half_end_sec")
                        in_half_bounds = True
                        if (
                            old[2] not in ("manual", "manual_override")
                            and hs is not None
                            and he is not None
                            and int(he) > int(hs)
                        ):
                            if old[1] < int(hs) - 45 or old[1] > int(he) + 45:
                                in_half_bounds = False

                        # P2-1：Track M 場次且新列非純人工覆寫者（真純人工列已由 apply_manual_overrides 標回 manual_override），
                        # 允許直接覆寫 DB 內歷史 [gemini_manifest] 殘留之舊 manual_override 或舊三軌片段。
                        if is_manifest_match:
                            pass
                        # 硬保護：即使在 --force-realign 下，既有保護錨點若位於新半局邊界內，嚴禁被 VLM 覆寫或降級
                        elif align_method in _VLM_METHODS and old[2] in PROTECTED_ALIGN_METHODS and in_half_bounds:
                            vid, start_sec, align_method, conf = old
                            used_old = True
                        elif (
                            preserve_higher_confidence
                            and old[2] == "gemini_manifest"
                            and align_method not in _MANIFEST_METHODS
                            and in_half_bounds
                        ):
                            # 未來切回 auto 時禁止三軌覆寫降級既有 gemini_manifest 錨點
                            vid, start_sec, align_method, conf = old
                            used_old = True
                        elif preserve_higher_confidence:
                            if align_method == "pre_broadcast" and old[2] not in ("manual", "manual_override"):
                                # 開播前已結束之漏錄標記允許直接覆寫非人工紀錄
                                pass
                            elif allow_vlm_rollback and old[2] in _VLM_METHODS and align_method not in _VLM_METHODS:
                                pass
                            else:
                                is_vlm_upgrade = (
                                    align_method in _VLM_METHODS
                                    and old[2] not in PROTECTED_ALIGN_METHODS
                                    and old[2] != "vlm_cv_refined"
                                )
                                if not is_vlm_upgrade and _CONF_RANK.get(conf, 0) < _CONF_RANK.get(old[3], 0):
                                    if in_half_bounds:
                                        vid, start_sec, align_method, conf = old
                                        used_old = True

                resolved.append(
                    {
                        "clip": c,
                        "vid": vid,
                        "start_sec": start_sec,
                        "align_method": align_method,
                        "conf": conf,
                        "orig": orig_tuple,
                        "used_old": used_old,
                    }
                )

            # 規則 B：檢查同影片打席單調性，若保留舊高信心殘留造成 >30s 倒置則撤銷保留
            bat_by_vid: dict[str, list[dict[str, Any]]] = {}
            for item in resolved:
                if item["clip"].get("clip_type") == "batting":
                    bat_by_vid.setdefault(item["vid"], []).append(item)

            for b_vid, items in bat_by_vid.items():
                items.sort(key=lambda it: _clip_seq_key(it["clip"]))
                changed = True
                while changed:
                    changed = False
                    for pos, it in enumerate(items):
                        if not it["used_old"] or it["align_method"] in ("manual", "manual_override"):
                            continue
                        # 硬保護：VLM 結果絕對不可因其他低信心片段而撤銷既有的非 VLM 保護錨點
                        if it["orig"][2] in _VLM_METHODS and it["align_method"] in PROTECTED_ALIGN_METHODS:
                            continue
                        cur_t = int(it["start_sec"])
                        orig_t = int(it["orig"][1])
                        trusted_prev = [
                            int(items[p]["start_sec"])
                            for p in range(pos)
                            if _CONF_RANK.get(items[p]["conf"], 0) >= 1
                        ]
                        trusted_next = [
                            int(items[q]["start_sec"])
                            for q in range(pos + 1, len(items))
                            if _CONF_RANK.get(items[q]["conf"], 0) >= 1
                        ]
                        prev_t = max(trusted_prev, default=None)
                        next_t = min(trusted_next, default=None)
                        breaks_prev = prev_t is not None and cur_t < prev_t - 30
                        breaks_next = next_t is not None and cur_t > next_t + 30
                        if breaks_prev or breaks_next:
                            orig_ok = (prev_t is None or orig_t >= prev_t - 30) and (
                                next_t is None or orig_t <= next_t + 30
                            )
                            # 若新結果更單調或不比舊值更衝突，則放棄過時舊值
                            old_err = (max(0, prev_t - cur_t) if breaks_prev else 0) + (
                                max(0, cur_t - next_t) if breaks_next else 0
                            )
                            new_err = (
                                (max(0, prev_t - orig_t) if (prev_t is not None and orig_t < prev_t - 30) else 0)
                                + (max(0, orig_t - next_t) if (next_t is not None and orig_t > next_t + 30) else 0)
                            )
                            if orig_ok or new_err < old_err:
                                it["vid"], it["start_sec"], it["align_method"], it["conf"] = it["orig"]
                                it["used_old"] = False
                                changed = True

            for it in resolved:
                c = it["clip"]
                vid = it["vid"]
                start_sec = it["start_sec"]
                align_method = it["align_method"]
                conf = it["conf"]
                conn.execute(
                    """
                    INSERT INTO player_video_clips (
                        match_id, player_uid, video_id, clip_type,
                        inning, half_side, event_index,
                        label_short, event_detail, start_sec,
                        align_method, confidence
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(match_id, player_uid, clip_type, inning, half_side, event_index)
                    DO UPDATE SET
                        video_id = excluded.video_id,
                        label_short = excluded.label_short,
                        event_detail = excluded.event_detail,
                        start_sec = excluded.start_sec,
                        align_method = excluded.align_method,
                        confidence = excluded.confidence
                    WHERE
                        video_id IS NOT excluded.video_id
                        OR label_short IS NOT excluded.label_short
                        OR event_detail IS NOT excluded.event_detail
                        OR start_sec IS NOT excluded.start_sec
                        OR align_method IS NOT excluded.align_method
                        OR confidence IS NOT excluded.confidence
                    """,
                    (
                        mid,
                        c["player_uid"],
                        vid,
                        c["clip_type"],
                        int(c["inning"]),
                        c["half_side"],
                        int(c["event_index"]),
                        c["label_short"],
                        c["event_detail"],
                        start_sec,
                        align_method,
                        conf,
                    ),
                )
                total += 1
    return total


def _load_or_prepare_zero_scorebug_transcripts(
    games: list[dict[str, Any]],
    raw_scans: dict[str, dict[str, Any]],
    asr_mode: str,
    model_size: Optional[str],
    align_only: bool,
    transcript_dir: Path = DEFAULT_TRANSCRIPT_DIR,
    tmp_dir: Optional[Path] = None,
    force_asr: bool = False,
    upgrade_asr_model: bool = False,
) -> dict[str, dict[str, Any]]:
    """預載既有語音逐字稿；voice_first 模式預補全片缺口，其餘模式僅補零偵測 Scorebug 影片。"""
    tmp_dir = Path(tmp_dir) if tmp_dir is not None else get_tmp_media_dir()
    transcript_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)

    games_by_vid: dict[str, list[dict[str, Any]]] = {}
    duration_by_vid: dict[str, int] = {}
    for g in games:
        for v in g.get("youtube_videos", []):
            vid = str(v["video_id"])
            games_by_vid.setdefault(vid, []).append(g)
            if v.get("duration_sec"):
                duration_by_vid[vid] = int(v["duration_sec"])

    transcripts_by_vid: dict[str, dict[str, Any]] = {}
    model: Any = None
    resolved_model_name = _resolve_whisper_config(model_size)[0]

    for vid, v_games in sorted(games_by_vid.items()):
        t_cache = transcript_dir / f"{vid}.json"
        if t_cache.exists():
            cached = json.loads(t_cache.read_text(encoding="utf-8"))
        else:
            cached = {"video_id": vid, "windows": [], "segments": []}

        scan = raw_scans.get(vid, {})
        samples = scan.get("samples", [])
        det_cnt = sum(1 for s in samples if s.get("detected"))
        dur_sec = int(scan.get("duration_sec") or duration_by_vid.get(vid) or 0)
        cached_wins = [tuple(x) for x in cached.get("windows", [])]
        cached_model = str(cached.get("model") or "").strip()
        need_full_retranscribe = bool(
            force_asr or (upgrade_asr_model and cached_model != resolved_model_name)
        )

        target_wins: list[tuple[int, int]] = []
        if not align_only and asr_mode == "voice_first" and dur_sec > 60:
            if need_full_retranscribe:
                target_wins = [(0, dur_sec)]
            else:
                target_wins = compute_missing_windows(0, dur_sec, cached_wins, min_gap_sec=30)
        elif (
            not align_only
            and asr_mode != "off"
            and det_cnt == 0
            and dur_sec > 300
            and not _window_covered((65, dur_sec - 30), cached_wins)
        ):
            target_wins = [(65, dur_sec)]

        if target_wins:
            if model is None:
                model = _get_whisper_model(model_size)
            teams_set: set[str] = set()
            jerseys_set: set[str] = set()
            for g in v_games:
                teams_set.add(g["away_team"])
                teams_set.add(g["home_team"])
                for pdata in g["players"].values():
                    if pdata.get("jersey_number"):
                        jerseys_set.add(str(pdata["jersey_number"]))
            prompt = (
                f"台灣少棒社區棒球轉播，對戰隊伍：{'、'.join(sorted(teams_set))}。"
                f"常見背號：{'、'.join(sorted(jerseys_set))}號。"
                "常見詞彙：一局上、二局下、三振、四壞球保送、一壘安打、二壘安打、游擊手、三壘手、接殺、刺殺、換投。"
            )
            if asr_mode == "voice_first":
                if upgrade_asr_model and not force_asr and cached_model != resolved_model_name:
                    reason_tag = f"voice_first 模型升級重轉 ({cached_model or 'none'} -> {resolved_model_name})"
                else:
                    reason_tag = "voice_first 全片增量補轉錄"
            else:
                reason_tag = "Scorebug=0 幀預轉錄全片"
            print(f"  [ASR 補轉錄] {vid} ({reason_tag} {len(target_wins)} 區段)...", flush=True)
            t0 = time.perf_counter()
            audio_tmp = tmp_dir / f"{vid}.audio"
            actual_audio: Optional[Path] = None
            try:
                actual_audio = download_temp_audio(vid, audio_tmp)
                new_segs = _transcribe_audio_windows(model, actual_audio, vid, target_wins, prompt, tmp_dir)
                if need_full_retranscribe and asr_mode == "voice_first":
                    merged_segs = list(new_segs)
                    merged_wins = _merge_windows(target_wins)
                else:
                    merged_segs = [
                        s
                        for s in cached.get("segments", [])
                        if not any((ws - 1) <= float(s["start"]) <= (we + 1) for ws, we in target_wins)
                    ]
                    merged_segs.extend(new_segs)
                    merged_wins = _merge_windows(cached_wins + target_wins)
                merged_segs.sort(key=lambda s: (s["start"], s["end"]))
                cached["segments"] = merged_segs
                cached["windows"] = [list(x) for x in merged_wins]
                cached["model"] = resolved_model_name
                cached["word_timestamps"] = True
                t_cache.write_text(json.dumps(cached, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                print(f"    -> 完成轉錄 {len(new_segs)} 段語音 (耗時 {time.perf_counter() - t0:.1f}s)", flush=True)
            except Exception as exc:
                print(f"    -> [WARN] {vid} 補轉錄失敗 ({exc})", flush=True)
            finally:
                if (
                    actual_audio
                    and actual_audio.exists()
                    and actual_audio.resolve().is_relative_to(tmp_dir.resolve())
                ):
                    actual_audio.unlink()
                for leftover in tmp_dir.glob(f"{vid}.*"):
                    if leftover.suffix != ".mp4":
                        leftover.unlink(missing_ok=True)

        if cached.get("segments"):
            transcripts_by_vid[vid] = cached

    return transcripts_by_vid


def _find_manifest_candidate_match_ids(
    db_path: Path | str,
    manifest_vids: set[str],
    *,
    since_date: Optional[str] = None,
    video_id_filter: Optional[str] = None,
) -> tuple[list[int], list[str]]:
    """由 SQLite `match_videos` 反查 Manifest 對應之候選 `match_id` 與查無配對之孤兒 `video_id`。"""
    if not manifest_vids:
        return [], []
    conn = get_db_connection(db_path)
    try:
        all_vids = sorted(manifest_vids)
        ph = ",".join("?" for _ in all_vids)
        bound_rows = conn.execute(
            f"SELECT DISTINCT video_id FROM match_videos WHERE video_id IN ({ph})",
            tuple(all_vids),
        ).fetchall()
        bound_vids = {str(r[0]) for r in bound_rows}
        orphan_vids = [v for v in all_vids if v not in bound_vids]

        target_vids = [video_id_filter] if video_id_filter else all_vids
        if not target_vids:
            return [], orphan_vids
        ph_t = ",".join("?" for _ in target_vids)
        where = [
            f"mv.video_id IN ({ph_t})",
            "m.boxscore_url IS NOT NULL",
            "m.pbp_url IS NOT NULL",
        ]
        params: list[Any] = list(target_vids)
        if since_date:
            where.append("m.match_date_iso >= ?")
            params.append(since_date)
        rows = conn.execute(
            f"""
            SELECT DISTINCT mv.match_id
            FROM match_videos mv
            JOIN matches m ON m.id = mv.match_id
            WHERE {' AND '.join(where)}
            ORDER BY mv.match_id ASC
            """,
            tuple(params),
        ).fetchall()
        return [int(r[0]) for r in rows], orphan_vids
    finally:
        conn.close()


def _report_pending_manifest_matches(
    db_path: Path | str,
    rejected_manifest_games: Optional[list[tuple[int, str, str, str, str]]] = None,
) -> list[dict[str, Any]]:
    """統計並單行清楚輸出 `[PENDING_MANIFEST]` 待補場次與退件對帳摘要。"""
    pending_items: list[dict[str, Any]] = []
    seen_mids: set[int] = set()
    conn = get_db_connection(db_path)
    try:
        rows = conn.execute(
            """
            SELECT m.id AS match_id, m.match_date_iso, m.away_team, m.home_team,
                   GROUP_CONCAT(DISTINCT mv.video_id) AS video_ids
            FROM matches m
            JOIN match_videos mv ON mv.match_id = m.id
            LEFT JOIN player_video_clips pvc ON pvc.match_id = m.id
            WHERE pvc.id IS NULL
              AND (
                  EXISTS (SELECT 1 FROM match_events me WHERE me.match_id = m.id)
                  OR m.away_score IS NOT NULL
              )
            GROUP BY m.id
            ORDER BY m.match_date_iso ASC, m.id ASC
            """
        ).fetchall()
        for r in rows:
            mid = int(r[0])
            seen_mids.add(mid)
            pending_items.append(
                {
                    "match_id": mid,
                    "match_date_iso": str(r[1] or ""),
                    "away_team": str(r[2] or ""),
                    "home_team": str(r[3] or ""),
                    "video_id": str(r[4] or ""),
                    "reason": "尚無 player_video_clips（等待 Manifest）",
                }
            )
    except sqlite3.OperationalError:
        pass
    finally:
        conn.close()

    for mid, mdate, away, home, vid, reason in rejected_manifest_games or []:
        if mid in seen_mids:
            continue
        pending_items.append(
            {
                "match_id": mid,
                "match_date_iso": mdate,
                "away_team": away,
                "home_team": home,
                "video_id": vid,
                "reason": reason,
            }
        )

    if pending_items:
        summary_parts = [
            f"match_id={it['match_id']}({it['match_date_iso']} {it['away_team']}vs{it['home_team']} vid={it['video_id']})"
            for it in pending_items
        ]
        print(
            f"[PENDING_MANIFEST] 共 {len(pending_items)} 場待補或退件：{', '.join(summary_parts)}",
            flush=True,
        )
    else:
        print("[PENDING_MANIFEST] 目前無待補場次（0 筆）。", flush=True)
    return pending_items


async def run_clips_pipeline(
    since_date: Optional[str] = None,
    match_ids: Optional[list[int]] = None,
    video_id_filter: Optional[str] = None,
    manifest_mode: str = DEFAULT_MANIFEST_MODE,
    manifest_dir: Path | str = DEFAULT_MANIFEST_CACHE_DIR,
    asr_mode: str = "voice_first",
    model_size: Optional[str] = None,
    pa_pre_roll: Optional[float] = None,
    force_scorebug: bool = False,
    force_asr: bool = False,
    upgrade_asr_model: bool = False,
    force_realign: bool = False,
    vlm_mode: str = "blind_only",
    vlm_model: str = DEFAULT_VLM_MODEL,
    vlm_opencv_refine: bool = True,
    reset_vlm: bool = False,
    parse_only: bool = False,
    align_only: bool = False,
    refresh_html: bool = False,
    db_path: Path | str = DEFAULT_DB_PATH,
    json_output: Path | str = DEFAULT_CLIPS_OUTPUT_PATH,
) -> None:
    if manifest_mode not in ALLOWED_MANIFEST_MODES:
        raise ValueError(f"不支援的 --manifest-mode：{manifest_mode}（允許：{ALLOWED_MANIFEST_MODES}）")

    # 動態 --since 預設：only 模式不套用 2026-10-01 截斷，避免遺漏歷史補檔（如 match_id=97）；
    # auto / off 模式維持既有預設 2026-10-01。
    effective_since = (
        since_date
        if since_date is not None
        else (None if manifest_mode == "only" else DEFAULT_SINCE_FALLBACK)
    )

    print("=" * 60)
    print(
        f"【球員影片集合定位管線】啟動 (manifest={manifest_mode}, since={effective_since}, "
        f"asr={asr_mode}, vlm={vlm_mode})"
    )
    print("=" * 60)

    init_db(db_path)
    ensure_overrides_template()

    # 0. 載入 Manifest 快取（off 模式跳過）
    manifests_by_vid: dict[str, tuple[Path, dict[str, Any]]] = {}
    if manifest_mode != "off":
        manifests_by_vid = load_manifest_cache_by_video_id(Path(manifest_dir))
        print(f"  - 已載入 Manifest 快取：{len(manifests_by_vid)} 份 ({manifest_dir})", flush=True)

    # 1. only 模式且未指定 match_ids 時：預篩選候選場次＋孤兒 Manifest 告警
    effective_match_ids = match_ids
    if manifest_mode == "only" and match_ids is None:
        if not manifests_by_vid:
            print("  - [SKIP] manifest_mode=only 且快取目錄無任何 Manifest，略過抓取與三軌流程。", flush=True)
            _report_pending_manifest_matches(db_path, [])
            return
        cand_ids, orphan_vids = _find_manifest_candidate_match_ids(
            db_path,
            set(manifests_by_vid.keys()),
            since_date=effective_since,
            video_id_filter=video_id_filter,
        )
        for ovid in orphan_vids:
            print(
                f"  [WARN] Manifest video_id={ovid} 尚未配對至任何 match_videos"
                "（可能原片尚未同步、標題未匹配或為 unlisted）",
                flush=True,
            )
        if not cand_ids:
            print("  - [SKIP] manifest_mode=only 下目前無任何對應到 match_videos 的候選場次。", flush=True)
            _report_pending_manifest_matches(db_path, [])
            return
        effective_match_ids = cand_ids
        print(f"  - Manifest 白名單預篩選候選場次：{len(effective_match_ids)} 場 {effective_match_ids}", flush=True)

    # 1. 官網單場解析
    print("\n>>> [1/6] 解析官網單場攻守與逐打席紀錄...", flush=True)
    games = fetch_and_parse_matches(
        db_path=db_path,
        since_date=effective_since,
        match_ids=effective_match_ids,
        parse_only=parse_only or align_only,
        force_refresh=refresh_html,
    )
    if video_id_filter:
        games = [
            g for g in games
            if any(v["video_id"] == video_id_filter for v in g.get("youtube_videos", []))
        ]
    print(f"  - 取得 {len(games)} 場含逐打席紀錄賽事", flush=True)

    # 1.5 Track M 分流：優先以 Manifest 免三軌直建
    allow_partial = manifest_mode == "only"
    manifest_games: list[dict[str, Any]] = []
    fallback_games: list[dict[str, Any]] = []
    rejected_manifest_games: list[tuple[int, str, str, str, str, str]] = []
    manifest_match_ids: set[int] = set()
    preserved_halves_by_match: dict[int, set[tuple[int, str]]] = {}
    clips_by_match: dict[int, list[dict[str, Any]]] = {}

    if manifest_mode != "off":
        for g in games:
            mid = int(g["match_id"])
            g_vids = [str(v.get("video_id") or "") for v in g.get("youtube_videos", [])]
            has_any_mf = any(v in manifests_by_vid for v in g_vids)
            eligible, reason, _ = check_game_manifest_eligibility(
                g,
                manifests_by_vid,
                allow_partial_halves=allow_partial,
            )
            if eligible:
                manifest_games.append(g)
            else:
                if has_any_mf:
                    rejected_manifest_games.append(
                        (
                            mid,
                            str(g.get("match_date_iso") or ""),
                            str(g.get("away_team") or ""),
                            str(g.get("home_team") or ""),
                            ",".join(v for v in g_vids if v),
                            f"Track M 退件: {reason}",
                        )
                    )
                if manifest_mode == "only":
                    print(
                        f"  [SKIP] match_id={mid} ({g.get('match_date_iso')} {g.get('away_team')} vs {g.get('home_team')}) "
                        f"略過（{reason}），保留既有 DB 紀錄不啟動三軌。",
                        flush=True,
                    )
                else:
                    fallback_games.append(g)
    else:
        fallback_games = list(games)

    if manifest_games:
        print(f"\n>>> [Track M] Manifest 快速通道直建 {len(manifest_games)} 場（免 OCR / ASR / VLM）...", flush=True)
        for g in manifest_games:
            mid = int(g["match_id"])
            clist, skipped_halves = align_game_from_manifests(
                g,
                manifests_by_vid,
                allow_partial_halves=allow_partial,
            )
            clips_by_match[mid] = clist
            manifest_match_ids.add(mid)
            if skipped_halves:
                preserved_halves_by_match[mid] = skipped_halves
        track_m_total = sum(len(clips_by_match[mid]) for mid in manifest_match_ids)
        print(f"  - Track M 完成：{len(manifest_games)} 場，共 {track_m_total} 筆片段", flush=True)

    # 僅在 fallback_games 非空（auto / off 模式）時才啟動傳統軌道 A / B / C
    fallback_clips_by_match: dict[int, list[dict[str, Any]]] = {}
    if fallback_games:
        # 2. 軌道 A：Scorebug 掃描與初版對齊（零偵測場次改採軌道 B-0 語音半局重建）
        print("\n>>> [2/6] 軌道 A：Scorebug 視覺狀態機掃描與對齊...", flush=True)
        raw_scans = await ensure_scorebug_scans(fallback_games, align_only=align_only, force_rescan=force_scorebug)
        transcripts_by_vid = _load_or_prepare_zero_scorebug_transcripts(
            games=fallback_games,
            raw_scans=raw_scans,
            asr_mode=asr_mode,
            model_size=model_size,
            align_only=align_only,
            force_asr=force_asr,
            upgrade_asr_model=upgrade_asr_model,
        )
    else:
        print("\n>>> [2/6~4/6] 無需回退傳統三軌（fallback_games=0），已完全跳過 OCR / Whisper / VLM。", flush=True)

    conn = get_db_connection(db_path)
    try:
        if fallback_games:
            for g in fallback_games:
                clist = align_game_all_players(
                    g,
                    raw_scans,
                    conn=conn,
                    transcripts_by_vid=transcripts_by_vid,
                )
                fallback_clips_by_match[int(g["match_id"])] = clist

            track_a_total = sum(len(v) for v in fallback_clips_by_match.values())
            print(f"  - 軌道 A 初版對齊完成：共 {track_a_total} 筆片段", flush=True)

            # 前置載入人工覆寫作為全局硬錨點，並先傳播至同半局鄰近打席與衍生片段
            pre_ov_cnt = apply_manual_overrides(fallback_clips_by_match)
            if pre_ov_cnt > 0:
                prop_cnt = propagate_manual_anchors(fallback_clips_by_match)
                print(
                    f"  - [前置人工錨點] 套用 {pre_ov_cnt} 筆覆寫並連動更新 {prop_cnt} 筆鄰近/衍生片段",
                    flush=True,
                )

            # 3. 軌道 B：本機 faster-whisper ASR 語音逐字稿精修
            print("\n>>> [3/6] 軌道 B：本機 faster-whisper ASR 語音精修...", flush=True)
            asr_stats = refine_clips_with_asr(
                games=fallback_games,
                clips_by_match=fallback_clips_by_match,
                conn=conn,
                asr_mode=asr_mode,
                model_size=model_size,
                pa_pre_roll=pa_pre_roll,
                force_asr=(force_asr and asr_mode != "voice_first"),
                align_only=align_only,
            )
            print(
                f"  - 軌道 B 完成：新轉錄影片 {asr_stats['videos_transcribed']} 支，"
                f"雙軌精修升級 {asr_stats['clips_upgraded']} 筆片段為 high",
                flush=True,
            )

            # 4. 軌道 C：Targeted VLM Fallback ＋ OpenCV ±2s 局部微調（僅處理無 ASR 且無 Scorebug 盲區）
            print("\n>>> [4/6] 軌道 C：Targeted VLM Fallback 盲區定位與微調...", flush=True)
            vlm_stats = refine_clips_with_vlm_fallback(
                games=fallback_games,
                clips_by_match=fallback_clips_by_match,
                conn=conn,
                vlm_mode=vlm_mode,
                model_name=vlm_model,
                use_opencv_refine=vlm_opencv_refine,
                align_only=align_only,
            )
            print(
                f"  - 軌道 C 完成：偵測盲區 {vlm_stats['blind_windows']} 段，"
                f"快取命中 {vlm_stats['cache_hits']}，API 呼叫 {vlm_stats['vlm_calls']}，"
                f"升級 {vlm_stats['clips_upgraded']} 筆片段",
                flush=True,
            )

            clips_by_match.update(fallback_clips_by_match)

        # 5. 全局單調性淨化、人工覆寫（Track M 略過 [gemini_manifest] 舊自動列）與入庫
        print("\n>>> [5/6] 執行單調性淨化、套用人工覆寫並寫入 player_video_clips...", flush=True)
        san_cnt = sum(_sanitize_match_clips_monotonicity(clist) for clist in clips_by_match.values())
        ov_cnt = apply_manual_overrides(
            clips_by_match,
            skip_gemini_auto_match_ids=manifest_match_ids,
        )
        stored_cnt = store_player_clips_to_db(
            conn,
            clips_by_match,
            preserve_higher_confidence=not (force_asr or force_realign),
            allow_vlm_rollback=reset_vlm,
            preserved_halves_by_match=preserved_halves_by_match,
            manifest_match_ids=manifest_match_ids,
        )
        print(f"  - 入庫完成：共 {stored_cnt} 筆 (單調性淨化 {san_cnt} 筆，人工覆寫 {ov_cnt} 筆)", flush=True)
    finally:
        conn.close()
        shutil.rmtree(get_tmp_media_dir(), ignore_errors=True)

    # 6. 匯出靜態 JSON
    print("\n>>> [6/6] 匯出靜態前端 player-clips.json...", flush=True)
    export_clips_json(db_path=db_path, output_path=json_output)

    # 結尾輸出 [PENDING_MANIFEST] 待補場次與退件對帳摘要
    _report_pending_manifest_matches(db_path, rejected_manifest_games)


def main() -> None:
    parser = argparse.ArgumentParser(description="台中小海盜 球員影片集合定位管線（支援 Track M 免三軌快速通道）")
    parser.add_argument(
        "--since",
        type=str,
        default=None,
        help="起始比賽日期 (YYYY-MM-DD)；未指定時 only 模式不截斷歷史補檔，auto/off 預設 2026-10-01",
    )
    parser.add_argument("--match-ids", type=str, help="僅處理指定之 match_id 清單 (逗號分隔，例如 154,155,156,157)")
    parser.add_argument("--video-id", type=str, help="僅處理指定單支 video_id (測試用)")
    parser.add_argument(
        "--manifest-mode",
        choices=ALLOWED_MANIFEST_MODES,
        default=DEFAULT_MANIFEST_MODE,
        help=f"Track M Manifest 快速通道模式 (預設 {DEFAULT_MANIFEST_MODE}：僅處理有 Manifest 場次，無檔安靜略過不開 GPU)",
    )
    parser.add_argument(
        "--manifest-dir",
        type=str,
        default=str(DEFAULT_MANIFEST_CACHE_DIR),
        help="Gemini Manifest 去敏快取資料夾路徑",
    )
    parser.add_argument(
        "--asr-mode",
        choices=["voice_first", "targeted", "low_medium", "speech_pa", "full", "off"],
        default="voice_first",
        help="ASR 語音精修模式 (預設 voice_first 全片語音優先；亦支援 targeted / low_medium / speech_pa / full / off)",
    )
    parser.add_argument(
        "--model",
        type=str,
        default=None,
        help="faster-whisper 模型尺寸（未指定時依 CUDA/CPU 自動選擇 large-v3-turbo 或 base）",
    )
    parser.add_argument("--pa-pre-roll", type=float, default=None, help="打席命中唱名後往前預留秒數 (voice_first / speech_pa 預設 1.0，其餘 5.0)")
    parser.add_argument("--force-scorebug", action="store_true", help="忽略既有 Scorebug 時間軸快取，強制重掃軌道 A 記分板 OCR")
    parser.add_argument("--force-asr", action="store_true", help="忽略既有語音轉錄快取，針對目標視窗強制重跑 Whisper")
    parser.add_argument(
        "--upgrade-asr-model",
        action="store_true",
        help="僅針對逐字稿 model != 目前解析模型（如 small/base 升 large-v3-turbo）的影片重轉全片，已完成升級者只補缺口（支援斷點續跑）",
    )
    parser.add_argument(
        "--force-realign",
        action="store_true",
        help="允許以本次重算結果覆寫資料庫既有高可信度片段（保留人工覆寫），無須重轉錄音軌",
    )
    parser.add_argument(
        "--vlm-mode",
        choices=["off", "blind_only", "upgrade_v3", "cv_only", "force"],
        default="blind_only",
        help="軌道 C 盲區視覺定位模式 (預設 blind_only；upgrade_v3 略過舊版 v2 重跑並支援 v3 斷點續跑；無 GEMINI_API_KEY 時自動安全略過)",
    )
    parser.add_argument(
        "--vlm-model",
        type=str,
        default=DEFAULT_VLM_MODEL,
        help=f"軌道 C Gemini 視覺模型名稱 (預設 {DEFAULT_VLM_MODEL})",
    )
    parser.add_argument(
        "--no-vlm-opencv-refine",
        action="store_true",
        help="停用軌道 C VLM 定位後的 OpenCV 局部 ±2~5 秒微調",
    )
    parser.add_argument(
        "--reset-vlm",
        action="store_true",
        help="允許以軌道 A/B 重算結果回退覆蓋資料庫中既有的 VLM 片段",
    )
    parser.add_argument("--parse-only", action="store_true", help="不連網抓 myscore.games")
    parser.add_argument("--align-only", action="store_true", help="僅使用既有本地快取重新對齊")
    parser.add_argument("--refresh-html", action="store_true", help="強制重新下載範圍內單場 HTML 快取")
    parser.add_argument("--db", type=str, default=str(DEFAULT_DB_PATH))
    parser.add_argument("--output", type=str, default=str(DEFAULT_CLIPS_OUTPUT_PATH))
    args = parser.parse_args()

    parsed_match_ids: Optional[list[int]] = None
    if args.match_ids:
        parsed_match_ids = [int(x.strip()) for x in args.match_ids.split(",") if x.strip()]

    asyncio.run(
        run_clips_pipeline(
            since_date=args.since,
            match_ids=parsed_match_ids,
            video_id_filter=args.video_id,
            manifest_mode=args.manifest_mode,
            manifest_dir=args.manifest_dir,
            asr_mode=args.asr_mode,
            model_size=args.model,
            pa_pre_roll=args.pa_pre_roll,
            force_scorebug=args.force_scorebug,
            force_asr=args.force_asr,
            upgrade_asr_model=args.upgrade_asr_model,
            force_realign=args.force_realign,
            vlm_mode=args.vlm_mode,
            vlm_model=args.vlm_model,
            vlm_opencv_refine=not args.no_vlm_opencv_refine,
            reset_vlm=args.reset_vlm,
            parse_only=args.parse_only,
            align_only=args.align_only,
            refresh_html=args.refresh_html,
            db_path=args.db,
            json_output=args.output,
        )
    )


if __name__ == "__main__":
    main()
