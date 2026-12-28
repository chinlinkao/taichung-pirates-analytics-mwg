#!/usr/bin/env python3
"""
Download a video file directly from Google Drive by file_id into the VM sandbox.

Used when a target video (`<yt_video_id>.mp4`) is found in Google Drive
(`yt_daily_job/cloud_sync_upload` or `pirates_baseball/videos`) and exceeds
the 10 MB MCP `drive:download_file_content` cap.

Requires the Drive file (or its parent folder) to be readable via link sharing
(`anyoneWithLink` reader). If Google Drive redirects to a login page
(`accounts.google.com/ServiceLogin`), exits with code 2 and prints
`DRIVE_AUTH_REQUIRED` so the caller can ask the user to enable link-view
sharing or fall back to YouTube `yt-dlp`.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

from config import probe_media

USER_AGENT = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"


def download_drive_file(file_id: str, out_path: Path) -> Path:
    out_path = out_path.resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)

    if out_path.exists() and out_path.stat().st_size > 1024:
        try:
            info = probe_media(out_path)
            if any(s.get("codec_type") == "video" for s in info.get("streams", [])):
                print(f"[download_drive_source] Reusing existing valid video: {out_path}")
                return out_path
        except Exception:
            out_path.unlink(missing_ok=True)

    url = f"https://drive.usercontent.google.com/download?id={file_id}&export=download&confirm=t"
    tmp_path = out_path.with_suffix(out_path.suffix + ".part")
    tmp_path.unlink(missing_ok=True)

    print(f"[download_drive_source] Downloading Drive file_id={file_id} -> {out_path} ...")
    res = subprocess.run(
        [
            "curl", "-fSL",
            "--retry", "5",
            "--retry-delay", "2",
            "-A", USER_AGENT,
            "-w", "\n%{http_code} %{content_type} %{url_effective}\n",
            "-o", str(tmp_path),
            url,
        ],
        capture_output=True,
        text=True,
    )

    meta_line = (res.stdout or "").strip().splitlines()[-1] if (res.stdout or "").strip() else ""
    if "accounts.google.com" in meta_line or "text/html" in meta_line.lower():
        tmp_path.unlink(missing_ok=True)
        print(
            f"[download_drive_source] DRIVE_AUTH_REQUIRED: Drive file {file_id} redirected to sign-in / HTML ({meta_line}). "
            "The file is currently private and >10 MB (exceeding MCP drive:download_file_content limit). "
            "Enable 'Anyone with the link (Viewer)' on the file/folder or fall back to YouTube.",
            file=sys.stderr,
        )
        sys.exit(2)

    if res.returncode != 0 or not tmp_path.exists() or tmp_path.stat().st_size < 1024:
        tmp_path.unlink(missing_ok=True)
        print(f"[download_drive_source] Download failed (rc={res.returncode}): {res.stderr}", file=sys.stderr)
        sys.exit(1)

    try:
        info = probe_media(tmp_path)
        has_vid = any(s.get("codec_type") == "video" for s in info.get("streams", []))
        if not has_vid:
            raise RuntimeError("No video stream found in downloaded file.")
    except Exception as exc:
        # Check if an HTML interstitial/login page slipped through
        head = tmp_path.read_bytes()[:512].lower()
        tmp_path.unlink(missing_ok=True)
        if b"<html" in head or b"servicelogin" in head or b"accounts.google.com" in head:
            print(
                f"[download_drive_source] DRIVE_AUTH_REQUIRED: Drive file {file_id} returned HTML instead of video.",
                file=sys.stderr,
            )
            sys.exit(2)
        print(f"[download_drive_source] Downloaded file failed ffprobe verification: {exc}", file=sys.stderr)
        sys.exit(1)

    tmp_path.replace(out_path)
    dur = float(info.get("format", {}).get("duration", 0.0))
    size_mb = out_path.stat().st_size / (1024 * 1024)
    print(f"[download_drive_source] Ready: {out_path} ({size_mb:.1f} MB, duration={dur:.1f}s)")
    return out_path


def main() -> None:
    p = argparse.ArgumentParser(description="Download a Google Drive video file by file_id into the VM sandbox")
    p.add_argument("--file-id", type=str, required=True, help="Google Drive file ID")
    p.add_argument("--out", type=Path, required=True, help="Output local MP4 path (e.g. /tmp/baseball_pa_G007/raw_hq.mp4)")
    args = p.parse_args()
    download_drive_file(args.file_id.strip(), args.out)


if __name__ == "__main__":
    main()
