#!/usr/bin/env python3
"""CLI wrapper for Stage 2A (high-quality rendering with native-FPS auto-detect, CRF 17, preset=fast, fixed keyframes, Traditional Chinese badge & Hard Gate)."""

from __future__ import annotations

import argparse
from pathlib import Path

from stage2a_render_highlights import render_highlights


def main() -> None:
    p = argparse.ArgumentParser(description="Stage 2A: Render high-quality PA highlight reel from manifest")
    p.add_argument("--work-dir", type=Path, required=True, help="Intermediate working directory")
    p.add_argument("--out-dir", type=Path, required=True, help="Output directory containing pa_clips_manifest.json")
    p.add_argument("--hq-video", type=Path, required=True, help="Path to HQ source video")
    p.add_argument("--audio", type=Path, default=None, help="Optional separate audio track (e.g. raw_audio.m4a)")
    p.add_argument("--output-name", type=str, default="pa_highlights_1080p60.mp4", help="Final MP4 filename")
    p.add_argument("--fps", type=int, default=0, help="Output FPS (0 = auto-detect native source FPS, capped at 60)")
    p.add_argument("--crf", type=int, default=17, help="x264 CRF quality (default 17 for visually lossless output)")
    p.add_argument("--preset", type=str, default="fast", help="x264 encoding preset (default fast)")
    p.add_argument("--keyframe-sec", type=float, default=2.0, help="Fixed keyframe interval in seconds for clean lossless Stage 3 splitting (default 2.0, 0 = auto)")
    p.add_argument("--workers", type=int, default=2)
    p.add_argument("--no-overlay", action="store_true")
    p.add_argument("--max-size-mb", type=float, default=0.0, help="Auto-adjust CRF if final MP4 exceeds this size in MB (default 0 = disabled to prevent double compression)")
    p.add_argument("--force-skip-audit", action="store_true", help="Bypass non-count Stage 1.6 debugging gates only (STRICTLY BLOCKED on count_mismatch or total PA count divergence)")
    p.add_argument("--only-pas", type=str, default="", help="Comma-separated PA IDs to incrementally re-render (e.g. PA_07,PA_14) before re-concatenating with stream-uniformity verification")
    p.add_argument("--auto-normalize-audio", action="store_true", help="If clips_hq has mixed audio sample rates/channels, losslessly copy video and normalize audio to 44100Hz/2ch AAC before concat")
    args = p.parse_args()
    only_pas = [x.strip() for x in args.only_pas.split(",") if x.strip()] or None

    render_highlights(
        work_dir=args.work_dir.resolve(),
        out_dir=args.out_dir.resolve(),
        hq_video=args.hq_video.resolve(),
        audio_path=args.audio.resolve() if args.audio else None,
        output_name=args.output_name,
        fps=args.fps,
        crf=args.crf,
        preset=args.preset,
        keyframe_sec=args.keyframe_sec,
        workers=args.workers,
        encoder="libx264",
        no_overlay=args.no_overlay,
        force_skip_audit=args.force_skip_audit,
        max_size_mb=args.max_size_mb,
        only_pas=only_pas,
        auto_normalize_audio=args.auto_normalize_audio,
    )


if __name__ == "__main__":
    main()
