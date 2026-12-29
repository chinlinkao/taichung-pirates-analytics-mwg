#!/usr/bin/env python3
"""
Standalone HQ Source Downloader & Multi-URL / Multi-File Auto-Merger (for Stage 1 sequential HQ preparation).

Accepts either:
  - `--url`: 1 or more YouTube URLs (space-separated or comma/newline-separated),
    downloads the highest available <=1080p stream per part (with automatic HLS m3u8
    fallback on HTTP 403), and merges >1 parts into a single continuous `raw_hq.mp4`.
  - `--input`: 1 or more local HQ video files (e.g. downloaded from Google Drive
    `yt_daily_job/cloud_sync_upload` or `pirates_baseball/videos`), symlinking/copying
    a single file or auto-merging >1 parts into `raw_hq.mp4` (lossless `-c copy` if
    specs match, or CRF 17 uniform normalization if resolution/FPS differ).
"""

from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path

from config import normalize_and_concat_media, parse_youtube_urls
from stage2a_render_highlights import download_hq_video


def main() -> None:
    p = argparse.ArgumentParser(description="Prepare (download or merge) <=1080p HQ video source for Stage 2A")
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument(
        "--url",
        type=str,
        nargs="+",
        help="One or more YouTube URLs in playback order (space-separated or comma-separated 'url1,url2')",
    )
    src.add_argument(
        "--input",
        type=Path,
        nargs="+",
        help="One or more local HQ video paths in playback order (e.g. from Google Drive)",
    )
    p.add_argument("--work-dir", type=Path, required=True, help="Intermediate working directory")
    p.add_argument("--out", type=Path, default=None, help="Output HQ MP4 path (default: <work-dir>/raw_hq.mp4)")
    p.add_argument("--no-check-cert", action="store_true", help="Pass --no-check-certificates to yt-dlp")
    args = p.parse_args()

    work_dir = args.work_dir.resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    out_path = args.out.resolve() if args.out else (work_dir / "raw_hq.mp4")

    if args.url:
        urls = parse_youtube_urls(args.url)
        if not urls:
            raise SystemExit("No valid YouTube URL provided.")
        hq = download_hq_video(urls, work_dir, no_check_cert=args.no_check_cert, out_path=out_path)
        print(f"[download_hq_source] HQ source ready: {hq}")
        return

    inputs = [Path(x).resolve() for x in args.input]
    for inp in inputs:
        if not inp.exists():
            raise SystemExit(f"Local HQ input not found: {inp}")

    if len(inputs) == 1:
        if inputs[0] != out_path:
            if out_path.exists() or out_path.is_symlink():
                out_path.unlink()
            try:
                out_path.symlink_to(inputs[0])
            except OSError:
                shutil.copy2(str(inputs[0]), str(out_path))
        print(f"[download_hq_source] Local HQ source ready: {out_path} -> {inputs[0]}")
        return

    merge_info = normalize_and_concat_media(
        part_videos=inputs,
        out_video=out_path,
        part_labels=[str(x) for x in inputs],
        encoder="libx264",
        crf=17,
        preset="fast",
    )
    (work_dir / "hq_merge_map.json").write_text(
        json.dumps(merge_info, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print(f"[download_hq_source] Merged {len(inputs)} local HQ parts -> {out_path}")


if __name__ == "__main__":
    main()
