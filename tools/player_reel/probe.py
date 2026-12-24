"""FFprobe 強化媒體指紋與 MP4 faststart 驗證模組 (tools/player_reel/probe.py)。"""

from __future__ import annotations

import json
import shutil
import struct
import subprocess
from pathlib import Path
from typing import Optional

from tools.player_reel.models import ProbeFingerprint


def resolve_binary(name: str) -> str:
    """檢查並回傳系統可執行檔路徑。"""
    found = shutil.which(name)
    if not found:
        raise FileNotFoundError(f"系統找不到必要工具 `{name}`，請確認已安裝並加入 PATH。")
    return found


def _parse_ratio(raw: str) -> float:
    text = (raw or "").strip()
    if not text or text == "0/0":
        return 0.0
    if "/" in text:
        parts = text.split("/", 1)
        try:
            num, den = float(parts[0]), float(parts[1])
            return num / den if den != 0 else 0.0
        except ValueError:
            return 0.0
    try:
        return float(text)
    except ValueError:
        return 0.0


def _to_float(val: object, default: float = 0.0) -> float:
    if val is None or val == "" or isinstance(val, bool):
        return default
    try:
        return float(val)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def probe_media(
    path: Path | str,
    *,
    ffprobe_bin: str = "ffprobe",
    timeout: int = 30,
) -> ProbeFingerprint:
    """透過 ffprobe 擷取強化媒體指紋（含 tbn、sar、avc1、HDR、VFR 與視音長度差）。"""
    media_path = Path(path)
    if not media_path.exists() or media_path.stat().st_size <= 0:
        raise ValueError(f"媒體檔不存在或為 0 byte：{media_path}")

    resolved = resolve_binary(ffprobe_bin)
    cmd = [
        resolved,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(media_path),
    ]
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        timeout=timeout,
    )
    if res.returncode != 0:
        raise RuntimeError(
            f"ffprobe 解析失敗 ({media_path.name})：{(res.stderr or '').strip()[:300]}"
        )

    info = json.loads(res.stdout or "{}")
    streams = info.get("streams") or []
    fmt = info.get("format") or {}

    v_stream: Optional[dict] = next((s for s in streams if s.get("codec_type") == "video"), None)
    a_stream: Optional[dict] = next((s for s in streams if s.get("codec_type") == "audio"), None)

    fmt_dur = _to_float(fmt.get("duration"), 0.0)
    fmt_start = _to_float(fmt.get("start_time"), 0.0)

    fp = ProbeFingerprint(
        path=str(media_path),
        file_size_bytes=media_path.stat().st_size,
        duration_s=fmt_dur,
        start_time=fmt_start,
    )

    if v_stream is not None:
        fp.has_video = True
        fp.vcodec = str(v_stream.get("codec_name") or "").lower()
        fp.profile = str(v_stream.get("profile") or "")
        fp.codec_tag_string = str(v_stream.get("codec_tag_string") or "").lower()
        fp.width = int(v_stream.get("width") or 0)
        fp.height = int(v_stream.get("height") or 0)
        sar = str(v_stream.get("sample_aspect_ratio") or "1:1").strip()
        fp.sar = "1:1" if sar in ("", "0:1", "N/A") else sar
        fp.pix_fmt = str(v_stream.get("pix_fmt") or "").lower()
        fp.color_transfer = str(v_stream.get("color_transfer") or "").lower()
        fp.color_space = str(v_stream.get("color_space") or "").lower()
        fp.is_hdr = (
            fp.color_transfer in ("arib-std-b67", "smpte2084")
            or "10le" in fp.pix_fmt
            or "10be" in fp.pix_fmt
            or fp.color_space.startswith("bt2020")
        )
        fp.avg_frame_rate = str(v_stream.get("avg_frame_rate") or "0/1")
        fp.r_frame_rate = str(v_stream.get("r_frame_rate") or "0/1")
        avg_fps = _parse_ratio(fp.avg_frame_rate)
        r_fps = _parse_ratio(fp.r_frame_rate)
        fp.fps = avg_fps if avg_fps > 0 else r_fps
        if avg_fps > 0 and r_fps > 0:
            fp.is_vfr = abs(avg_fps - r_fps) / max(avg_fps, r_fps) > 0.02
        fp.video_time_base = str(v_stream.get("time_base") or "")
        v_start = _to_float(v_stream.get("start_time"), fmt_start)
        fp.start_time = v_start
        fp.video_duration_s = _to_float(v_stream.get("duration"), fmt_dur)

    if a_stream is not None:
        fp.has_audio = True
        fp.acodec = str(a_stream.get("codec_name") or "").lower()
        fp.sample_rate = int(_to_float(a_stream.get("sample_rate"), 0))
        fp.channels = int(_to_float(a_stream.get("channels"), 0))
        fp.audio_duration_s = _to_float(a_stream.get("duration"), fmt_dur)

    if fp.duration_s <= 0:
        fp.duration_s = max(fp.video_duration_s, fp.audio_duration_s)

    return fp


