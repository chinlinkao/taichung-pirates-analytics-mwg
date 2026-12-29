"""
Stage 2B (Optional): Extract 0.25x slow-motion clips for PAs flagged with
needs_deep_mechanics=true in pa_clips_manifest.json.
"""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path

from config import build_video_codec_args


def export_slowmo_clips(
    hq_video: Path,
    manifest_path: Path,
    out_dir: Path,
    encoder: str = "libx264",
    slow_factor: float = 4.0,
    max_clips: int = 10,
) -> list[Path]:
    slowmo_dir = out_dir / "slowmo_mechanics"
    slowmo_dir.mkdir(parents=True, exist_ok=True)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    targets = [c for c in manifest["clips"] if c.get("needs_deep_mechanics")][:max_clips]
    if not targets:
        print("[Stage 2B] No PAs flagged with needs_deep_mechanics=true.")
        return []

    v_args = build_video_codec_args(
        encoder=encoder,
        quality=20,
        preset="veryfast",
        high_profile=False,
    )
    print(f"[Stage 2B] Generating {len(targets)} slow-motion clips ({1.0/slow_factor:.2f}x, encoder={encoder})...")
    outputs = []
    for c in targets:
        pa_id = c["pa_id"]
        cs = float(c["clip_start_sec"])
        dur = min(8.0, round(float(c["clip_end_sec"]) - cs, 3))
        out_mp4 = slowmo_dir / f"{pa_id}_slowmo.mp4"
        subprocess.run([
            "ffmpeg", "-y", "-v", "error",
            "-ss", f"{cs:.3f}", "-t", f"{dur:.3f}", "-i", str(hq_video),
            "-vf", f"setpts={slow_factor}*PTS",
            "-an",
            *v_args,
            str(out_mp4),
        ], check=True)
        outputs.append(out_mp4)
        print(f"  Saved {out_mp4.name}")
    return outputs


def main() -> None:
    p = argparse.ArgumentParser(
        description="Stage 2B (Optional): Extract 0.25x slow-motion clips for PAs flagged needs_deep_mechanics=true"
    )
    p.add_argument("--hq-video", type=Path, required=True, help="Path to HQ source video")
    p.add_argument("--manifest", type=Path, required=True, help="Path to pa_clips_manifest.json")
    p.add_argument("--out-dir", type=Path, required=True, help="Output directory (creates slowmo_mechanics/ subfolder)")
    p.add_argument("--encoder", type=str, default="libx264", help="Video encoder (default libx264)")
    p.add_argument("--slow-factor", type=float, default=4.0, help="Slow-motion PTS multiplier (default 4.0 = 0.25x)")
    p.add_argument("--max-clips", type=int, default=10, help="Maximum number of slow-motion clips to export (default 10)")
    args = p.parse_args()

    export_slowmo_clips(
        hq_video=args.hq_video.resolve(),
        manifest_path=args.manifest.resolve(),
        out_dir=args.out_dir.resolve(),
        encoder=args.encoder,
        slow_factor=args.slow_factor,
        max_clips=args.max_clips,
    )


if __name__ == "__main__":
    main()
