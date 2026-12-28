"""
Shared configuration, Windows x64 / cross-platform font detection,
Intel Quick Sync (h264_qsv) hardware encoder probing, multi-URL parsing &
auto-merge helpers, and utility helpers.
"""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Optional, Sequence, Union


EVENT_ZH = {
    "hit_single": "一壘安打",
    "hit_extra_base": "長打",
    "home_run": "全壘打",
    "strikeout_swinging": "揮空三振",
    "strikeout_looking": "站著三振",
    "walk_or_hbp": "保送/觸身",
    "out_grounder": "滾地出局",
    "out_fly_or_line": "飛球/平飛出局",
    "reached_on_error": "失誤上壘",
    "sacrifice": "犧牲打",
    "needs_review": "待確認",
}

OUT_EVENT_TYPES = {
    "strikeout_swinging",
    "strikeout_looking",
    "out_grounder",
    "out_fly_or_line",
    "sacrifice",
}

# Pure-visual PA termination criteria (a PA only ends when one of these occurs)
VALID_PA_END_TRIGGERS = {
    "batter_replaced",   # 打者離場並由不同球員接替打擊（比對背號/體型/左右打）
    "ran_to_first",      # 打者棄棒並跑向一壘（安打、保送、觸身球或野手選擇）
    "half_inning_swap",  # 發生攻守交換（該打席形成第 3 出局）
}

# Four mandatory objective visual facts recorded BEFORE concluding a PA outcome
VISUAL_EVIDENCE_KEYS = (
    "fielder_reaction",           # 內外野手第一時間反應（尤其外野手是否往後退防）
    "batter_trajectory_past_1b",  # 打者過一壘後的連續軌跡（回休息區／停一壘／繞壘衝二壘）
    "throw_and_umpire_gesture",   # 防守方最終傳球方向與主審／壘審手勢
    "exiting_player_identity",    # 走回休息區的是打者本人還是原壘上跑者（排除撿棒下一棒／球僮）
)

# Normalized ROI boxes (x1, y1, x2, y2 in [0, 1]).
# Wide `home_plate` (0.00-0.78) spans 1st-base, behind-home-plate, and 3rd-base
# fixed camera angles so batters/catchers never fall outside the motion trigger zone.
# `far_field_upper` crops the upper half (2B/3B + outfield) of 720p/1080p footage
# to resolve outfield ball landings and 2B/3B tag plays.
DEFAULT_ROIS = {
    "home_plate": (0.00, 0.35, 0.78, 0.92),
    "catcher": (0.00, 0.45, 0.16, 0.88),
    "batter": (0.14, 0.42, 0.36, 0.88),
    "pitcher": (0.40, 0.38, 0.62, 0.74),
    "field": (0.24, 0.34, 0.98, 0.80),
    "far_field_upper": (0.00, 0.05, 1.00, 0.58),
}


_ZH_NUM_MAP = [
    ("十九", "19"), ("十八", "18"), ("十七", "17"), ("十六", "16"),
    ("十五", "15"), ("十四", "14"), ("十三", "13"), ("十二", "12"),
    ("十一", "11"), ("十", "10"),
    ("九", "9"), ("八", "8"), ("七", "7"), ("六", "6"),
    ("五", "5"), ("四", "4"), ("三", "3"), ("二", "2"), ("一", "1"),
]


def parse_youtube_urls(raw: Union[str, Sequence[str], None]) -> list[str]:
    """
    Parse one or more YouTube URLs from a string (comma/newline/semicolon/pipe/whitespace
    separated) or sequence of strings, preserving playback order and deduplicating exact entries.
    """
    if raw is None:
        return []
    items = [raw] if isinstance(raw, str) else list(raw)
    urls: list[str] = []
    seen: set[str] = set()
    for item in items:
        if not item:
            continue
        for token in re.split(r"[\s,;|]+", str(item).strip()):
            tok = token.strip()
            if not tok or tok in seen:
                continue
            seen.add(tok)
            urls.append(tok)
    return urls