def is_fast_concat_compatible(fingerprints: list[ProbeFingerprint]) -> tuple[bool, list[str]]:
    """強化版 Fast Concat 相容性檢查。

    除基本編碼／解析度／幀率外，額外強制檢查：
    - 具視訊與音訊雙軌、非 VFR、非 HDR、`codec_tag_string == "avc1"`
    - `video_time_base` (`tbn`) 與 `sar` 完全一致
    - `|video_duration_s - audio_duration_s| <= 0.05s`
    - `|start_time| <= 0.05s`
    """
    reasons: list[str] = []
    if not fingerprints:
        return False, ["無任何切片"]

    ref = fingerprints[0]
    for idx, fp in enumerate(fingerprints):
        label = Path(fp.path).name or f"clip#{idx}"
        if not fp.has_video:
            reasons.append(f"{label}: 缺少視訊軌")
        if not fp.has_audio:
            reasons.append(f"{label}: 缺少音訊軌")
        if fp.is_vfr:
            reasons.append(f"{label}: 偵測到 VFR ({fp.avg_frame_rate} vs {fp.r_frame_rate})")
        if fp.is_hdr:
            reasons.append(f"{label}: 偵測到 HDR ({fp.color_transfer}/{fp.pix_fmt})")
        if fp.codec_tag_string and fp.codec_tag_string != "avc1":
            reasons.append(f"{label}: codec_tag={fp.codec_tag_string} != avc1")
        if fp.has_video and fp.has_audio:
            av_diff = abs(fp.video_duration_s - fp.audio_duration_s)
            if av_diff > 0.05:
                reasons.append(f"{label}: 視音長度差 {av_diff * 1000:.1f}ms > 50ms")
        if abs(fp.start_time) > 0.05:
            reasons.append(f"{label}: start_time={fp.start_time:.3f}s 偏移 > 50ms")

        if idx > 0:
            if fp.vcodec != ref.vcodec:
                reasons.append(f"{label}: vcodec 不一致 ({fp.vcodec} vs {ref.vcodec})")
            if fp.profile != ref.profile:
                reasons.append(f"{label}: profile 不一致 ({fp.profile} vs {ref.profile})")
            if (fp.width, fp.height) != (ref.width, ref.height):
                reasons.append(f"{label}: 解析度不一致 ({fp.width}x{fp.height} vs {ref.width}x{ref.height})")
            if fp.sar != ref.sar:
                reasons.append(f"{label}: SAR 不一致 ({fp.sar} vs {ref.sar})")
            if fp.pix_fmt != ref.pix_fmt:
                reasons.append(f"{label}: pix_fmt 不一致 ({fp.pix_fmt} vs {ref.pix_fmt})")
            if fp.video_time_base != ref.video_time_base:
                reasons.append(f"{label}: time_base 不一致 ({fp.video_time_base} vs {ref.video_time_base})")
            if ref.fps > 0 and fp.fps > 0 and abs(fp.fps - ref.fps) / ref.fps > 0.005:
                reasons.append(f"{label}: fps 不一致 ({fp.fps:.3f} vs {ref.fps:.3f})")
            if fp.acodec != ref.acodec:
                reasons.append(f"{label}: acodec 不一致 ({fp.acodec} vs {ref.acodec})")
            if fp.sample_rate != ref.sample_rate:
                reasons.append(f"{label}: sample_rate 不一致 ({fp.sample_rate} vs {ref.sample_rate})")
            if fp.channels != ref.channels:
                reasons.append(f"{label}: channels 不一致 ({fp.channels} vs {ref.channels})")

    return len(reasons) == 0, reasons


