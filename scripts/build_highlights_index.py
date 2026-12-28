"""雙索引與時長側車建置管線 (scripts/build_highlights_index.py)。

同步產出：
1. `web/public/data/highlights_index.json`（公開靜態資源，<= 500 KB，零路徑／零個資，進 Git）
2. `data/segment_durations_manifest.json`（純數值時長側車檔，僅存 basename，進 Git）
3. `data/private_clip_catalog.json`（私有切片定位總表，.gitignore）
4. `outputs/reels/unmatched_names.csv`（utf-8-sig 未匹配紀錄報表）

設計保證：
- `--offline-public-only` 模式直接重用進 Git 的 `data/segment_durations_manifest.json`，
  與本機產出之 `highlights_index.json` **100% 位元一致**。
- 內建體積與隱私閘道，違規直接 Exit 1。
"""

from __future__ import annotations

import argparse
import concurrent.futures
import csv
import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.check_privacy_hygiene import (
    MAX_HIGHLIGHTS_INDEX_BYTES,
    WARN_HIGHLIGHTS_INDEX_BYTES,
    WARN_HIGHLIGHTS_INDEX_GZIP_BYTES,
    scan_public_files,
)
from src.clips_manifest import (
    DEFAULT_MANIFEST_CACHE_DIR,
    DEFAULT_MANIFEST_INDEX_PATH,
    align_pa_sequence_with_batters,
    load_manifest_cache_by_video_id,
    match_non_pa_event,
    normalize_half_label,
)
from src.export_json import resolve_pirate_side
from src.highlights_match import DEFAULT_HIGHLIGHTS_CACHE_PATH, load_highlights_cache
from src.highlights_merge import is_main_highlight_video_filename, resolve_segment_order
from src.match_events import (
    extract_runner_name,
    is_standalone_baserunning_event,
    summarize_baserunning_result,
    summarize_pa_result,
)
from tools.player_reel.catalog import (
    _classify_event_text,
    derive_tags,
    normalize_event_type,
    parse_rbi,
)
from tools.player_reel.logging_utils import format_metrics_summary
from tools.player_reel.models import (
    ClipRecord,
    SegmentRef,
    is_coach_pitch_player,
    make_clip_id,
)
from tools.player_reel.probe import probe_media, read_mp4_duration_fast
from tools.player_reel.roster import (
    DEFAULT_LOCAL_ROSTER_PATH,
    DEFAULT_PUBLIC_ROSTER_PATH,
    RosterRegistry,
)

DEFAULT_DB_PATH = Path("data/pirates.db")
DEFAULT_PLAYER_REELS_PATH = Path("config/player_reels.yaml")
DEFAULT_BASERUNNING_COMPILATIONS_PATH = Path("config/baserunning_compilations.json")
DEFAULT_DURATIONS_MANIFEST_PATH = Path("data/segment_durations_manifest.json")
DEFAULT_PUBLIC_OUTPUT_PATH = Path("web/public/data/highlights_index.json")
DEFAULT_META_OUTPUT_PATH = Path("web/public/data/highlights_meta.json")
DEFAULT_PRIVATE_OUTPUT_PATH = Path("data/private_clip_catalog.json")
DEFAULT_UNMATCHED_CSV_PATH = Path("outputs/reels/unmatched_names.csv")
DEFAULT_PLAYER_CLIPS_JSON_PATH = Path("web/public/data/player-clips.json")
DEFAULT_LOCAL_HIGHLIGHTS_ROOT = Path(r"G:\我的雲端硬碟\pirates_baseball\highlights")
SHARD_TRIGGER_GAMES = 200
_SEASON_SHARD_FILE_RE = re.compile(r"^highlights_(\d{4})\.json$")
_ROLE_DEDUP_PRIORITY = {"batting": 0, "pitching": 1, "defense": 2, "baserunning": 3}

# 從檔名解析單 PA、拆分 PA (PA03a/b) 或多 PA 範圍 (PA01-PA03 / PA_01-PA_03 / PA_01_PA_04)
_PA_RANGE_RE = re.compile(r"PA_?(\d+)\s*[-_]\s*PA_?(\d+)", re.IGNORECASE)
_PA_SINGLE_RE = re.compile(r"(?:^|[^A-Za-z])PA_?(\d+)([a-z])?(?=$|[^0-9A-Za-z])", re.IGNORECASE)


def _atomic_write_text(path: Path, content: str, encoding: str = "utf-8") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(content, encoding=encoding, newline="\n")
    os.replace(tmp, path)


def _open_readonly_db(db_path: Path | str) -> sqlite3.Connection:
    path = Path(db_path)
    if not path.exists():
        raise FileNotFoundError(
            f"找不到資料庫檔案：{path}（請先執行：python scripts/state_store.py pull --assets db,durations）"
        )
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.row_factory = sqlite3.Row
    return conn


def _parse_pa_ids_from_filename(filename: str) -> tuple[list[str], bool]:
    """從分段檔名解析涵蓋的 `pa_id` 清單與是否為拆分副段（`a/b`）。"""
    stem = Path(filename).stem
    m_range = _PA_RANGE_RE.search(stem)
    if m_range:
        start_i, end_i = int(m_range.group(1)), int(m_range.group(2))
        if 0 < start_i <= end_i and (end_i - start_i) <= 30:
            return [f"PA_{n:02d}" for n in range(start_i, end_i + 1)], False
    m_single = _PA_SINGLE_RE.search(stem)
    if m_single:
        num = int(m_single.group(1))
        sub = m_single.group(2)
        return [f"PA_{num:02d}"], bool(sub)
    return [], False


def _normalize_pa_id(raw_pa_id: Any, pa_index: Optional[int] = None) -> str:
    """統一將 `PA1` / `PA_1` / `PA01` 正規化為 `PA_01`。"""
    text = str(raw_pa_id or "").strip()
    m = re.search(r"PA_?(\d+)", text, re.IGNORECASE)
    if m:
        return f"PA_{int(m.group(1)):02d}"
    if pa_index is not None:
        return f"PA_{int(pa_index):02d}"
    return text


def _short_tournament(league_title: str, year: int, season: str, age_group: str) -> str:
    """精簡盃賽名稱以控制公開 JSON 體積。"""
    t = (league_title or "").strip()
    if t:
        t = re.sub(r"^\d{4}\s*", "", t)
        t = re.sub(r"全國.*棒球", "", t).strip() or t
        return t[:24]
    return f"{year}{season}{age_group}".strip()


def _shorten_desc(text: str, max_len: int = 36) -> str:
    """壓縮文字描述並移除冗餘標點以控制公開 JSON 體積。"""
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    if len(cleaned) > max_len:
        return cleaned[: max_len - 1] + "…"
    return cleaned


def _format_half_short(inning: int, half_side: str) -> str:
    return f"{int(inning)}{'上' if str(half_side).upper() == 'TOP' else '下'}"


def align_half_pas(
    m_clips_only: list[dict[str, Any]],
    pirate_db_pas: list[dict[str, Any]],
) -> list[tuple[int, int]]:
    """對齊單一半局的 manifest 打席與 DB 打席（相容舊版無 official_batter 等長、後綴與缺漏槽位補齊）。"""
    if not m_clips_only or not pirate_db_pas:
        return []

    has_official_batter = any(
        str(c.get("official_batter") or "").strip() for c in m_clips_only
    )
    if not has_official_batter:
        if len(m_clips_only) == len(pirate_db_pas):
            return [(i, i) for i in range(len(m_clips_only))]
        return []

    # 正規化帶動作後綴的 official_batter（如「林〇恩犧牲」→「林〇恩」）
    db_names_sorted = sorted(
        {str(e.get("batter_name") or "").strip() for e in pirate_db_pas if str(e.get("batter_name") or "").strip()},
        key=len,
        reverse=True,
    )
    norm_clips: list[dict[str, Any]] = []
    for c in m_clips_only:
        ob = str(c.get("official_batter") or "").strip()
        if ob and ob not in db_names_sorted:
            for dn in db_names_sorted:
                if len(dn) >= 2 and ob.startswith(dn):
                    ob = dn
                    break
        copied = dict(c)
        copied["official_batter"] = ob
        norm_clips.append(copied)

    pairs = align_pa_sequence_with_batters(norm_clips, pirate_db_pas)

    # 若等長且所有既有配對皆落在對角線 (m_i == d_i)，補齊空/None 的同位槽
    if (
        len(m_clips_only) == len(pirate_db_pas)
        and pairs
        and all(m_i == d_i for m_i, d_i in pairs)
    ):
        paired_idx = {m_i for m_i, _ in pairs}
        merged = list(pairs)
        for k in range(len(m_clips_only)):
            if k in paired_idx:
                continue
            ob_raw = str(norm_clips[k].get("official_batter") or "").strip()
            if not ob_raw:
                merged.append((k, k))
        merged.sort(key=lambda item: item[0])
        return merged

    return pairs