def extract_youtube_video_id(url: str) -> str:
    """Extract the 11-character YouTube video ID from standard watch/live/shorts/youtu.be URLs."""
    s = str(url or "").strip()
    if not s:
        return ""
    patterns = (
        r"[?&]v=([A-Za-z0-9_-]{11})",
        r"youtu\.be/([A-Za-z0-9_-]{11})",
        r"youtube\.com/(?:live|shorts|embed)/([A-Za-z0-9_-]{11})",
        r"^([A-Za-z0-9_-]{11})$",
    )
    for pat in patterns:
        m = re.search(pat, s)
        if m:
            return m.group(1)
    return ""


def normalize_inning_label(label: str) -> str:
    """Normalize English/Chinese half-inning labels (e.g. 'TOP 1', '一局下', '4局上（進攻）') into canonical 'N上'/'N下'."""
    s = str(label or "").strip()
    if not s:
        return ""
    m_en = re.match(r"^(TOP|BOT|BOTTOM|T|B)\s*(\d+)(?:st|nd|rd|th)?\b", s, re.I)
    if m_en:
        half = "上" if m_en.group(1).upper().startswith("T") else "下"
        return f"{int(m_en.group(2))}{half}"
    norm = s
    for k, v in _ZH_NUM_MAP:
        norm = norm.replace(k, v)
    m_zh = re.search(r"第?\s*(\d+)\s*局?\s*([上下])半?", norm)
    if m_zh:
        return f"{int(m_zh.group(1))}{m_zh.group(2)}"
    return s


