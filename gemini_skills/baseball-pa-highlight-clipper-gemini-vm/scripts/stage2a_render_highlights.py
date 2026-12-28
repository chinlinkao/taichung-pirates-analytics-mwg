"""
Stage 2A: High-quality rendering with Traditional Chinese top-left badge
(including explicit '待確認' blind-spot tagging), native-FPS auto-detection,
CRF 17 + preset=fast + fixed 2s keyframe interval (for lossless Stage 3
splitting), disabled 75 MB auto-CRF double compression by default
(--max-size-mb 0), HLS m3u8 HQ download fallback, native multi-URL HQ
auto-merging, strengthened Stage 1.6 Hard Gate verification (forbidding
--force-skip-audit on count_mismatch), and seamless concat into the final MP4.
"""

from __future__ import annotations

import json
import math
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional, Sequence, Union

from config import (
    build_audio_codec_args,
    build_video_codec_args,
    detect_font,
    escape_drawtext_fontpath,
    escape_drawtext_text,
    normalize_and_concat_media,
    parse_youtube_urls,
    probe_media,
    resolve_clip_badge_label,
    verify_stream_uniformity,
)


def _detect_source_fps(video_path: Path, max_fps: int = 60) -> int:
    """Detect native integer FPS from source video stream (capped at max_fps)."""
    try:
        info = probe_media(video_path)
        for s in info.get("streams", []):
            if s.get("codec_type") == "video" and s.get("r_frame_rate"):
                num, den = s["r_frame_rate"].split("/")
                val = float(num) / max(1.0, float(den))
                if 15.0 <= val <= max_fps + 1.0:
                    return int(round(min(val, float(max_fps))))
    except Exception:
        pass
    return 30


def _download_single_hq_video(url: str, out_path: Path, no_check_cert: bool = False) -> Path:
    """Download a single <=1080p YouTube video stream to `out_path` with HLS m3u8 fallback."""
    if out_path.exists():
        print(f"[Stage 2A] Reusing existing HQ video: {out_path.name}")
        return out_path

    cert_flag = (["--no-check-certificates"] if no_check_cert else []) + [
        "--js-runtimes", "node", "--retries", "10", "--fragment-retries", "10", "--concurrent-fragments", "8",
    ]
    print(f"[Stage 2A] Downloading high-quality (<=1080p) video -> {out_path.name}...")
    try:
        subprocess.run([
            "yt-dlp", *cert_flag,
            "-f", "299/137/bestvideo[height<=1080][vcodec^=avc1][ext=mp4]/bestvideo[height<=1080][ext=mp4]/bestvideo[height<=1080]/136",
            "-o", str(out_path),
            url,
        ], check=True)
    except subprocess.CalledProcessError:
        print(f"[Stage 2A] Direct DASH HQ video failed (e.g. HTTP 403) for {out_path.name}; falling back to HLS m3u8 stream (301/270/232)...")
        out_path.unlink(missing_ok=True)
        subprocess.run([
            "yt-dlp", *cert_flag,
            "-f", "301/270/bestvideo[protocol^=m3u8][height<=1080][vcodec^=avc1]/bestvideo[protocol^=m3u8][height<=1080]/232/96/95",
            "-o", str(out_path),
            url,
        ], check=True)
    return out_path


