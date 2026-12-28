"""按球季打包跑壘（baserunning）精華合輯母片、上傳 YouTube 並維護公開對照表。

設計重點：
1. 從 `data/private_clip_catalog.json` 讀取所有 `role == "baserunning"` 切片，依球季分組並穩定排序。
2. 優先自本機原片目錄（預設 `G:\\我的雲端硬碟\\pirates_baseball\\videos`）依 `raw_yt_id` 分批複製到暫存後精準裁切，
   避免 Google Drive FUSE 隨機尋道卡頓；每完成一支原片立即釋放暫存檔。
3. 缺少本機原片時，支援以 `yt-dlp --download-sections` 僅抓取目標小段（自動偵測 cookies）；
   若觸發 YouTube 反機器人驗證（`Sign in to confirm you're not a bot`），立即停止該季缺片下載、
   標記為 `needs_cookies` 並保留已完成快取，**絕不繞過驗證、絕不上傳殘缺母片**。
4. 統一標準化為 1280×720 / 30fps / H.264 / AAC 48kHz stereo，並於每段前後保留緩衝秒數供前端微調。
5. 以 `ffmpeg -f concat -c copy -movflags +faststart` 零重編碼合併，實測時長誤差 `< 1.0s` 後
   透過 `src/highlights_sync.py` 以 `unlisted` 上傳至目標頻道，並原子更新 `config/baserunning_compilations.json`。
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.highlights_sync import (
    _load_env_if_available,
    _log_target_youtube_channel,
    build_drive_and_youtube_services,
    upload_video_to_youtube,
)
from tools.player_reel.probe import probe_media, resolve_binary

DEFAULT_CATALOG_PATH = Path("data/private_clip_catalog.json")
DEFAULT_RAW_VIDEOS_DIR = Path(r"G:\我的雲端硬碟\pirates_baseball\videos")
DEFAULT_REGISTRY_PATH = Path("config/baserunning_compilations.json")
DEFAULT_CACHE_DIR = Path(".cache/player_reel/baserunning_compilations")
DEFAULT_OUTPUT_DIR = Path("outputs/reels/baserunning")
DEFAULT_DRIVE_COOKIES_PATH = Path(r"G:\我的雲端硬碟\pirates_baseball\data\cookies.txt")
DEFAULT_LOCAL_COOKIES_PATH = Path("data/cookies.txt")
DEFAULT_PAD_BEFORE_S = 2.0
DEFAULT_PAD_AFTER_S = 2.0
MAX_CONCAT_DRIFT_S = 1.0

_BOT_CHECK_MARKERS = (
    "sign in to confirm you're not a bot",
    "sign in to confirm you’re not a bot",
    "confirm you are not a bot",
)
_INN_RE = re.compile(r"(\d+)\s*([上下])")


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}_{threading.get_ident()}")
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    os.replace(tmp, path)


def _format_mmss(sec: float) -> str:
    total = max(0, int(round(sec)))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def _inning_sort_key(inning_label: str) -> tuple[int, int]:
    m = _INN_RE.search(str(inning_label or ""))
    if not m:
        return (99, 9)
    return (int(m.group(1)), 0 if m.group(2) == "上" else 1)


def load_registry(path: Path) -> dict[str, Any]:
    """讀取公開跑壘合輯對照表。"""
    if not path.is_file():
        return {
            "schema_version": "1.0",
            "updated_at": "",
            "compilations": {},
            "clips": {},
        }
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        return {
            "schema_version": "1.0",
            "updated_at": "",
            "compilations": {},
            "clips": {},
        }
    data.setdefault("schema_version", "1.0")
    data.setdefault("updated_at", "")
    if not isinstance(data.get("compilations"), dict):
        data["compilations"] = {}
    if not isinstance(data.get("clips"), dict):
        data["clips"] = {}
    return data


def resolve_cookies_path(explicit: Optional[str] = None) -> Optional[Path]:
    """依序偵測可用的 YouTube Netscape cookies 檔案。"""
    candidates: list[Optional[str]] = [
        explicit,
        os.getenv("YT_COOKIES_PATH"),
        str(DEFAULT_LOCAL_COOKIES_PATH),
        str(DEFAULT_DRIVE_COOKIES_PATH),
    ]
    for raw in candidates:
        if not raw or not str(raw).strip():
            continue
        p = Path(str(raw).strip())
        try:
            if p.is_file() and p.stat().st_size > 0:
                return p
        except OSError:
            continue
    return None


def _is_bot_check_error(text: str) -> bool:
    low = (text or "").lower()
    return any(marker in low for marker in _BOT_CHECK_MARKERS)


def collect_baserunning_clips_by_season(
    catalog_path: Path,
    *,
    seasons: Optional[set[int]] = None,
) -> dict[int, list[dict[str, Any]]]:
    """讀取私有切片總表中的 baserunning 紀錄，依球季分組並穩定排序。"""
    if not catalog_path.is_file():
        raise FileNotFoundError(f"找不到私有切片總表：{catalog_path}")
    raw = json.loads(catalog_path.read_text(encoding="utf-8-sig"))
    clips_map = raw.get("clips") if isinstance(raw, dict) else None
    if not isinstance(clips_map, dict):
        return {}

    grouped: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for clip_id, rec in clips_map.items():
        if not isinstance(rec, dict) or rec.get("role") != "baserunning":
            continue
        season = int(rec.get("season") or 0)
        if season <= 0:
            continue
        if seasons is not None and season not in seasons:
            continue
        raw_yt_id = str(rec.get("raw_yt_id") or "").strip()
        if not raw_yt_id:
            continue
        try:
            raw_start_s = float(rec["raw_start_s"])
            raw_end_s = float(rec["raw_end_s"])
        except (KeyError, TypeError, ValueError):
            continue
        if raw_end_s <= raw_start_s:
            continue
        entry = dict(rec)
        entry["clip_id"] = str(entry.get("clip_id") or clip_id)
        entry["raw_yt_id"] = raw_yt_id
        entry["raw_start_s"] = round(raw_start_s, 3)
        entry["raw_end_s"] = round(raw_end_s, 3)
        grouped[season].append(entry)

    for season, items in grouped.items():
        items.sort(
            key=lambda c: (
                str(c.get("date") or ""),
                int(c.get("match_id") or 0),
                _inning_sort_key(str(c.get("inning") or "")),
                float(c.get("raw_start_s") or 0.0),
                str(c.get("clip_id") or ""),
            )
        )
    return dict(sorted(grouped.items()))


def _compute_cut_bounds(
    raw_start_s: float,
    raw_end_s: float,
    pad_before_s: float,
    pad_after_s: float,
) -> tuple[float, float, float]:
    """計算實際裁切區間與保留緩衝秒數，回傳 `(cut_start_s, cut_end_s, actual_pad_before_s)`。"""
    cut_start_s = round(max(0.0, raw_start_s - max(0.0, pad_before_s)), 3)
    cut_end_s = round(max(cut_start_s + 1.0, raw_end_s + max(0.0, pad_after_s)), 3)
    actual_pad_before = round(max(0.0, raw_start_s - cut_start_s), 3)
    return cut_start_s, cut_end_s, actual_pad_before


def _slice_meta_matches(
    meta_path: Path,
    slice_path: Path,
    *,
    raw_yt_id: str,
    cut_start_s: float,
    cut_end_s: float,
    pad_before_s: float,
    pad_after_s: float,
) -> Optional[float]:
    """檢查切片快取與 metadata 是否完全相符，命中時回傳實測時長。"""
    if not slice_path.is_file() or not meta_path.is_file() or slice_path.stat().st_size <= 0:
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if (
        meta.get("raw_yt_id") == raw_yt_id
        and abs(float(meta.get("cut_start_s", -1)) - cut_start_s) < 1e-3
        and abs(float(meta.get("cut_end_s", -1)) - cut_end_s) < 1e-3
        and abs(float(meta.get("pad_before_s", -1)) - pad_before_s) < 1e-3
        and abs(float(meta.get("pad_after_s", -1)) - pad_after_s) < 1e-3
    ):
        dur = float(meta.get("slice_duration_s") or 0.0)
        if dur > 0:
            return dur
    return None


def _transcode_standard_slice(
    src_path: Path,
    dest_path: Path,
    *,
    seek_start_s: float,
    duration_s: float,
    src_has_audio: Optional[bool] = None,
    ffmpeg_bin: str = "ffmpeg",
) -> float:
    """使用 FFmpeg 混合快尋精準裁切並轉碼為統一 720p/30fps/H.264/AAC 標準切片，回傳實測時長。"""
    resolved_ffmpeg = resolve_binary(ffmpeg_bin)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_name(
        f".{dest_path.stem}.tmp.{os.getpid()}_{threading.get_ident()}{dest_path.suffix}"
    )

    has_audio = src_has_audio if src_has_audio is not None else probe_media(src_path, timeout=30).has_audio
    pre_seek = max(0.0, seek_start_s - 5.0)
    post_seek = max(0.0, seek_start_s - pre_seek)

    vf = (
        "scale=1280:720:force_original_aspect_ratio=decrease,"
        "pad=1280:720:(ow-iw)/2:(oh-ih)/2,"
        "setsar=1,fps=30,format=yuv420p"
    )
    cmd = [
        resolved_ffmpeg,
        "-hide_banner",
        "-y",
        "-ss",
        f"{pre_seek:.3f}",
        "-i",
        str(src_path),
    ]
    if not has_audio:
        cmd.extend(
            [
                "-f",
                "lavfi",
                "-i",
                "anullsrc=channel_layout=stereo:sample_rate=48000",
            ]
        )
    cmd.extend(
        [
            "-ss",
            f"{post_seek:.3f}",
            "-t",
            f"{duration_s:.3f}",
            "-map",
            "0:v:0",
            "-map",
            "0:a:0" if has_audio else "1:a:0",
            "-vf",
            vf,
            "-c:v",
            "libx264",
            "-preset",
            "fast",
            "-crf",
            "21",
            "-g",
            "30",
            "-keyint_min",
            "30",
            "-sc_threshold",
            "0",
            "-video_track_timescale",
            "30000",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-ar",
            "48000",
            "-ac",
            "2",
            "-shortest",
            "-movflags",
            "+faststart",
            str(tmp_path),
        ]
    )
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        timeout=300,
    )
    if proc.returncode != 0 or not tmp_path.is_file() or tmp_path.stat().st_size <= 0:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        tail = (proc.stderr or "").strip()[-400:]
        raise RuntimeError(f"FFmpeg 切片失敗 ({src_path.name} -> {dest_path.name}): {tail}")

    os.replace(tmp_path, dest_path)
    out_fp = probe_media(dest_path, timeout=30)
    if not out_fp.has_video or out_fp.duration_s <= 0:
        raise RuntimeError(f"產出切片驗證失敗（無視訊或時長為 0）：{dest_path}")
    return round(float(out_fp.duration_s), 3)


def _download_raw_section(
    raw_yt_id: str,
    cut_start_s: float,
    cut_end_s: float,
    dest_path: Path,
    *,
    cookies_path: Optional[Path],
) -> tuple[bool, str]:
    """使用 yt-dlp 僅抓取目標區間小段；遇 bot 檢查立即回傳 (False, 'bot_check')。"""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_base = dest_path.with_name(f".{dest_path.stem}.tmp.{os.getpid()}")
    tmp_mp4 = Path(f"{tmp_base}.mp4")
    for p in dest_path.parent.glob(f"{tmp_base.name}*"):
        p.unlink(missing_ok=True)

    url = f"https://www.youtube.com/watch?v={raw_yt_id}"
    section_spec = f"*{cut_start_s:.3f}-{cut_end_s:.3f}"
    fmt = (
        "bestvideo[height<=720][vcodec^=avc1][ext=mp4]+bestaudio[ext=m4a]/"
        "best[height<=720][ext=mp4]/"
        "best[height<=720]/"
        "best"
    )
    cmd = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--no-warnings",
        "--no-part",
        "--merge-output-format",
        "mp4",
        "-f",
        fmt,
        "--download-sections",
        section_spec,
        "--force-keyframes-at-cuts",
        "-o",
        f"{tmp_base}.%(ext)s",
    ]
    if cookies_path is not None:
        cmd.extend(["--cookies", str(cookies_path)])
    cmd.append(url)

    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        timeout=300,
    )
    combined = f"{proc.stdout or ''}\n{proc.stderr or ''}"
    if proc.returncode != 0:
        for p in dest_path.parent.glob(f"{tmp_base.name}*"):
            p.unlink(missing_ok=True)
        if _is_bot_check_error(combined):
            return False, "bot_check"
        return False, combined.strip()[-300:]

    candidates = [p for p in dest_path.parent.glob(f"{tmp_base.name}*") if p.is_file() and p.stat().st_size > 0]
    if not candidates:
        return False, "yt-dlp 未產生輸出檔案"
    picked = tmp_mp4 if tmp_mp4.is_file() else candidates[0]
    os.replace(picked, dest_path)
    for p in candidates:
        if p != picked and p.exists():
            p.unlink(missing_ok=True)
    return True, "ok"


def _find_local_raw_video(raw_videos_dir: Path, raw_yt_id: str) -> Optional[Path]:
    if not raw_videos_dir.is_dir():
        return None
    for ext in (".mp4", ".mov", ".mkv", ".m4v"):
        candidate = raw_videos_dir / f"{raw_yt_id}{ext}"
        if candidate.is_file() and candidate.stat().st_size > 0:
            return candidate
    for p in raw_videos_dir.iterdir():
        if p.is_file() and p.suffix.lower() in (".mp4", ".mov", ".mkv", ".m4v") and raw_yt_id in p.stem:
            if p.stat().st_size > 0:
                return p
    return None


def compute_compilation_offsets(
    ordered_items: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], float]:
    """依切片順序與實測 `slice_duration_s` 累加計算每段偏移與合輯總時長。"""
    offset = 0.0
    mapped: list[dict[str, Any]] = []
    for item in ordered_items:
        slice_dur = round(float(item["slice_duration_s"]), 3)
        pad_before = round(float(item["actual_pad_before_s"]), 3)
        pad_after = round(float(item["pad_after_s"]), 3)
        raw_dur = round(max(1.0, float(item["raw_end_s"]) - float(item["raw_start_s"])), 3)
        start_s = round(offset + pad_before, 3)
        mapped.append(
            {
                "clip_id": item["clip_id"],
                "slice_offset_s": round(offset, 3),
                "slice_duration_s": slice_dur,
                "start_s": start_s,
                "duration_s": round(raw_dur, 1),
                "pad_before_s": pad_before,
                "pad_after_s": pad_after,
                "raw_yt_id": item["raw_yt_id"],
                "raw_start_s": round(float(item["raw_start_s"]), 3),
                "raw_end_s": round(float(item["raw_end_s"]), 3),
            }
        )
        offset += slice_dur
    return mapped, round(offset, 3)


def _concat_slices(
    slice_paths: list[Path],
    output_path: Path,
    *,
    ffmpeg_bin: str = "ffmpeg",
) -> float:
    """使用 concat demuxer 無損串接所有標準切片，回傳成片實測總時長。"""
    resolved_ffmpeg = resolve_binary(ffmpeg_bin)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = output_path.with_name(f".{output_path.stem}.tmp.{os.getpid()}{output_path.suffix}")

    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        suffix=".txt",
        delete=False,
    ) as tf:
        list_path = Path(tf.name)
        for sp in slice_paths:
            escaped = str(sp.resolve()).replace("\\", "/").replace("'", "'\\''")
            tf.write(f"file '{escaped}'\n")

    try:
        cmd = [
            resolved_ffmpeg,
            "-hide_banner",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(list_path),
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            str(tmp_out),
        ]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=600,
        )
        if proc.returncode != 0 or not tmp_out.is_file() or tmp_out.stat().st_size <= 0:
            if tmp_out.exists():
                tmp_out.unlink(missing_ok=True)
            tail = (proc.stderr or "").strip()[-400:]
            raise RuntimeError(f"FFmpeg 合併失敗 ({output_path.name}): {tail}")
    finally:
        list_path.unlink(missing_ok=True)

    os.replace(tmp_out, output_path)
    out_fp = probe_media(output_path, timeout=60)
    if not out_fp.has_video or out_fp.duration_s <= 0:
        raise RuntimeError(f"合輯母片驗證失敗：{output_path}")
    return round(float(out_fp.duration_s), 3)


def build_compilation_youtube_description(
    season: int,
    mapped_entries: list[dict[str, Any]],
    clip_lookup: dict[str, dict[str, Any]],
    *,
    volume_num: int = 1,
) -> str:
    """產出合規 YouTube 說明欄（僅含遮罩姓名與日期場次，嚴禁真名與本機路徑）。"""
    vol_suffix = f" Vol.{volume_num}" if volume_num >= 2 else ""
    lines = [
        f"台中小海盜 {season} 球季跑壘精華合輯母片{vol_suffix}（共 {len(mapped_entries)} 球）",
        "供網站內嵌連播使用（含每球前後緩衝秒數）。",
        "",
        "片段索引（僅顯示遮罩姓名）：",
    ]
    for idx, entry in enumerate(mapped_entries, start=1):
        rec = clip_lookup[entry["clip_id"]]
        ts = _format_mmss(entry["start_s"])
        masked = str(rec.get("masked_name") or "").strip()
        date_str = str(rec.get("date") or "").strip()
        opp = str(rec.get("opponent") or "").strip()
        inn = str(rec.get("inning") or "").strip()
        ev = str(rec.get("event_type") or "").strip()
        lines.append(f"{idx:03d}. [{ts}] {date_str} vs {opp} · {inn} {masked} {ev}")
    desc = "\n".join(lines)
    # YouTube description 上限 5000 字元
    if len(desc) > 4800:
        desc = desc[:4750].rstrip() + "\n…（其餘索引略，詳見網站對照表）"
    return desc


def resolve_next_compilation_id(
    registry: dict[str, Any],
    season: int,
) -> tuple[str, int]:
    """依對照表計算指定球季的下一卷 `compilation_id` 與卷號。

    - 該季尚無卷冊 -> `(str(season), 1)`
    - 已有 `str(season)`（視為第 1 卷）或 `{season}_volN` -> `(f"{season}_vol{max_vol + 1}", max_vol + 1)`
    """
    comp_map = registry.get("compilations") if isinstance(registry, dict) else None
    if not isinstance(comp_map, dict):
        return str(season), 1

    season_key = str(season)
    vol_pattern = re.compile(rf"^{re.escape(season_key)}_vol(\d+)$")
    max_vol = 0
    for key, comp in comp_map.items():
        if not isinstance(comp, dict):
            continue
        k_str = str(key)
        m = vol_pattern.match(k_str)
        if m:
            max_vol = max(max_vol, int(m.group(1)))
            continue
        if k_str == season_key:
            raw_vol = comp.get("volume")
            try:
                v_num = int(raw_vol) if raw_vol is not None else 1
            except (TypeError, ValueError):
                v_num = 1
            max_vol = max(max_vol, max(1, v_num))
            continue
        try:
            comp_season = int(comp.get("season") or 0)
        except (TypeError, ValueError):
            comp_season = 0
        if comp_season == int(season):
            raw_vol = comp.get("volume")
            try:
                v_num = int(raw_vol) if raw_vol is not None else 1
            except (TypeError, ValueError):
                v_num = 1
            max_vol = max(max_vol, max(1, v_num))

    if max_vol == 0:
        return season_key, 1
    next_vol = max_vol + 1
    return f"{season_key}_vol{next_vol}", next_vol


def _season_has_multiple_volumes(registry: dict[str, Any], season: int) -> bool:
    """檢查該球季是否已在對照表中登記多卷母片（含 `vol >= 2`）。"""
    comp_map = registry.get("compilations") if isinstance(registry, dict) else None
    if not isinstance(comp_map, dict):
        return False
    season_key = str(season)
    vol_pattern = re.compile(rf"^{re.escape(season_key)}_vol(\d+)$")
    matched = 0
    for key, comp in comp_map.items():
        if not isinstance(comp, dict):
            continue
        k_str = str(key)
        m = vol_pattern.match(k_str)
        if m and int(m.group(1)) >= 2:
            return True
        if k_str == season_key:
            matched += 1
        else:
            try:
                if int(comp.get("season") or 0) == int(season):
                    matched += 1
            except (TypeError, ValueError):
                pass
    return matched >= 2


def filter_unregistered_clips(
    registry: dict[str, Any],
    items: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], int]:
    """過濾出尚未在對照表登記（或缺少非空 `yt_id`）的新片段。"""
    clips_store = registry.get("clips") if isinstance(registry, dict) else None
    if not isinstance(clips_store, dict):
        return list(items), 0

    new_items: list[dict[str, Any]] = []
    already_registered = 0
    for rec in items:
        cid = str(rec.get("clip_id") or "")
        prev = clips_store.get(cid)
        if isinstance(prev, dict) and str(prev.get("yt_id") or "").strip():
            already_registered += 1
        else:
            new_items.append(rec)
    return new_items, already_registered


def is_season_fully_covered_in_registry(
    registry: dict[str, Any],
    season: int,
    items: list[dict[str, Any]],
) -> bool:
    """檢查指定球季的所有 `items` 是否皆已存在於對照表且具非空 `yt_id`。"""
    del season
    new_items, _ = filter_unregistered_clips(registry, items)
    return len(new_items) == 0


def is_season_registry_up_to_date(
    registry: dict[str, Any],
    season: int,
    mapped_entries: list[dict[str, Any]],
) -> bool:
    """檢查對照表是否已有完全相同的該季合輯與 yt_id（冪等防重複上傳）。"""
    comp_key = str(season)
    comp = registry.get("compilations", {}).get(comp_key)
    if not isinstance(comp, dict) or not str(comp.get("yt_id") or "").strip():
        return False
    yt_id = str(comp["yt_id"]).strip()
    existing_clips = {
        cid: c
        for cid, c in registry.get("clips", {}).items()
        if isinstance(c, dict) and str(c.get("compilation_id")) == comp_key
    }
    if len(existing_clips) != len(mapped_entries):
        return False
    for entry in mapped_entries:
        prev = existing_clips.get(entry["clip_id"])
        if not prev:
            return False
        if str(prev.get("yt_id") or "") != yt_id:
            return False
        if abs(float(prev.get("start_s", -999)) - float(entry["start_s"])) > 0.2:
            return False
    return True


def _update_compilation_in_registry(
    registry: dict[str, Any],
    *,
    compilation_id: str,
    season: int,
    yt_id: str,
    title: str,
    duration_s: float,
    mapped_entries: list[dict[str, Any]],
    volume: int = 1,
) -> None:
    """僅寫入／更新指定 `compilation_id` 的母片與所屬切片，絕不刪除同球季其他既有卷冊。"""
    comp_key = str(compilation_id)
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    registry["updated_at"] = now_iso
    registry.setdefault("compilations", {})[comp_key] = {
        "yt_id": yt_id,
        "title": title,
        "season": int(season),
        "volume": int(volume),
        "created_at": today_str,
        "clip_count": len(mapped_entries),
        "duration_s": round(float(duration_s), 3),
    }
    clips_store = registry.setdefault("clips", {})
    # 僅移除該 compilation_id 的舊項目，保留同球季其他卷冊
    for cid in [
        k
        for k, v in clips_store.items()
        if isinstance(v, dict) and str(v.get("compilation_id")) == comp_key
    ]:
        del clips_store[cid]
    for entry in mapped_entries:
        clips_store[entry["clip_id"]] = {
            "compilation_id": comp_key,
            "yt_id": yt_id,
            "start_s": entry["start_s"],
            "duration_s": entry["duration_s"],
            "slice_offset_s": entry["slice_offset_s"],
            "slice_duration_s": entry["slice_duration_s"],
            "pad_before_s": entry["pad_before_s"],
            "pad_after_s": entry["pad_after_s"],
            "raw_yt_id": entry["raw_yt_id"],
            "raw_start_s": entry["raw_start_s"],
            "raw_end_s": entry["raw_end_s"],
        }


def _update_season_in_registry(
    registry: dict[str, Any],
    season: int,
    yt_id: str,
    title: str,
    duration_s: float,
    mapped_entries: list[dict[str, Any]],
) -> None:
    _update_compilation_in_registry(
        registry,
        compilation_id=str(season),
        season=season,
        yt_id=yt_id,
        title=title,
        duration_s=duration_s,
        mapped_entries=mapped_entries,
        volume=1,
    )


def _build_slices_for_season(
    season: int,
    items: list[dict[str, Any]],
    *,
    raw_videos_dir: Path,
    slices_dir: Path,
    raw_sections_dir: Path,
    cookies_path: Optional[Path],
    pad_before_s: float,
    pad_after_s: float,
    workers: int = 3,
    dry_run: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    """為單一球季建立標準化切片快取。

    回傳 `(ready_items, missing_items, bot_check_hit)`。
    """
    slices_dir.mkdir(parents=True, exist_ok=True)
    raw_sections_dir.mkdir(parents=True, exist_ok=True)

    ready_by_id: dict[str, dict[str, Any]] = {}
    pending_local_by_vid: dict[str, list[tuple[dict[str, Any], float, float, float, Path, Path]]] = defaultdict(list)
    pending_remote: list[tuple[dict[str, Any], float, float, float, Path, Path]] = []

    for rec in items:
        cid = rec["clip_id"]
        raw_yt_id = rec["raw_yt_id"]
        cut_start_s, cut_end_s, actual_pad_before = _compute_cut_bounds(
            rec["raw_start_s"], rec["raw_end_s"], pad_before_s, pad_after_s
        )
        slice_path = slices_dir / f"{cid}.mp4"
        meta_path = slices_dir / f"{cid}.meta.json"
        cached_dur = _slice_meta_matches(
            meta_path,
            slice_path,
            raw_yt_id=raw_yt_id,
            cut_start_s=cut_start_s,
            cut_end_s=cut_end_s,
            pad_before_s=actual_pad_before,
            pad_after_s=pad_after_s,
        )
        if cached_dur is not None:
            ready_by_id[cid] = {
                **rec,
                "slice_path": slice_path,
                "slice_duration_s": cached_dur,
                "actual_pad_before_s": actual_pad_before,
                "pad_after_s": pad_after_s,
            }
            continue

        local_src = _find_local_raw_video(raw_videos_dir, raw_yt_id)
        if local_src is not None:
            pending_local_by_vid[raw_yt_id].append(
                (rec, cut_start_s, cut_end_s, actual_pad_before, slice_path, meta_path)
            )
        else:
            pending_remote.append(
                (rec, cut_start_s, cut_end_s, actual_pad_before, slice_path, meta_path)
            )

    print(
        f"[Season {season}] 總計 {len(items)} 筆｜"
        f"已快取 {len(ready_by_id)}｜"
        f"待切本機原片 {sum(len(v) for v in pending_local_by_vid.values())}（{len(pending_local_by_vid)} 支）｜"
        f"缺少本機原片 {len(pending_remote)}",
        flush=True,
    )

    if dry_run:
        missing_dry = [t[0] for t in pending_remote]
        return list(ready_by_id.values()), missing_dry, False

    # 1. 直接對本機／Drive G:\ 原片執行 FFmpeg 混合快尋平行裁切（免整檔複製）
    state_lock = threading.Lock()
    total_local_vids = len(pending_local_by_vid)
    print_lock = threading.Lock()

    def _process_local_video(
        v_idx: int,
        raw_yt_id: str,
        jobs: list[tuple[dict[str, Any], float, float, float, Path, Path]],
    ) -> None:
        local_src = _find_local_raw_video(raw_videos_dir, raw_yt_id)
        if local_src is None:
            with state_lock:
                pending_remote.extend(jobs)
            return
        with print_lock:
            print(
                f"  [{v_idx}/{total_local_vids}] 串流快尋裁切 {raw_yt_id}（{len(jobs)} 筆切片）…",
                flush=True,
            )
        src_has_audio = probe_media(local_src, timeout=30).has_audio
        for rec, cut_start_s, cut_end_s, actual_pad_before, slice_path, meta_path in jobs:
            cid = rec["clip_id"]
            dur_s = round(cut_end_s - cut_start_s, 3)
            actual_dur = _transcode_standard_slice(
                local_src,
                slice_path,
                seek_start_s=cut_start_s,
                duration_s=dur_s,
                src_has_audio=src_has_audio,
            )
            _atomic_write_json(
                meta_path,
                {
                    "clip_id": cid,
                    "raw_yt_id": raw_yt_id,
                    "cut_start_s": cut_start_s,
                    "cut_end_s": cut_end_s,
                    "pad_before_s": actual_pad_before,
                    "pad_after_s": pad_after_s,
                    "slice_duration_s": actual_dur,
                },
            )
            with state_lock:
                ready_by_id[cid] = {
                    **rec,
                    "slice_path": slice_path,
                    "slice_duration_s": actual_dur,
                    "actual_pad_before_s": actual_pad_before,
                    "pad_after_s": pad_after_s,
                }
            with print_lock:
                print(
                    f"    ✓ {cid} [{cut_start_s:.1f}s ~ {cut_end_s:.1f}s] -> {actual_dur:.2f}s",
                    flush=True,
                )

    max_workers = max(1, int(workers))
    if pending_local_by_vid:
        if max_workers == 1:
            for v_idx, (raw_yt_id, jobs) in enumerate(sorted(pending_local_by_vid.items()), start=1):
                _process_local_video(v_idx, raw_yt_id, jobs)
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
                futures = [
                    executor.submit(_process_local_video, v_idx, raw_yt_id, jobs)
                    for v_idx, (raw_yt_id, jobs) in enumerate(sorted(pending_local_by_vid.items()), start=1)
                ]
                for fut in concurrent.futures.as_completed(futures):
                    fut.result()

    # 2. 處理缺少本機原片之切片（優先讀取 raw_sections 快取，否則呼叫 yt-dlp）
    missing_items: list[dict[str, Any]] = []
    bot_check_hit = False
    for rec, cut_start_s, cut_end_s, actual_pad_before, slice_path, meta_path in pending_remote:
        cid = rec["clip_id"]
        raw_yt_id = rec["raw_yt_id"]
        sec_path = raw_sections_dir / f"{cid}.mp4"
        if not sec_path.is_file() or sec_path.stat().st_size <= 0:
            if bot_check_hit:
                missing_items.append(rec)
                continue
            print(f"    - 下載缺片區間 {cid} ({raw_yt_id} [{cut_start_s:.1f}s~{cut_end_s:.1f}s]) …", flush=True)
            ok, reason = _download_raw_section(
                raw_yt_id,
                cut_start_s,
                cut_end_s,
                sec_path,
                cookies_path=cookies_path,
            )
            if not ok:
                if reason == "bot_check":
                    print(
                        f"    [WARN] YouTube 要求登入驗證（bot check），停止下載剩餘缺片。"
                        f"請匯出 data/cookies.txt 後重跑。",
                        flush=True,
                    )
                    bot_check_hit = True
                else:
                    print(f"    [WARN] 區間下載失敗 ({cid}): {reason}", flush=True)
                missing_items.append(rec)
                continue

        sec_fp = probe_media(sec_path, timeout=30)
        target_dur = round(min(cut_end_s - cut_start_s, float(sec_fp.duration_s or (cut_end_s - cut_start_s))), 3)
        actual_dur = _transcode_standard_slice(
            sec_path,
            slice_path,
            seek_start_s=0.0,
            duration_s=target_dur,
        )
        _atomic_write_json(
            meta_path,
            {
                "clip_id": cid,
                "raw_yt_id": raw_yt_id,
                "cut_start_s": cut_start_s,
                "cut_end_s": cut_end_s,
                "pad_before_s": actual_pad_before,
                "pad_after_s": pad_after_s,
                "slice_duration_s": actual_dur,
            },
        )
        ready_by_id[cid] = {
            **rec,
            "slice_path": slice_path,
            "slice_duration_s": actual_dur,
            "actual_pad_before_s": actual_pad_before,
            "pad_after_s": pad_after_s,
        }

    ordered_ready = [ready_by_id[rec["clip_id"]] for rec in items if rec["clip_id"] in ready_by_id]
    return ordered_ready, missing_items, bot_check_hit


def main() -> int:
    parser = argparse.ArgumentParser(description="按球季打包跑壘（baserunning）精華合輯母片並上傳 YouTube")
    parser.add_argument("--catalog", type=str, default=str(DEFAULT_CATALOG_PATH))
    parser.add_argument("--raw-videos-dir", type=str, default=str(DEFAULT_RAW_VIDEOS_DIR))
    parser.add_argument("--registry", type=str, default=str(DEFAULT_REGISTRY_PATH))
    parser.add_argument("--cache-dir", type=str, default=str(DEFAULT_CACHE_DIR))
    parser.add_argument("--output-dir", type=str, default=str(DEFAULT_OUTPUT_DIR))
    parser.add_argument("--seasons", type=str, default=None, help="逗號分隔球季，例如 2024,2025,2026")
    parser.add_argument("--cookies", type=str, default=None, help="選填 YouTube Netscape cookies.txt 路徑")
    parser.add_argument("--pad-before", type=float, default=DEFAULT_PAD_BEFORE_S)
    parser.add_argument("--pad-after", type=float, default=DEFAULT_PAD_AFTER_S)
    parser.add_argument("--workers", type=int, default=3, help="本機原片平行裁切執行緒數（預設 3）")
    parser.add_argument(
        "--incremental",
        action="store_true",
        help="增量卷冊模式：跳過已登記舊片段，只將新球打包為下一卷母片（如 2026_vol2），絕不動既有母片",
    )
    parser.add_argument(
        "--min-new-clips",
        type=int,
        default=1,
        help="搭配 --incremental 使用，單季新增片段少於此門檻時略過不建新卷（預設 1）",
    )
    parser.add_argument("--skip-upload", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force-upload", action="store_true")
    args = parser.parse_args()

    if args.incremental and args.force_upload:
        print("[ERROR] --incremental 與 --force-upload 不可同時指定（增量模式不會覆蓋既有母片）", file=sys.stderr)
        return 1

    catalog_path = Path(args.catalog)
    raw_videos_dir = Path(args.raw_videos_dir)
    registry_path = Path(args.registry)
    cache_dir = Path(args.cache_dir)
    output_dir = Path(args.output_dir)
    seasons_filter: Optional[set[int]] = None
    if args.seasons:
        seasons_filter = {int(tok.strip()) for tok in args.seasons.split(",") if tok.strip()}

    cookies_path = resolve_cookies_path(args.cookies)
    mode_label = "增量卷冊模式 (--incremental)" if args.incremental else "單季整併模式"
    print(
        f"[INFO] 跑壘合輯打包啟動｜mode={mode_label}｜raw_videos_dir={raw_videos_dir}｜"
        f"cookies={'已偵測' if cookies_path else '無（僅用本機檔，缺片將提示）'}",
        flush=True,
    )

    by_season = collect_baserunning_clips_by_season(catalog_path, seasons=seasons_filter)
    if not by_season:
        print("[ERROR] private_clip_catalog.json 中找不到任何 baserunning 切片！", file=sys.stderr)
        return 1

    registry = load_registry(registry_path)
    slices_dir = cache_dir / "slices"
    raw_sections_dir = cache_dir / "raw_sections"
    youtube_service: Any = None
    summary: dict[str, Any] = {}

    for season, items in by_season.items():
        if args.incremental:
            target_items, already_registered = filter_unregistered_clips(registry, items)
            if len(target_items) == 0:
                print(
                    f"[Season {season}] 無新增未登記片段（已收錄 {already_registered} 筆），略過",
                    flush=True,
                )
                summary[str(season)] = {
                    "status": "no_new_clips",
                    "already_registered": already_registered,
                    "new_clips": 0,
                }
                continue
            min_new = max(1, int(args.min_new_clips))
            if len(target_items) < min_new:
                print(
                    f"[Season {season}] 新增 {len(target_items)} 筆低於門檻 --min-new-clips={min_new}"
                    f"（已收錄 {already_registered} 筆），暫不建新卷",
                    flush=True,
                )
                summary[str(season)] = {
                    "status": "below_threshold",
                    "already_registered": already_registered,
                    "new_clips": len(target_items),
                    "min_new_clips": min_new,
                }
                continue
            comp_id, vol_num = resolve_next_compilation_id(registry, season)
            print(
                f"[Season {season} -> {comp_id}] 增量打包 {len(target_items)} 筆新片段"
                f"（保留既有 {already_registered} 筆不動）",
                flush=True,
            )
        else:
            if not args.force_upload and _season_has_multiple_volumes(registry, season):
                if is_season_fully_covered_in_registry(registry, season, items):
                    print(
                        f"[Season {season}] 已有多卷母片且所有 {len(items)} 筆片段皆已收錄，略過",
                        flush=True,
                    )
                    summary[str(season)] = {
                        "status": "already_uploaded",
                        "clip_count": len(items),
                        "multi_volume": True,
                    }
                else:
                    new_items_cnt = len(filter_unregistered_clips(registry, items)[0])
                    print(
                        f"[Season {season}] 偵測到既有母片已採多卷制，且尚有 {new_items_cnt} 筆新片段；"
                        f"為避免覆蓋舊卷請改用 --incremental",
                        flush=True,
                    )
                    summary[str(season)] = {
                        "status": "use_incremental_recommended",
                        "new_clips": new_items_cnt,
                        "total": len(items),
                    }
                continue
            target_items = items
            comp_id = str(season)
            vol_num = 1

        ready_items, missing_items, bot_check_hit = _build_slices_for_season(
            season,
            target_items,
            raw_videos_dir=raw_videos_dir,
            slices_dir=slices_dir,
            raw_sections_dir=raw_sections_dir,
            cookies_path=cookies_path,
            pad_before_s=float(args.pad_before),
            pad_after_s=float(args.pad_after),
            workers=int(args.workers),
            dry_run=args.dry_run,
        )

        if args.dry_run:
            entry_sum: dict[str, Any] = {
                "status": "dry_run",
                "compilation_id": comp_id,
                "volume": vol_num,
                "total": len(target_items),
                "ready": len(ready_items),
                "missing_remote": len(missing_items),
                "missing_video_ids": sorted({m["raw_yt_id"] for m in missing_items}),
            }
            summary[comp_id if args.incremental else str(season)] = entry_sum
            continue

        if missing_items:
            miss_vids = sorted({m["raw_yt_id"] for m in missing_items})
            status = "needs_cookies" if bot_check_hit else "incomplete"
            print(
                f"[{comp_id}] 尚缺 {len(missing_items)} 筆片段（{len(miss_vids)} 支原片），"
                f"略過合併與上傳（status={status}）",
                flush=True,
            )
            summary[comp_id if args.incremental else str(season)] = {
                "status": status,
                "compilation_id": comp_id,
                "volume": vol_num,
                "total": len(target_items),
                "cached_ready": len(ready_items),
                "missing_clips": len(missing_items),
                "missing_video_ids": miss_vids,
            }
            continue

        mapped_entries, expected_dur = compute_compilation_offsets(ready_items)
        if not args.incremental and not args.force_upload and is_season_registry_up_to_date(registry, season, mapped_entries):
            yt_existing = registry["compilations"][str(season)]["yt_id"]
            print(f"[Season {season}] 對照表已是最新（yt_id={yt_existing}，{len(mapped_entries)} 筆），略過重複上傳", flush=True)
            summary[str(season)] = {
                "status": "already_uploaded",
                "yt_id": yt_existing,
                "clip_count": len(mapped_entries),
                "duration_s": expected_dur,
            }
            continue

        out_mp4 = output_dir / f"baserunning_{comp_id}.mp4"
        print(f"[{comp_id}] 合併 {len(ready_items)} 段切片 -> {out_mp4} …", flush=True)
        actual_dur = _concat_slices([it["slice_path"] for it in ready_items], out_mp4)
        drift = abs(actual_dur - expected_dur)
        print(
            f"[{comp_id}] 合併完成：實測 {actual_dur:.2f}s / 預估 {expected_dur:.2f}s（誤差 {drift:.2f}s）",
            flush=True,
        )
        if drift > MAX_CONCAT_DRIFT_S:
            raise RuntimeError(
                f"{comp_id} 合輯時長誤差 {drift:.2f}s 超過允許上限 {MAX_CONCAT_DRIFT_S:.2f}s"
            )

        vol_title_suffix = f" Vol.{vol_num}" if vol_num >= 2 else ""
        title = f"【台中小海盜】{season} 跑壘精華合輯母片{vol_title_suffix}（{len(mapped_entries)} 球）"
        clip_lookup = {rec["clip_id"]: rec for rec in target_items}
        desc = build_compilation_youtube_description(
            season,
            mapped_entries,
            clip_lookup,
            volume_num=vol_num,
        )

        if args.skip_upload:
            summary[comp_id if args.incremental else str(season)] = {
                "status": "built_skip_upload",
                "compilation_id": comp_id,
                "volume": vol_num,
                "output_path": str(out_mp4),
                "clip_count": len(mapped_entries),
                "duration_s": actual_dur,
                "drift_s": round(drift, 3),
            }
            continue

        if youtube_service is None:
            _load_env_if_available()
            _, youtube_service = build_drive_and_youtube_services(need_drive=False, need_youtube=True)
            _log_target_youtube_channel(youtube_service)

        print(f"[{comp_id}] 上傳不公開影片至 YouTube：{title} …", flush=True)
        resp = upload_video_to_youtube(
            youtube_service,
            out_mp4,
            title=title,
            description=desc,
            privacy_status="unlisted",
        )
        yt_id = str(resp.get("id") or "").strip()
        if not yt_id:
            raise RuntimeError(f"{comp_id} 上傳成功但未回傳影片 ID：{resp}")
        print(f"[{comp_id}] 上傳完成！yt_id={yt_id}", flush=True)

        _update_compilation_in_registry(
            registry,
            compilation_id=comp_id,
            season=season,
            yt_id=yt_id,
            title=title,
            duration_s=actual_dur,
            mapped_entries=mapped_entries,
            volume=vol_num,
        )
        _atomic_write_json(registry_path, registry)
        summary[comp_id if args.incremental else str(season)] = {
            "status": "uploaded",
            "compilation_id": comp_id,
            "volume": vol_num,
            "yt_id": yt_id,
            "clip_count": len(mapped_entries),
            "duration_s": actual_dur,
            "drift_s": round(drift, 3),
        }

    print("\n=== 跑壘合輯打包摘要 ===", flush=True)
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