def hms(sec: float) -> str:
    sec = max(0.0, float(sec))
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = int(sec % 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def parse_hms(text: str) -> float:
    parts = [float(p) for p in text.strip().split(":")]
    if len(parts) == 3:
        return parts[0] * 3600 + parts[1] * 60 + parts[2]
    if len(parts) == 2:
        return parts[0] * 60 + parts[1]
    return parts[0]


def escape_drawtext_text(s: str) -> str:
    return (
        s.replace("\\", "\\\\")
        .replace(":", "\\:")
        .replace("'", "\\'")
        .replace("%", "\\%")
    )


def escape_drawtext_fontpath(font_path: Optional[str]) -> Optional[str]:
    if not font_path:
        return None
    # FFmpeg drawtext on Windows requires forward slashes and escaped drive colon: C\:/Windows/Fonts/...
    p = str(Path(font_path).resolve()).replace("\\", "/")
    if len(p) >= 2 and p[1] == ":":
        p = p[0] + "\\:" + p[2:]
    return p


def detect_font(prefer_cjk: bool = True, override: Optional[str] = None) -> Optional[str]:
    """Auto-detect a usable system font across Windows x64, macOS, and Linux."""
    if override and Path(override).exists():
        return str(Path(override).resolve())

    env_key = "ZH_FONT_PATH" if prefer_cjk else "EN_FONT_PATH"
    env_val = os.getenv(env_key)
    if env_val and Path(env_val).exists():
        return str(Path(env_val).resolve())

    system = platform.system()
    if prefer_cjk:
        candidates = {
            "Windows": [
                "C:/Windows/Fonts/msjhbd.ttc",
                "C:/Windows/Fonts/msjh.ttc",
                "C:/Windows/Fonts/kaiu.ttf",
                "C:/Windows/Fonts/mingliu.ttc",
            ],
            "Darwin": [
                "/System/Library/Fonts/PingFang.ttc",
                "/System/Library/Fonts/STHeiti Medium.ttc",
                "/Library/Fonts/Arial Unicode.ttf",
            ],
            "Linux": [
                "/usr/share/fonts/opentype/noto/NotoSerifCJK-Bold.ttc",
                "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
                "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
                "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
            ],
        }.get(system, [])
    else:
        candidates = {
            "Windows": [
                "C:/Windows/Fonts/arialbd.ttf",
                "C:/Windows/Fonts/consolab.ttf",
                "C:/Windows/Fonts/segoeui.ttf",
            ],
            "Darwin": [
                "/System/Library/Fonts/Helvetica.ttc",
                "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
            ],
            "Linux": [
                "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
                "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            ],
        }.get(system, [])

    for c in candidates:
        if Path(c).exists():
            return c
    return None


def probe_qsv_available() -> bool:
    """Test whether FFmpeg Intel Quick Sync (h264_qsv) works on this machine."""
    try:
        res = subprocess.run(
            [
                "ffmpeg", "-y", "-v", "error",
                "-f", "lavfi", "-i", "color=c=black:s=320x240:d=0.1",
                "-c:v", "h264_qsv", "-pix_fmt", "nv12",
                "-f", "null", "-",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
        )
        return res.returncode == 0
    except Exception:
        return False


def resolve_video_encoder(mode: str = "auto") -> str:
    """Resolve requested encoder mode ('auto', 'qsv', 'cpu') into actual FFmpeg codec."""
    mode = (mode or "auto").lower()
    if mode == "cpu":
        return "libx264"
    if mode == "qsv":
        if probe_qsv_available():
            return "h264_qsv"
        print("[Encoder] 警告：系統無法啟動 h264_qsv，自動退回 CPU libx264。")
        return "libx264"
    if probe_qsv_available():
        print("[Encoder] 已偵測到 Intel Quick Sync 硬體加速，啟用 h264_qsv。")
        return "h264_qsv"
    print("[Encoder] 未偵測到 h264_qsv，使用 CPU libx264 編碼。")
    return "libx264"


def build_video_codec_args(
    encoder: str,
    quality: int = 17,
    preset: str = "fast",
    fps: Optional[int] = None,
    high_profile: bool = True,
    gop_size: Optional[int] = None,
) -> list[str]:
    """Return FFmpeg video encoding arguments for h264_qsv or libx264 (with optional fixed GOP keyframe interval)."""
    args: list[str] = []
    if encoder == "h264_qsv":
        qsv_preset = preset if preset in {"veryfast", "faster", "fast", "medium", "slow", "slower", "veryslow"} else "faster"
        args += ["-c:v", "h264_qsv", "-preset", qsv_preset, "-global_quality", str(quality)]
        if high_profile:
            args += ["-profile:v", "high"]
        args += ["-pix_fmt", "nv12"]
        if gop_size and gop_size > 0:
            args += ["-g", str(int(gop_size))]
    else:
        args += ["-c:v", "libx264", "-preset", preset, "-crf", str(quality)]
        if high_profile:
            args += ["-profile:v", "high"]
        args += ["-pix_fmt", "yuv420p", "-threads", "1"]
        if gop_size and gop_size > 0:
            g = str(int(gop_size))
            args += ["-g", g, "-keyint_min", g, "-sc_threshold", "0"]

    if fps is not None:
        args += ["-r", str(fps)]
    return args


DEFAULT_AUDIO_SAMPLE_RATE = 44100
DEFAULT_AUDIO_CHANNELS = 2
DEFAULT_AUDIO_BITRATE = "128k"


def build_audio_codec_args(
    sample_rate: int = DEFAULT_AUDIO_SAMPLE_RATE,
    channels: int = DEFAULT_AUDIO_CHANNELS,
    bitrate: str = DEFAULT_AUDIO_BITRATE,
) -> list[str]:
    """Return standardized FFmpeg AAC audio encoding arguments so all rendered clips share identical audio stream parameters."""
    return [
        "-c:a", "aac",
        "-b:a", str(bitrate),
        "-ar", str(int(sample_rate)),
        "-ac", str(int(channels)),
    ]


def resolve_clip_badge_label(clip: dict) -> str:
    """Resolve the authoritative Traditional Chinese badge label with unified fallback across official/reconciled fields."""
    et_zh = ""
    for key in ("official_event_zh", "event_label_zh", "event_type_zh"):
        val = str(clip.get(key, "") or "").strip()
        if val:
            et_zh = val
            break
    if not et_zh:
        et_key = str(clip.get("event_type", "") or "").strip()
        et_zh = EVENT_ZH.get(et_key, "")

    is_review = (clip.get("review_status") == "needs_review") or (clip.get("event_type") == "needs_review")
    if is_review:
        if not et_zh or et_zh == "待確認":
            return "待確認"
        if "待確認" not in et_zh:
            return f"{et_zh}(待確認)"
    return et_zh


def probe_media(path: Path) -> dict:
    """Run ffprobe and return parsed JSON info (format + streams)."""
    out = subprocess.check_output([
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration,size:stream=codec_type,codec_name,width,height,pix_fmt,r_frame_rate,sample_rate,channels",
        "-of", "json", str(path),
    ]).decode("utf-8", errors="replace")
    return json.loads(out)


def _parse_fps_float(rate_str: str) -> float:
    try:
        if "/" in str(rate_str):
            n, d = str(rate_str).split("/", 1)
            return float(n) / max(1.0, float(d))
        return float(rate_str)
    except Exception:
        return 30.0


def normalize_and_concat_media(
    part_videos: Sequence[Path],
    out_video: Path,
    part_audios: Optional[Sequence[Optional[Path]]] = None,
    out_audio: Optional[Path] = None,
    part_labels: Optional[Sequence[str]] = None,
    encoder: str = "libx264",
    crf: int = 17,
    preset: str = "fast",
    target_width: Optional[int] = None,
    target_height: Optional[int] = None,
    target_fps: Optional[int] = None,
) -> dict:
    """
    Concatenate multiple game video parts (and optional separate audio parts) into
    a single continuous timeline without A/V drift:
      - Video: Uses lossless `-c copy` concat whenever all parts share identical
        codec, resolution, pixel format, and frame rate; otherwise normalizes all
        parts to a uniform resolution/FPS/pix_fmt before concatenating.
      - Audio: When `part_audios` + `out_audio` are provided, aligns EVERY audio
        part to the exact duration of its paired video part (`apad` + `-t` or
        `anullsrc` if silent/missing) at standardized `44100 Hz / 2ch / 128k AAC`
        before concatenating so Part 2+ never drifts out of A/V sync.
    """
    v_paths = [Path(p).resolve() for p in part_videos]
    if not v_paths:
        raise ValueError("normalize_and_concat_media: part_videos is empty.")

    out_video = Path(out_video).resolve()
    out_video.parent.mkdir(parents=True, exist_ok=True)
    if out_audio is not None:
        out_audio = Path(out_audio).resolve()
        out_audio.parent.mkdir(parents=True, exist_ok=True)

    # Probe every video part
    v_sigs: list[tuple] = []
    v_dims: list[tuple[int, int, float, float]] = []  # (w, h, fps, dur)
    for vp in v_paths:
        info = probe_media(vp)
        dur = float(info["format"]["duration"])
        v_s = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), None)
        if not v_s:
            raise RuntimeError(f"No video stream found in {vp}")
        sig = (
            v_s.get("codec_name"),
            int(v_s.get("width", 0)),
            int(v_s.get("height", 0)),
            v_s.get("pix_fmt"),
            v_s.get("r_frame_rate"),
        )
        v_sigs.append(sig)
        v_dims.append((sig[1], sig[2], _parse_fps_float(sig[4]), dur))

    tmp_dir = Path(tempfile.mkdtemp(prefix="merge_parts_", dir=str(out_video.parent)))
    try:
        uniform_video = len(set(v_sigs)) == 1 and target_width is None and target_height is None and target_fps is None
        video_mode = "lossless_copy" if uniform_video else "normalized_reencode"

        if len(v_paths) == 1 and uniform_video:
            if v_paths[0] != out_video:
                shutil.copy2(str(v_paths[0]), str(out_video))
            final_v_parts = [out_video]
            final_v_durs = [v_dims[0][3]]
        else:
            if uniform_video:
                final_v_parts = v_paths
                final_v_durs = [x[3] for x in v_dims]
            else:
                # Choose uniform target dimensions (max across parts, capped at 1920x1080, even integers)
                tw = target_width or min(1920, max(x[0] for x in v_dims))
                th = target_height or min(1080, max(x[1] for x in v_dims))
                tw = max(2, tw - (tw % 2))
                th = max(2, th - (th % 2))
                tfps = target_fps or int(round(min(60.0, max(x[2] for x in v_dims))))
                tfps = max(15, min(60, tfps))
                v_args = build_video_codec_args(
                    encoder=encoder,
                    quality=crf,
                    preset=preset,
                    fps=tfps,
                    high_profile=True,
                    gop_size=tfps * 2,
                )
                vf = (
                    f"scale={tw}:{th}:force_original_aspect_ratio=decrease,"
                    f"pad={tw}:{th}:(ow-iw)/2:(oh-ih)/2,setsar=1"
                )
                print(
                    f"[Auto-Merge] Video specs differ across {len(v_paths)} parts -> "
                    f"normalizing to {tw}x{th}@{tfps}fps (CRF={crf}, preset={preset})..."
                )
                final_v_parts = []
                final_v_durs = []
                for idx, vp in enumerate(v_paths, 1):
                    norm_v = tmp_dir / f"v_norm_{idx:02d}.mp4"
                    subprocess.run(
                        [
                            "ffmpeg", "-y", "-v", "error",
                            "-i", str(vp),
                            "-an", "-vf", vf,
                            *v_args,
                            "-movflags", "+faststart",
                            str(norm_v),
                        ],
                        check=True,
                    )
                    final_v_parts.append(norm_v)
                    final_v_durs.append(get_duration_sec(norm_v))

            v_concat_txt = tmp_dir / "v_concat.txt"
            with open(v_concat_txt, "w", encoding="utf-8") as f:
                for p in final_v_parts:
                    p_posix = p.resolve().as_posix().replace("'", "'\\''")
                    f.write(f"file '{p_posix}'\n")
            subprocess.run(
                [
                    "ffmpeg", "-y", "-v", "error",
                    "-f", "concat", "-safe", "0",
                    "-i", str(v_concat_txt),
                    "-c", "copy", "-movflags", "+faststart",
                    str(out_video),
                ],
                check=True,
            )

        # Align & concat audio parts to match each video part's exact duration (prevents A/V drift)
        audio_mode = "none"
        if part_audios is not None and out_audio is not None:
            if len(part_audios) != len(v_paths):
                raise ValueError("part_audios length must match part_videos length.")
            a_args = build_audio_codec_args()
            aligned_a_parts: list[Path] = []
            for idx, (ap, v_dur) in enumerate(zip(part_audios, final_v_durs), 1):
                norm_a = tmp_dir / f"a_norm_{idx:02d}.m4a"
                if ap is not None and Path(ap).exists() and has_audio_stream(Path(ap)):
                    subprocess.run(
                        [
                            "ffmpeg", "-y", "-v", "error",
                            "-i", str(Path(ap).resolve()),
                            "-vn", "-af", "apad",
                            "-t", f"{v_dur:.3f}",
                            *a_args,
                            str(norm_a),
                        ],
                        check=True,
                    )
                else:
                    subprocess.run(
                        [
                            "ffmpeg", "-y", "-v", "error",
                            "-f", "lavfi",
                            "-i", f"anullsrc=r={DEFAULT_AUDIO_SAMPLE_RATE}:cl=stereo",
                            "-t", f"{v_dur:.3f}",
                            *a_args,
                            str(norm_a),
                        ],
                        check=True,
                    )
                aligned_a_parts.append(norm_a)

            a_concat_txt = tmp_dir / "a_concat.txt"
            with open(a_concat_txt, "w", encoding="utf-8") as f:
                for p in aligned_a_parts:
                    p_posix = p.resolve().as_posix().replace("'", "'\\''")
                    f.write(f"file '{p_posix}'\n")
            subprocess.run(
                [
                    "ffmpeg", "-y", "-v", "error",
                    "-f", "concat", "-safe", "0",
                    "-i", str(a_concat_txt),
                    "-c", "copy",
                    str(out_audio),
                ],
                check=True,
            )
            audio_mode = "duration_aligned_aac_44100"

        parts_meta: list[dict] = []
        cursor = 0.0
        for idx, dur in enumerate(final_v_durs, 1):
            lbl = str(part_labels[idx - 1]) if (part_labels and idx - 1 < len(part_labels)) else v_paths[idx - 1].name
            parts_meta.append({
                "part_index": idx,
                "label": lbl,
                "video_id": extract_youtube_video_id(lbl),
                "duration_sec": round(dur, 3),
                "merged_start_sec": round(cursor, 3),
                "merged_end_sec": round(cursor + dur, 3),
                "merged_start_hms": hms(cursor),
                "merged_end_hms": hms(cursor + dur),
            })
            cursor += dur

        return {
            "part_count": len(v_paths),
            "video_merge_mode": video_mode,
            "audio_merge_mode": audio_mode,
            "total_duration_sec": round(get_duration_sec(out_video), 3),
            "parts": parts_meta,
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def verify_stream_uniformity(
    clip_paths: list[Path],
    auto_normalize_audio: bool = False,
    target_sample_rate: int = DEFAULT_AUDIO_SAMPLE_RATE,
    target_channels: int = DEFAULT_AUDIO_CHANNELS,
    target_bitrate: str = DEFAULT_AUDIO_BITRATE,
) -> dict:
    """
    Hard Gate before lossless `-c copy` concat or Stage 3 segmentation:
    Verify every clip shares identical video and audio stream parameters
    (codec, resolution, pix_fmt, frame rate, audio sample_rate, channels).

    If `auto_normalize_audio=True` and ONLY audio parameters diverge, re-encode
    the audio stream in-place (`-c:v copy` + standardized AAC) on mismatched
    clips and re-verify uniformity.
    """
    if not clip_paths:
        raise ValueError("verify_stream_uniformity: clip_paths is empty.")

    def _scan(paths: list[Path]):
        v_groups: dict[tuple, list[Path]] = {}
        a_groups: dict[tuple, list[Path]] = {}
        for p in paths:
            info = probe_media(p)
            streams = info.get("streams", [])
            v_s = next((s for s in streams if s.get("codec_type") == "video"), None)
            a_s = next((s for s in streams if s.get("codec_type") == "audio"), None)
            v_sig = (
                (v_s.get("codec_name"), v_s.get("width"), v_s.get("height"), v_s.get("pix_fmt"), v_s.get("r_frame_rate"))
                if v_s else ("none",)
            )
            a_sig = (
                (a_s.get("codec_name"), str(a_s.get("sample_rate", "")), int(a_s.get("channels", 0)))
                if a_s else ("none", "0", 0)
            )
            v_groups.setdefault(v_sig, []).append(p)
            a_groups.setdefault(a_sig, []).append(p)
        return v_groups, a_groups

    v_groups, a_groups = _scan(clip_paths)

    if len(v_groups) > 1:
        details = "; ".join(
            f"{sig}: {len(ps)} files (e.g. {[p.name for p in ps[:3]]})"
            for sig, ps in v_groups.items()
        )
        raise RuntimeError(
            f"[STREAM UNIFORMITY HARD GATE BLOCKED] 偵測到片段視訊流規格不一致，禁止執行無損 -c copy 合併或分段！\n"
            f"  視訊規格分布：{details}\n"
            f"  請使用 stage2a_render_highlights.py（或 --only-pas）統一重渲異常片段。"
        )

    normalized_files: list[str] = []
    if len(a_groups) > 1:
        if auto_normalize_audio:
            target_sig = ("aac", str(int(target_sample_rate)), int(target_channels))
            a_args = build_audio_codec_args(
                sample_rate=target_sample_rate,
                channels=target_channels,
                bitrate=target_bitrate,
            )
            for sig, ps in a_groups.items():
                if sig == target_sig:
                    continue
                for p in ps:
                    tmp_out = p.with_name(f"{p.stem}.norm_tmp.mp4")
                    if sig[0] == "none":
                        dur = get_duration_sec(p)
                        subprocess.run([
                            "ffmpeg", "-y", "-v", "error",
                            "-i", str(p),
                            "-f", "lavfi", "-t", f"{dur:.3f}",
                            "-i", f"anullsrc=r={int(target_sample_rate)}:cl={'stereo' if target_channels == 2 else 'mono'}",
                            "-map", "0:v:0", "-map", "1:a:0",
                            "-c:v", "copy", *a_args,
                            "-shortest", "-movflags", "+faststart",
                            str(tmp_out),
                        ], check=True)
                    else:
                        subprocess.run([
                            "ffmpeg", "-y", "-v", "error",
                            "-i", str(p),
                            "-map", "0:v:0", "-map", "0:a:0",
                            "-c:v", "copy", *a_args,
                            "-movflags", "+faststart",
                            str(tmp_out),
                        ], check=True)
                    tmp_out.replace(p)
                    normalized_files.append(p.name)
            v_groups, a_groups = _scan(clip_paths)
            if len(a_groups) > 1:
                raise RuntimeError(
                    f"[STREAM UNIFORMITY HARD GATE BLOCKED] 自動正規化音訊後仍存在不一致：{list(a_groups.keys())}"
                )
        else:
            details = "; ".join(
                f"{sig[0]}/{sig[1]}Hz/{sig[2]}ch: {len(ps)} files (e.g. {[p.name for p in ps[:3]]})"
                for sig, ps in a_groups.items()
            )
            raise RuntimeError(
                f"[STREAM UNIFORMITY HARD GATE BLOCKED] 偵測到片段音訊取樣率或聲道規格不一致，禁止執行無損 -c copy 合併或分段！\n"
                f"  音訊規格分布：{details}\n"
                f"  請改用 stage2a_render_1080p60.py --only-pas 重渲異常片段，或加上 --auto-normalize-audio 以無損視訊統一音訊為 {target_sample_rate}Hz/{target_channels}ch。"
            )

    v_sig = next(iter(v_groups.keys()))
    a_sig = next(iter(a_groups.keys()))
    return {
        "total_clips": len(clip_paths),
        "video_signature": {
            "codec_name": v_sig[0],
            "width": v_sig[1] if len(v_sig) > 1 else None,
            "height": v_sig[2] if len(v_sig) > 2 else None,
            "pix_fmt": v_sig[3] if len(v_sig) > 3 else None,
            "r_frame_rate": v_sig[4] if len(v_sig) > 4 else None,
        },
        "audio_signature": {
            "codec_name": a_sig[0],
            "sample_rate": int(a_sig[1]) if str(a_sig[1]).isdigit() else 0,
            "channels": a_sig[2],
        },
        "normalized_files": normalized_files,
    }


def get_duration_sec(path: Path) -> float:
    info = probe_media(path)
    return float(info["format"]["duration"])


def has_audio_stream(path: Path) -> bool:
    info = probe_media(path)
    return any(s.get("codec_type") == "audio" for s in info.get("streams", []))