def download_hq_video(
    url: Union[str, Sequence[str]],
    work_dir: Path,
    no_check_cert: bool = False,
    out_path: Optional[Path] = None,
) -> Path:
    """
    Download 1080p60 (or best <=1080p) video stream(s) from YouTube with HLS m3u8 fallback.
    When multiple URLs are provided (comma/newline-separated string or list), downloads
    every part and merges them into a single continuous HQ MP4 (lossless `-c copy` if
    specs match, or CRF 17 uniform normalization if resolution/FPS differ).
    """
    urls = parse_youtube_urls(url)
    if not urls:
        raise ValueError("download_hq_video: no valid YouTube URL provided.")

    hq_path = Path(out_path).resolve() if out_path else (work_dir / "raw_1080p60.mp4")
    hq_path.parent.mkdir(parents=True, exist_ok=True)
    if hq_path.exists():
        print(f"[Stage 2A] Reusing existing HQ video: {hq_path.name}")
        return hq_path

    if len(urls) == 1:
        return _download_single_hq_video(urls[0], hq_path, no_check_cert=no_check_cert)

    parts_dir = work_dir / "raw_parts"
    parts_dir.mkdir(parents=True, exist_ok=True)
    part_paths: list[Path] = []
    print(f"[Stage 2A] Multi-URL mode detected ({len(urls)} parts): downloading & auto-merging HQ streams...")
    for idx, u in enumerate(urls, 1):
        p_out = parts_dir / f"part{idx:02d}_hq.mp4"
        _download_single_hq_video(u, p_out, no_check_cert=no_check_cert)
        part_paths.append(p_out)

    merge_info = normalize_and_concat_media(
        part_videos=part_paths,
        out_video=hq_path,
        part_labels=urls,
        encoder="libx264",
        crf=17,
        preset="fast",
    )
    (work_dir / "hq_merge_map.json").write_text(
        json.dumps(merge_info, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    for p_out in part_paths:
        p_out.unlink(missing_ok=True)
    print(
        f"[Stage 2A] Merged {len(urls)} HQ parts ({merge_info['video_merge_mode']}, "
        f"total={merge_info['total_duration_sec']:.1f}s) -> {hq_path.name}"
    )
    return hq_path


def verify_official_audit_gate(work_dir: Path, manifest: dict, force_skip_audit: bool = False) -> None:
    """
    Hard Gate: Refuse to render if official_conflict_report.json exists and still
    contains unresolved conflicted half-innings OR if manifest PA count diverges
    from official total_official count.

    CRITICAL: --force-skip-audit is STRICTLY FORBIDDEN whenever any half-inning
    has `count_mismatch` or total PA count diverges from `total_official`.
    """
    report_path = work_dir / "official_conflict_report.json"
    if not report_path.exists():
        return
    report = json.loads(report_path.read_text(encoding="utf-8"))

    # Non-bypassable check: count_mismatch or total PA count divergence
    # (in explicitly approved allow_partial mode with documented missing PAs, compare against total_official - documented_missing_official_count)
    count_mismatch_innings = [
        ci.get("inning_half", "?")
        for ci in report.get("conflicted_innings", [])
        if any(iss.get("type") == "count_mismatch" for iss in ci.get("issues", []))
    ]
    tot_off = report.get("total_official")
    cur_cnt = len(manifest.get("clips", []))
    allow_partial = bool(report.get("allow_partial", False))
    doc_missing = int(report.get("documented_missing_official_count") or 0)
    partial_manifest_ok = bool(manifest.get("truncated_source") is True or manifest.get("allow_partial") is True)
    if allow_partial and doc_missing > 0 and partial_manifest_ok and tot_off is not None:
        expected_cnt = int(tot_off) - doc_missing
        count_label = f"核准局部放行預期數 ({expected_cnt} = 官網 {tot_off} - 已記錄缺漏 {doc_missing})"
    else:
        expected_cnt = int(tot_off) if tot_off is not None else None
        count_label = f"官網打席數 ({tot_off})"

    if count_mismatch_innings or (expected_cnt is not None and cur_cnt != expected_cnt):
        raise RuntimeError(
            f"[Stage 2A HARD GATE BLOCKED — CANNOT FORCE SKIP] 嚴禁在打席數不符時使用 --force-skip-audit 跳過稽核！"
            f"manifest 打席數 ({cur_cnt}) vs {count_label}，count_mismatch 半局：{count_mismatch_innings}。"
            f"請保留 Stage 1 揮棒錨點重新目視覆核上述半局原片並修正 pa_clips_manifest.json，直到打席數一致且通過 stage16_official_reconcile.py。"
        )

    if force_skip_audit:
        print("[Stage 2A] Warning: --force-skip-audit enabled (PA counts match); bypassing remaining Stage 1.6 debugging gates.")
        return

    unresolved = report.get("unresolved_innings")
    if unresolved is None:
        unresolved = [ci.get("inning_half", "?") for ci in report.get("conflicted_innings", [])]
    if unresolved:
        clips_hint = report.get("required_audit_clips", [])
        raise RuntimeError(
            f"[Stage 2A HARD GATE BLOCKED] official_conflict_report.json 尚有未完成多模態複檢的衝突半局：{unresolved}。"
            f"請先針對每個衝突半局保留 Stage 1 揮棒錨點並檢視稽核影片（{clips_hint}），"
            f"修正時間軸並標記 audit_verified=true 與 audit_evidence 後重新執行 stage16_official_reconcile.py 確認 0 conflicted，再進行渲染。"
        )


def render_highlights(
    work_dir: Path,
    out_dir: Path,
    hq_video: Path,
    audio_path: Optional[Path] = None,
    output_name: str = "pa_highlights_1080p60.mp4",
    fps: int = 0,
    crf: int = 17,
    preset: str = "fast",
    keyframe_sec: float = 2.0,
    workers: int = 4,
    encoder: str = "libx264",
    zh_font: Optional[str] = None,
    no_overlay: bool = False,
    force_skip_audit: bool = False,
    max_size_mb: float = 0.0,
    only_pas: Optional[list[str]] = None,
    auto_normalize_audio: bool = False,
) -> Path:
    t0 = time.time()
    clips_dir = work_dir / "clips_hq"
    clips_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    manifest_path = out_dir / "pa_clips_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    verify_official_audit_gate(work_dir, manifest, force_skip_audit=force_skip_audit)

    clips = manifest["clips"]
    if not clips:
        raise ValueError("pa_clips_manifest.json 中沒有任何打席片段可供渲染。")

    eff_fps = fps if (fps and fps > 0) else _detect_source_fps(hq_video, max_fps=60)
    gop_size = max(1, int(round(eff_fps * keyframe_sec))) if (keyframe_sec and keyframe_sec > 0) else None
    font_arg = escape_drawtext_fontpath(detect_font(prefer_cjk=True, override=zh_font))
    if not font_arg and not no_overlay:
        print("[Stage 2A] Warning: 未偵測到中文字型，請用 --zh-font 指定字型路徑以避免中文角標亂碼。")

    use_separate_audio = audio_path is not None and audio_path.exists()
    v_args = build_video_codec_args(
        encoder=encoder,
        quality=crf,
        preset=preset,
        fps=eff_fps,
        high_profile=True,
        gop_size=gop_size,
    )
    a_args = build_audio_codec_args()
    eff_workers = min(max(1, workers), 3) if encoder == "h264_qsv" else max(1, workers)
    gop_note = f", gop={gop_size} ({keyframe_sec:.1f}s)" if gop_size else ""

    if only_pas:
        wanted = {str(x).strip() for x in only_pas if str(x).strip()}
        known = {str(c["pa_id"]) for c in clips}
        unknown = sorted(wanted - known)
        if unknown:
            raise ValueError(f"--only-pas 包含不存在於 manifest 的打席 ID：{unknown}")
        render_targets = [
            c for c in clips
            if str(c["pa_id"]) in wanted or not (clips_dir / f"{c['pa_id']}.mp4").exists()
        ]
        print(
            f"[Stage 2A] Incremental re-render: {len(render_targets)}/{len(clips)} clips "
            f"({eff_fps}fps, Q={crf}, preset={preset}{gop_note}, audio=44100Hz/2ch, encoder={encoder}, workers={eff_workers})..."
        )
    else:
        render_targets = clips
        print(
            f"[Stage 2A] Rendering {len(render_targets)} clips "
            f"({eff_fps}fps, Q={crf}, preset={preset}{gop_note}, audio=44100Hz/2ch, encoder={encoder}, workers={eff_workers})..."
        )

    def _render_one(c: dict):
        pa_id = c["pa_id"]
        cs = float(c["clip_start_sec"])
        dur = round(float(c["clip_end_sec"]) - cs, 3)
        out_mp4 = clips_dir / f"{pa_id}.mp4"

        vf_filters = []
        if not no_overlay:
            inning = str(c.get("inning_half_guess", "")).strip()
            et_zh = resolve_clip_badge_label(c)
            raw_hms = str(c.get("raw_start_hms", "")).strip()
            parts = [f"#{pa_id}"]
            if inning:
                parts.append(inning)
            if et_zh:
                parts.append(et_zh)
            if raw_hms:
                parts.append(raw_hms)
            label = escape_drawtext_text(" | ".join(parts))
            font_clause = f"fontfile='{font_arg}':" if font_arg else ""
            vf_filters.append(
                f"drawtext={font_clause}text='{label}':"
                f"x=28:y=26:fontsize=30:fontcolor=white:"
                f"box=1:boxcolor=black@0.58:boxborderw=10"
            )

        cmd = ["ffmpeg", "-y", "-v", "error"]
        if use_separate_audio:
            cmd += [
                "-ss", f"{cs:.3f}", "-t", f"{dur:.3f}", "-i", str(hq_video),
                "-ss", f"{cs:.3f}", "-t", f"{dur:.3f}", "-i", str(audio_path),
                "-map", "0:v:0", "-map", "1:a:0",
            ]
        else:
            cmd += [
                "-ss", f"{cs:.3f}", "-t", f"{dur:.3f}", "-i", str(hq_video),
                "-map", "0:v:0", "-map", "0:a:0?",
            ]

        if vf_filters:
            cmd += ["-vf", ",".join(vf_filters)]

        cmd += [
            *v_args,
            *a_args,
            "-shortest",
            "-movflags", "+faststart",
            str(out_mp4),
        ]
        subprocess.run(cmd, check=True)
        return pa_id, out_mp4

    done = 0
    if render_targets:
        with ThreadPoolExecutor(max_workers=eff_workers) as ex:
            for _ in ex.map(_render_one, render_targets):
                done += 1
                if done % 10 == 0 or done == len(render_targets):
                    print(f"  Rendered {done}/{len(render_targets)} ({time.time() - t0:.1f}s elapsed)", flush=True)

    ordered_clip_paths = [clips_dir / f"{c['pa_id']}.mp4" for c in clips]
    uni = verify_stream_uniformity(ordered_clip_paths, auto_normalize_audio=auto_normalize_audio)
    a_sig = uni["audio_signature"]
    v_sig = uni["video_signature"]
    norm_note = f" (auto-normalized {len(uni['normalized_files'])} clip(s))" if uni["normalized_files"] else ""
    print(
        f"[Stage 2A] Stream uniformity gate PASSED ({uni['total_clips']} clips): "
        f"video={v_sig['codec_name']} {v_sig['width']}x{v_sig['height']} {v_sig['r_frame_rate']}, "
        f"audio={a_sig['codec_name']} {a_sig['sample_rate']}Hz/{a_sig['channels']}ch{norm_note}"
    )

    concat_txt = clips_dir / "concat_list.txt"
    with open(concat_txt, "w", encoding="utf-8") as f:
        for c in clips:
            p_posix = (clips_dir / f"{c['pa_id']}.mp4").resolve().as_posix().replace("'", "'\\''")
            f.write(f"file '{p_posix}'\n")

    final_mp4 = out_dir / output_name
    subprocess.run([
        "ffmpeg", "-y", "-v", "error",
        "-f", "concat", "-safe", "0", "-i", str(concat_txt),
        "-c", "copy", "-movflags", "+faststart",
        str(final_mp4),
    ], check=True)

    info = probe_media(final_mp4)
    dur_s = float(info["format"]["duration"])
    size_mb = int(info["format"]["size"]) / (1024 * 1024)

    # Optional Auto-CRF (disabled by default via max_size_mb=0 to preserve original quality without double compression)
    if max_size_mb and max_size_mb > 0 and size_mb > max_size_mb:
        orig_mb = size_mb
        ratio = orig_mb / float(max_size_mb)
        est_bump = max(2, int(round(6.0 * math.log2(max(1.01, ratio)) + 1.0)))
        candidate_crfs = []
        c_try = min(32, crf + est_bump)
        for step in (0, 2, 5):
            val = min(32, c_try + step)
            if val not in candidate_crfs:
                candidate_crfs.append(val)

        tmp_reenc = work_dir / f"{final_mp4.stem}_drive_fit.mp4"
        best_mb = orig_mb
        best_crf = crf
        for try_crf in candidate_crfs:
            print(f"[Stage 2A] Output is {orig_mb:.1f} MB (> {max_size_mb:.0f} MB); auto-adjusting CRF {crf} -> {try_crf}...")
            reenc_v_args = build_video_codec_args(
                encoder=encoder,
                quality=try_crf,
                preset=preset,
                fps=None,
                high_profile=True,
                gop_size=gop_size,
            )
            subprocess.run([
                "ffmpeg", "-y", "-v", "error",
                "-i", str(final_mp4),
                "-map", "0:v:0", "-map", "0:a:0?",
                *reenc_v_args,
                "-c:a", "copy",
                "-movflags", "+faststart",
                str(tmp_reenc),
            ], check=True)
            new_info = probe_media(tmp_reenc)
            new_mb = int(new_info["format"]["size"]) / (1024 * 1024)
            print(f"  -> CRF {try_crf} result: {new_mb:.1f} MB")
            if new_mb < best_mb:
                tmp_reenc.replace(final_mp4)
                best_mb = new_mb
                best_crf = try_crf
                info = new_info
            else:
                tmp_reenc.unlink(missing_ok=True)
            if best_mb <= max_size_mb:
                break
        size_mb = best_mb
        print(f"[Stage 2A] Auto-CRF complete: CRF {crf} -> {best_crf} ({orig_mb:.1f} MB -> {size_mb:.1f} MB)")

    print(f"\n[Stage 2A] FINAL HIGHLIGHT READY: {final_mp4}")
    print(f"  Duration: {dur_s:.1f}s ({int(dur_s // 60)}m {int(dur_s % 60):02d}s), Size: {size_mb:.1f} MB")
    if size_mb > 6.5:
        print("  [Note] Exceeds 6.5 MB Drive single-file upload limit -> run stage3_lossless_segment.py for lossless <=6.2 MB Drive segments.")
    print(f"  Total Stage 2A time: {time.time() - t0:.1f}s")
    return final_mp4
