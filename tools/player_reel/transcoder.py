"""標準化轉碼、2-pass loudnorm、HDR→SDR、9:16 構圖與 BGM 混音模組 (tools/player_reel/transcoder.py)。"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Optional

from tools.player_reel.logging_utils import RunLogger
from tools.player_reel.models import (
    DEFAULT_VERTICAL_FIT,
    HwAccelMode,
    ProbeFingerprint,
    ReelAspect,
    VerticalFitMode,
)
from tools.player_reel.probe import probe_media, resolve_binary

_LOUDNORM_JSON_RE = re.compile(r"\{[^{}]*\"input_i\"[^{}]*\}", re.DOTALL)
_HW_ENCODER_CACHE: dict[tuple[str, str], str] = {}


def clear_hw_encoder_cache() -> None:
    """清除硬體編碼器探測快取（供測試隔離使用）。"""
    _HW_ENCODER_CACHE.clear()


def probe_hw_encoder(
    hwaccel: HwAccelMode = "auto",
    *,
    ffmpeg_bin: str = "ffmpeg",
    timeout: int = 15,
) -> str:
    """以真實 1 幀黑畫面實測探測可用 H.264 硬體編碼器，失敗自動回退 `libx264`。"""
    mode = (hwaccel or "none").strip().lower()
    if mode == "none":
        return "libx264"

    resolved = resolve_binary(ffmpeg_bin)
    cache_key = (resolved, mode)
    if cache_key in _HW_ENCODER_CACHE:
        return _HW_ENCODER_CACHE[cache_key]

    if mode == "auto":
        candidates = ("h264_nvenc", "h264_videotoolbox")
    elif mode == "nvenc":
        candidates = ("h264_nvenc",)
    elif mode == "videotoolbox":
        candidates = ("h264_videotoolbox",)
    else:
        raise ValueError(f"不支援的 --hwaccel 模式：{hwaccel!r}")

    selected = "libx264"
    for enc in candidates:
        cmd = [
            resolved,
            "-hide_banner",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=256x144:d=0.1",
            "-frames:v",
            "1",
            "-pix_fmt",
            "yuv420p",
            "-c:v",
            enc,
            "-f",
            "null",
            "-",
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                stdin=subprocess.DEVNULL,
                timeout=timeout,
            )
            if proc.returncode == 0:
                selected = enc
                break
        except (OSError, subprocess.SubprocessError):
            continue

    _HW_ENCODER_CACHE[cache_key] = selected
    return selected


def _video_encoder_args(encoder: str, *, preset: str = "fast", crf: int = 20) -> list[str]:
    """依編碼器回傳統一輸出 `yuv420p` 之 FFmpeg 視訊編碼參數。"""
    if encoder == "h264_nvenc":
        return [
            "-c:v",
            "h264_nvenc",
            "-preset",
            "p4",
            "-rc",
            "vbr",
            "-cq",
            str(crf),
            "-b:v",
            "0",
            "-pix_fmt",
            "yuv420p",
        ]
    if encoder == "h264_videotoolbox":
        return [
            "-c:v",
            "h264_videotoolbox",
            "-q:v",
            "65",
            "-pix_fmt",
            "yuv420p",
        ]
    return [
        "-c:v",
        "libx264",
        "-preset",
        preset,
        "-crf",
        str(crf),
        "-pix_fmt",
        "yuv420p",
    ]


def measure_loudness(
    src_path: Path | str,
    *,
    ffmpeg_bin: str = "ffmpeg",
    timeout: int = 120,
) -> Optional[dict[str, str]]:
    """執行 2-pass loudnorm Pass 1 音量量測；純靜音段（`< -60 LUFS`）回傳 None 跳過增益。"""
    resolved = resolve_binary(ffmpeg_bin)
    cmd = [
        resolved,
        "-hide_banner",
        "-i",
        str(src_path),
        "-vn",
        "-af",
        "loudnorm=I=-16:TP=-1.5:LRA=11:print_format=json",
        "-f",
        "null",
        "-",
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
        return None
    m = _LOUDNORM_JSON_RE.search(res.stderr or "")
    if not m:
        return None
    try:
        stats = json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
    raw_i = str(stats.get("input_i") or "").strip().lower()
    if raw_i in ("", "-inf", "inf", "nan"):
        return None
    try:
        if float(raw_i) < -60.0:
            return None
    except ValueError:
        return None
    return {
        "input_i": str(stats["input_i"]),
        "input_tp": str(stats.get("input_tp", "-1.5")),
        "input_lra": str(stats.get("input_lra", "11")),
        "input_thresh": str(stats.get("input_thresh", "-26")),
        "target_offset": str(stats.get("target_offset", "0")),
    }


def _build_video_filter(
    *,
    fp: ProbeFingerprint,
    target_aspect: ReelAspect,
    target_fps: int,
    use_tonemap: bool,
    has_overlay: bool,
    fade_s: float,
    margin_s: float = 0.3,
    vertical_fit: VerticalFitMode = DEFAULT_VERTICAL_FIT,
    crop_center_x: float = 0.5,
    fg_height: Optional[int] = None,
) -> str:
    """組裝標準化視訊濾鏡圖（支援 HDR→SDR、16:9 / 9:16 四種直式構圖、Lower-Third 與淡入淡出）。"""
    hdr_prefix = ""
    if fp.is_hdr:
        if use_tonemap:
            hdr_prefix = (
                "zscale=t=linear:npl=100,format=gbrpf32le,"
                "tonemap=hable:desat=0,"
                "zscale=p=bt709:t=bt709:m=bt709:r=tv,format=yuv420p,"
            )
        else:
            hdr_prefix = "format=yuv420p,"

    dur = max(0.5, fp.video_duration_s or fp.duration_s)
    fade_chain = ""
    if fade_s > 0 and dur >= fade_s * 3:
        fade_out_start = max(0.0, dur - fade_s)
        fade_chain = f",fade=t=in:st=0:d={fade_s:.2f},fade=t=out:st={fade_out_start:.2f}:d={fade_s:.2f}"

    if target_aspect == "9:16":
        cx = min(1.0, max(0.0, float(crop_center_x)))
        crop_pos = f"x='clip(iw*{cx:.4f}-ow/2,0,iw-ow)':y='(ih-oh)/2'"
        if vertical_fit == "fill":
            base_graph = (
                f"[0:v]{hdr_prefix}fps={target_fps},setsar=1,"
                f"scale=1080:1920:force_original_aspect_ratio=increase:flags=lanczos,"
                f"crop=1080:1920:{crop_pos},format=yuv420p{fade_chain}[vbase]"
            )
        elif vertical_fit == "zoom_4_5":
            fh = (int(fg_height) if (fg_height and fg_height > 0) else 1350) & ~1
            base_graph = (
                f"[0:v]{hdr_prefix}fps={target_fps},setsar=1,split=2[bgsrc][fgsrc];"
                f"[bgsrc]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=20:5[bg];"
                f"[fgsrc]scale=1080:{fh}:force_original_aspect_ratio=increase:flags=lanczos,"
                f"crop=1080:{fh}:{crop_pos}[fg];"
                f"[bg][fg]overlay=(W-w)/2:(H-h)/2,format=yuv420p{fade_chain}[vbase]"
            )
        elif vertical_fit == "blur":
            base_graph = (
                f"[0:v]{hdr_prefix}fps={target_fps},setsar=1,split=2[bgsrc][fgsrc];"
                f"[bgsrc]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=20:5[bg];"
                f"[fgsrc]scale=1080:1920:force_original_aspect_ratio=decrease:flags=lanczos[fg];"
                f"[bg][fg]overlay=(W-w)/2:(H-h)/2,format=yuv420p{fade_chain}[vbase]"
            )
        else:
            # 預設 zoom_1_1：智慧置中投打捕主審（基準 1080x1080，超寬時自動放寬保護視野）
            fh = (int(fg_height) if (fg_height and fg_height > 0) else 1080) & ~1
            base_graph = (
                f"[0:v]{hdr_prefix}fps={target_fps},setsar=1,split=2[bgsrc][fgsrc];"
                f"[bgsrc]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=20:5[bg];"
                f"[fgsrc]scale=1080:{fh}:force_original_aspect_ratio=increase:flags=lanczos,"
                f"crop=1080:{fh}:{crop_pos}[fg];"
                f"[bg][fg]overlay=(W-w)/2:(H-h)/2,format=yuv420p{fade_chain}[vbase]"
            )
    else:
        base_graph = (
            f"[0:v]{hdr_prefix}"
            f"scale=1920:1080:force_original_aspect_ratio=decrease,"
            f"pad=1920:1080:(ow-iw)/2:(oh-ih)/2:black,"
            f"setsar=1,fps={target_fps},format=yuv420p{fade_chain}[vbase]"
        )

    if has_overlay:
        if dur > margin_s * 3:
            end_enable = max(margin_s + 0.1, dur - margin_s)
            ov = f"[vbase][1:v]overlay=0:0:enable='between(t,{margin_s:.2f},{end_enable:.2f})'[vout]"
        else:
            ov = "[vbase][1:v]overlay=0:0[vout]"
        return f"{base_graph};{ov}"
    return f"{base_graph.replace('[vbase]', '[vout]')}"


def normalize_clip(
    src_path: Path | str,
    dest_path: Path | str,
    *,
    fp: Optional[ProbeFingerprint] = None,
    target_aspect: ReelAspect = "16:9",
    target_fps: int = 30,
    vertical_fit: VerticalFitMode = DEFAULT_VERTICAL_FIT,
    crop_center_x: float = 0.5,
    fg_height: Optional[int] = None,
    loudnorm: bool = True,
    overlay_png: Optional[Path | str] = None,
    fade_s: float = 0.0,
    timescale: int = 30000,
    crf: int = 20,
    preset: str = "fast",
    hwaccel: HwAccelMode = "none",
    resolved_encoder: Optional[str] = None,
    ffmpeg_bin: str = "ffmpeg",
    timeout: int = 300,
    logger: Optional[RunLogger] = None,
    clip_id: Optional[str] = None,
) -> Path:
    """將單一切片標準化轉碼為 CANONICAL_SPEC（防 A/V 累積漂移、HDR→SDR、2-pass loudnorm、選配硬體加速）。"""
    t0 = time.monotonic()
    src = Path(src_path)
    dest = Path(dest_path)
    info = fp or probe_media(src, timeout=30)
    resolved = resolve_binary(ffmpeg_bin)
    target_encoder = resolved_encoder or probe_hw_encoder(hwaccel, ffmpeg_bin=resolved)

    exact_dur = info.video_duration_s if info.video_duration_s > 0 else info.duration_s
    if exact_dur <= 0:
        raise ValueError(f"無法取得有效視訊長度：{src}")

    has_ov = overlay_png is not None and Path(overlay_png).is_file()
    ln_stats: Optional[dict[str, str]] = None
    if info.has_audio and loudnorm:
        ln_stats = measure_loudness(src, ffmpeg_bin=resolved, timeout=min(120, timeout))

    def _run_encode(use_tonemap: bool, encoder_name: str) -> subprocess.CompletedProcess[str]:
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(f".{dest.stem}.tmp.{os.getpid()}{dest.suffix}")

        cmd = [resolved, "-hide_banner", "-y", "-i", str(src)]
        next_idx = 1
        ov_idx: Optional[int] = None
        if has_ov:
            cmd.extend(["-i", str(overlay_png)])
            ov_idx = next_idx
            next_idx += 1

        if info.has_audio:
            a_src_idx = 0
        else:
            cmd.extend(["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"])
            a_src_idx = next_idx
            next_idx += 1

        vfilter = _build_video_filter(
            fp=info,
            target_aspect=target_aspect,
            target_fps=target_fps,
            use_tonemap=use_tonemap,
            has_overlay=has_ov,
            fade_s=fade_s,
            vertical_fit=vertical_fit,
            crop_center_x=crop_center_x,
            fg_height=fg_height,
        )
        if has_ov and ov_idx != 1:
            vfilter = vfilter.replace("[1:v]", f"[{ov_idx}:v]")

        # 音訊濾鏡鏈：強制 aresample async + apad，再截齊 exact_dur 防 A/V 累積漂移
        a_parts = ["aresample=async=1:first_pts=0"]
        if info.has_audio and ln_stats is not None:
            a_parts.append(
                "loudnorm=I=-16:TP=-1.5:LRA=11:"
                f"measured_I={ln_stats['input_i']}:"
                f"measured_TP={ln_stats['input_tp']}:"
                f"measured_LRA={ln_stats['input_lra']}:"
                f"measured_thresh={ln_stats['input_thresh']}:"
                f"offset={ln_stats['target_offset']}:linear=true"
            )
        if info.has_audio and fade_s > 0 and exact_dur >= fade_s * 3:
            a_parts.append(f"afade=t=in:st=0:d={fade_s:.2f}")
            a_parts.append(f"afade=t=out:st={max(0.0, exact_dur - fade_s):.2f}:d={fade_s:.2f}")
        a_parts.append("aformat=sample_rates=48000:channel_layouts=stereo")
        a_parts.append("apad")
        afilter = f"[{a_src_idx}:a]{','.join(a_parts)}[aout]"

        cmd.extend(
            [
                "-filter_complex",
                f"{vfilter};{afilter}",
                "-map",
                "[vout]",
                "-map",
                "[aout]",
                "-t",
                f"{exact_dur:.3f}",
                *_video_encoder_args(encoder_name, preset=preset, crf=crf),
                "-colorspace",
                "bt709",
                "-color_primaries",
                "bt709",
                "-color_trc",
                "bt709",
                "-video_track_timescale",
                str(timescale),
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-ar",
                "48000",
                "-ac",
                "2",
                "-movflags",
                "+faststart",
                str(tmp),
            ]
        )
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=timeout,
        )
        if proc.returncode == 0 and tmp.exists() and tmp.stat().st_size > 0:
            os.replace(tmp, dest)
        elif tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        return proc

    used_encoder = target_encoder
    res = _run_encode(use_tonemap=info.is_hdr, encoder_name=used_encoder)
    if res.returncode != 0 and used_encoder != "libx264":
        if logger:
            logger.log(
                "normalize",
                status="warn",
                clip_id=clip_id,
                encoder=used_encoder,
                error_code="HWACCEL_FALLBACK",
                detail=f"硬體編碼 {used_encoder} 失敗，自動回退 libx264",
            )
        used_encoder = "libx264"
        res = _run_encode(use_tonemap=info.is_hdr, encoder_name=used_encoder)
    if res.returncode != 0 and info.is_hdr:
        # 若環境 zscale/tonemap 不支援特定像素格式，優雅退回 yuv420p
        res = _run_encode(use_tonemap=False, encoder_name=used_encoder)
    if res.returncode != 0:
        raise RuntimeError(
            f"標準化轉碼失敗 ({src.name})：{(res.stderr or '').strip()[-400:]}"
        )

    if logger:
        vfit_detail = ""
        if target_aspect == "9:16":
            vfit_detail = f",vfit={vertical_fit}"
            if vertical_fit != "blur":
                cx_log = min(1.0, max(0.0, float(crop_center_x)))
                vfit_detail = f"{vfit_detail},cx={cx_log:.3f}"
        logger.log(
            "normalize",
            clip_id=clip_id,
            encoder=used_encoder,
            cache_hit=False,
            duration_ms=(time.monotonic() - t0) * 1000.0,
            detail=f"aspect={target_aspect},fps={target_fps},loudnorm={ln_stats is not None}{vfit_detail}",
        )
    return dest


def render_card_video(
    png_path: Path | str,
    dest_path: Path | str,
    *,
    duration_s: float = 3.0,
    aspect: ReelAspect = "16:9",
    fps: int = 30,
    timescale: int = 30000,
    hwaccel: HwAccelMode = "none",
    resolved_encoder: Optional[str] = None,
    ffmpeg_bin: str = "ffmpeg",
    timeout: int = 120,
) -> Path:
    """將靜態片頭／片尾 PNG 轉為完全對齊 CANONICAL_SPEC 的等長 MP4（含 48kHz 靜音軌）。"""
    resolved = resolve_binary(ffmpeg_bin)
    target_encoder = resolved_encoder or probe_hw_encoder(hwaccel, ffmpeg_bin=resolved)
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    w, h = (1080, 1920) if aspect == "9:16" else (1920, 1080)

    def _run_card(encoder_name: str) -> subprocess.CompletedProcess[str]:
        tmp = dest.with_name(f".{dest.stem}.tmp.{os.getpid()}{dest.suffix}")
        cmd = [
            resolved,
            "-hide_banner",
            "-y",
            "-loop",
            "1",
            "-i",
            str(png_path),
            "-f",
            "lavfi",
            "-i",
            "anullsrc=channel_layout=stereo:sample_rate=48000",
            "-t",
            f"{duration_s:.3f}",
            "-vf",
            f"scale={w}:{h},setsar=1,fps={fps},format=yuv420p",
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            *_video_encoder_args(encoder_name, preset="fast", crf=20),
            "-colorspace",
            "bt709",
            "-color_primaries",
            "bt709",
            "-color_trc",
            "bt709",
            "-video_track_timescale",
            str(timescale),
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-ar",
            "48000",
            "-ac",
            "2",
            "-shortest",
            "-movflags",
            "+faststart",
            str(tmp),
        ]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=timeout,
        )
        if proc.returncode == 0 and tmp.exists() and tmp.stat().st_size > 0:
            os.replace(tmp, dest)
        elif tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        return proc

    res = _run_card(target_encoder)
    if res.returncode != 0 and target_encoder != "libx264":
        res = _run_card("libx264")
    if res.returncode != 0:
        raise RuntimeError(f"片頭／片尾卡轉 MP4 失敗：{(res.stderr or '').strip()[-300:]}")
    return dest


def mix_bgm(
    video_path: Path | str,
    bgm_path: Path | str,
    dest_path: Path | str,
    *,
    bgm_volume: float = 0.15,
    fade_out_s: float = 2.0,
    ffmpeg_bin: str = "ffmpeg",
    timeout: int = 300,
) -> Path:
    """混入背景音樂（保留原片音量 normalize=0、alimiter 防爆音、結尾淡出與 +faststart）。"""
    v_path = Path(video_path)
    b_path = Path(bgm_path)
    if not b_path.is_file():
        raise FileNotFoundError(f"找不到背景音樂檔：{b_path}")

    fp = probe_media(v_path, timeout=30)
    total_dur = max(1.0, fp.duration_s)
    fade_d = min(fade_out_s, total_dur * 0.4)
    fade_start = max(0.0, total_dur - fade_d)
    vol = max(0.0, min(1.0, float(bgm_volume)))

    resolved = resolve_binary(ffmpeg_bin)
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.stem}.tmp.{os.getpid()}{dest.suffix}")

    filter_complex = (
        f"[1:a]volume={vol:.3f},aresample=48000,"
        f"aformat=sample_rates=48000:channel_layouts=stereo,"
        f"afade=t=out:st={fade_start:.2f}:d={fade_d:.2f}[bgm];"
        f"[0:a]aresample=48000,aformat=sample_rates=48000:channel_layouts=stereo[orig];"
        f"[orig][bgm]amix=inputs=2:duration=first:dropout_transition=2:normalize=0,"
        f"alimiter=limit=0.95[aout]"
    )
    cmd = [
        resolved,
        "-hide_banner",
        "-y",
        "-i",
        str(v_path),
        "-stream_loop",
        "-1",
        "-i",
        str(b_path),
        "-filter_complex",
        filter_complex,
        "-map",
        "0:v:0",
        "-map",
        "[aout]",
        "-t",
        f"{total_dur:.3f}",
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-ar",
        "48000",
        "-ac",
        "2",
        "-movflags",
        "+faststart",
        str(tmp),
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
    if res.returncode != 0 or not tmp.exists() or tmp.stat().st_size <= 0:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        raise RuntimeError(f"BGM 混音失敗：{(res.stderr or '').strip()[-400:]}")
    os.replace(tmp, dest)
    return dest
