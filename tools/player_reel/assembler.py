"""雙軌精華影片組裝引擎 (tools/player_reel/assembler.py)。

職責：
- Fast 模式：全組通過強化指紋檢核（`tbn`、`sar`、`avc1`、`|dur_v-dur_a|<=50ms`、`start_time`）
  則直接 `-c copy`；否則僅對異常切片或整組標準化至 `CANONICAL_SPEC` 後無損串接。
- Showcase 模式：Pillow 片頭卡／Lower-Third／片尾卡 ＋ 2-pass `loudnorm` ＋ 單段快取後 `-c copy`。
- 原子輸出 `.mp4`（最終 `ffprobe` 驗收：視音雙軌、`+faststart`、誤差 `< 0.5s`）、`.chapters.txt` 與 `.report.json`。
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Optional

from tools.player_reel.chapters import build_chapters
from tools.player_reel.framing import compute_adaptive_fg_height, detect_baseball_framing
from tools.player_reel.graphics import (
    compute_graphics_hash,
    load_presets,
    render_intro_card,
    render_lower_third,
    render_outro_card,
)
from tools.player_reel.logging_utils import RunLogger, new_run_id
from tools.player_reel.models import (
    BuildReport,
    ClipRecord,
    ClipTrimSpec,
    DEFAULT_VERTICAL_FIT,
    HwAccelMode,
    PlacedClipReport,
    ProbeFingerprint,
    ReelAspect,
    ReelMode,
    ReelScope,
    SkippedClip,
    VerticalFitMode,
)
from tools.player_reel.probe import (
    has_faststart,
    is_fast_concat_compatible,
    probe_media,
    resolve_binary,
)
from tools.player_reel.roster import RosterRegistry
from tools.player_reel.storage import ClipStorageBackend, fetch_clips_parallel
from tools.player_reel.transcoder import mix_bgm, normalize_clip, probe_hw_encoder, render_card_video


def _compute_norm_cache_key(
    *,
    clip_id: str,
    src_path: Path,
    mode: ReelMode,
    aspect: ReelAspect,
    fps: int,
    loudnorm: bool,
    overlay_hash: str,
    template_version: str,
    encoder: str = "libx264",
    vertical_fit: VerticalFitMode = DEFAULT_VERTICAL_FIT,
    crop_center_x: float = 0.5,
    fg_height: Optional[int] = None,
    trim: Optional[ClipTrimSpec] = None,
) -> str:
    st = src_path.stat()
    raw = f"{clip_id}|{st.st_size}|{st.st_mtime_ns}|{mode}|{aspect}|{fps}|{int(loudnorm)}|{overlay_hash}|{template_version}"
    if aspect == "9:16":
        raw = f"{raw}|vfit={vertical_fit}|sfv1|cx={crop_center_x:.3f}|fh={fg_height or 0}"
    if trim is not None and trim.is_nonzero():
        raw = f"{raw}|trim={trim.start_delta_s:.2f},{trim.end_delta_s:.2f}"
    if encoder and encoder != "libx264":
        raw = f"{raw}|{encoder}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _concat_copy_atomic(
    file_paths: list[Path],
    dest_path: Path,
    *,
    work_dir: Path,
    ffmpeg_bin: str = "ffmpeg",
    timeout: int = 300,
) -> Path:
    resolved = resolve_binary(ffmpeg_bin)
    work_dir.mkdir(parents=True, exist_ok=True)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    list_file = work_dir / f"concat_{os.getpid()}_{time.monotonic_ns()}.txt"
    tmp_out = dest_path.with_name(f".{dest_path.stem}.tmp.{os.getpid()}{dest_path.suffix}")

    lines: list[str] = []
    for fp in file_paths:
        escaped = fp.resolve().as_posix().replace("'", "'\\''")
        lines.append(f"file '{escaped}'")
    list_file.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")

    try:
        cmd = [
            resolved,
            "-hide_banner",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(list_file),
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            str(tmp_out),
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
        if res.returncode != 0 or not tmp_out.exists() or tmp_out.stat().st_size <= 0:
            raise RuntimeError(
                f"FFmpeg concat -c copy 失敗：{(res.stderr or '').strip()[-400:]}"
            )
        os.replace(tmp_out, dest_path)
        return dest_path
    except Exception:
        if tmp_out.exists():
            try:
                tmp_out.unlink()
            except OSError:
                pass
        raise
    finally:
        if list_file.exists():
            try:
                list_file.unlink()
            except OSError:
                pass


def _build_stats_summary(clips: list[ClipRecord]) -> str:
    ev_counts = Counter(c.event_type for c in clips)
    total_rbi = sum(c.rbi for c in clips)
    parts = [f"{len(clips)} 支精華"]
    # 打擊
    if ev_counts["HR"]:
        parts.append(f"{ev_counts['HR']} 全壘打")
    if ev_counts["3B"]:
        parts.append(f"{ev_counts['3B']} 三壘安打")
    if ev_counts["2B"]:
        parts.append(f"{ev_counts['2B']} 二壘安打")
    if ev_counts["1B"]:
        parts.append(f"{ev_counts['1B']} 一壘安打")
    if total_rbi:
        parts.append(f"{total_rbi} 打點")
    # 投球
    if ev_counts["K_PITCH"]:
        parts.append(f"{ev_counts['K_PITCH']} 奪三振")
    if ev_counts["OUT_PITCH"]:
        parts.append(f"{ev_counts['OUT_PITCH']} 解決打席")
    # 守備
    if ev_counts["WEB_GEM"]:
        parts.append(f"{ev_counts['WEB_GEM']} 美技/雙殺")
    def_outs = ev_counts["PUTOUT"] + ev_counts["CATCH"]
    if def_outs:
        parts.append(f"{def_outs} 守備出局")
    # 跑壘
    if ev_counts["SB"]:
        parts.append(f"{ev_counts['SB']} 盜壘")
    return " • ".join(parts)


def assemble_reel(
    clips: list[ClipRecord],
    *,
    backend: ClipStorageBackend,
    output_path: Path | str,
    cache_dir: Path | str = Path(".cache/player_reel"),
    roster: Optional[RosterRegistry] = None,
    presets: Optional[dict[str, Any]] = None,
    scope: ReelScope = "player",
    player_uid: Optional[str] = None,
    title: str = "台中小海盜 個人精華",
    subtitle: str = "台中小海盜",
    mode: ReelMode = "fast",
    aspect: ReelAspect = "16:9",
    vertical_fit: VerticalFitMode = DEFAULT_VERTICAL_FIT,
    smart_framing: bool = True,
    fps: int = 30,
    hwaccel: HwAccelMode = "none",
    loudnorm: bool = True,
    display_name_mode: Literal["masked", "local"] = "masked",
    include_intro: bool = True,
    include_outro: bool = True,
    overlay: bool = True,
    bgm_path: Optional[Path | str] = None,
    bgm_volume: float = 0.15,
    workers: int = 4,
    keep_temp: bool = False,
    clip_trims: Optional[dict[str, ClipTrimSpec]] = None,
    raw_videos_dir: Optional[Path | str] = None,
    logger: Optional[RunLogger] = None,
) -> BuildReport:
    """執行完整精華組裝管線並回傳 `BuildReport`。"""
    t_start = time.monotonic()
    cfg = presets or load_presets()
    template_version = str(cfg.get("template_version", "1.0"))
    intro_dur = float(cfg.get("intro_duration_s", 3.0))
    outro_dur = float(cfg.get("outro_duration_s", 3.0))

    run_logger = logger or RunLogger("assembler")
    out_mp4 = Path(output_path)
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    chapters_path = out_mp4.with_suffix(".chapters.txt")
    report_path = out_mp4.with_suffix(".report.json")

    if not clips:
        raise ValueError("沒有任何符合條件的切片可供組裝")

    cdir = Path(cache_dir)
    norm_cache_dir = cdir / "normalized"
    norm_cache_dir.mkdir(parents=True, exist_ok=True)

    # 1. 平行抓取並快取原始切片（含選配秒數微調）
    trims_map = clip_trims or {}
    trim_warnings: list[str] = []
    ready_map, skipped_clips = fetch_clips_parallel(
        clips,
        backend,
        cdir,
        max_workers=workers,
        logger=run_logger,
        clip_trims=trims_map,
        raw_videos_dir=raw_videos_dir,
        warnings_out=trim_warnings,
    )
    for w in trim_warnings:
        run_logger.log("trim", status="warn", detail=w)
    ordered_ready: list[tuple[ClipRecord, Path, bool]] = []
    for clip in clips:
        if clip.clip_id in ready_map:
            p, hit = ready_map[clip.clip_id]
            ordered_ready.append((clip, p, hit))

    if not ordered_ready:
        raise RuntimeError(
            f"全部 {len(clips)} 支切片皆無法讀取或損毀，無法產出精華影片"
        )

    # 2. 嚴格 FFprobe 指紋分析
    fingerprints: list[ProbeFingerprint] = []
    valid_entries: list[tuple[ClipRecord, Path, bool, ProbeFingerprint]] = []
    for clip, path, hit in ordered_ready:
        try:
            fp = probe_media(path, timeout=30)
            if not fp.has_video or fp.duration_s <= 0:
                raise RuntimeError("缺少有效視訊軌或時長為 0")
            fingerprints.append(fp)
            valid_entries.append((clip, path, hit, fp))
        except Exception as err:
            skipped_clips.append(
                SkippedClip(clip_id=clip.clip_id, reason=str(err)[:300], stage="probe")
            )

    if not valid_entries:
        raise RuntimeError("通過 ffprobe 檢核之有效切片數為 0")

    def _name_for(clip: ClipRecord) -> str:
        if roster is not None:
            return roster.get_display_name(clip.player_uid, mode=display_name_mode)
        return clip.masked_name

    temp_root = Path(tempfile.mkdtemp(prefix="pirates_reel_"))
    try:
        concat_inputs: list[Path] = []
        placed_reports: list[PlacedClipReport] = []
        chapter_segments: list[tuple[float, str]] = []
        cursor_s = 0.0
        cache_hits = sum(1 for _, _, hit, _ in valid_entries if hit)

        hero_uid = player_uid or (valid_entries[0][0].player_uid if scope == "player" else None)
        hero_name = (
            roster.get_display_name(hero_uid, mode=display_name_mode)
            if (scope == "player" and hero_uid and roster is not None)
            else (valid_entries[0][0].masked_name if scope == "player" else "團隊精選合輯")
        )
        hero_jersey = roster.get_jersey(hero_uid) if (scope == "player" and hero_uid and roster is not None) else ""
        stats_summary = _build_stats_summary([e[0] for e in valid_entries])

        # 決定是否走純 Fast 無損直拼
        need_transcode_layout = (mode == "showcase") or (aspect == "9:16")
        fast_ok, fast_reasons = (False, ["showcase/9:16"]) if need_transcode_layout else is_fast_concat_compatible(fingerprints)
        resolved_encoder = "libx264"

        if mode == "fast" and aspect == "16:9" and fast_ok:
            # 100% 通過強化指紋檢核 → 極速無損直拼
            for clip, raw_path, raw_hit, fp in valid_entries:
                seg_dur = fp.video_duration_s if fp.video_duration_s > 0 else fp.duration_s
                concat_inputs.append(raw_path)
                placed_reports.append(
                    PlacedClipReport(
                        clip_id=clip.clip_id,
                        player_uid=clip.player_uid,
                        date=clip.date,
                        opponent=clip.opponent,
                        event_type=clip.event_type,
                        output_start_s=round(cursor_s, 3),
                        output_end_s=round(cursor_s + seg_dur, 3),
                        duration_s=round(seg_dur, 3),
                        cache_hit=raw_hit,
                        reencoded=False,
                    )
                )
                ch_ev = (
                    f"[{clip.position}] {clip.event_type}"
                    if (clip.role == "defense" and clip.position)
                    else clip.event_type
                )
                ch_label = f"{clip.inning} {_name_for(clip)} {ch_ev}"
                if clip.rbi > 0:
                    ch_label += f" ({clip.rbi}打點)"
                chapter_segments.append((cursor_s, ch_label))
                cursor_s += seg_dur
        else:
            # 轉碼至統一 CANONICAL_SPEC（Showcase 含片頭/Lower-Third/片尾；Fast 異質回退標準化）
            resolved_encoder = probe_hw_encoder(hwaccel)
            if mode == "fast" and fast_reasons:
                run_logger.log(
                    "compat_check",
                    status="warn",
                    detail=f"Fast 直拼不相容，自動標準化：{'; '.join(fast_reasons[:5])}",
                )

            if mode == "showcase" and include_intro:
                intro_png = temp_root / "intro.png"
                intro_mp4 = temp_root / "intro.mp4"
                render_intro_card(
                    intro_png,
                    scope=scope,
                    title=title,
                    subtitle=subtitle,
                    display_name=hero_name,
                    jersey=hero_jersey,
                    stats_summary=stats_summary,
                    aspect=aspect,
                    presets=cfg,
                )
                render_card_video(
                    intro_png,
                    intro_mp4,
                    duration_s=intro_dur,
                    aspect=aspect,
                    fps=fps,
                    resolved_encoder=resolved_encoder,
                )
                intro_fp = probe_media(intro_mp4, timeout=30)
                concat_inputs.append(intro_mp4)
                chapter_segments.append((0.0, "開場"))
                cursor_s += intro_fp.video_duration_s if intro_fp.video_duration_s > 0 else intro_dur

            for clip, raw_path, raw_hit, fp in valid_entries:
                disp_name = _name_for(clip)
                use_ov = (mode == "showcase") and overlay
                ov_hash = (
                    compute_graphics_hash(
                        template_version=template_version,
                        display_name=disp_name,
                        aspect=aspect,
                        payload={
                            "date": clip.date,
                            "tournament": clip.tournament,
                            "opponent": clip.opponent,
                            "inning": clip.inning,
                            "role": clip.role,
                            "pos": clip.position or "",
                            "ev": clip.event_type,
                            "rbi": clip.rbi,
                            "desc": clip.desc,
                        },
                    )
                    if use_ov
                    else "none"
                )
                use_smart_crop = (aspect == "9:16") and (vertical_fit != "blur") and smart_framing
                if use_smart_crop:
                    framing = detect_baseball_framing(raw_path)
                    crop_cx = framing.center_x
                    fg_h = compute_adaptive_fg_height(
                        vertical_fit,
                        src_width=fp.width,
                        src_height=fp.height,
                        span_w=framing.span_w,
                    )
                else:
                    crop_cx = 0.5
                    fg_h = None

                norm_key = _compute_norm_cache_key(
                    clip_id=clip.clip_id,
                    src_path=raw_path,
                    mode=mode,
                    aspect=aspect,
                    fps=fps,
                    loudnorm=(loudnorm if mode == "showcase" else False),
                    overlay_hash=ov_hash,
                    template_version=template_version,
                    encoder=resolved_encoder,
                    vertical_fit=vertical_fit,
                    crop_center_x=crop_cx,
                    fg_height=fg_h,
                    trim=trims_map.get(clip.clip_id),
                )
                norm_path = norm_cache_dir / f"{clip.clip_id}_{norm_key}.mp4"
                norm_hit = False
                if norm_path.is_file() and norm_path.stat().st_size > 0:
                    try:
                        nfp = probe_media(norm_path, timeout=20)
                        if nfp.has_video and nfp.has_audio and nfp.duration_s > 0:
                            norm_hit = True
                            try:
                                os.utime(norm_path, None)
                            except OSError:
                                pass
                    except Exception:
                        norm_hit = False

                if not norm_hit:
                    ov_png: Optional[Path] = None
                    if use_ov:
                        ov_png = temp_root / f"ov_{clip.clip_id}.png"
                        render_lower_third(
                            ov_png,
                            clip=clip,
                            display_name=disp_name,
                            aspect=aspect,
                            presets=cfg,
                        )
                    normalize_clip(
                        raw_path,
                        norm_path,
                        fp=fp,
                        target_aspect=aspect,
                        target_fps=fps,
                        vertical_fit=vertical_fit,
                        crop_center_x=crop_cx,
                        fg_height=fg_h,
                        loudnorm=(loudnorm if mode == "showcase" else False),
                        overlay_png=ov_png,
                        fade_s=0.25 if mode == "showcase" else 0.0,
                        resolved_encoder=resolved_encoder,
                        logger=run_logger,
                        clip_id=clip.clip_id,
                    )
                    nfp = probe_media(norm_path, timeout=30)
                else:
                    cache_hits += 1

                seg_dur = nfp.video_duration_s if nfp.video_duration_s > 0 else nfp.duration_s
                concat_inputs.append(norm_path)
                placed_reports.append(
                    PlacedClipReport(
                        clip_id=clip.clip_id,
                        player_uid=clip.player_uid,
                        date=clip.date,
                        opponent=clip.opponent,
                        event_type=clip.event_type,
                        output_start_s=round(cursor_s, 3),
                        output_end_s=round(cursor_s + seg_dur, 3),
                        duration_s=round(seg_dur, 3),
                        cache_hit=raw_hit or norm_hit,
                        reencoded=not norm_hit,
                        crop_center_x=round(crop_cx, 3) if (aspect == "9:16" and vertical_fit != "blur") else None,
                    )
                )
                ch_ev = (
                    f"[{clip.position}] {clip.event_type}"
                    if (clip.role == "defense" and clip.position)
                    else clip.event_type
                )
                ch_label = f"{clip.inning} {disp_name} {ch_ev}"
                if clip.rbi > 0:
                    ch_label += f" ({clip.rbi}打點)"
                chapter_segments.append((cursor_s, ch_label))
                cursor_s += seg_dur

            if mode == "showcase" and include_outro:
                outro_png = temp_root / "outro.png"
                outro_mp4 = temp_root / "outro.mp4"
                render_outro_card(
                    outro_png,
                    title=hero_name if scope == "player" else title,
                    stats_summary=stats_summary,
                    aspect=aspect,
                    presets=cfg,
                )
                render_card_video(
                    outro_png,
                    outro_mp4,
                    duration_s=outro_dur,
                    aspect=aspect,
                    fps=fps,
                    resolved_encoder=resolved_encoder,
                )
                outro_fp = probe_media(outro_mp4, timeout=30)
                concat_inputs.append(outro_mp4)
                cursor_s += outro_fp.video_duration_s if outro_fp.video_duration_s > 0 else outro_dur

        # 3. 合併輸出至暫存成品
        assembled_tmp = temp_root / "assembled.mp4"
        _concat_copy_atomic(concat_inputs, assembled_tmp, work_dir=temp_root)

        # 4. 選配背景音樂混音
        final_tmp = temp_root / "final.mp4"
        if bgm_path:
            mix_bgm(assembled_tmp, bgm_path, final_tmp, bgm_volume=bgm_volume)
        else:
            final_tmp = assembled_tmp

        # 5. 最終 ffprobe 驗收（視音雙軌、+faststart、總長誤差 < 0.5s）
        final_fp = probe_media(final_tmp, timeout=30)
        faststart_ok = has_faststart(final_tmp)
        if not final_fp.has_video or not final_fp.has_audio:
            raise RuntimeError(
                f"最終成片驗收失敗：has_video={final_fp.has_video}, has_audio={final_fp.has_audio}"
            )
        if not faststart_ok:
            raise RuntimeError("最終成片驗收失敗：缺少 MP4 +faststart（moov 不在 mdat 前）")
        dur_err = abs(final_fp.duration_s - cursor_s)
        if dur_err >= 0.5:
            raise RuntimeError(
                f"最終成片總長誤差超標：實際 {final_fp.duration_s:.3f}s vs 預期 {cursor_s:.3f}s (差 {dur_err:.3f}s)"
            )

        # 6. 原子落地 MP4、章節與報告
        out_atomic = out_mp4.with_name(f".{out_mp4.name}.tmp.{os.getpid()}")
        shutil.copy2(final_tmp, out_atomic)
        os.replace(out_atomic, out_mp4)

        _entries, chapters_text, ch_valid, ch_warnings = build_chapters(
            chapter_segments, final_fp.duration_s
        )
        ch_tmp = chapters_path.with_name(f".{chapters_path.name}.tmp.{os.getpid()}")
        ch_tmp.write_text(chapters_text + ("\n" if chapters_text else ""), encoding="utf-8", newline="\n")
        os.replace(ch_tmp, chapters_path)

        total_reqs = len(clips)
        denom = max(1, len(valid_entries) * (2 if (mode == "showcase" or aspect == "9:16") else 1))
        report = BuildReport(
            run_id=run_logger.run_id,
            created_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            scope=scope,
            player_uid=hero_uid if scope == "player" else None,
            display_name_mode=display_name_mode,
            mode=mode,
            aspect=aspect,
            vertical_fit=vertical_fit if aspect == "9:16" else None,
            fps=fps,
            encoder=resolved_encoder,
            loudnorm=loudnorm,
            output_path=str(out_mp4),
            chapters_path=str(chapters_path),
            requested_clips=total_reqs,
            included_clips=len(valid_entries),
            skipped_clips=skipped_clips,
            cache_hits=cache_hits,
            cache_hit_rate=round(min(1.0, cache_hits / denom), 3),
            total_encode_s=round(time.monotonic() - t_start, 2),
            expected_duration_s=round(cursor_s, 3),
            output_duration_s=round(final_fp.duration_s, 3),
            duration_error_s=round(dur_err, 3),
            has_faststart=faststart_ok,
            chapters_valid_for_youtube=ch_valid,
            chapter_warnings=ch_warnings,
            trim_warnings=trim_warnings,
            placed_clips=placed_reports,
        )
        rp_tmp = report_path.with_name(f".{report_path.name}.tmp.{os.getpid()}")
        rp_tmp.write_text(report.model_dump_json(indent=2) + "\n", encoding="utf-8", newline="\n")
        os.replace(rp_tmp, report_path)

        run_logger.log(
            "complete",
            duration_ms=(time.monotonic() - t_start) * 1000.0,
            detail=f"included={report.included_clips}/{total_reqs},dur={report.output_duration_s}s,err={report.duration_error_s}s",
        )
        return report
    finally:
        if not keep_temp:
            shutil.rmtree(temp_root, ignore_errors=True)
