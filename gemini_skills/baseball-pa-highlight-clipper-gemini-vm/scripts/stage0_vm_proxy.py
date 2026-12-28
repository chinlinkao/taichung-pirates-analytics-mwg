#!/usr/bin/env python3
"""CLI wrapper for Stage 0 (VM proxy preparation with native multi-URL/multi-file auto-merge, step-split support for long local videos, half-inning-first semantic chunking, pure-visual mode, and scan grids)."""

from __future__ import annotations

import argparse
from pathlib import Path

from config import extract_youtube_video_id, parse_youtube_urls
from stage0_prepare_and_proxy import (
    build_proxy_chunks,
    download_lightweight_proxy,
    extract_signals,
    prepare_local_proxy,
)


def main() -> None:
    p = argparse.ArgumentParser(description="Stage 0: Prepare proxy video (supporting 1 or multiple YouTube URLs / local files with auto-merge and --step splitting), half-inning scan grids, and timestamp-burned chunks for VM tagging")
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument(
        "--url",
        type=str,
        nargs="+",
        help="One or more YouTube video URLs in playback order (accepts space-separated args OR comma/newline-separated string like 'url1,url2')",
    )
    src.add_argument(
        "--input",
        type=Path,
        nargs="+",
        help="One or more local uploaded video paths in playback order (auto-merged if >1)",
    )
    p.add_argument("--work-dir", type=Path, required=True, help="Intermediate working directory")
    p.add_argument(
        "--step",
        choices=["all", "proxy", "audio", "scan"],
        default="all",
        help="Stage 0 execution step: 'proxy' (prepare raw_360p.mp4 only), 'audio' (extract/copy raw_audio.m4a only), 'scan' (ensure media ready then extract signals & render scan grids/chunks), or 'all' (full pipeline, default)",
    )
    p.add_argument("--skip-start", type=int, default=0, help="Seconds to skip at start (warmup)")
    p.add_argument("--chunks", type=int, default=0, help="Explicit chunk count (0 = auto by --max-chunk-sec; ignored when --half-innings-json is provided)")
    p.add_argument("--max-chunk-sec", type=int, default=150, help="Max duration in seconds per proxy chunk (default 150s = 2.5m to prevent VLM drift/hallucination)")
    p.add_argument("--overlap-sec", type=int, default=18, help="Overlap in seconds when splitting long windows/half-innings (default 18s, recommended 15-20s)")
    p.add_argument("--workers", type=int, default=2, help="FFmpeg worker count (default 2 for 2-vCPU VM)")
    p.add_argument("--no-check-cert", action="store_true", help="Pass --no-check-certificates to yt-dlp")
    p.add_argument("--pure-visual", action="store_true", help="Force pure-visual / no-audio mode (ignore audio Z-score and rely on visual motion + full-game scan grids)")
    p.add_argument("--inning-scan-step", type=int, default=8, help="Interval in seconds for full-game half-inning swap scan grids (default 8s; use 4 for 0.25fps, 0 to disable)")
    p.add_argument("--scan-only", action="store_true", help="Pass 0A: prepare proxy/audio, extract signals, and render opening_anchor_grid + half_inning_scan grids only (skip chunk rendering until half_innings.json is prepared)")
    p.add_argument("--half-innings-json", type=Path, default=None, help="Pass 0B: JSON file listing half-inning boundaries ([{inning_half, start_sec, end_sec, offense_jersey, defense_jersey}, ...]) for strict half-inning-first chunking")
    args = p.parse_args()

    work_dir = args.work_dir.resolve()
    work_dir.mkdir(parents=True, exist_ok=True)

    do_video = args.step in ("all", "proxy", "scan")
    do_audio = args.step in ("all", "audio", "scan")

    if args.url:
        urls = parse_youtube_urls(args.url)
        if not urls:
            raise ValueError("--url did not contain any valid URL.")
        vid_360, aud_path, title = download_lightweight_proxy(
            urls,
            work_dir,
            no_check_cert=args.no_check_cert,
            do_video=do_video,
            do_audio=do_audio,
        )
        source_meta = {
            "type": "youtube" if len(urls) == 1 else "youtube_multi",
            "url": urls[0] if len(urls) == 1 else ",".join(urls),
            "urls": urls,
            "video_ids": [extract_youtube_video_id(u) for u in urls],
            "title": title,
        }
    else:
        inputs = [Path(x).resolve() for x in args.input]
        vid_360, aud_path, title = prepare_local_proxy(
            inputs,
            work_dir,
            encoder="libx264",
            do_video=do_video,
            do_audio=do_audio,
        )
        source_meta = {
            "type": "local" if len(inputs) == 1 else "local_multi",
            "input_file": str(inputs[0]) if len(inputs) == 1 else ",".join(str(x) for x in inputs),
            "input_files": [str(x) for x in inputs],
            "title": title,
        }

    if args.step == "proxy":
        print(f"[Stage 0 --step proxy] Complete! Ready: {vid_360.name}")
        return
    if args.step == "audio":
        print(f"[Stage 0 --step audio] Complete! Ready: {aud_path.name}")
        return

    merge_map_path = work_dir / "source_merge_map.json"
    if merge_map_path.exists():
        import json
        source_meta["merge_map"] = json.loads(merge_map_path.read_text(encoding="utf-8"))

    sig_path = extract_signals(vid_360, aud_path, work_dir)
    build_proxy_chunks(
        vid_path=vid_360,
        aud_path=aud_path,
        sig_path=sig_path,
        work_dir=work_dir,
        skip_start_sec=args.skip_start,
        num_chunks=args.chunks,
        max_chunk_sec=args.max_chunk_sec,
        overlap_sec=args.overlap_sec,
        workers=args.workers,
        encoder="libx264",
        source_meta=source_meta,
        pure_visual=args.pure_visual,
        inning_scan_step=args.inning_scan_step,
        scan_only=args.scan_only,
        half_innings_json=args.half_innings_json.resolve() if args.half_innings_json else None,
    )


if __name__ == "__main__":
    main()