def has_faststart(mp4_path: Path | str) -> bool:
    """檢查 MP4 頂層 atoms 是否具備 `+faststart`（`moov` 位於 `mdat` 之前）。"""
    path = Path(mp4_path)
    if not path.exists():
        return False
    file_size = path.stat().st_size
    offset = 0
    moov_pos: Optional[int] = None
    mdat_pos: Optional[int] = None

    with open(path, mode="rb") as fh:
        while offset + 8 <= file_size:
            fh.seek(offset)
            header = fh.read(8)
            if len(header) < 8:
                break
            box_size, box_type = struct.unpack(">I4s", header)
            type_str = box_type.decode("ascii", errors="ignore")
            if type_str == "moov" and moov_pos is None:
                moov_pos = offset
            elif type_str == "mdat" and mdat_pos is None:
                mdat_pos = offset

            if box_size == 1:
                ext = fh.read(8)
                if len(ext) < 8:
                    break
                box_size = struct.unpack(">Q", ext)[0]
                if box_size < 16:
                    break
            elif box_size == 0:
                break
            elif box_size < 8:
                break
            offset += box_size
            if moov_pos is not None and mdat_pos is not None:
                break

    return moov_pos is not None and (mdat_pos is None or moov_pos < mdat_pos)


def read_mp4_duration_fast(mp4_path: Path | str) -> Optional[float]:
    """純 Python 解析 MP4 `moov/mvhd` box 取得精準秒數（免呼叫 ffprobe 子程序，大幅加速雲端掛載盤掃描）。"""
    path = Path(mp4_path)
    try:
        file_size = path.stat().st_size
        if file_size < 16:
            return None
        with open(path, mode="rb") as fh:
            offset = 0
            while offset + 8 <= file_size:
                fh.seek(offset)
                hdr = fh.read(8)
                if len(hdr) < 8:
                    break
                box_size, box_type = struct.unpack(">I4s", hdr)
                hdr_len = 8
                if box_size == 1:
                    ext = fh.read(8)
                    if len(ext) < 8:
                        break
                    box_size = struct.unpack(">Q", ext)[0]
                    hdr_len = 16
                elif box_size == 0:
                    box_size = file_size - offset
                if box_size < hdr_len:
                    break

                if box_type == b"moov":
                    inner = offset + hdr_len
                    end = min(file_size, offset + box_size)
                    while inner + 8 <= end:
                        fh.seek(inner)
                        ihdr = fh.read(8)
                        if len(ihdr) < 8:
                            break
                        isize, itype = struct.unpack(">I4s", ihdr)
                        ihdr_len = 8
                        if isize == 1:
                            iext = fh.read(8)
                            if len(iext) < 8:
                                break
                            isize = struct.unpack(">Q", iext)[0]
                            ihdr_len = 16
                        elif isize == 0:
                            isize = end - inner
                        if isize < ihdr_len:
                            break
                        if itype == b"mvhd":
                            data = fh.read(min(isize - ihdr_len, 36))
                            if not data:
                                return None
                            ver = data[0]
                            if ver == 0 and len(data) >= 20:
                                timescale, duration = struct.unpack(">II", data[12:20])
                                if timescale > 0 and duration > 0:
                                    return duration / timescale
                                return None
                            if ver == 1 and len(data) >= 32:
                                timescale, duration = struct.unpack(">IQ", data[20:32])
                                if timescale > 0 and duration > 0:
                                    return duration / timescale
                                return None
                            return None
                        inner += isize
                    return None
                offset += box_size
    except OSError:
        return None
    return None