def _load_durations_manifest(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"schema_version": "1.0", "updated_at": "2026-12-23T00:00:00Z", "games": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return {"schema_version": "1.0", "updated_at": "2026-12-23T00:00:00Z", "games": {}}
    if not isinstance(data, dict):
        return {"schema_version": "1.0", "updated_at": "2026-12-23T00:00:00Z", "games": {}}
    data.setdefault("schema_version", "1.0")
    data.setdefault("updated_at", "2026-12-23T00:00:00Z")
    if not isinstance(data.get("games"), dict):
        data["games"] = {}
    return data


def _load_player_reels(path: Path) -> dict[str, list[dict[str, Any]]]:
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8-sig")) or {}
    reels_raw = data.get("reels") if isinstance(data, dict) else None
    if not isinstance(reels_raw, dict):
        return {}
    result: dict[str, list[dict[str, Any]]] = {}
    for uid, items in reels_raw.items():
        if isinstance(items, list) and not is_coach_pitch_player(str(uid)):
            result[str(uid)] = [dict(it) for it in items if isinstance(it, dict)]
    return result


def _load_baserunning_compilations(path: Optional[Path | str]) -> dict[str, dict[str, Any]]:
    """讀取跑壘合輯母片公開對照表（clip_id -> {yt_id, start_s, duration_s, ...}）。"""
    if not path:
        return {}
    p = Path(path)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return {}
    clips_raw = data.get("clips") if isinstance(data, dict) else None
    if not isinstance(clips_raw, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for cid, entry in clips_raw.items():
        if not isinstance(entry, dict):
            continue
        yt_id = str(entry.get("yt_id") or "").strip()
        start_val = entry.get("start_s")
        if not yt_id or start_val is None:
            continue
        try:
            float(start_val)
        except (TypeError, ValueError):
            continue
        out[str(cid)] = dict(entry)
    return out


def _load_manifest_folder_map(index_path: Path) -> dict[str, str]:
    """讀取 manifest_index.json，建立 video_id -> parent_folder_name 映射。"""
    if not index_path.exists():
        return {}
    try:
        data = json.loads(index_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return {}
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, dict):
        return {}
    out: dict[str, str] = {}
    for meta in files.values():
        if not isinstance(meta, dict):
            continue
        vid = str(meta.get("video_id") or "").strip()
        folder = str(meta.get("parent_folder_name") or "").strip()
        if vid and folder:
            out[vid] = folder
    return out


def _probe_duration_safe(path: Path) -> tuple[Optional[float], int]:
    """優先以純 Python MP4 `moov/mvhd` 解析取得實測秒數，失敗時退回 `ffprobe`。"""
    try:
        size = path.stat().st_size
    except OSError:
        return None, 0
    fast_dur = read_mp4_duration_fast(path)
    if fast_dur is not None and fast_dur > 0:
        return round(fast_dur, 3), size
    try:
        fp = probe_media(path, timeout=30)
        if fp.duration_s > 0:
            return round(fp.duration_s, 3), size
    except Exception:
        pass
    return None, size


def _resolve_folder_segments(
    folder_dir: Optional[Path],
    match_id: str,
    durations_manifest_games: dict[str, Any],
    *,
    allow_probe: bool,
    refresh_durations: bool,
    max_probe_workers: int = 4,
) -> tuple[list[dict[str, Any]], Optional[float], str, bool]:
    """解析單場資料夾的分段順序、每段時長與 uploaded 總長。

    回傳 `(ordered_segments, uploaded_total_duration_s, timing_confidence, manifest_changed)`，
    其中每個 segment dict 含：`basename`, `rel_path`, `pa_ids`, `split_subpart`, `duration_s`, `size_bytes`, `cum_start_s`。
    """
    existing_entry = durations_manifest_games.get(match_id) or {}
    cached_segs: dict[str, dict[str, Any]] = dict(existing_entry.get("segments") or {})
    uploaded_total_dur: Optional[float] = existing_entry.get("uploaded_total_duration_s")
    manifest_changed = False

    ordered_names: list[str] = []
    seg_meta_by_name: dict[str, dict[str, Any]] = {}
    rel_prefix = "mp4_segments"

    if folder_dir is not None and folder_dir.is_dir():
        seg_dir = folder_dir / "mp4_segments"
        scan_dir = seg_dir if seg_dir.is_dir() else folder_dir
        rel_prefix = "mp4_segments" if seg_dir.is_dir() else ""

        sm_path = seg_dir / "segments_manifest.json"
        if not sm_path.exists():
            sm_path = folder_dir / "segments_manifest.json"
        cl_path = seg_dir / "concat_list.txt"
        if not cl_path.exists():
            cl_path = folder_dir / "concat_list.txt"

        sm_data: Optional[dict[str, Any]] = None
        if sm_path.exists():
            try:
                sm_data = json.loads(sm_path.read_text(encoding="utf-8-sig"))
            except (OSError, json.JSONDecodeError):
                sm_data = None
        concat_text: Optional[str] = None
        if sm_data is None and cl_path.exists():
            try:
                concat_text = cl_path.read_text(encoding="utf-8-sig")
            except OSError:
                concat_text = None

        available_files: dict[str, int] = {}
        for p in scan_dir.iterdir():
            if p.is_file() and p.suffix.lower() in (".mp4", ".mov", ".mkv", ".m4v"):
                if not p.name.startswith(".") and ".merging.tmp." not in p.name.lower():
                    available_files[p.name] = p.stat().st_size

        if available_files:
            try:
                ordered_names, _ = resolve_segment_order(
                    available_files,
                    segments_manifest_data=sm_data,
                    concat_list_text=concat_text,
                )
            except Exception:
                ordered_names = sorted(available_files.keys())

        if sm_data and isinstance(sm_data.get("segments"), list):
            for seg_item in sm_data["segments"]:
                if not isinstance(seg_item, dict):
                    continue
                fname = str(seg_item.get("filename") or "").strip()
                if not fname:
                    continue
                raw_pa_ids = seg_item.get("pa_ids") or []
                pa_ids = [_normalize_pa_id(pid) for pid in raw_pa_ids if str(pid).strip()]
                seg_meta_by_name[fname] = {
                    "pa_ids": pa_ids,
                    "split_subpart": bool(seg_item.get("split_subpart")),
                    "size_bytes": available_files.get(fname, 0),
                }

        for name in ordered_names:
            if name not in seg_meta_by_name:
                parsed_ids, is_split = _parse_pa_ids_from_filename(name)
                seg_meta_by_name[name] = {
                    "pa_ids": parsed_ids,
                    "split_subpart": is_split,
                    "size_bytes": available_files.get(name, 0),
                }

        # 增量探測缺漏或需更新的分段時長
        if allow_probe and ordered_names:
            to_probe: list[str] = []
            for name in ordered_names:
                c_item = cached_segs.get(name)
                cur_size = available_files.get(name, 0)
                if (
                    refresh_durations
                    or c_item is None
                    or c_item.get("duration_s") is None
                    or (cur_size > 0 and c_item.get("size_bytes") not in (None, cur_size))
                ):
                    to_probe.append(name)

            if to_probe:
                with concurrent.futures.ThreadPoolExecutor(max_workers=max_probe_workers) as pool:
                    fut_map = {
                        name: pool.submit(_probe_duration_safe, scan_dir / name)
                        for name in to_probe
                    }
                    for name, fut in fut_map.items():
                        dur, size_b = fut.result()
                        if dur is not None and dur > 0:
                            cached_segs[name] = {
                                "duration_s": round(float(dur), 3),
                                "size_bytes": int(size_b),
                            }
                            manifest_changed = True

        # 探測 uploaded/<folder>.mp4 總長以偵測漂移（分段有異動或與舊總長誤差 > 2.0s 時自動重探）
        up_dir = folder_dir / "uploaded"
        if allow_probe and up_dir.is_dir():
            up_mp4s = sorted(
                [p for p in up_dir.iterdir() if p.is_file() and is_main_highlight_video_filename(p.name)]
            )
            probed_seg_sum: Optional[float] = None
            if ordered_names and all(
                (cached_segs.get(name) or {}).get("duration_s") is not None
                and float((cached_segs.get(name) or {})["duration_s"]) > 0
                for name in ordered_names
            ):
                probed_seg_sum = sum(
                    float(cached_segs[name]["duration_s"]) for name in ordered_names
                )
            should_probe_uploaded = (
                refresh_durations
                or uploaded_total_dur is None
                or manifest_changed
                or (
                    probed_seg_sum is not None
                    and abs(probed_seg_sum - float(uploaded_total_dur)) > 2.0
                )
            )
            if up_mp4s and should_probe_uploaded:
                dur, _ = _probe_duration_safe(up_mp4s[0])
                if dur is not None and dur > 0:
                    new_up_dur = round(float(dur), 3)
                    if uploaded_total_dur != new_up_dur:
                        uploaded_total_dur = new_up_dur
                        manifest_changed = True
    else:
        # 離線模式（--offline-public-only）：完全依賴側車檔 cached_segs 順序與已存 pa_ids（缺漏才退回檔名解析）
        if cached_segs:
            ordered_names = sorted(cached_segs.keys())
            for name in ordered_names:
                c_meta = cached_segs[name] or {}
                if isinstance(c_meta.get("pa_ids"), list):
                    pa_ids = [_normalize_pa_id(pid) for pid in c_meta["pa_ids"] if str(pid).strip()]
                    is_split = bool(c_meta.get("split_subpart"))
                else:
                    pa_ids, is_split = _parse_pa_ids_from_filename(name)
                seg_meta_by_name[name] = {
                    "pa_ids": pa_ids,
                    "split_subpart": is_split,
                    "size_bytes": int(c_meta.get("size_bytes") or 0),
                }

    # 若側車檔同時含已排序清單（如 order），優先沿用之以與本機 100% 一致
    if not allow_probe and isinstance(existing_entry.get("segment_order"), list):
        order_list = [n for n in existing_entry["segment_order"] if n in cached_segs]
        if order_list:
            ordered_names = order_list

    # 組裝累計偏移與檢查精準度
    ordered_segments: list[dict[str, Any]] = []
    cum_s = 0.0
    all_have_dur = bool(ordered_names)
    for name in ordered_names:
        c_item = cached_segs.get(name) or {}
        dur = c_item.get("duration_s")
        if dur is None or float(dur) <= 0:
            all_have_dur = False
            dur_val = 0.0
        else:
            dur_val = float(dur)
        meta = seg_meta_by_name.get(name) or {"pa_ids": [], "split_subpart": False, "size_bytes": 0}
        rel_path = f"{rel_prefix}/{name}" if rel_prefix else name
        ordered_segments.append(
            {
                "basename": name,
                "rel_path": rel_path,
                "pa_ids": list(meta["pa_ids"]),
                "split_subpart": bool(meta["split_subpart"]),
                "duration_s": round(dur_val, 3),
                "size_bytes": int(meta["size_bytes"] or 0),
                "cum_start_s": round(cum_s, 3),
            }
        )
        cum_s += dur_val

    timing_confidence = "exact" if all_have_dur else "estimated"
    if all_have_dur and uploaded_total_dur is not None and abs(cum_s - uploaded_total_dur) > 2.0:
        timing_confidence = "estimated"

    # 若本機執行，將乾淨 basename -> {duration_s, size_bytes, pa_ids, [split_subpart]} 與順序寫回側車結構
    if allow_probe and ordered_names:
        clean_segs: dict[str, dict[str, Any]] = {}
        for name in ordered_names:
            if name in cached_segs and cached_segs[name].get("duration_s") is not None:
                smeta = seg_meta_by_name.get(name) or {}
                seg_entry: dict[str, Any] = {
                    "duration_s": round(float(cached_segs[name]["duration_s"]), 3),
                    "size_bytes": int(cached_segs[name].get("size_bytes") or 0),
                }
                if smeta.get("pa_ids"):
                    seg_entry["pa_ids"] = list(smeta["pa_ids"])
                if smeta.get("split_subpart"):
                    seg_entry["split_subpart"] = True
                clean_segs[name] = seg_entry
        new_entry: dict[str, Any] = {
            "timing_confidence": timing_confidence,
            "segment_order": ordered_names,
            "segments": clean_segs,
        }
        if uploaded_total_dur is not None:
            new_entry["uploaded_total_duration_s"] = round(float(uploaded_total_dur), 3)
        if durations_manifest_games.get(match_id) != new_entry:
            durations_manifest_games[match_id] = new_entry
            manifest_changed = True

    return ordered_segments, uploaded_total_dur, timing_confidence, manifest_changed


def _find_uploaded_rel_path(folder_dir: Optional[Path]) -> Optional[str]:
    if folder_dir is None or not folder_dir.is_dir():
        return None
    up_dir = folder_dir / "uploaded"
    if not up_dir.is_dir():
        return None
    for p in sorted(up_dir.iterdir()):
        if p.is_file() and is_main_highlight_video_filename(p.name):
            return f"uploaded/{p.name}"
    return None


_PUBLIC_KEEP_TAGS = frozenset({"clutch", "double_play", "caught_stealing"})

# 與事件碼中文完全等價之冗餘描述（公開索引省略 desc，交由前端 getClipEventLabel 呈現）
_REDUNDANT_DESC_BY_EV: dict[str, frozenset[str]] = {
    "1B": frozenset({"一壘安打"}),
    "2B": frozenset({"二壘安打"}),
    "3B": frozenset({"三壘安打"}),
    "HR": frozenset({"全壘打"}),
    "BB": frozenset({"四壞保送", "四壞球保送", "保送"}),
    "HBP": frozenset({"觸身球"}),
    "SO": frozenset({"三振"}),
    "SF": frozenset({"犧牲打", "高飛犧牲打"}),
    "FC": frozenset({"野手選擇"}),
    "E": frozenset({"失誤上壘", "失誤"}),
    "OUT": frozenset({"出局", "滾地出局", "飛球出局"}),
    "K_PITCH": frozenset({"三振", "不死三振", "奪三振"}),
    "BB_PITCH": frozenset({"四壞保送", "四壞球保送", "保送"}),
    "HBP_PITCH": frozenset({"觸身球"}),
    "OUT_PITCH": frozenset({"出局", "滾地出局", "飛球出局"}),
    "HIT_PITCH": frozenset({"被安打", "一壘安打"}),
    "ERR_PITCH": frozenset({"失誤上壘", "失誤"}),
    "PITCH": frozenset({"投球"}),
    "WEB_GEM": frozenset({"美技守備", "雙殺"}),
    "PUTOUT": frozenset({"刺殺", "封殺", "觸殺"}),
    "CATCH": frozenset({"接殺", "飛球接殺"}),
    "ERR_FIELD": frozenset({"守備失誤", "失誤"}),
    "FIELD": frozenset({"守備處理", "守備"}),
    "SB": frozenset({"盜壘成功", "盜壘"}),
    "CS": frozenset({"盜壘失敗"}),
    "PO_OUT": frozenset({"牽制出局"}),
    "EARLY_LEAVE": frozenset({"提早離壘", "提早離壘出局"}),
    "BR_OUT": frozenset({"壘間出局"}),
    "WP_PB": frozenset({"暴投進壘", "捕逸進壘", "暴投／捕逸進壘"}),
    "ERR_ADV": frozenset({"失誤進壘"}),
    "BR_OTHER": frozenset({"跑壘事件"}),
}

_BR_ONBASE_KEYWORDS: tuple[str, ...] = (
    "上壘",
    "安打",
    "保送",
    "四壞",
    "觸身",
    "失誤",
    "野手選擇",
    "不死三振",
)


def _parse_inn_sort_key(inn_label: str) -> tuple[int, int]:
    """將 '3上' / '3下' 解析為可排序元組 (inning, 0|1)。"""
    m = re.match(r"^(\d+)\s*([上下])$", (inn_label or "").strip())
    if not m:
        return (999, 9)
    return (int(m.group(1)), 0 if m.group(2) == "上" else 1)

_PITCHER_FIELDING_KEYWORDS = (
    "投手接到",
    "投手接殺",
    "投手接球",
    "投手傳",
    "投手失誤",
    "投手方向",
    "投手前",
    "投手觸殺",
    "投手刺殺",
)


def _slim_public_desc(ev_type: str, desc_short: str) -> str:
    """若簡述與事件碼中文完全等價則回傳空字串（零損失瘦身）。"""
    cleaned = (desc_short or "").strip()
    if not cleaned or cleaned == ev_type:
        return ""
    if cleaned in _REDUNDANT_DESC_BY_EV.get(ev_type, frozenset()):
        return ""
    return cleaned


def _parse_involved_positions(raw: Any) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return [str(x).strip() for x in parsed if str(x).strip()]
        except json.JSONDecodeError:
            return []
    return []


def _reconcile_shifted_segment_pa_map(
    ordered_segs: list[dict[str, Any]],
    manifest_clips: list[dict[str, Any]],
    *,
    match_id: Any = "",
    tol_single: float = 0.6,
    tol_multi: float = 1.0,
) -> tuple[dict[str, list[dict[str, Any]]], bool]:
    """當舊切片較新版 Manifest 多出 1~3 個單 PA 且時長大面積錯位時，透過 DP 略過多餘切片重對齊。

    回傳 `(segs_by_pa_id, reconciled)`；對 `ordered_segs` 與其中 dict 嚴格維持不可變，
    重映射時一律建立淺拷貝並覆寫 `pa_ids`，同時保留原始 `cum_start_s`。
    """
    direct_map: dict[str, list[dict[str, Any]]] = {}
    for s in ordered_segs:
        for pid in s.get("pa_ids") or []:
            direct_map.setdefault(pid, []).append(s)

    # 前置條件 1：切片與 manifest 數量足夠
    if not ordered_segs or not manifest_clips or len(manifest_clips) < 5:
        return direct_map, False

    # 前置條件 2：所有切片皆有非空 pa_ids，且無跨段重複（排除 split_subpart 如 PA03a/b）
    seen_seg_pids: set[str] = set()
    total_seg_pas = 0
    for s in ordered_segs:
        pids = s.get("pa_ids") or []
        if not pids:
            return direct_map, False
        for pid in pids:
            if pid in seen_seg_pids:
                return direct_map, False
            seen_seg_pids.add(pid)
        total_seg_pas += len(pids)

    # 前置條件 3：每筆 manifest clip 皆具正規化 pa_id 與有效時長 (> 0)
    man_pa_ids: list[str] = []
    man_durs: list[float] = []
    man_dur_by_pa: dict[str, float] = {}
    for rc in manifest_clips:
        pid_n = _normalize_pa_id(rc.get("pa_id"), rc.get("pa_index"))
        cs = rc.get("clip_start_sec")
        ce = rc.get("clip_end_sec")
        if not pid_n or cs is None or ce is None:
            return direct_map, False
        try:
            dur = float(ce) - float(cs)
        except (TypeError, ValueError):
            return direct_map, False
        if dur <= 0:
            return direct_map, False
        man_pa_ids.append(pid_n)
        man_durs.append(dur)
        man_dur_by_pa[pid_n] = dur

    # 前置條件 4：切片總 PA 槽數比 manifest 多出 1~3 個
    m_len = len(man_pa_ids)
    delta = total_seg_pas - m_len
    if not (1 <= delta <= 3):
        return direct_map, False

    # 前置條件 5：直接映射下失配段數 >= 3 才啟動 DP 校正
    direct_mismatches = 0
    for s in ordered_segs:
        pids = s.get("pa_ids") or []
        if not all(p in man_dur_by_pa for p in pids):
            direct_mismatches += 1
            continue
        exp_d = sum(man_dur_by_pa[p] for p in pids)
        seg_d = float(s.get("duration_s") or 0.0)
        tol = tol_multi if len(pids) > 1 else tol_single
        if abs(seg_d - exp_d) > tol:
            direct_mismatches += 1
    if direct_mismatches < 3:
        return direct_map, False

    # DP 最佳子序列對齊：同分時優先略過最早索引的單 PA 切片
    s_len = len(ordered_segs)
    prefix_pas = [0] * (s_len + 1)
    for i, s in enumerate(ordered_segs):
        prefix_pas[i + 1] = prefix_pas[i] + len(s["pa_ids"])

    dp: list[dict[int, tuple[float, tuple[int, ...]]]] = [{} for _ in range(s_len + 1)]
    dp[0][0] = (0.0, ())

    for i in range(s_len):
        sg = ordered_segs[i]
        k = len(sg["pa_ids"])
        seg_d = float(sg.get("duration_s") or 0.0)
        tol = tol_multi if k > 1 else tol_single
        for sk, (cur_err, skipped) in dp[i].items():
            m_idx = prefix_pas[i] - sk
            # 轉移 1：匹配當前切片（涵蓋單 PA 或多 PA 合併段）
            if m_idx + k <= m_len:
                exp_d = sum(man_durs[m_idx : m_idx + k])
                err = abs(seg_d - exp_d)
                if err <= tol:
                    cand = (round(cur_err + err, 6), skipped)
                    if sk not in dp[i + 1] or cand < dp[i + 1][sk]:
                        dp[i + 1][sk] = cand
            # 轉移 2：略過多餘單 PA 切片（保留後續 cum_start_s）
            if sk < delta and k == 1:
                cand_skip = (round(cur_err, 6), skipped + (i,))
                if (sk + 1) not in dp[i + 1] or cand_skip < dp[i + 1][sk + 1]:
                    dp[i + 1][sk + 1] = cand_skip

    if delta not in dp[s_len]:
        print(
            f"  [SEGMENT_PA_MISMATCH_WARN] match_id={match_id} 切片 PA={total_seg_pas} "
            f"vs manifest={m_len} (直接失配 {direct_mismatches} 段)，DP 無法收斂重對齊",
            flush=True,
        )
        return direct_map, False

    total_err, skipped_tuple = dp[s_len][delta]
    skipped_set = set(skipped_tuple)
    skipped_names = [
        ordered_segs[idx].get("basename") or str(ordered_segs[idx].get("pa_ids"))
        for idx in skipped_tuple
    ]

    remapped: dict[str, list[dict[str, Any]]] = {}
    m_cursor = 0
    for i, sg in enumerate(ordered_segs):
        if i in skipped_set:
            continue
        k = len(sg["pa_ids"])
        new_pids = man_pa_ids[m_cursor : m_cursor + k]
        m_cursor += k
        sg_copy = dict(sg)
        sg_copy["pa_ids"] = new_pids
        for pid in new_pids:
            remapped.setdefault(pid, []).append(sg_copy)

    print(
        f"  [SEGMENT_SHIFT_RECONCILED] match_id={match_id} 略過 {len(skipped_tuple)} 支多餘切片 "
        f"{skipped_names}（原失配 {direct_mismatches} 段，重對齊總誤差 {total_err:.3f}s）",
        flush=True,
    )
    return remapped, True


def _resolve_clip_timing_and_segment(
    *,
    pa_id_norm: str,
    folder_name: Optional[str],
    video_source: str,
    timing_conf: str,
    raw_start_s: Optional[float],
    raw_end_s: Optional[float],
    segs_by_pa_id: dict[str, list[dict[str, Any]]],
    all_manifest_pa_durs: dict[str, float],
    whole_game_rel: Optional[str],
    whole_game_cum_map: dict[str, tuple[float, float]],
) -> tuple[Optional[float], Optional[float], int, float, str, Optional[SegmentRef]]:
    """共用 4 種切片型態定位與精華/公開秒數計算（供 batting / pitching / defense 一致使用）。"""
    hl_t: Optional[float] = None
    hl_d: Optional[float] = None
    seg_ref: Optional[SegmentRef] = None
    clip_conf = timing_conf

    matched_segs = segs_by_pa_id.get(pa_id_norm, [])
    if matched_segs and folder_name:
        if len(matched_segs) == 1 and len(matched_segs[0]["pa_ids"]) == 1:
            # 型態 1：single_file
            sg = matched_segs[0]
            hl_t = float(sg["cum_start_s"])
            hl_d = (
                float(sg["duration_s"])
                if sg["duration_s"] > 0
                else (
                    max(1.0, (raw_end_s - raw_start_s))
                    if (raw_start_s is not None and raw_end_s is not None)
                    else 0.0
                )
            )
            seg_ref = SegmentRef(
                kind="single_file",
                folder_name=folder_name,
                rel_paths=[sg["rel_path"]],
                file_size_bytes=sg["size_bytes"] or None,
            )
        elif len(matched_segs) > 1 and all(len(sg["pa_ids"]) == 1 for sg in matched_segs):
            # 型態 2：split_subparts (PA03a + PA03b)
            hl_t = float(matched_segs[0]["cum_start_s"])
            hl_d = sum(float(sg["duration_s"]) for sg in matched_segs)
            total_sz = sum(int(sg["size_bytes"] or 0) for sg in matched_segs)
            seg_ref = SegmentRef(
                kind="split_subparts",
                folder_name=folder_name,
                rel_paths=[sg["rel_path"] for sg in matched_segs],
                file_size_bytes=total_sz or None,
            )
        else:
            # 型態 3：multi_pa_slice (PA01-PA03)
            sg = matched_segs[0]
            group_pa_ids = sg["pa_ids"]
            est_weights = [max(1.0, all_manifest_pa_durs.get(p, 12.0)) for p in group_pa_ids]
            weight_sum = sum(est_weights) or 1.0
            sg_dur = float(sg["duration_s"]) if sg["duration_s"] > 0 else weight_sum
            idx_in_grp = group_pa_ids.index(pa_id_norm)
            offset_ratio = sum(est_weights[:idx_in_grp]) / weight_sum
            len_ratio = est_weights[idx_in_grp] / weight_sum
            local_start = round(sg_dur * offset_ratio, 3)
            local_end = round(sg_dur * (offset_ratio + len_ratio), 3)
            hl_t = float(sg["cum_start_s"]) + local_start
            hl_d = max(1.0, local_end - local_start)
            clip_conf = "estimated"
            seg_ref = SegmentRef(
                kind="multi_pa_slice",
                folder_name=folder_name,
                rel_paths=[sg["rel_path"]],
                slice_start_s=local_start,
                slice_end_s=local_end,
                file_size_bytes=sg["size_bytes"] or None,
            )
    elif folder_name and whole_game_rel and pa_id_norm in whole_game_cum_map:
        # 型態 4：whole_game_slice (無 PA 檔名，退回 uploaded/<folder>.mp4)
        wg_start, wg_dur = whole_game_cum_map[pa_id_norm]
        hl_t = round(wg_start, 3)
        hl_d = round(max(1.0, wg_dur), 3)
        clip_conf = "estimated"
        seg_ref = SegmentRef(
            kind="whole_game_slice",
            folder_name=folder_name,
            rel_paths=[whole_game_rel],
            slice_start_s=hl_t,
            slice_end_s=round(hl_t + hl_d, 3),
        )
    else:
        clip_conf = "estimated"
        if raw_start_s is not None and raw_end_s is not None:
            hl_d = round(max(1.0, raw_end_s - raw_start_s), 1)

    pub_t = (
        int(round(hl_t))
        if (video_source == "highlight" and hl_t is not None)
        else (int(round(raw_start_s)) if raw_start_s is not None else 0)
    )
    pub_d = (
        round(hl_d, 1)
        if hl_d is not None
        else (
            round(max(1.0, (raw_end_s - raw_start_s)), 1)
            if (raw_start_s is not None and raw_end_s is not None)
            else 0.0
        )
    )
    return hl_t, hl_d, pub_t, pub_d, clip_conf, seg_ref


def _resolve_fielding_half_attributions(
    lineup_rows: list[dict[str, Any]],
    match_halves: dict[tuple[int, str], list[dict[str, Any]]],
    fielding_side: str,
) -> dict[tuple[int, str, int], dict[str, Any]]:
    """追蹤單場海盜守備半局之投手歸戶與野手守備參與（對齊 src/match_events.py 規則）。

    回傳映射：`(inning, half_side, event_index) -> {"pitcher_uid": ..., "pitcher_name": ..., "fielders": [...]}`，
    其中 `fielders` 各項為 `(player_uid, masked_name, position, event_text)`。
    """
    active_pos_by_uid: dict[str, str] = {}
    uid_to_masked_name: dict[str, str] = {}
    pos_uncertain_uids: set[str] = set()
    current_pitcher_uid: Optional[str] = None

    for lr in lineup_rows:
        p_uid = str(lr.get("player_uid") or "").strip()
        p_name = str(lr.get("masked_name") or "").strip()
        p_pos = str(lr.get("position") or "").strip()
        p_order = str(lr.get("batting_order") or "").strip()
        if not p_uid or is_coach_pitch_player(p_uid, p_name):
            continue
        if p_name:
            uid_to_masked_name[p_uid] = p_name
        if p_pos:
            active_pos_by_uid[p_uid] = p_pos
        if (p_pos == "投" or p_order == "投手") and current_pitcher_uid is None:
            current_pitcher_uid = p_uid

    def _collect_fielders(ev_text: str, involved: list[str]) -> list[tuple[str, str, str, str]]:
        if not involved:
            return []
        found: list[tuple[str, str, str, str]] = []
        for f_uid, f_pos in active_pos_by_uid.items():
            if not f_pos or f_uid in pos_uncertain_uids or f_pos not in involved:
                continue
            if is_coach_pitch_player(f_uid, uid_to_masked_name.get(f_uid, "")):
                continue
            if f_pos == "投" and not any(kw in ev_text for kw in _PITCHER_FIELDING_KEYWORDS):
                continue
            found.append((f_uid, uid_to_masked_name.get(f_uid, f_uid), f_pos, ev_text))
        return found

    attributions: dict[tuple[int, str, int], dict[str, Any]] = {}
    target_halves = sorted(
        (hk for hk in match_halves.keys() if hk[1] == fielding_side),
        key=lambda x: x[0],
    )
    for hk in target_halves:
        events = match_halves[hk]
        for idx, ev in enumerate(events):
            etype = str(ev.get("event_type") or "")
            if etype == "pitch_change":
                p_uid_raw = str(ev.get("pitcher_uid") or "").strip()
                p_name_raw = str(ev.get("pitcher_name") or "").strip()
                if not p_uid_raw or is_coach_pitch_player(p_uid_raw, p_name_raw):
                    # 換成教練拋打或無法歸戶之投手，不得誤記至前任投手
                    current_pitcher_uid = None
                    continue
                if current_pitcher_uid and current_pitcher_uid != p_uid_raw:
                    if active_pos_by_uid.get(current_pitcher_uid) == "投":
                        pos_uncertain_uids.add(current_pitcher_uid)
                current_pitcher_uid = p_uid_raw
                active_pos_by_uid[p_uid_raw] = "投"
                pos_uncertain_uids.discard(p_uid_raw)
                if p_name_raw:
                    uid_to_masked_name[p_uid_raw] = p_name_raw
                continue

            if etype != "pa":
                continue

            ev_idx = int(ev["event_index"])
            ev_text = str(ev.get("event_text") or "")
            involved = _parse_involved_positions(ev.get("involved_positions"))
            fielders = _collect_fielders(ev_text, involved)
            seen_f_uids = {(item[0], item[2]) for item in fielders}

            # 附掛緊接於此 PA 之後的 runner 出局守備（如本壘觸殺），遇下一 PA 或換投停止
            for nxt in events[idx + 1 :]:
                nxt_type = str(nxt.get("event_type") or "")
                if nxt_type in ("pa", "pitch_change"):
                    break
                if nxt_type != "runner":
                    continue
                if int(nxt.get("outs_delta") or 0) <= 0:
                    continue
                nxt_inv = _parse_involved_positions(nxt.get("involved_positions"))
                if not nxt_inv:
                    continue
                nxt_text = str(nxt.get("event_text") or "")
                for item in _collect_fielders(nxt_text, nxt_inv):
                    if (item[0], item[2]) not in seen_f_uids:
                        fielders.append(item)
                        seen_f_uids.add((item[0], item[2]))

            p_uid_valid = (
                current_pitcher_uid
                if (
                    current_pitcher_uid
                    and not is_coach_pitch_player(
                        current_pitcher_uid,
                        uid_to_masked_name.get(current_pitcher_uid, ""),
                    )
                )
                else None
            )
            attributions[(hk[0], hk[1], ev_idx)] = {
                "pitcher_uid": p_uid_valid,
                "pitcher_name": uid_to_masked_name.get(p_uid_valid, "") if p_uid_valid else "",
                "fielders": fielders,
            }

    return attributions


def _compute_public_size_gzip(path: Path) -> tuple[float, float]:
    import gzip

    raw = path.read_bytes()
    gz = gzip.compress(raw, compresslevel=6)
    return len(raw) / 1024.0, len(gz) / 1024.0


def build_season_shards(
    public_doc: dict[str, Any],
) -> tuple[dict[str, Any], dict[int, dict[str, Any]]]:
    """將完整 `highlights_index.json` 依球季切分為輕量 `highlights_meta.json` 與各季分片。"""
    generated_at = str(public_doc.get("generated_at") or "")
    games: dict[str, dict[str, Any]] = public_doc.get("games") or {}
    players: dict[str, dict[str, Any]] = public_doc.get("players") or {}

    seasons_set: set[int] = set()
    games_by_season: dict[int, dict[str, dict[str, Any]]] = {}
    game_season_map: dict[str, int] = {}

    for mid_str, gmeta in games.items():
        season = int(gmeta["season"])
        seasons_set.add(season)
        game_season_map[mid_str] = season
        games_by_season.setdefault(season, {})[mid_str] = dict(gmeta)

    players_by_season: dict[int, dict[str, dict[str, Any]]] = {s: {} for s in seasons_set}
    meta_players: dict[str, dict[str, Any]] = {}
    dedup_by_game: dict[str, dict[str, tuple[int, str]]] = {}

    for uid, p_obj in players.items():
        p_name = str(p_obj.get("name") or uid)
        p_jersey = str(p_obj.get("jersey") or "")
        p_reels = list(p_obj.get("reels") or [])
        p_highlights = list(p_obj.get("highlights") or [])

        counts = {"total": 0, "batting": 0, "pitching": 0, "defense": 0, "baserunning": 0}
        p_seasons: set[int] = set()
        hl_by_season: dict[int, list[dict[str, Any]]] = {}

        for h in p_highlights:
            mid_str = str(h.get("g") or "")
            season = game_season_map.get(mid_str)
            if season is None:
                continue
            p_seasons.add(season)
            hl_by_season.setdefault(season, []).append(h)

            role = str(h.get("role") or "batting")
            if role == "pitching":
                counts["pitching"] += 1
            elif role == "defense":
                counts["defense"] += 1
            elif role == "baserunning":
                counts["baserunning"] += 1
            else:
                counts["batting"] += 1
            counts["total"] += 1

            # 與前端 getGameClipCount() 一致之同 (pa || clip_id) 去重規則
            clip_id = str(h.get("clip_id") or "")
            dedup_key = str(h.get("pa") or clip_id)
            prio = _ROLE_DEDUP_PRIORITY.get(role, 9)
            gmap = dedup_by_game.setdefault(mid_str, {})
            prev = gmap.get(dedup_key)
            if prev is None or (prio, clip_id) < prev:
                gmap[dedup_key] = (prio, clip_id)

        for season, s_highlights in hl_by_season.items():
            s_reels = [
                r
                for r in p_reels
                if isinstance(r, dict) and r.get("season") is not None and int(r["season"]) == season
            ]
            players_by_season.setdefault(season, {})[uid] = {
                "name": p_name,
                "jersey": p_jersey,
                "reels": s_reels,
                "highlights": s_highlights,
            }

        meta_players[uid] = {
            "name": p_name,
            "jersey": p_jersey,
            "seasons": sorted(p_seasons, reverse=True),
            "counts": counts,
            "reels": p_reels,
        }

    meta_games: dict[str, dict[str, Any]] = {}
    for mid_str, gmeta in games.items():
        entry = dict(gmeta)
        entry["clip_count"] = len(dedup_by_game.get(mid_str, {}))
        meta_games[mid_str] = entry

    ordered_seasons = sorted(seasons_set, reverse=True)
    shards_meta: dict[str, dict[str, Any]] = {}
    shards_by_season: dict[int, dict[str, Any]] = {}

    for season in ordered_seasons:
        s_games = dict(sorted(games_by_season.get(season, {}).items()))
        s_players = dict(sorted(players_by_season.get(season, {}).items()))
        clips_count = sum(len(p["highlights"]) for p in s_players.values())
        shards_meta[str(season)] = {
            "file": f"highlights_{season}.json",
            "games_count": len(s_games),
            "clips_count": clips_count,
        }
        shards_by_season[season] = {
            "schema_version": "3.3-shard",
            "season": season,
            "generated_at": generated_at,
            "games": s_games,
            "players": s_players,
        }

    meta_doc = {
        "schema_version": "3.3-sharded",
        "generated_at": generated_at,
        "seasons": ordered_seasons,
        "shards": shards_meta,
        "games": dict(sorted(meta_games.items())),
        "players": dict(sorted(meta_players.items())),
    }
    return meta_doc, shards_by_season


def build_highlights_index(
    *,
    db_path: Path = DEFAULT_DB_PATH,
    manifests_dir: Path = DEFAULT_MANIFEST_CACHE_DIR,
    roster_path: Path = DEFAULT_PUBLIC_ROSTER_PATH,
    local_roster_path: Optional[Path] = DEFAULT_LOCAL_ROSTER_PATH,
    player_reels_path: Path = DEFAULT_PLAYER_REELS_PATH,
    durations_manifest_path: Path = DEFAULT_DURATIONS_MANIFEST_PATH,
    highlights_cache_path: Path = DEFAULT_HIGHLIGHTS_CACHE_PATH,
    public_output_path: Path = DEFAULT_PUBLIC_OUTPUT_PATH,
    private_output_path: Path = DEFAULT_PRIVATE_OUTPUT_PATH,
    unmatched_csv_path: Path = DEFAULT_UNMATCHED_CSV_PATH,
    player_clips_json_path: Path = DEFAULT_PLAYER_CLIPS_JSON_PATH,
    baserunning_compilations_path: Optional[Path | str] = DEFAULT_BASERUNNING_COMPILATIONS_PATH,
    storage_mode: str = "auto",
    local_root: Path = DEFAULT_LOCAL_HIGHLIGHTS_ROOT,
    raw_videos_root: Optional[Path] = None,
    offline_public_only: bool = False,
    refresh_durations: bool = False,
    probe_workers: int = 16,
    shard_mode: str = "auto",
) -> dict[str, Any]:
    """建置雙索引與時長側車檔，回傳核心可觀測指標摘要 dict。"""
    allow_probe = (not offline_public_only) and storage_mode in ("auto", "local") and local_root.is_dir()

    roster = RosterRegistry.load(roster_path)
    player_reels = _load_player_reels(player_reels_path)
    baserunning_comp_map = _load_baserunning_compilations(baserunning_compilations_path)
    durations_doc = _load_durations_manifest(durations_manifest_path)
    durations_games: dict[str, Any] = durations_doc["games"]
    hv_cache = load_highlights_cache(highlights_cache_path).get("videos") or {}
    manifest_folder_map = _load_manifest_folder_map(manifests_dir / "manifest_index.json")
    manifests_by_vid = load_manifest_cache_by_video_id(manifests_dir)

    # 掃描本機原片目錄（若指定 --raw-videos-dir），供獨立跑壘切片建立 raw_video_slice
    raw_video_files_by_id: dict[str, tuple[str, int]] = {}
    if raw_videos_root is not None and raw_videos_root.is_dir() and not offline_public_only:
        for p in sorted(raw_videos_root.iterdir()):
            if not (p.is_file() and p.suffix.lower() in (".mp4", ".mov", ".mkv", ".m4v")):
                continue
            if p.name.startswith("."):
                continue
            fsize = p.stat().st_size
            if fsize <= 0:
                continue
            raw_video_files_by_id[p.stem] = (p.name, fsize)
            for m_vid in re.findall(r"[A-Za-z0-9_-]{11}", p.stem):
                raw_video_files_by_id.setdefault(m_vid, (p.name, fsize))

    # 掃描本機資料夾名稱以支援後備比對
    local_folders: dict[str, Path] = {}
    if local_root.is_dir() and not offline_public_only:
        for d in local_root.iterdir():
            if d.is_dir() and d.name not in ("uploaded", "tmp"):
                local_folders[d.name] = d

    conn = _open_readonly_db(db_path)
    try:
        matches_rows = conn.execute(
            """
            SELECT m.id AS match_id, m.team_id, m.league_id, m.match_date_iso,
                   m.away_team, m.home_team, t.team_name,
                   l.league_title, l.year, l.season, l.age_group
            FROM matches m
            JOIN teams t ON m.team_id = t.team_id
            JOIN leagues l ON m.league_id = l.league_id
            ORDER BY m.match_date_iso ASC, m.id ASC;
            """
        ).fetchall()

        hl_rows = conn.execute(
            """
            SELECT mh.match_id, mh.video_id, mh.sort_order, hv.drive_file_name
            FROM match_highlights mh
            JOIN highlight_videos hv ON mh.video_id = hv.video_id
            ORDER BY mh.match_id ASC, mh.sort_order ASC, mh.video_id ASC;
            """
        ).fetchall()

        mv_rows = conn.execute(
            """
            SELECT match_id, video_id, sort_order
            FROM match_videos
            ORDER BY match_id ASC, sort_order ASC, video_id ASC;
            """
        ).fetchall()

        # 動態探測可用表與欄位（相容真實完整 DB 與精簡測試夾具）
        table_names = {
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table';"
            ).fetchall()
        }
        ev_cols = {
            str(r[1])
            for r in conn.execute("PRAGMA table_info(match_events);").fetchall()
        }
        select_pitcher_uid = "pitcher_uid" if "pitcher_uid" in ev_cols else "NULL AS pitcher_uid"
        select_pitcher_name = "pitcher_name" if "pitcher_name" in ev_cols else "NULL AS pitcher_name"
        select_outs_delta = "outs_delta" if "outs_delta" in ev_cols else "0 AS outs_delta"
        select_inv_pos = (
            "involved_positions"
            if "involved_positions" in ev_cols
            else "NULL AS involved_positions"
        )

        ev_rows = conn.execute(
            f"""
            SELECT match_id, inning, half_side, event_index, event_type,
                   batter_uid, batter_name,
                   {select_pitcher_uid}, {select_pitcher_name},
                   {select_outs_delta}, {select_inv_pos}, event_text
            FROM match_events
            WHERE event_type IN ('pa', 'pitch_change', 'runner', 'sub')
            ORDER BY match_id ASC, inning ASC,
                     CASE WHEN half_side = 'TOP' THEN 0 ELSE 1 END ASC,
                     event_index ASC;
            """
        ).fetchall()

        lineup_rows_all: list[sqlite3.Row] = []
        if "match_lineups" in table_names:
            lineup_rows_all = conn.execute(
                """
                SELECT match_id, player_uid, masked_name, batting_order, position
                FROM match_lineups
                WHERE player_uid IS NOT NULL
                ORDER BY match_id ASC, id ASC;
                """
            ).fetchall()

        team_roster_by_name: dict[int, dict[str, list[str]]] = {}
        global_unique_by_name: dict[str, str] = {}
        if "team_rosters" in table_names and "players" in table_names:
            for tr in conn.execute(
                """
                SELECT tr.team_id, p.player_uid, p.masked_name
                FROM team_rosters tr
                JOIN players p ON tr.player_uid = p.player_uid
                ORDER BY tr.team_id ASC, p.player_uid ASC;
                """
            ).fetchall():
                t_id = int(tr["team_id"])
                p_uid = str(tr["player_uid"])
                m_name = str(tr["masked_name"]).strip()
                if is_coach_pitch_player(p_uid, m_name):
                    continue
                team_roster_by_name.setdefault(t_id, {}).setdefault(m_name, []).append(p_uid)

            for gr in conn.execute(
                """
                SELECT masked_name, MIN(player_uid) AS player_uid, COUNT(*) AS cnt
                FROM players
                WHERE player_uid != 'coach_pitch_888'
                GROUP BY masked_name
                HAVING cnt = 1;
                """
            ).fetchall():
                p_uid = str(gr["player_uid"])
                m_name = str(gr["masked_name"]).strip()
                if not is_coach_pitch_player(p_uid, m_name):
                    global_unique_by_name[m_name] = p_uid
        else:
            name_to_uids_fb: dict[str, set[str]] = {}
            for uid_fb, info_fb in roster.players.items():
                mn_fb = str(info_fb.masked_name or "").strip()
                if mn_fb and not is_coach_pitch_player(uid_fb, mn_fb):
                    name_to_uids_fb.setdefault(mn_fb, set()).add(uid_fb)
            for mn_fb, uid_set in name_to_uids_fb.items():
                if len(uid_set) == 1:
                    global_unique_by_name[mn_fb] = next(iter(uid_set))
    finally:
        conn.close()

    hl_by_match: dict[int, list[dict[str, Any]]] = {}
    for r in hl_rows:
        hl_by_match.setdefault(int(r["match_id"]), []).append(dict(r))

    mv_by_match: dict[int, list[dict[str, Any]]] = {}
    for r in mv_rows:
        mv_by_match.setdefault(int(r["match_id"]), []).append(dict(r))

    evs_by_match_half: dict[int, dict[tuple[int, str], list[dict[str, Any]]]] = {}
    for r in ev_rows:
        mid = int(r["match_id"])
        hk = (int(r["inning"]), str(r["half_side"]).upper())
        evs_by_match_half.setdefault(mid, {}).setdefault(hk, []).append(dict(r))

    lineups_by_match: dict[int, list[dict[str, Any]]] = {}
    for r in lineup_rows_all:
        lineups_by_match.setdefault(int(r["match_id"]), []).append(dict(r))

    public_games: dict[str, dict[str, Any]] = {}
    public_players: dict[str, dict[str, Any]] = {}
    private_clips: dict[str, dict[str, Any]] = {}
    unmatched_rows: list[dict[str, Any]] = []
    clips_batting_count = 0
    clips_pitching_count = 0
    clips_defense_count = 0
    clips_baserunning_count = 0

    games_highlight_exact = 0
    games_raw_fallback = 0
    duration_drift_warnings = 0
    segment_shift_reconciled = 0
    manifest_any_changed = False
    folder_probe_cache: dict[str, tuple[list[dict[str, Any]], Optional[float], str]] = {}
    unsaved_changes = False
    total_candidates = sum(
        1
        for mr in matches_rows
        if hl_by_match.get(int(mr["match_id"]))
        or any(str(m["video_id"]) in manifests_by_vid for m in mv_by_match.get(int(mr["match_id"]), []))
    )
    processed_idx = 0

    def _ensure_public_player(uid: str, fallback_masked: str) -> dict[str, Any]:
        if uid not in public_players:
            public_players[uid] = {
                "name": roster.get_display_name(uid, "masked") if uid in roster.players else fallback_masked,
                "jersey": roster.get_jersey(uid),
                "reels": player_reels.get(uid, []),
                "highlights": [],
            }
        return public_players[uid]

    def _resolve_folder_name_for_match(
        hl_list: list[dict[str, Any]],
        mv_list: list[dict[str, Any]],
    ) -> Optional[str]:
        for h in hl_list:
            vid = str(h["video_id"])
            cached_hv = hv_cache.get(vid) or {}
            pf = str(cached_hv.get("parent_folder_name") or "").strip()
            if pf:
                return pf
            dfn = str(h.get("drive_file_name") or "").strip()
            if dfn:
                return Path(dfn).stem
        for m in mv_list:
            vid = str(m["video_id"])
            pf = manifest_folder_map.get(vid)
            if pf:
                return pf
        return None

    for mr in matches_rows:
        mid = int(mr["match_id"])
        mid_str = str(mid)
        hl_list = hl_by_match.get(mid, [])
        mv_list = mv_by_match.get(mid, [])
        matched_mvs = [m for m in mv_list if str(m["video_id"]) in manifests_by_vid]

        if not hl_list and not matched_mvs:
            continue

        _side, opponent = resolve_pirate_side(
            str(mr["team_name"]), str(mr["away_team"]), str(mr["home_team"])
        )
        opponent_str = opponent or str(mr["away_team"] if mr["home_team"] == mr["team_name"] else mr["home_team"])
        folder_name = _resolve_folder_name_for_match(hl_list, mv_list)
        folder_dir: Optional[Path] = None
        if folder_name and folder_name in local_folders:
            folder_dir = local_folders[folder_name]
        elif local_folders and mv_list:
            # 以原直播 video_id 關鍵字模糊匹配資料夾名
            for m in mv_list:
                vid = str(m["video_id"])
                for fn, fpath in local_folders.items():
                    if vid in fn:
                        folder_name = fn
                        folder_dir = fpath
                        break
                if folder_dir is not None:
                    break

        processed_idx += 1
        cache_key = folder_dir.name if (allow_probe and folder_dir is not None) else None
        if cache_key and cache_key in folder_probe_cache:
            ordered_segs, uploaded_dur, timing_conf = folder_probe_cache[cache_key]
            # 複用同資料夾探測結果並同步寫入本 match_id 的側車紀錄（海盜內戰共用精華）
            clean_segs_dup: dict[str, dict[str, Any]] = {}
            for s in ordered_segs:
                if float(s["duration_s"]) > 0:
                    se: dict[str, Any] = {
                        "duration_s": round(float(s["duration_s"]), 3),
                        "size_bytes": int(s.get("size_bytes") or 0),
                    }
                    if s.get("pa_ids"):
                        se["pa_ids"] = list(s["pa_ids"])
                    if s.get("split_subpart"):
                        se["split_subpart"] = True
                    clean_segs_dup[s["basename"]] = se
            dup_entry: dict[str, Any] = {
                "timing_confidence": timing_conf,
                "segment_order": [s["basename"] for s in ordered_segs],
                "segments": clean_segs_dup,
            }
            if uploaded_dur is not None:
                dup_entry["uploaded_total_duration_s"] = round(float(uploaded_dur), 3)
            m_changed = durations_games.get(mid_str) != dup_entry
            if m_changed:
                durations_games[mid_str] = dup_entry
        else:
            ordered_segs, uploaded_dur, timing_conf, m_changed = _resolve_folder_segments(
                folder_dir,
                mid_str,
                durations_games,
                allow_probe=allow_probe,
                refresh_durations=refresh_durations,
                max_probe_workers=max(1, probe_workers),
            )
            if cache_key:
                folder_probe_cache[cache_key] = (ordered_segs, uploaded_dur, timing_conf)
        if m_changed:
            manifest_any_changed = True
            unsaved_changes = True

        if allow_probe and (processed_idx % 10 == 0 or processed_idx == total_candidates):
            print(
                f"  [PROGRESS] {processed_idx}/{total_candidates} match_id={mid} "
                f"({folder_name or '-'}) segs={len(ordered_segs)} conf={timing_conf}",
                flush=True,
            )
            if unsaved_changes:
                durations_doc["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                _atomic_write_text(
                    durations_manifest_path,
                    json.dumps(durations_doc, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                )
                unsaved_changes = False

        seg_sum_dur = sum(float(s["duration_s"]) for s in ordered_segs)
        if (
            uploaded_dur is not None
            and seg_sum_dur > 0
            and abs(seg_sum_dur - uploaded_dur) > 2.0
        ):
            duration_drift_warnings += 1
            print(
                f"  [DURATION_DRIFT_WARN] match_id={mid} 分段加總 {seg_sum_dur:.2f}s "
                f"vs uploaded {uploaded_dur:.2f}s (差 {abs(seg_sum_dur - uploaded_dur):.2f}s)",
                flush=True,
            )

        primary_hl = hl_list[0] if hl_list else None
        video_source = "highlight" if primary_hl else "raw"
        yt_id = str(primary_hl["video_id"]) if primary_hl else str(matched_mvs[0]["video_id"])

        total_dur_val = (
            round(uploaded_dur, 1)
            if uploaded_dur and uploaded_dur > 0
            else (round(seg_sum_dur, 1) if seg_sum_dur > 0 else None)
        )
        if video_source == "highlight" and timing_conf == "exact" and ordered_segs:
            games_highlight_exact += 1
        elif video_source == "raw":
            games_raw_fallback += 1

        game_date = str(mr["match_date_iso"] or "")
        season_year = int(mr["year"])
        tournament = _short_tournament(
            str(mr["league_title"] or ""), season_year, str(mr["season"] or ""), str(mr["age_group"] or "")
        )
        public_games[mid_str] = {
            "date": game_date,
            "season": season_year,
            "tournament": tournament,
            "team": str(mr["team_name"]),
            "opponent": opponent_str,
            "yt_id": yt_id,
            "video_source": video_source,
            "timing_confidence": timing_conf,
            "total_duration_s": total_dur_val,
        }

        if not matched_mvs:
            continue

        # 將同場所有 manifest clips 與 non_pa_event_anchors 依半局分組
        m_clips_by_half: dict[tuple[int, str], list[tuple[str, dict[str, Any]]]] = {}
        npa_by_half: dict[tuple[int, str], list[tuple[str, dict[str, Any]]]] = {}
        all_manifest_pa_durs: dict[str, float] = {}
        all_manifest_clips_ordered: list[tuple[str, dict[str, Any]]] = []
        for mv in matched_mvs:
            raw_vid = str(mv["video_id"])
            _, payload = manifests_by_vid[raw_vid]
            for rc in payload.get("clips") or []:
                if not isinstance(rc, dict):
                    continue
                cs = rc.get("clip_start_sec")
                ce = rc.get("clip_end_sec")
                try:
                    cs_f = float(cs) if cs is not None else 0.0
                    ce_f = float(ce) if ce is not None else cs_f
                except (TypeError, ValueError):
                    cs_f, ce_f = 0.0, 0.0
                pa_id_norm = _normalize_pa_id(rc.get("pa_id"), rc.get("pa_index"))
                if pa_id_norm and ce_f > cs_f:
                    all_manifest_pa_durs[pa_id_norm] = max(1.0, ce_f - cs_f)
                all_manifest_clips_ordered.append((raw_vid, rc))
                hk = normalize_half_label(
                    str(rc.get("inning_half_guess") or rc.get("inning_half") or "")
                )
                if hk is not None:
                    m_clips_by_half.setdefault(hk, []).append((raw_vid, rc))

            raw_npa = payload.get("non_pa_event_anchors")
            if isinstance(raw_npa, dict):
                for hl_str, npa_items in raw_npa.items():
                    hk_npa = normalize_half_label(str(hl_str))
                    if hk_npa is None or not isinstance(npa_items, list):
                        continue
                    for npa_it in npa_items:
                        if not isinstance(npa_it, dict):
                            continue
                        if npa_it.get("start_sec") is None:
                            continue
                        npa_by_half.setdefault(hk_npa, []).append((raw_vid, npa_it))

        # 建立 pa_id -> 對應 segments 清單映射（單一影片且存在切片位移時自動 DP 重對齊）
        if len(matched_mvs) == 1 and ordered_segs:
            segs_by_pa_id, did_reconcile = _reconcile_shifted_segment_pa_map(
                ordered_segs,
                [rc for _, rc in all_manifest_clips_ordered],
                match_id=mid,
            )
            if did_reconcile:
                segment_shift_reconciled += 1
        else:
            segs_by_pa_id = {}
            for s in ordered_segs:
                for pid in s["pa_ids"]:
                    segs_by_pa_id.setdefault(pid, []).append(s)

        # 計算無 PA 檔名時整場回退的累計秒數比例
        whole_game_rel = _find_uploaded_rel_path(folder_dir) if not offline_public_only else None
        if whole_game_rel is None and folder_name:
            whole_game_rel = f"uploaded/{folder_name}.mp4"
        whole_game_cum_map: dict[str, tuple[float, float]] = {}
        mf_total_dur = sum(
            max(1.0, float(rc.get("clip_end_sec") or 0) - float(rc.get("clip_start_sec") or 0))
            for _, rc in all_manifest_clips_ordered
        )
        if mf_total_dur > 0:
            scale_wg = (float(uploaded_dur) / mf_total_dur) if (uploaded_dur and uploaded_dur > 0) else 1.0
            acc_wg = 0.0
            for _, rc in all_manifest_clips_ordered:
                pid_n = _normalize_pa_id(rc.get("pa_id"), rc.get("pa_index"))
                raw_d = max(1.0, float(rc.get("clip_end_sec") or 0) - float(rc.get("clip_start_sec") or 0))
                scaled_d = raw_d * scale_wg
                if pid_n:
                    whole_game_cum_map[pid_n] = (acc_wg, scaled_d)
                acc_wg += scaled_d

        # 逐半局將 manifest PA 與 pirates.db match_events 對齊（含打擊、投球、守備全收錄）
        db_halves = evs_by_match_half.get(mid, {})
        used_clip_ids: set[str] = set()
        fielding_side: Optional[str] = (
            "BOT" if _side == "away" else ("TOP" if _side == "home" else None)
        )
        fielding_attrs = (
            _resolve_fielding_half_attributions(
                lineups_by_match.get(mid, []),
                db_halves,
                fielding_side,
            )
            if fielding_side is not None
            else {}
        )

        def _append_clip_record(
            *,
            clip_id: str,
            uid: str,
            masked: str,
            pa_id_norm: str,
            pa_index_int: Optional[int],
            inn_label: str,
            role: str,
            pos_zh: Optional[str],
            ev_type: str,
            rbi: int,
            tags: list[str],
            desc_full: str,
            desc_short: str,
            raw_vid: str,
            raw_start_s: Optional[float],
            raw_end_s: Optional[float],
            hl_t: Optional[float],
            hl_d: Optional[float],
            pub_t: int,
            pub_d: float,
            clip_conf: str,
            seg_ref: Optional[SegmentRef],
            clip_yt_override: Optional[str] = None,
            clip_yt_source: Optional[str] = None,
        ) -> None:
            nonlocal clips_batting_count, clips_pitching_count, clips_defense_count, clips_baserunning_count
            clip_record = ClipRecord(
                clip_id=clip_id,
                player_uid=uid,
                masked_name=masked,
                match_id=mid,
                date=game_date,
                season=season_year,
                tournament=tournament,
                team_name=str(mr["team_name"]),
                opponent=opponent_str,
                pa_id=pa_id_norm,
                pa_index=pa_index_int,
                inning=inn_label,
                role=role,  # type: ignore[arg-type]
                position=pos_zh,
                event_type=ev_type,
                rbi=rbi,
                tags=tags,
                desc=desc_full,
                highlight_yt_id=str(primary_hl["video_id"]) if primary_hl else None,
                highlight_start_s=round(hl_t, 3) if hl_t is not None else None,
                highlight_duration_s=round(hl_d, 3) if hl_d is not None else None,
                raw_yt_id=raw_vid,
                raw_start_s=raw_start_s,
                raw_end_s=raw_end_s,
                timing_confidence=clip_conf,  # type: ignore[arg-type]
                segment=seg_ref,
            )
            private_clips[clip_id] = clip_record.model_dump(mode="json")

            p_bucket = _ensure_public_player(uid, masked)
            hl_item: dict[str, Any] = {
                "clip_id": clip_id,
                "g": mid_str,
                "pa": pa_id_norm,
                "inn": inn_label,
                "role": role,
                "ev": ev_type,
                "t": pub_t,
                "d": pub_d,
            }
            if clip_yt_override:
                hl_item["yt"] = clip_yt_override
            if clip_yt_source:
                hl_item["ys"] = clip_yt_source
            if pos_zh:
                hl_item["pos"] = pos_zh
            if rbi > 0:
                hl_item["rbi"] = rbi
            # 零損失欄位瘦身：公開索引僅保留無法由 ev 直接推導之加值標籤與非冗餘簡述
            slim_tags = [t for t in tags if t in _PUBLIC_KEEP_TAGS]
            if slim_tags:
                hl_item["tags"] = slim_tags
            slim_desc = _slim_public_desc(ev_type, desc_short)
            if slim_desc:
                hl_item["desc"] = slim_desc
            p_bucket["highlights"].append(hl_item)

            if role == "batting":
                clips_batting_count += 1
            elif role == "pitching":
                clips_pitching_count += 1
            elif role == "defense":
                clips_defense_count += 1
            elif role == "baserunning":
                clips_baserunning_count += 1

        team_by_name_map = team_roster_by_name.get(int(mr["team_id"]), {})

        for hk in sorted(db_halves.keys(), key=lambda x: (x[0], 0 if x[1] == "TOP" else 1)):
            half_all_events = db_halves[hk]
            half_pas = [e for e in half_all_events if str(e.get("event_type") or "") == "pa"]

            m_half_items = m_clips_by_half.get(hk, [])
            is_fielding_half = fielding_side is not None and hk[1] == fielding_side

            if not is_fielding_half:
                # 1. 自方進攻半局打席（僅處理非教練拋打之 batter_uid）
                if half_pas:
                    pirate_db_pas = [
                        e
                        for e in half_pas
                        if e.get("batter_uid")
                        and not is_coach_pitch_player(
                            str(e["batter_uid"]), str(e.get("batter_name") or "")
                        )
                    ]
                    if pirate_db_pas:
                        if not m_half_items:
                            for db_ev in pirate_db_pas:
                                unmatched_rows.append(
                                    {
                                        "match_id": mid,
                                        "date": game_date,
                                        "inning": _format_half_short(*hk),
                                        "batter_name": db_ev.get("batter_name") or "",
                                        "reason": "manifest_half_missing",
                                    }
                                )
                        else:
                            m_clips_only = [it[1] for it in m_half_items]
                            pairs = align_half_pas(m_clips_only, pirate_db_pas)
                            matched_db_indices = {d_i for _, d_i in pairs}

                            for d_i, db_ev in enumerate(pirate_db_pas):
                                if d_i not in matched_db_indices:
                                    unmatched_rows.append(
                                        {
                                            "match_id": mid,
                                            "date": game_date,
                                            "inning": _format_half_short(*hk),
                                            "batter_name": db_ev.get("batter_name") or "",
                                            "reason": "pa_not_aligned_in_manifest",
                                        }
                                    )

                            for m_i, d_i in pairs:
                                raw_vid, mc = m_half_items[m_i]
                                db_ev = pirate_db_pas[d_i]
                                uid = str(db_ev["batter_uid"])
                                masked = str(db_ev.get("batter_name") or roster.get_display_name(uid, "masked"))
                                if is_coach_pitch_player(uid, masked):
                                    continue

                                raw_pa_idx = mc.get("pa_index")
                                pa_id_norm = _normalize_pa_id(mc.get("pa_id"), raw_pa_idx)
                                m_pa_num = re.search(r"PA_?(\d+)", pa_id_norm, re.IGNORECASE)
                                pa_index_int = int(m_pa_num.group(1)) if m_pa_num else int(raw_pa_idx or db_ev["event_index"])

                                batter_seq = 1
                                clip_id = make_clip_id(mid, pa_index=pa_index_int, role="batting", batter_seq=batter_seq)
                                while clip_id in used_clip_ids:
                                    batter_seq += 1
                                    clip_id = make_clip_id(mid, pa_index=pa_index_int, role="batting", batter_seq=batter_seq)
                                used_clip_ids.add(clip_id)

                                ev_text = str(db_ev.get("event_text") or "")
                                res_short = str(mc.get("result_short") or mc.get("official_result_zh") or "")
                                ev_type = normalize_event_type(res_short, ev_text, role="batting")
                                rbi = parse_rbi(ev_text, event_type=ev_type)
                                tags = derive_tags(ev_type, rbi, ev_text, role="batting")

                                raw_start_s = float(mc["clip_start_sec"]) if mc.get("clip_start_sec") is not None else None
                                raw_end_s = float(mc["clip_end_sec"]) if mc.get("clip_end_sec") is not None else None
                                hl_t, hl_d, pub_t, pub_d, clip_conf, seg_ref = _resolve_clip_timing_and_segment(
                                    pa_id_norm=pa_id_norm,
                                    folder_name=folder_name,
                                    video_source=video_source,
                                    timing_conf=timing_conf,
                                    raw_start_s=raw_start_s,
                                    raw_end_s=raw_end_s,
                                    segs_by_pa_id=segs_by_pa_id,
                                    all_manifest_pa_durs=all_manifest_pa_durs,
                                    whole_game_rel=whole_game_rel,
                                    whole_game_cum_map=whole_game_cum_map,
                                )

                                inn_label = _format_half_short(*hk)
                                desc_full = ev_text or res_short or ev_type
                                res_ev = (
                                    _classify_event_text(res_short, "batting")
                                    if (ev_text and res_short)
                                    else None
                                )
                                if res_ev is not None and res_ev != ev_type:
                                    desc_short = _shorten_desc(summarize_pa_result(ev_text), max_len=28)
                                else:
                                    desc_short = _shorten_desc(res_short or desc_full, max_len=28)

                                _append_clip_record(
                                    clip_id=clip_id,
                                    uid=uid,
                                    masked=masked,
                                    pa_id_norm=pa_id_norm,
                                    pa_index_int=pa_index_int,
                                    inn_label=inn_label,
                                    role="batting",
                                    pos_zh=None,
                                    ev_type=ev_type,
                                    rbi=rbi,
                                    tags=tags,
                                    desc_full=desc_full,
                                    desc_short=desc_short,
                                    raw_vid=raw_vid,
                                    raw_start_s=raw_start_s,
                                    raw_end_s=raw_end_s,
                                    hl_t=hl_t,
                                    hl_d=hl_d,
                                    pub_t=pub_t,
                                    pub_d=pub_d,
                                    clip_conf=clip_conf,
                                    seg_ref=seg_ref,
                                )

                # 2. 自方進攻半局獨立跑壘事件（僅收錄有 non_pa_event_anchors 精準錨點者）
                npa_half_items = npa_by_half.get(hk, [])
                if npa_half_items:
                    known_br_names = (
                        set(team_by_name_map.keys())
                        | set(global_unique_by_name.keys())
                        | {
                            str(e.get("batter_name") or "").strip()
                            for e in half_all_events
                            if str(e.get("batter_name") or "").strip()
                        }
                    )
                    recent_onbase_uid_by_name: dict[str, str] = {}
                    runner_uid_by_ev_idx: dict[int, tuple[str, str]] = {}
                    for ev in half_all_events:
                        ev_t = str(ev.get("event_type") or "")
                        ev_txt = str(ev.get("event_text") or "")
                        ev_i = int(ev["event_index"])
                        if ev_t == "pa":
                            b_uid = str(ev.get("batter_uid") or "").strip()
                            b_name = str(ev.get("batter_name") or "").strip()
                            if b_uid and b_name and not is_coach_pitch_player(b_uid, b_name):
                                if int(ev.get("outs_delta") or 0) == 0 or any(
                                    kw in ev_txt for kw in _BR_ONBASE_KEYWORDS
                                ):
                                    recent_onbase_uid_by_name[b_name] = b_uid
                        elif ev_t == "sub" and "代跑" in ev_txt:
                            pr_name: Optional[str] = None
                            for kn in sorted(known_br_names, key=len, reverse=True):
                                if kn and ev_txt.startswith(kn):
                                    pr_name = kn
                                    break
                            if pr_name is None:
                                m_pr = re.match(r"^([^\s，,：:（(]{2,5}?)\s*上場代跑", ev_txt)
                                if m_pr:
                                    pr_name = m_pr.group(1).strip()
                            if pr_name:
                                cands_pr = team_by_name_map.get(pr_name, [])
                                pr_uid: Optional[str] = None
                                if len(cands_pr) == 1:
                                    pr_uid = cands_pr[0]
                                elif len(cands_pr) == 0:
                                    pr_uid = global_unique_by_name.get(pr_name)
                                if pr_uid and not is_coach_pitch_player(pr_uid, pr_name):
                                    recent_onbase_uid_by_name[pr_name] = pr_uid
                        elif ev_t == "runner" and is_standalone_baserunning_event(ev_txt, event_type=ev_t):
                            rname = extract_runner_name(ev_txt, known_br_names)
                            if not rname:
                                continue
                            r_uid = recent_onbase_uid_by_name.get(rname)
                            if not r_uid:
                                cands_r = team_by_name_map.get(rname, [])
                                if len(cands_r) == 1:
                                    r_uid = cands_r[0]
                                elif len(cands_r) == 0:
                                    r_uid = global_unique_by_name.get(rname)
                            if r_uid and not is_coach_pitch_player(r_uid, rname):
                                runner_uid_by_ev_idx[ev_i] = (r_uid, rname)

                    used_npa_ev_indices: set[int] = set()
                    inn_label_br = _format_half_short(*hk)
                    for raw_vid, anchor in npa_half_items:
                        anchor_text = str(
                            anchor.get("text")
                            or anchor.get("official_text")
                            or anchor.get("event_text")
                            or ""
                        )
                        matched_ev = match_non_pa_event(
                            anchor_text,
                            half_all_events,
                            used_npa_ev_indices,
                        )
                        if matched_ev is None:
                            continue
                        ev_idx_br = int(matched_ev["event_index"])
                        used_npa_ev_indices.add(ev_idx_br)
                        if str(matched_ev.get("event_type") or "") != "runner":
                            continue
                        ev_txt_br = str(matched_ev.get("event_text") or "")
                        if not is_standalone_baserunning_event(ev_txt_br, event_type="runner"):
                            continue
                        resolved_runner = runner_uid_by_ev_idx.get(ev_idx_br)
                        if not resolved_runner:
                            continue
                        r_uid, r_masked = resolved_runner
                        if is_coach_pitch_player(r_uid, r_masked):
                            continue

                        try:
                            a_start = float(anchor["start_sec"])
                        except (TypeError, ValueError):
                            continue
                        try:
                            a_end = (
                                float(anchor["end_sec"])
                                if anchor.get("end_sec") is not None
                                else a_start
                            )
                        except (TypeError, ValueError):
                            a_end = a_start

                        raw_start_br = round(max(0.0, a_start - 2.0), 3)
                        raw_end_br = round(max(raw_start_br + 5.0, a_end + 2.0), 3)
                        pub_t_br = int(round(raw_start_br))
                        pub_d_br = round(raw_end_br - raw_start_br, 1)

                        br_clip_id = make_clip_id(
                            mid,
                            role="baserunning",
                            inning=hk[0],
                            half_side=hk[1],
                            event_index=ev_idx_br,
                        )
                        if br_clip_id in used_clip_ids:
                            continue
                        used_clip_ids.add(br_clip_id)

                        comp_entry = baserunning_comp_map.get(br_clip_id)
                        clip_yt_source: Optional[str] = None
                        if comp_entry is not None:
                            pub_t_br = int(round(float(comp_entry["start_s"])))
                            if comp_entry.get("duration_s") is not None:
                                pub_d_br = round(float(comp_entry["duration_s"]), 1)
                            yt_override = str(comp_entry["yt_id"])
                            clip_yt_source = "br"
                        else:
                            yt_override = (
                                raw_vid
                                if public_games[mid_str]["yt_id"] != raw_vid
                                else None
                            )
                            if yt_override:
                                clip_yt_source = "raw"

                        br_res_short = summarize_baserunning_result(ev_txt_br)
                        br_ev_type = normalize_event_type(br_res_short, ev_txt_br, role="baserunning")
                        br_tags = derive_tags(br_ev_type, 0, ev_txt_br, role="baserunning")
                        br_desc_short = _shorten_desc(br_res_short, max_len=24)

                        raw_file_info = raw_video_files_by_id.get(raw_vid)
                        br_seg_ref = (
                            SegmentRef(
                                kind="raw_video_slice",
                                folder_name="",
                                rel_paths=[raw_file_info[0]],
                                slice_start_s=raw_start_br,
                                slice_end_s=raw_end_br,
                                file_size_bytes=raw_file_info[1],
                            )
                            if raw_file_info is not None
                            else None
                        )

                        _append_clip_record(
                            clip_id=br_clip_id,
                            uid=r_uid,
                            masked=r_masked,
                            pa_id_norm="",
                            pa_index_int=None,
                            inn_label=inn_label_br,
                            role="baserunning",
                            pos_zh=None,
                            ev_type=br_ev_type,
                            rbi=0,
                            tags=br_tags,
                            desc_full=ev_txt_br,
                            desc_short=br_desc_short,
                            raw_vid=raw_vid,
                            raw_start_s=raw_start_br,
                            raw_end_s=raw_end_br,
                            hl_t=None,
                            hl_d=pub_d_br,
                            pub_t=pub_t_br,
                            pub_d=pub_d_br,
                            clip_conf="exact",
                            seg_ref=br_seg_ref,
                            clip_yt_override=yt_override,
                            clip_yt_source=clip_yt_source,
                        )
            else:
                # 海盜守備半局（對手進攻）：歸戶投球與所有參與守備野手
                if not half_pas:
                    continue
                opp_db_pas = half_pas
                if not m_half_items:
                    continue

                m_clips_only = [it[1] for it in m_half_items]
                pairs = align_half_pas(m_clips_only, opp_db_pas)
                inn_label = _format_half_short(*hk)

                for m_i, d_i in pairs:
                    raw_vid, mc = m_half_items[m_i]
                    db_ev = opp_db_pas[d_i]
                    ev_idx_int = int(db_ev["event_index"])
                    attr = fielding_attrs.get((hk[0], hk[1], ev_idx_int))
                    if not attr:
                        continue

                    raw_pa_idx = mc.get("pa_index")
                    pa_id_norm = _normalize_pa_id(mc.get("pa_id"), raw_pa_idx)
                    m_pa_num = re.search(r"PA_?(\d+)", pa_id_norm, re.IGNORECASE)
                    pa_index_int = int(m_pa_num.group(1)) if m_pa_num else int(raw_pa_idx or ev_idx_int)

                    raw_start_s = float(mc["clip_start_sec"]) if mc.get("clip_start_sec") is not None else None
                    raw_end_s = float(mc["clip_end_sec"]) if mc.get("clip_end_sec") is not None else None
                    hl_t, hl_d, pub_t, pub_d, clip_conf, seg_ref = _resolve_clip_timing_and_segment(
                        pa_id_norm=pa_id_norm,
                        folder_name=folder_name,
                        video_source=video_source,
                        timing_conf=timing_conf,
                        raw_start_s=raw_start_s,
                        raw_end_s=raw_end_s,
                        segs_by_pa_id=segs_by_pa_id,
                        all_manifest_pa_durs=all_manifest_pa_durs,
                        whole_game_rel=whole_game_rel,
                        whole_game_cum_map=whole_game_cum_map,
                    )

                    ev_text = str(db_ev.get("event_text") or "")
                    res_short = str(mc.get("result_short") or mc.get("official_result_zh") or "")

                    # 1. 投球片段
                    p_uid = attr.get("pitcher_uid")
                    if p_uid and not is_coach_pitch_player(str(p_uid), str(attr.get("pitcher_name") or "")):
                        p_uid_str = str(p_uid)
                        p_masked = str(
                            attr.get("pitcher_name")
                            or (roster.get_display_name(p_uid_str, "masked") if p_uid_str in roster.players else p_uid_str)
                        )
                        p_seq = 1
                        p_clip_id = make_clip_id(mid, pa_index=pa_index_int, role="pitching", batter_seq=p_seq)
                        while p_clip_id in used_clip_ids:
                            p_seq += 1
                            p_clip_id = make_clip_id(mid, pa_index=pa_index_int, role="pitching", batter_seq=p_seq)
                        used_clip_ids.add(p_clip_id)

                        p_ev_type = normalize_event_type(res_short, ev_text, role="pitching")
                        p_tags = derive_tags(p_ev_type, 0, ev_text, role="pitching")
                        p_desc_full = ev_text or res_short or p_ev_type
                        p_desc_short = _shorten_desc(
                            summarize_pa_result(ev_text) if ev_text else (res_short or p_ev_type),
                            max_len=22,
                        )

                        _append_clip_record(
                            clip_id=p_clip_id,
                            uid=p_uid_str,
                            masked=p_masked,
                            pa_id_norm=pa_id_norm,
                            pa_index_int=pa_index_int,
                            inn_label=inn_label,
                            role="pitching",
                            pos_zh=None,
                            ev_type=p_ev_type,
                            rbi=0,
                            tags=p_tags,
                            desc_full=p_desc_full,
                            desc_short=p_desc_short,
                            raw_vid=raw_vid,
                            raw_start_s=raw_start_s,
                            raw_end_s=raw_end_s,
                            hl_t=hl_t,
                            hl_d=hl_d,
                            pub_t=pub_t,
                            pub_d=pub_d,
                            clip_conf=clip_conf,
                            seg_ref=seg_ref,
                        )

                    # 2. 守備片段（帶純 ASCII 守位代碼防同 PA 多野手撞鍵）
                    for f_uid, f_masked, f_pos, f_text in attr.get("fielders") or []:
                        if is_coach_pitch_player(str(f_uid), str(f_masked)):
                            continue
                        f_uid_str = str(f_uid)
                        f_clip_id = make_clip_id(
                            mid,
                            pa_index=pa_index_int,
                            role="defense",
                            pos_code=f_pos,
                        )
                        if f_clip_id in used_clip_ids:
                            continue
                        used_clip_ids.add(f_clip_id)

                        f_ev_type = normalize_event_type("", f_text, role="defense")
                        f_tags = derive_tags(f_ev_type, 0, f_text, role="defense")
                        f_summary = summarize_pa_result(f_text) if f_text else f_ev_type
                        f_desc_short = _shorten_desc(f_summary, max_len=22)

                        _append_clip_record(
                            clip_id=f_clip_id,
                            uid=f_uid_str,
                            masked=str(f_masked),
                            pa_id_norm=pa_id_norm,
                            pa_index_int=pa_index_int,
                            inn_label=inn_label,
                            role="defense",
                            pos_zh=f_pos,
                            ev_type=f_ev_type,
                            rbi=0,
                            tags=f_tags,
                            desc_full=f_text or f_ev_type,
                            desc_short=f_desc_short,
                            raw_vid=raw_vid,
                            raw_start_s=raw_start_s,
                            raw_end_s=raw_end_s,
                            hl_t=hl_t,
                            hl_d=hl_d,
                            pub_t=pub_t,
                            pub_d=pub_d,
                            clip_conf=clip_conf,
                            seg_ref=seg_ref,
                        )

    # 確保各球員 highlights 依日期／場次／局數／秒數確定性排序（支援同場跨來源跑壘片段穿插）
    for uid, p_obj in public_players.items():
        p_obj["highlights"].sort(
            key=lambda h: (
                public_games[h["g"]]["date"],
                int(h["g"]),
                _parse_inn_sort_key(str(h.get("inn") or "")),
                h["t"],
                h["clip_id"],
            )
        )

    # 若時長側車檔有實質更新（本機模式），原子寫出
    if manifest_any_changed and not offline_public_only:
        durations_doc["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        _atomic_write_text(
            durations_manifest_path,
            json.dumps(durations_doc, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        )

    # generated_at 固定沿用時長側車檔 updated_at，確保本機與 --offline-public-only 位元一致
    stable_generated_at = str(durations_doc.get("updated_at") or "2026-12-23T00:00:00Z")

    public_doc = {
        "schema_version": "3.2",
        "generated_at": stable_generated_at,
        "games": public_games,
        "players": public_players,
    }
    public_json_str = json.dumps(public_doc, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    _atomic_write_text(public_output_path, public_json_str)

    # 依場次與體積門檻決定是否同步輸出按球季分片（highlights_meta.json + highlights_<season>.json）
    raw_kb, gz_kb = _compute_public_size_gzip(public_output_path)
    raw_bytes_len = raw_kb * 1024.0
    gz_bytes_len = gz_kb * 1024.0
    sm = (shard_mode or "auto").strip().lower()
    if sm not in ("auto", "off", "always"):
        raise ValueError(f"不支援的 --shard-mode：{shard_mode!r}")
    should_shard = sm == "always" or (
        sm == "auto"
        and (
            len(public_games) >= SHARD_TRIGGER_GAMES
            or raw_bytes_len > WARN_HIGHLIGHTS_INDEX_BYTES
            or gz_bytes_len > WARN_HIGHLIGHTS_INDEX_GZIP_BYTES
        )
    )

    sharded_files_written: list[Path] = []
    shard_seasons: list[int] = []
    if should_shard:
        meta_doc, shards_by_season = build_season_shards(public_doc)
        out_dir = public_output_path.parent
        meta_path = out_dir / DEFAULT_META_OUTPUT_PATH.name
        _atomic_write_text(
            meta_path,
            json.dumps(meta_doc, ensure_ascii=False, separators=(",", ":"), sort_keys=True),
        )
        sharded_files_written.append(meta_path)

        active_shard_names: set[str] = set()
        for season in sorted(shards_by_season.keys(), reverse=True):
            shard_name = f"highlights_{season}.json"
            active_shard_names.add(shard_name)
            shard_path = out_dir / shard_name
            _atomic_write_text(
                shard_path,
                json.dumps(shards_by_season[season], ensure_ascii=False, separators=(",", ":"), sort_keys=True),
            )
            sharded_files_written.append(shard_path)
            shard_seasons.append(season)

        # 清理不再屬於目前球季清單的殘留分片檔
        if out_dir.is_dir():
            for existing in out_dir.iterdir():
                if (
                    existing.is_file()
                    and _SEASON_SHARD_FILE_RE.match(existing.name)
                    and existing.name not in active_shard_names
                ):
                    try:
                        existing.unlink()
                    except OSError:
                        pass

    # 私有總表與未匹配報表（--offline-public-only 時不覆寫本機私有目錄）
    if not offline_public_only:
        private_doc = {
            "schema_version": "3.2",
            "generated_at": stable_generated_at,
            "clips": dict(sorted(private_clips.items())),
        }
        _atomic_write_text(
            private_output_path,
            json.dumps(private_doc, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        )

        unmatched_csv_path.parent.mkdir(parents=True, exist_ok=True)
        with open(unmatched_csv_path, mode="w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.DictWriter(
                fh,
                fieldnames=["match_id", "date", "inning", "batter_name", "reason"],
            )
            writer.writeheader()
            writer.writerows(unmatched_rows)

    # 與既有 player-clips.json 覆蓋率交叉檢核
    pc_overlap_info = "N/A"
    if player_clips_json_path.exists():
        try:
            pc_data = json.loads(player_clips_json_path.read_text(encoding="utf-8-sig"))
            pc_players = pc_data.get("players") or {}
            pc_matches = {
                int(m["match_id"])
                for p in pc_players.values()
                for m in (p.get("matches") or [])
            }
            hl_matches = {int(k) for k in public_games.keys()}
            overlap = len(pc_matches & hl_matches)
            pc_overlap_info = f"{overlap}/{len(hl_matches)} 場次與 player-clips.json 重疊（原庫共 {len(pc_matches)} 場）"
        except Exception:
            pc_overlap_info = "讀取失敗"

    # 內建雙層體積與隱私閘道（涵蓋單體索引與所有產出之分片檔）
    size_warnings: list[str] = []
    audit_targets = (
        [public_output_path]
        + sharded_files_written
        + ([durations_manifest_path] if durations_manifest_path.exists() else [])
    )
    violations = scan_public_files(
        Path("."),
        audit_targets,
        local_roster_path=local_roster_path,
        max_index_bytes=MAX_HIGHLIGHTS_INDEX_BYTES,
        warnings_out=size_warnings,
    )

    metrics = {
        "mode": "offline_public_only" if offline_public_only else ("local_probe" if allow_probe else storage_mode),
        "games_total": len(public_games),
        "games_highlight_exact": games_highlight_exact,
        "games_raw_fallback": games_raw_fallback,
        "players_indexed": len(public_players),
        "clips_matched": len(private_clips),
        "clips_batting": clips_batting_count,
        "clips_pitching": clips_pitching_count,
        "clips_defense": clips_defense_count,
        "clips_baserunning": clips_baserunning_count,
        "clips_unmatched": len(unmatched_rows),
        "duration_drift_warnings": duration_drift_warnings,
        "segment_shift_reconciled": segment_shift_reconciled,
        "public_json_kb": round(raw_kb, 2),
        "public_json_gzip_kb": round(gz_kb, 2),
        "sharded_output": should_shard,
        "shard_seasons": shard_seasons,
        "player_clips_overlap": pc_overlap_info,
        "privacy_violations": len(violations),
    }
    print(format_metrics_summary("highlights_index 建置指標", metrics), flush=True)

    for w in size_warnings:
        print(f"::warning::{w}", flush=True)

    if len(unmatched_rows) > 0:
        print(f"::warning::共有 {len(unmatched_rows)} 筆打席未匹配，請檢視 {unmatched_csv_path}", flush=True)
    if duration_drift_warnings > 0:
        print(f"::warning::共有 {duration_drift_warnings} 場分段加總與 uploaded 總長誤差 > 2.0s", flush=True)
    if violations:
        for v in violations:
            print(f"  ✗ {v}", file=sys.stderr)
        raise RuntimeError(f"公開索引未通過隱私／體積閘道（共 {len(violations)} 項違規）")

    return metrics


def main() -> int:
    parser = argparse.ArgumentParser(description="建置 Phase 5 雙索引與時長側車檔")
    parser.add_argument("--db", type=str, default=str(DEFAULT_DB_PATH))
    parser.add_argument("--manifests-dir", type=str, default=str(DEFAULT_MANIFEST_CACHE_DIR))
    parser.add_argument("--roster", type=str, default=str(DEFAULT_PUBLIC_ROSTER_PATH))
    parser.add_argument("--local-roster", type=str, default=str(DEFAULT_LOCAL_ROSTER_PATH))
    parser.add_argument("--player-reels", type=str, default=str(DEFAULT_PLAYER_REELS_PATH))
    parser.add_argument(
        "--baserunning-compilations",
        type=str,
        default=str(DEFAULT_BASERUNNING_COMPILATIONS_PATH),
        help="選填跑壘合輯母片公開對照表 JSON（預設 config/baserunning_compilations.json）",
    )
    parser.add_argument("--durations-manifest", type=str, default=str(DEFAULT_DURATIONS_MANIFEST_PATH))
    parser.add_argument("--highlights-cache", type=str, default=str(DEFAULT_HIGHLIGHTS_CACHE_PATH))
    parser.add_argument("--public-output", type=str, default=str(DEFAULT_PUBLIC_OUTPUT_PATH))
    parser.add_argument("--private-output", type=str, default=str(DEFAULT_PRIVATE_OUTPUT_PATH))
    parser.add_argument("--unmatched-output", type=str, default=str(DEFAULT_UNMATCHED_CSV_PATH))
    parser.add_argument("--player-clips-json", type=str, default=str(DEFAULT_PLAYER_CLIPS_JSON_PATH))
    parser.add_argument("--storage", choices=["auto", "local", "rclone", "offline"], default="auto")
    parser.add_argument("--local-root", type=str, default=str(DEFAULT_LOCAL_HIGHLIGHTS_ROOT))
    parser.add_argument(
        "--raw-videos-dir",
        type=str,
        default=None,
        help="選配完整比賽原片目錄（供獨立跑壘 baserunning 切片填入 raw_video_slice）",
    )
    parser.add_argument("--offline-public-only", action="store_true")
    parser.add_argument("--refresh-durations", action="store_true")
    parser.add_argument("--probe-workers", type=int, default=16)
    parser.add_argument(
        "--shard-mode",
        choices=["auto", "off", "always"],
        default="auto",
        help="按球季分片輸出策略（auto 於場次 >= 200 或體積達黃燈時啟用）",
    )
    parser.add_argument(
        "--auto-pull-state",
        action="store_true",
        help="若本機缺少 data/pirates.db 或時長側車檔，自動自 GitHub Releases 拉取",
    )
    args = parser.parse_args()

    try:
        repo_root = Path(".").resolve()
        db_target = Path(args.db)
        dur_target = Path(args.durations_manifest)
        pointer_exists = (repo_root / "data" / "pipeline_state.json").is_file()
        missing_assets: list[str] = []
        if not db_target.exists() and db_target.resolve() == (repo_root / DEFAULT_DB_PATH).resolve():
            missing_assets.append("db")
        if (
            args.offline_public_only
            and not dur_target.exists()
            and dur_target.resolve() == (repo_root / DEFAULT_DURATIONS_MANIFEST_PATH).resolve()
        ):
            missing_assets.append("durations")
        if missing_assets and pointer_exists:
            if args.auto_pull_state:
                from scripts.state_store import pull_state_assets

                pull_state_assets(repo_root, assets=tuple(missing_assets))
            elif "durations" in missing_assets and "db" not in missing_assets:
                print(
                    "[ERROR] 缺少時長側車檔 data/segment_durations_manifest.json（自 ADR-01 起已卸載至 GitHub Releases）。"
                    "請先執行：python scripts/state_store.py pull --assets db,durations（或加上 --auto-pull-state）",
                    file=sys.stderr,
                )
                return 1

        build_highlights_index(
            db_path=Path(args.db),
            manifests_dir=Path(args.manifests_dir),
            roster_path=Path(args.roster),
            local_roster_path=Path(args.local_roster) if args.local_roster else None,
            player_reels_path=Path(args.player_reels),
            durations_manifest_path=Path(args.durations_manifest),
            highlights_cache_path=Path(args.highlights_cache),
            public_output_path=Path(args.public_output),
            private_output_path=Path(args.private_output),
            unmatched_csv_path=Path(args.unmatched_output),
            player_clips_json_path=Path(args.player_clips_json),
            baserunning_compilations_path=(
                Path(args.baserunning_compilations)
                if args.baserunning_compilations
                else None
            ),
            storage_mode=args.storage,
            local_root=Path(args.local_root),
            raw_videos_root=Path(args.raw_videos_dir) if args.raw_videos_dir else None,
            offline_public_only=args.offline_public_only,
            refresh_durations=args.refresh_durations,
            probe_workers=args.probe_workers,
            shard_mode=args.shard_mode,
        )
    except Exception as err:
        print(f"[ERROR] 建置索引失敗：{err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
