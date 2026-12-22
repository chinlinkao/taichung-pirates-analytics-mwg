"""多段賽事精華影片無損合併引擎 (src/highlights_merge.py)。

功能職責：
- 支援本機／Colab 掛載目錄（--local-dir，含 --stage-local-dir 兩段式本機暫存避開 FUSE）
  與 Google Drive API v3（--folder-id / --subfolder）雙模式合併。
- 匯出共用分段與暫存檔名判定函式（供 src/highlights_sync.py 共同引用以阻擋 P0 碎段誤傳）。
- 支援型態 A（mp4_segments/ 內分段）與型態 B（場次根目錄散落碎段）兩種未合併目錄結構；
  合併驗收通過後永久保留原始分段，型態 B 自動收攏移入 mp4_segments/。
- 內建落地完整性／穩定性閘門、三層權威排序（segments_manifest.json → 純文字 concat_list.txt
  → 自然數值檔名排序）、ffmpeg -c copy 無損串流合併（失敗自動回退重編碼）、
  ffprobe 強制驗收與 .merging.tmp.mp4 原子落地。
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

# 支援直接執行腳本時能匯入根目錄模組
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    load_dotenv = None

try:
    from googleapiclient.http import MediaFileUpload
except ImportError:  # pragma: no cover
    MediaFileUpload = None

# 本機／Colab 掛載模式維持純標準庫零依賴（與 src/highlights_match.py 保持一致）
KNOWN_VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".m4v", ".webm", ".avi"}
FOLDER_MIME = "application/vnd.google-apps.folder"
GOOGLE_DOC_MIME = "application/vnd.google-apps.document"
SEGMENT_SUBFOLDER_NAME = "mp4_segments"
IGNORED_SCAN_FOLDER_NAMES = {"uploaded", "mp4_segments", "segments", "tmp", "temp", ".git"}
UPLOAD_CHUNK_SIZE_BYTES = 16 * 1024 * 1024  # 16 MB
PA_CLIPS_MANIFEST_NAME = "pa_clips_manifest.json"
SEGMENTS_MANIFEST_NAME = "segments_manifest.json"
CONCAT_LIST_NAME = "concat_list.txt"

# 精準辨識單打席、拆分字母、多打席組合（連字號／底線）與 _segXX 歷史碎段，
# 並容許 Google Drive 下載副本後綴 ` (1)`；刻意不匹配純 `_part_2.mp4` 雙段主影片。
_SEGMENT_VIDEO_RE = re.compile(
    r"(?:_part_?(\d+)_PA_?(\d+)(?:([a-z])|[-_]PA_?\d+)?|_seg_?(\d{2,}))(?:\s*\(\d+\))?\.(mp4|mov|mkv|m4v)$",
    re.IGNORECASE,
)
_FALLBACK_PART_NUM_RE = re.compile(r"_part_?(\d+)(?:\s*\(\d+\))?\.(mp4|mov|mkv|m4v)$", re.IGNORECASE)
_MERGING_TMP_RE = re.compile(r"\.merging\.tmp\.", re.IGNORECASE)
_DUPLICATE_COPY_RE = re.compile(r"^(.+?)\s*\(\d+\)(\.[^.]+)$")
_CONCAT_LINE_RE = re.compile(r"^\s*file\s+(.+?)\s*$", re.IGNORECASE)
_NATURAL_TOKEN_RE = re.compile(r"(\d+)")


class MergeError(RuntimeError):
    """精華影片合併一般例外。"""


class MergeIntegrityError(MergeError):
    """合併前完整性／穩定性閘門失敗（缺段、0-byte、manifest 毀損或檔案未穩定）。"""


class MergeVerificationError(MergeError):
    """合併後 ffprobe 驗收失敗（缺音／視訊軌或時長誤差超標）。"""


def _load_env_if_available() -> None:
    if load_dotenv is not None:
        load_dotenv(override=False)


def _escape_drive_q(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


def is_segment_video_filename(name: str) -> bool:
    """判定檔名是否為分段碎段影片（絕不誤判 `..._part_2.mp4` 等主影片）。"""
    return bool(_SEGMENT_VIDEO_RE.search(name or ""))


def is_temp_merge_filename(name: str) -> bool:
    """判定檔名是否為合併過程暫存檔（如 `.{folder}.merging.tmp.mp4`）。"""
    raw = name or ""
    if _MERGING_TMP_RE.search(raw):
        return True
    return raw.startswith(".") and ".tmp." in raw.lower()


def is_main_highlight_video_filename(name: str) -> bool:
    """判定檔名是否為非分段、非暫存之合法主精華影片檔。"""
    raw = name or ""
    if Path(raw).suffix.lower() not in KNOWN_VIDEO_EXTENSIONS:
        return False
    if is_temp_merge_filename(raw):
        return False
    if is_segment_video_filename(raw):
        return False
    return True


def _is_any_video_filename(name: str) -> bool:
    raw = name or ""
    return Path(raw).suffix.lower() in KNOWN_VIDEO_EXTENSIONS and not is_temp_merge_filename(raw)


def _extract_basename_any_os(raw_path: str) -> str:
    """跨作業系統取檔名（處理 Linux `/tmp/...` 與 Windows `C:\\...` 路徑）。"""
    normalized = (raw_path or "").strip().replace("\\", "/")
    return normalized.rstrip("/").rsplit("/", 1)[-1]


def _safe_stage_dirname(folder_name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", folder_name or "stage").strip(" .")
    return cleaned or "stage"


def validate_pa_clips_manifest(raw_text: str, label: str = PA_CLIPS_MANIFEST_NAME) -> None:
    """驗證 `pa_clips_manifest.json` JSON 合法且 `clips` 非空。"""
    try:
        data = json.loads(raw_text.lstrip("\ufeff"))
    except json.JSONDecodeError as err:
        raise MergeIntegrityError(f"{label} JSON 解析失敗：{err}") from err
    if not isinstance(data, dict):
        raise MergeIntegrityError(f"{label} 根結構必須為物件 (dict)")
    clips = data.get("clips")
    if not isinstance(clips, list) or len(clips) == 0:
        raise MergeIntegrityError(f"{label} 缺少非空的 clips 清單")


def check_local_stability(
    paths: list[Path],
    min_stable_sec: float,
    now: Optional[float] = None,
) -> None:
    """檢查本地檔案最新修改時間是否已穩定超過指定秒數。"""
    if min_stable_sec <= 0 or not paths:
        return
    current = time.time() if now is None else now
    newest_age: Optional[float] = None
    newest_name = ""
    for p in paths:
        age = current - p.stat().st_mtime
        if newest_age is None or age < newest_age:
            newest_age = age
            newest_name = p.name
    if newest_age is not None and newest_age < min_stable_sec:
        raise MergeIntegrityError(
            f"檔案尚未穩定（{newest_name} 距今僅 {newest_age:.1f}s < {min_stable_sec:.1f}s），"
            "疑似雲端硬碟仍在同步中，已中止合併。"
        )


def check_drive_stability(
    items: list[dict[str, Any]],
    min_stable_sec: float,
    now: Optional[float] = None,
) -> None:
    """檢查 Google Drive 項目最新 `modifiedTime`（RFC3339）是否已穩定超過指定秒數。"""
    if min_stable_sec <= 0 or not items:
        return
    current = time.time() if now is None else now
    newest_age: Optional[float] = None
    newest_name = ""
    for item in items:
        raw_ts = str(item.get("modifiedTime") or "").strip()
        if not raw_ts:
            continue
        try:
            normalized = raw_ts[:-1] + "+00:00" if raw_ts.endswith("Z") else raw_ts
            dt_val = datetime.fromisoformat(normalized)
            if dt_val.tzinfo is None:
                dt_val = dt_val.replace(tzinfo=timezone.utc)
            age = current - dt_val.timestamp()
        except ValueError:
            continue
        if newest_age is None or age < newest_age:
            newest_age = age
            newest_name = str(item.get("name") or item.get("id") or "")
    if newest_age is not None and newest_age < min_stable_sec:
        raise MergeIntegrityError(
            f"Google Drive 檔案尚未穩定（{newest_name} 距今僅 {newest_age:.1f}s < {min_stable_sec:.1f}s），"
            "疑似仍在雲端上傳分段中，已略過合併以防競態。"
        )


def _natural_segment_sort_key(filename: str) -> tuple[Any, ...]:
    """三級自然數值排序鍵，防止超過 99 段時字典序錯亂。"""
    m = _SEGMENT_VIDEO_RE.search(filename)
    if m:
        part_s, pa_s, sub_letter, seg_s, _ext = m.groups()
        if part_s is not None and pa_s is not None:
            return (0, int(part_s), int(pa_s), (sub_letter or "").lower(), filename.lower(), filename)
        if seg_s is not None:
            return (1, int(seg_s), 0, "", filename.lower(), filename)
    m_part = _FALLBACK_PART_NUM_RE.search(filename)
    if m_part:
        return (2, int(m_part.group(1)), 0, "", filename.lower(), filename)
    tokens: list[tuple[int, int | str]] = []
    for tok in _NATURAL_TOKEN_RE.split(filename.lower()):
        if not tok:
            continue
        if tok.isdigit():
            tokens.append((0, int(tok)))
        else:
            tokens.append((1, tok))
    return (3, tuple(tokens), filename)


def _parse_concat_list_filenames(concat_list_text: str) -> list[str]:
    """從純文字 `concat_list.txt`（支援 UTF-8 / utf-8-sig）解析檔名 basename 清單。"""
    cleaned_text = concat_list_text.lstrip("\ufeff")
    filenames: list[str] = []
    for raw_line in cleaned_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        m = _CONCAT_LINE_RE.match(line)
        if not m:
            continue
        target = m.group(1).strip()
        if len(target) >= 2 and target[0] == "'" and target[-1] == "'":
            target = target[1:-1].replace("'\\''", "'")
        elif len(target) >= 2 and target[0] == '"' and target[-1] == '"':
            target = target[1:-1].replace('\\"', '"')
        basename = _extract_basename_any_os(target)
        if basename:
            filenames.append(basename)
    return filenames


def _check_all_present_and_nonzero(
    ordered_names: list[str],
    available_files: dict[str, int],
    source_label: str,
) -> None:
    missing: list[str] = []
    empty: list[str] = []
    for name in ordered_names:
        if name not in available_files:
            missing.append(name)
        elif available_files[name] <= 0:
            empty.append(name)
    if missing or empty:
        parts: list[str] = []
        if missing:
            sample = ", ".join(missing[:5])
            parts.append(f"缺少 {len(missing)} 檔（如 {sample}）")
        if empty:
            sample = ", ".join(empty[:5])
            parts.append(f"發現 {len(empty)} 支 0-byte 空檔（如 {sample}）")
        raise MergeIntegrityError(
            f"依 {source_label} 核對分段完整性失敗：{'；'.join(parts)}。已中止合併以防產出缺打席殘片。"
        )


def resolve_segment_order(
    available_files: dict[str, int],
    *,
    segments_manifest_data: Optional[dict[str, Any]] = None,
    concat_list_text: Optional[str] = None,
) -> tuple[list[str], str]:
    """三層權威排序演算法：segments_manifest.json → concat_list.txt → 自然數值檔名排序。"""
    # 第一順位：segments_manifest.json
    if segments_manifest_data is not None:
        if not isinstance(segments_manifest_data, dict):
            raise MergeIntegrityError("segments_manifest.json 根結構必須為物件 (dict)")
        segments = segments_manifest_data.get("segments")
        if not isinstance(segments, list) or len(segments) == 0:
            raise MergeIntegrityError("segments_manifest.json 缺少非空的 segments 清單")

        total_expected = segments_manifest_data.get("total_segments")
        if isinstance(total_expected, int) and not isinstance(total_expected, bool):
            if total_expected != len(segments):
                raise MergeIntegrityError(
                    f"segments_manifest.json total_segments ({total_expected}) "
                    f"與 segments 實際項目數 ({len(segments)}) 不符"
                )

        sortable_items: list[tuple[int, int, str]] = []
        for idx, seg in enumerate(segments):
            if not isinstance(seg, dict):
                raise MergeIntegrityError(f"segments_manifest.json 第 {idx} 筆不是物件")
            raw_part = seg.get("part")
            if raw_part is None or isinstance(raw_part, bool):
                raise MergeIntegrityError(f"segments_manifest.json 第 {idx} 筆缺少 part 編號")
            try:
                part_num = int(raw_part)
            except (TypeError, ValueError) as err:
                raise MergeIntegrityError(
                    f"segments_manifest.json 第 {idx} 筆 part 無法轉為整數：{raw_part!r}"
                ) from err
            raw_ref = str(seg.get("filename") or seg.get("path") or "").strip()
            basename = _extract_basename_any_os(raw_ref)
            if not basename:
                raise MergeIntegrityError(f"segments_manifest.json part={part_num} 缺少 filename/path")
            sortable_items.append((part_num, idx, basename))

        sortable_items.sort(key=lambda item: (item[0], item[1]))
        ordered = [item[2] for item in sortable_items]
        _check_all_present_and_nonzero(ordered, available_files, SEGMENTS_MANIFEST_NAME)
        return ordered, "segments_manifest"

    # 第二順位：純文字 concat_list.txt
    if concat_list_text is not None:
        ordered = _parse_concat_list_filenames(concat_list_text)
        if not ordered:
            raise MergeIntegrityError("concat_list.txt 解析結果為空，無法決定分段順序")
        _check_all_present_and_nonzero(ordered, available_files, CONCAT_LIST_NAME)
        return ordered, "concat_list"

    # 第三順位：自然數值檔名排序（自動剔除已存在原檔之 Google Drive 副本 ` (1)`）
    video_names = [name for name in available_files if _is_any_video_filename(name)]
    filtered_names: list[str] = []
    for name in sorted(video_names):
        dup_match = _DUPLICATE_COPY_RE.match(name)
        if dup_match:
            original_name = f"{dup_match.group(1)}{dup_match.group(2)}"
            if original_name in available_files:
                print(
                    f"  [WARN] 偵測到疑似重複副本，排序時自動略過：{name}（保留 {original_name}）",
                    flush=True,
                )
                continue
        filtered_names.append(name)

    if not filtered_names:
        raise MergeIntegrityError("找不到任何可用的分段影片檔")

    empty_files = [n for n in filtered_names if available_files[n] <= 0]
    if empty_files:
        sample = ", ".join(empty_files[:5])
        raise MergeIntegrityError(f"發現 {len(empty_files)} 支 0-byte 分段空檔（如 {sample}），已中止合併。")

    ordered = sorted(filtered_names, key=_natural_segment_sort_key)
    return ordered, "natural_filename"


def write_safe_concat_list(segment_paths: list[Path], dest_path: Path) -> Path:
    """於指定路徑寫入 UTF-8 無 BOM 安全 `concat_list.txt`（絕對路徑＋單引號跳脫）。"""
    lines: list[str] = []
    for seg_path in segment_paths:
        abs_posix = seg_path.resolve().as_posix()
        escaped = abs_posix.replace("'", "'\\''")
        lines.append(f"file '{escaped}'")
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    dest_path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return dest_path


def _resolve_media_binary(binary_name: str) -> str:
    found = shutil.which(binary_name)
    if not found:
        raise MergeError(f"系統找不到必要工具 `{binary_name}`，請先安裝 ffmpeg/ffprobe 並加入 PATH。")
    return found


def probe_video_info(video_path: Path, ffprobe_bin: str = "ffprobe") -> dict[str, Any]:
    """透過 ffprobe 取得影片大小、視訊／音訊軌存在性與總時長。"""
    resolved_bin = _resolve_media_binary(ffprobe_bin)
    cmd = [
        resolved_bin,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(video_path),
    ]
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if res.returncode != 0:
        raise MergeVerificationError(
            f"ffprobe 讀取失敗 ({video_path.name}): {(res.stderr or '').strip()[:400]}"
        )
    try:
        info = json.loads(res.stdout or "{}")
    except json.JSONDecodeError as err:
        raise MergeVerificationError(f"ffprobe 輸出 JSON 解析失敗 ({video_path.name}): {err}") from err

    streams = info.get("streams") or []
    fmt = info.get("format") or {}
    has_video = any(s.get("codec_type") == "video" for s in streams)
    has_audio = any(s.get("codec_type") == "audio" for s in streams)
    duration_sec = 0.0
    raw_dur = fmt.get("duration")
    if raw_dur is not None:
        try:
            duration_sec = float(raw_dur)
        except (TypeError, ValueError):
            duration_sec = 0.0
    if duration_sec <= 0.0:
        stream_durs = []
        for s in streams:
            try:
                if s.get("duration") is not None:
                    stream_durs.append(float(s["duration"]))
            except (TypeError, ValueError):
                pass
        if stream_durs:
            duration_sec = max(stream_durs)

    size_bytes = video_path.stat().st_size if video_path.exists() else 0
    return {
        "size_bytes": size_bytes,
        "has_video": has_video,
        "has_audio": has_audio,
        "duration_sec": duration_sec,
    }


def verify_merged_output(
    output_path: Path,
    segment_paths: list[Path],
    ffprobe_bin: str = "ffprobe",
) -> dict[str, Any]:
    """強制驗收合併成品：檔案非空、同時具 video 與 audio 軌、總時長誤差在合理範圍內。"""
    if not output_path.exists() or output_path.stat().st_size <= 0:
        raise MergeVerificationError(f"合併成品不存在或為 0 byte：{output_path}")

    out_info = probe_video_info(output_path, ffprobe_bin=ffprobe_bin)
    if not out_info["has_video"]:
        raise MergeVerificationError(f"合併成品缺少視訊軌 (video stream)：{output_path.name}")
    if not out_info["has_audio"]:
        raise MergeVerificationError(f"合併成品缺少音訊軌 (audio stream)：{output_path.name}")
    actual_duration = float(out_info["duration_sec"])
    if actual_duration <= 0.0:
        raise MergeVerificationError(f"合併成品時長無效 ({actual_duration}s)：{output_path.name}")

    max_workers = min(8, max(1, os.cpu_count() or 4))
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        seg_infos = list(pool.map(lambda p: probe_video_info(p, ffprobe_bin=ffprobe_bin), segment_paths))
    expected_duration = sum(float(i["duration_sec"]) for i in seg_infos)

    tolerance_sec = max(5.0, expected_duration * 0.02)
    diff_sec = abs(actual_duration - expected_duration)
    if diff_sec > tolerance_sec:
        raise MergeVerificationError(
            f"合併成品時長驗收失敗：成品 {actual_duration:.2f}s vs 分段加總 {expected_duration:.2f}s "
            f"(誤差 {diff_sec:.2f}s > 容許 {tolerance_sec:.2f}s)"
        )

    return {
        "size_bytes": int(out_info["size_bytes"]),
        "actual_duration_sec": round(actual_duration, 3),
        "expected_duration_sec": round(expected_duration, 3),
        "diff_sec": round(diff_sec, 3),
        "tolerance_sec": round(tolerance_sec, 3),
    }


def run_ffmpeg_concat(
    concat_list_path: Path,
    output_path: Path,
    *,
    allow_reencode_fallback: bool = True,
    ffmpeg_bin: str = "ffmpeg",
) -> str:
    """執行 ffmpeg concat：優先 `-c copy` 無損合併，失敗時可視設定回退重編碼。"""
    resolved_bin = _resolve_media_binary(ffmpeg_bin)
    copy_cmd = [
        resolved_bin,
        "-hide_banner",
        "-y",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(concat_list_path),
        "-c",
        "copy",
        "-movflags",
        "+faststart",
        str(output_path),
    ]
    copy_res = subprocess.run(
        copy_cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if copy_res.returncode == 0:
        return "copy"

    copy_err_tail = (copy_res.stderr or "").strip()[-500:]
    if not allow_reencode_fallback:
        raise MergeError(f"ffmpeg -c copy 無損合併失敗（已停用重編碼備援）：{copy_err_tail}")

    print(
        f"  [WARN] ffmpeg -c copy 失敗，自動回退重編碼模式 (libx264/aac)：{copy_err_tail[:200]}",
        flush=True,
    )
    reencode_cmd = [
        resolved_bin,
        "-hide_banner",
        "-y",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(concat_list_path),
        "-c:v",
        "libx264",
        "-preset",
        "fast",
        "-crf",
        "20",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-ar",
        "44100",
        "-ac",
        "2",
        "-movflags",
        "+faststart",
        str(output_path),
    ]
    re_res = subprocess.run(
        reencode_cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if re_res.returncode != 0:
        re_err_tail = (re_res.stderr or "").strip()[-500:]
        raise MergeError(f"ffmpeg 重編碼備援亦失敗：{re_err_tail}")
    return "reencode"


def _copy_file_atomic_to_dest(src_path: Path, final_dest: Path) -> Path:
    """先分塊寫入目標同層 `.{name}.merging.tmp.mp4` 並 fsync，再原子替換。"""
    final_dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_dest = final_dest.parent / f".{final_dest.stem}.merging.tmp{final_dest.suffix}"
    try:
        with open(src_path, "rb") as src_fh, open(tmp_dest, "wb") as dst_fh:
            shutil.copyfileobj(src_fh, dst_fh, length=UPLOAD_CHUNK_SIZE_BYTES)
            dst_fh.flush()
            os.fsync(dst_fh.fileno())
        os.replace(tmp_dest, final_dest)
        return final_dest
    except Exception:
        if tmp_dest.exists():
            try:
                tmp_dest.unlink()
            except OSError:
                pass
        raise


def _consolidate_type_b_local(folder_dir: Path, segment_filenames: list[str]) -> int:
    """將型態 B 根目錄散落碎段與對應 manifest/concat_list 移入 mp4_segments/（絕不刪除）。"""
    seg_dir = folder_dir / SEGMENT_SUBFOLDER_NAME
    seg_dir.mkdir(parents=True, exist_ok=True)
    moved = 0

    candidates: list[str] = list(dict.fromkeys(segment_filenames))
    for aux_name in (CONCAT_LIST_NAME, SEGMENTS_MANIFEST_NAME):
        if (folder_dir / aux_name).is_file():
            candidates.append(aux_name)

    for name in candidates:
        src = folder_dir / name
        if not src.is_file():
            continue
        dst = seg_dir / name
        if dst.exists():
            print(f"  [WARN] 收攏目標已存在，保留原檔不覆蓋：{dst}", flush=True)
            continue
        shutil.move(str(src), str(dst))
        moved += 1
    return moved


def _read_text_auto_utf8(path: Path) -> str:
    return path.read_text(encoding="utf-8-sig")


def _detect_local_folder_plan(folder_dir: Path, *, force: bool = False) -> dict[str, Any]:
    """檢查單一本地場次資料夾的冪等狀態與目錄型態（型態 A / 型態 B）。"""
    root_entries = [p for p in folder_dir.iterdir()]
    root_files = {p.name: p for p in root_entries if p.is_file()}
    uploaded_dir = folder_dir / "uploaded"
    uploaded_main = (
        [p.name for p in uploaded_dir.iterdir() if p.is_file() and is_main_highlight_video_filename(p.name)]
        if uploaded_dir.is_dir()
        else []
    )
    root_main = [name for name in root_files if is_main_highlight_video_filename(name)]

    if (root_main or uploaded_main) and not force:
        existing_label = (root_main + uploaded_main)[0]
        return {
            "status": "skipped",
            "reason": f"已有主精華影片：{existing_label}",
            "layout_type": None,
        }

    # 型態 A：存在 mp4_segments/ 且含影片檔
    seg_dir = folder_dir / SEGMENT_SUBFOLDER_NAME
    if seg_dir.is_dir():
        seg_files = {
            p.name: p for p in seg_dir.iterdir() if p.is_file() and _is_any_video_filename(p.name)
        }
        if seg_files:
            return {
                "status": "pending",
                "layout_type": "type_a",
                "segment_dir": seg_dir,
                "available_files": {name: p.stat().st_size for name, p in seg_files.items()},
                "segment_paths_map": seg_files,
                "segments_manifest_path": (
                    seg_dir / SEGMENTS_MANIFEST_NAME
                    if (seg_dir / SEGMENTS_MANIFEST_NAME).is_file()
                    else (
                        folder_dir / SEGMENTS_MANIFEST_NAME
                        if (folder_dir / SEGMENTS_MANIFEST_NAME).is_file()
                        else None
                    )
                ),
                "concat_list_path": (
                    seg_dir / CONCAT_LIST_NAME
                    if (seg_dir / CONCAT_LIST_NAME).is_file()
                    else (
                        folder_dir / CONCAT_LIST_NAME
                        if (folder_dir / CONCAT_LIST_NAME).is_file()
                        else None
                    )
                ),
                "pa_clips_manifest_path": (
                    folder_dir / PA_CLIPS_MANIFEST_NAME
                    if (folder_dir / PA_CLIPS_MANIFEST_NAME).is_file()
                    else None
                ),
            }

    # 型態 B：根目錄散落碎段
    root_segs = {
        name: p for name, p in root_files.items() if is_segment_video_filename(name)
    }
    if root_segs:
        return {
            "status": "pending",
            "layout_type": "type_b",
            "segment_dir": folder_dir,
            "available_files": {name: p.stat().st_size for name, p in root_segs.items()},
            "segment_paths_map": root_segs,
            "segments_manifest_path": (
                folder_dir / SEGMENTS_MANIFEST_NAME
                if (folder_dir / SEGMENTS_MANIFEST_NAME).is_file()
                else None
            ),
            "concat_list_path": (
                folder_dir / CONCAT_LIST_NAME
                if (folder_dir / CONCAT_LIST_NAME).is_file()
                else None
            ),
            "pa_clips_manifest_path": (
                folder_dir / PA_CLIPS_MANIFEST_NAME
                if (folder_dir / PA_CLIPS_MANIFEST_NAME).is_file()
                else None
            ),
        }

    return {"status": "skipped", "reason": "無待合併分段影片", "layout_type": None}


def _merge_single_local_folder(
    folder_dir: Path,
    *,
    dry_run: bool = False,
    force: bool = False,
    allow_reencode_fallback: bool = True,
    min_stable_sec: float = 0.0,
    stage_local_dir: Optional[Path] = None,
) -> dict[str, Any]:
    folder_name = folder_dir.name
    plan = _detect_local_folder_plan(folder_dir, force=force)
    if plan["status"] == "skipped":
        return {
            "folder_name": folder_name,
            "status": "skipped",
            "reason": plan["reason"],
            "layout_type": None,
        }

    layout_type = plan["layout_type"]
    pa_manifest_path: Optional[Path] = plan["pa_clips_manifest_path"]
    seg_manifest_path: Optional[Path] = plan["segments_manifest_path"]
    concat_path: Optional[Path] = plan["concat_list_path"]
    seg_paths_map: dict[str, Path] = plan["segment_paths_map"]

    # 穩定性閘門（僅在非 dry_run 或明確要求時檢核）
    paths_to_check = list(seg_paths_map.values())
    for opt_p in (pa_manifest_path, seg_manifest_path, concat_path):
        if opt_p is not None:
            paths_to_check.append(opt_p)
    if min_stable_sec > 0 and not dry_run:
        check_local_stability(paths_to_check, min_stable_sec)

    # 驗證 pa_clips_manifest.json（若存在）
    if pa_manifest_path is not None:
        validate_pa_clips_manifest(_read_text_auto_utf8(pa_manifest_path), pa_manifest_path.name)

    seg_manifest_data: Optional[dict[str, Any]] = None
    if seg_manifest_path is not None:
        try:
            seg_manifest_data = json.loads(_read_text_auto_utf8(seg_manifest_path))
        except json.JSONDecodeError as err:
            raise MergeIntegrityError(f"{seg_manifest_path.name} JSON 解析失敗：{err}") from err

    concat_text: Optional[str] = None
    if seg_manifest_data is None and concat_path is not None:
        concat_text = _read_text_auto_utf8(concat_path)

    ordered_names, order_source = resolve_segment_order(
        plan["available_files"],
        segments_manifest_data=seg_manifest_data,
        concat_list_text=concat_text,
    )
    total_bytes = sum(plan["available_files"][n] for n in ordered_names)
    total_mb = total_bytes / (1024 * 1024)
    final_output = folder_dir / f"{folder_name}.mp4"

    if dry_run:
        print(
            f"  [DRY-RUN] 待合併 ({'型態 B 根目錄碎段' if layout_type == 'type_b' else '型態 A mp4_segments'})："
            f"{folder_name} | 分段數={len(ordered_names)} ({total_mb:.1f} MB) | 排序來源={order_source}",
            flush=True,
        )
        return {
            "folder_name": folder_name,
            "status": "dry_run",
            "layout_type": layout_type,
            "segment_count": len(ordered_names),
            "order_source": order_source,
            "total_size_mb": round(total_mb, 2),
            "output_path": str(final_output),
        }

    print(
        f"\n  [MERGE] 開始合併 ({'型態 B' if layout_type == 'type_b' else '型態 A'})：{folder_name} "
        f"| {len(ordered_names)} 段 ({total_mb:.1f} MB) | 排序={order_source}",
        flush=True,
    )

    tmp_output = folder_dir / f".{folder_name}.merging.tmp.mp4"
    mode_used = ""
    verify_stats: dict[str, Any] = {}
    moved_count = 0

    if stage_local_dir is not None:
        stage_folder = stage_local_dir / _safe_stage_dirname(folder_name)
        try:
            stage_segs_dir = stage_folder / "segs"
            stage_segs_dir.mkdir(parents=True, exist_ok=True)
            print(f"    [STAGE] 複製 {len(ordered_names)} 段至本機暫存：{stage_segs_dir}", flush=True)
            staged_paths: list[Path] = []
            for name in ordered_names:
                dst_seg = stage_segs_dir / name
                shutil.copy2(seg_paths_map[name], dst_seg)
                staged_paths.append(dst_seg)

            safe_concat = write_safe_concat_list(staged_paths, stage_folder / "safe_concat_list.txt")
            staged_output = stage_folder / f"{folder_name}.mp4"
            mode_used = run_ffmpeg_concat(
                safe_concat,
                staged_output,
                allow_reencode_fallback=allow_reencode_fallback,
            )
            verify_stats = verify_merged_output(staged_output, staged_paths)
            _copy_file_atomic_to_dest(staged_output, final_output)
        finally:
            shutil.rmtree(stage_folder, ignore_errors=True)
    else:
        source_paths = [seg_paths_map[name] for name in ordered_names]
        try:
            with tempfile.TemporaryDirectory(prefix="pirates_merge_") as tmp_dir:
                safe_concat = write_safe_concat_list(source_paths, Path(tmp_dir) / "safe_concat_list.txt")
                mode_used = run_ffmpeg_concat(
                    safe_concat,
                    tmp_output,
                    allow_reencode_fallback=allow_reencode_fallback,
                )
            verify_stats = verify_merged_output(tmp_output, source_paths)
            os.replace(tmp_output, final_output)
        finally:
            if tmp_output.exists():
                try:
                    tmp_output.unlink()
                except OSError:
                    pass

    if layout_type == "type_b":
        moved_count = _consolidate_type_b_local(folder_dir, ordered_names)
        print(f"    [CLEANUP] 型態 B 已自動收攏 {moved_count} 檔至 {SEGMENT_SUBFOLDER_NAME}/（永久保留）", flush=True)

    print(
        f"    [OK] 完成：{final_output.name} | 模式={mode_used} | "
        f"時長={verify_stats['actual_duration_sec']}s (誤差 {verify_stats['diff_sec']}s) | "
        f"大小={verify_stats['size_bytes'] / (1024 * 1024):.1f} MB",
        flush=True,
    )
    return {
        "folder_name": folder_name,
        "status": "merged",
        "layout_type": layout_type,
        "segment_count": len(ordered_names),
        "order_source": order_source,
        "mode": mode_used,
        "output_path": str(final_output),
        "consolidated_files": moved_count,
        "verification": verify_stats,
    }


def _ensure_drive_subfolder(drive_service: Any, parent_folder_id: str, name: str) -> str:
    query = (
        f"'{_escape_drive_q(parent_folder_id)}' in parents "
        f"and name = '{_escape_drive_q(name)}' and mimeType = '{FOLDER_MIME}' and trashed = false"
    )
    resp = (
        drive_service.files()
        .list(
            q=query,
            spaces="drive",
            fields="files(id, name)",
            pageSize=10,
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        )
        .execute()
    )
    files = resp.get("files", [])
    if files:
        return str(files[0]["id"])
    created = (
        drive_service.files()
        .create(
            body={"name": name, "mimeType": FOLDER_MIME, "parents": [parent_folder_id]},
            fields="id",
            supportsAllDrives=True,
        )
        .execute()
    )
    return str(created["id"])


def _consolidate_type_b_drive(
    drive_service: Any,
    folder_id: str,
    items_to_move: list[dict[str, Any]],
) -> int:
    """Drive API 零流量將型態 B 散落碎段與對應 manifest/concat_list 移入 mp4_segments/。"""
    if not items_to_move:
        return 0
    seg_folder_id = _ensure_drive_subfolder(drive_service, folder_id, SEGMENT_SUBFOLDER_NAME)
    moved = 0
    for item in items_to_move:
        drive_service.files().update(
            fileId=str(item["id"]),
            addParents=seg_folder_id,
            removeParents=folder_id,
            fields="id, parents",
            supportsAllDrives=True,
        ).execute()
        moved += 1
    return moved


def _upload_merged_file_to_drive(
    drive_service: Any,
    parent_folder_id: str,
    file_path: Path,
    file_name: str,
) -> dict[str, Any]:
    if MediaFileUpload is None:
        raise MergeError("尚未安裝 google-api-python-client，無法上傳合併成品至 Google Drive。")
    media = MediaFileUpload(
        str(file_path),
        mimetype="video/mp4",
        chunksize=UPLOAD_CHUNK_SIZE_BYTES,
        resumable=True,
    )
    request = drive_service.files().create(
        body={"name": file_name, "parents": [parent_folder_id]},
        media_body=media,
        fields="id, name, size",
        supportsAllDrives=True,
    )
    response: Optional[dict[str, Any]] = None
    while response is None:
        status, response = request.next_chunk()
        if status is not None:
            print(f"    上傳 Drive 進度: {int(status.progress() * 100)}%", flush=True)
    return response


def _is_plain_text_drive_file(item: dict[str, Any], target_name: str) -> bool:
    name = str(item.get("name") or "")
    if name.lower().endswith(".gdoc"):
        return False
    if str(item.get("mimeType") or "") == GOOGLE_DOC_MIME:
        return False
    return name == target_name


def _merge_single_drive_folder(
    drive_service: Any,
    folder_item: dict[str, Any],
    *,
    dry_run: bool = False,
    force: bool = False,
    allow_reencode_fallback: bool = True,
    min_stable_sec: float = 0.0,
) -> dict[str, Any]:
    from src.highlights_sync import _list_drive_children, download_drive_file

    folder_id = str(folder_item["id"])
    folder_name = str(folder_item["name"])
    children = _list_drive_children(drive_service, folder_id)

    root_files = [c for c in children if c.get("mimeType") != FOLDER_MIME]
    subfolders = {
        str(c.get("name") or ""): c for c in children if c.get("mimeType") == FOLDER_MIME
    }

    root_main = [str(c["name"]) for c in root_files if is_main_highlight_video_filename(str(c.get("name") or ""))]
    uploaded_main: list[str] = []
    if "uploaded" in subfolders:
        for uc in _list_drive_children(drive_service, str(subfolders["uploaded"]["id"])):
            if uc.get("mimeType") != FOLDER_MIME and is_main_highlight_video_filename(str(uc.get("name") or "")):
                uploaded_main.append(str(uc["name"]))

    if (root_main or uploaded_main) and not force:
        return {
            "folder_name": folder_name,
            "status": "skipped",
            "reason": f"已有主精華影片：{(root_main + uploaded_main)[0]}",
            "layout_type": None,
        }

    layout_type: Optional[str] = None
    seg_items_map: dict[str, dict[str, Any]] = {}
    seg_manifest_item: Optional[dict[str, Any]] = None
    concat_item: Optional[dict[str, Any]] = None
    stability_items: list[dict[str, Any]] = list(root_files)
    pa_manifest_item = next(
        (c for c in root_files if _is_plain_text_drive_file(c, PA_CLIPS_MANIFEST_NAME)),
        None,
    )

    # 型態 A 優先檢查
    if SEGMENT_SUBFOLDER_NAME in subfolders:
        seg_children = _list_drive_children(drive_service, str(subfolders[SEGMENT_SUBFOLDER_NAME]["id"]))
        stability_items.extend(c for c in seg_children if c.get("mimeType") != FOLDER_MIME)
        seg_vids = {
            str(c["name"]): c
            for c in seg_children
            if c.get("mimeType") != FOLDER_MIME and _is_any_video_filename(str(c.get("name") or ""))
        }
        if seg_vids:
            layout_type = "type_a"
            seg_items_map = seg_vids
            seg_manifest_item = next(
                (c for c in seg_children if _is_plain_text_drive_file(c, SEGMENTS_MANIFEST_NAME)),
                None,
            ) or next(
                (c for c in root_files if _is_plain_text_drive_file(c, SEGMENTS_MANIFEST_NAME)),
                None,
            )
            concat_item = next(
                (c for c in seg_children if _is_plain_text_drive_file(c, CONCAT_LIST_NAME)),
                None,
            ) or next(
                (c for c in root_files if _is_plain_text_drive_file(c, CONCAT_LIST_NAME)),
                None,
            )

    # 型態 B
    if layout_type is None:
        root_segs = {
            str(c["name"]): c
            for c in root_files
            if is_segment_video_filename(str(c.get("name") or ""))
        }
        if root_segs:
            layout_type = "type_b"
            seg_items_map = root_segs
            seg_manifest_item = next(
                (c for c in root_files if _is_plain_text_drive_file(c, SEGMENTS_MANIFEST_NAME)),
                None,
            )
            concat_item = next(
                (c for c in root_files if _is_plain_text_drive_file(c, CONCAT_LIST_NAME)),
                None,
            )

    if layout_type is None:
        return {"folder_name": folder_name, "status": "skipped", "reason": "無待合併分段影片", "layout_type": None}

    # 防競態穩定閘門：兩份 Manifest 尚未同時齊全時，才檢查最新修改時間是否已穩定
    if min_stable_sec > 0 and not (seg_manifest_item is not None and pa_manifest_item is not None):
        check_drive_stability(stability_items, min_stable_sec)

    available_files = {
        name: int(item["size"]) if item.get("size") is not None else 1
        for name, item in seg_items_map.items()
    }

    with tempfile.TemporaryDirectory(prefix="pirates_drv_merge_") as tmp_dir:
        tmp_root = Path(tmp_dir)

        if pa_manifest_item is not None:
            pa_tmp = tmp_root / PA_CLIPS_MANIFEST_NAME
            download_drive_file(drive_service, str(pa_manifest_item["id"]), pa_tmp)
            validate_pa_clips_manifest(_read_text_auto_utf8(pa_tmp), PA_CLIPS_MANIFEST_NAME)

        seg_manifest_data: Optional[dict[str, Any]] = None
        if seg_manifest_item is not None:
            sm_tmp = tmp_root / SEGMENTS_MANIFEST_NAME
            download_drive_file(drive_service, str(seg_manifest_item["id"]), sm_tmp)
            try:
                seg_manifest_data = json.loads(_read_text_auto_utf8(sm_tmp))
            except json.JSONDecodeError as err:
                raise MergeIntegrityError(f"{SEGMENTS_MANIFEST_NAME} JSON 解析失敗：{err}") from err

        concat_text: Optional[str] = None
        if seg_manifest_data is None and concat_item is not None:
            cl_tmp = tmp_root / CONCAT_LIST_NAME
            download_drive_file(drive_service, str(concat_item["id"]), cl_tmp)
            concat_text = _read_text_auto_utf8(cl_tmp)

        ordered_names, order_source = resolve_segment_order(
            available_files,
            segments_manifest_data=seg_manifest_data,
            concat_list_text=concat_text,
        )
        total_mb = sum(available_files[n] for n in ordered_names) / (1024 * 1024)
        output_name = f"{folder_name}.mp4"

        if dry_run:
            print(
                f"  [DRY-RUN] (Drive) 待合併 ({'型態 B' if layout_type == 'type_b' else '型態 A'})："
                f"{folder_name} | 分段數={len(ordered_names)} ({total_mb:.1f} MB) | 排序來源={order_source}",
                flush=True,
            )
            return {
                "folder_name": folder_name,
                "status": "dry_run",
                "layout_type": layout_type,
                "segment_count": len(ordered_names),
                "order_source": order_source,
                "total_size_mb": round(total_mb, 2),
                "output_name": output_name,
            }

        print(
            f"\n  [MERGE] (Drive) 開始合併 ({'型態 B' if layout_type == 'type_b' else '型態 A'})：{folder_name} "
            f"| {len(ordered_names)} 段 ({total_mb:.1f} MB) | 排序={order_source}",
            flush=True,
        )
        segs_dl_dir = tmp_root / "segs"
        segs_dl_dir.mkdir(parents=True, exist_ok=True)
        local_seg_paths: list[Path] = []
        for idx, name in enumerate(ordered_names, start=1):
            dest = segs_dl_dir / name
            print(f"    下載分段 [{idx}/{len(ordered_names)}]：{name}", flush=True)
            download_drive_file(drive_service, str(seg_items_map[name]["id"]), dest)
            local_seg_paths.append(dest)

        safe_concat = write_safe_concat_list(local_seg_paths, tmp_root / "safe_concat_list.txt")
        merged_tmp = tmp_root / output_name
        mode_used = run_ffmpeg_concat(
            safe_concat,
            merged_tmp,
            allow_reencode_fallback=allow_reencode_fallback,
        )
        verify_stats = verify_merged_output(merged_tmp, local_seg_paths)
        uploaded = _upload_merged_file_to_drive(drive_service, folder_id, merged_tmp, output_name)

        moved_count = 0
        if layout_type == "type_b":
            move_targets: list[dict[str, Any]] = [seg_items_map[n] for n in ordered_names]
            for aux_item in (concat_item, seg_manifest_item):
                if aux_item is not None:
                    move_targets.append(aux_item)
            moved_count = _consolidate_type_b_drive(drive_service, folder_id, move_targets)
            print(
                f"    [CLEANUP] (Drive) 型態 B 已零流量收攏 {moved_count} 檔至 {SEGMENT_SUBFOLDER_NAME}/",
                flush=True,
            )

        print(
            f"    [OK] (Drive) 完成並回存：{output_name} (id={uploaded.get('id')}) | "
            f"模式={mode_used} | 時長={verify_stats['actual_duration_sec']}s",
            flush=True,
        )
        return {
            "folder_name": folder_name,
            "status": "merged",
            "layout_type": layout_type,
            "segment_count": len(ordered_names),
            "order_source": order_source,
            "mode": mode_used,
            "drive_file_id": uploaded.get("id"),
            "output_name": output_name,
            "consolidated_files": moved_count,
            "verification": verify_stats,
        }


def merge_highlights(
    *,
    local_dir: Optional[Path | str] = None,
    scan_subfolders: bool = False,
    folder_id: Optional[str] = None,
    subfolder: Optional[str] = None,
    drive_service: Any = None,
    stage_local_dir: Optional[Path | str] = None,
    max_folders: Optional[int] = None,
    min_stable_sec: float = 0.0,
    force: bool = False,
    allow_reencode_fallback: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    """多段精華影片無損合併總入口（支援本機／Colab 暫存與 Drive API 雙模式）。"""
    _load_env_if_available()

    summary: dict[str, Any] = {
        "scanned": 0,
        "pending": 0,
        "merged": 0,
        "skipped": 0,
        "failed": 0,
        "dry_run": dry_run,
        "results": [],
    }

    if local_dir is not None:
        root = Path(local_dir)
        if not root.exists() or not root.is_dir():
            raise FileNotFoundError(f"找不到指定的本機資料夾：{root}")

        if scan_subfolders:
            target_dirs = [
                p
                for p in sorted(root.iterdir(), key=lambda x: x.name)
                if p.is_dir() and p.name.strip().lower() not in IGNORED_SCAN_FOLDER_NAMES
            ]
        else:
            target_dirs = [root]

        stage_path = Path(stage_local_dir) if stage_local_dir else None
        if stage_path is not None and not dry_run:
            stage_path.mkdir(parents=True, exist_ok=True)

        summary["scanned"] = len(target_dirs)
        print(f"[INFO] 開始掃描本機目錄（共 {len(target_dirs)} 個候選場次資料夾）...", flush=True)

        for folder in target_dirs:
            if max_folders is not None and summary["pending"] >= max_folders:
                print(f"[INFO] 已達單次處理上限 (--max-folders={max_folders})，停止後續場次。", flush=True)
                break
            try:
                res = _merge_single_local_folder(
                    folder,
                    dry_run=dry_run,
                    force=force,
                    allow_reencode_fallback=allow_reencode_fallback,
                    min_stable_sec=min_stable_sec,
                    stage_local_dir=stage_path,
                )
            except MergeError as err:
                summary["pending"] += 1
                summary["failed"] += 1
                print(f"  [ERROR] {folder.name} 合併失敗：{err}", flush=True)
                summary["results"].append(
                    {"folder_name": folder.name, "status": "failed", "error": str(err)}
                )
                continue

            summary["results"].append(res)
            if res["status"] == "skipped":
                summary["skipped"] += 1
            elif res["status"] == "dry_run":
                summary["pending"] += 1
            elif res["status"] == "merged":
                summary["pending"] += 1
                summary["merged"] += 1
    else:
        from src.highlights_sync import _list_drive_children, build_drive_and_youtube_services

        resolved_folder_id = (folder_id or os.environ.get("GDRIVE_HIGHLIGHTS_FOLDER_ID") or "").strip()
        if not resolved_folder_id:
            raise RuntimeError(
                "未指定 Google Drive 資料夾 ID（請設定 GDRIVE_HIGHLIGHTS_FOLDER_ID 或傳入 --folder-id / --local-dir）。"
            )
        if drive_service is None:
            drive_service, _ = build_drive_and_youtube_services(need_drive=True, need_youtube=False)

        root_children = _list_drive_children(drive_service, resolved_folder_id)
        folder_items = [
            c
            for c in root_children
            if c.get("mimeType") == FOLDER_MIME
            and str(c.get("name") or "").strip().lower() not in IGNORED_SCAN_FOLDER_NAMES
        ]
        if subfolder:
            folder_items = [c for c in folder_items if str(c.get("name") or "") == subfolder]
            if not folder_items:
                raise FileNotFoundError(
                    f"在 Google Drive 資料夾 ({resolved_folder_id}) 中找不到指定子資料夾：{subfolder}"
                )
        folder_items.sort(key=lambda x: str(x.get("name") or ""))
        summary["scanned"] = len(folder_items)
        print(f"[INFO] 開始掃描 Google Drive 目錄（共 {len(folder_items)} 個候選場次資料夾）...", flush=True)

        for item in folder_items:
            if max_folders is not None and summary["pending"] >= max_folders:
                print(f"[INFO] 已達單次處理上限 (--max-folders={max_folders})，停止後續場次。", flush=True)
                break
            fname = str(item.get("name") or "")
            try:
                res = _merge_single_drive_folder(
                    drive_service,
                    item,
                    dry_run=dry_run,
                    force=force,
                    allow_reencode_fallback=allow_reencode_fallback,
                    min_stable_sec=min_stable_sec,
                )
            except MergeError as err:
                summary["pending"] += 1
                summary["failed"] += 1
                print(f"  [ERROR] {fname} 合併失敗：{err}", flush=True)
                summary["results"].append({"folder_name": fname, "status": "failed", "error": str(err)})
                continue

            summary["results"].append(res)
            if res["status"] == "skipped":
                summary["skipped"] += 1
            elif res["status"] == "dry_run":
                summary["pending"] += 1
            elif res["status"] == "merged":
                summary["pending"] += 1
                summary["merged"] += 1

    print(
        f"\n[SUMMARY] 掃描={summary['scanned']} | 待處理={summary['pending']} | "
        f"已合併={summary['merged']} | 略過={summary['skipped']} | 失敗={summary['failed']}",
        flush=True,
    )
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(
        description="台中小海盜 多段賽事精華影片無損合併引擎（本機 / Colab / Drive API）"
    )
    parser.add_argument("--local-dir", type=str, help="本機場次資料夾或 highlights 根目錄路徑")
    parser.add_argument(
        "--scan-subfolders",
        action="store_true",
        help="搭配 --local-dir 時掃描 1 層場次子資料夾",
    )
    parser.add_argument("--folder-id", type=str, help="Google Drive highlights 根資料夾 ID")
    parser.add_argument("--subfolder", type=str, help="僅處理指定名稱之 Google Drive 單一子資料夾")
    parser.add_argument(
        "--stage-local-dir",
        type=str,
        help="Colab/FUSE 專用：先將分段複製至此本機高速暫存目錄合併驗收後再原子寫回",
    )
    parser.add_argument(
        "--max-folders",
        type=int,
        default=None,
        help="單次最多處理幾場待合併場次（預設不限制）",
    )
    parser.add_argument(
        "--min-stable-sec",
        type=float,
        default=0.0,
        help="穩定性閘門（適用本機與 Drive API 模式）：檔案最後修改時間須距今至少幾秒（預設 0 停用）",
    )
    parser.add_argument("--force", action="store_true", help="即使已存在主精華影片仍強制重新合併")
    parser.add_argument(
        "--no-reencode-fallback",
        action="store_true",
        help="停用 ffmpeg -c copy 失敗時的重編碼備援",
    )
    parser.add_argument("--dry-run", action="store_true", help="僅預覽待合併場次與排序來源，不寫入任何檔案")
    args = parser.parse_args()

    res = merge_highlights(
        local_dir=args.local_dir,
        scan_subfolders=args.scan_subfolders,
        folder_id=args.folder_id,
        subfolder=args.subfolder,
        stage_local_dir=args.stage_local_dir,
        max_folders=args.max_folders,
        min_stable_sec=args.min_stable_sec,
        force=args.force,
        allow_reencode_fallback=not args.no_reencode_fallback,
        dry_run=args.dry_run,
    )
    if res["failed"] > 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
