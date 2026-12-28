#!/usr/bin/env python3
"""
Pure-visual Two-Stage Frame Extraction & Far-Field HQ Zoom Helper.

Implements the fixed-camera, no-audio, no-scoreboard visual verification tools:
  1. `coarse-scan` (default 0.25 fps = 1 frame / 4s):
     Scans full-game or a half-inning range into timestamped contact sheets to
     locate half-inning defensive lineup swaps (jersey color + catcher gear)
     and each plate appearance's final-pitch start (`pitch_start_sec`).
  2. `high-fps-track` (2–3 fps, default 2.5 fps for 10–15s, default 14s):
     Extracts dense sequential frames after pitch release / ball contact so
     visual inspection never misses a batter's post-1B trajectory (turn back
     to dugout vs. stop at 1B vs. round 1B to 2B), fielder first reaction,
     final throw target, umpire gesture, or exiting player identity.
  3. `far-field-zoom` (720p/1080p upper-half 2B/3B + outfield crop @ 2–3 fps):
     Crops and enlarges the upper half of original HQ footage (`far_field_upper`
     ROI) for outfield hits or multi-runner plays to resolve ball landing spots
     and 2B/3B tag plays before deciding between a confirmed outcome or
     `needs_review` ("待確認").
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Iterable

import cv2
import numpy as np

from config import DEFAULT_ROIS, get_duration_sec, hms


def _parse_roi(roi_str: str | None, default_key: str = "far_field_upper") -> tuple[float, float, float, float]:
    if not roi_str:
        return DEFAULT_ROIS[default_key]
    parts = [float(x.strip()) for x in roi_str.split(",")]
    if len(parts) != 4:
        raise ValueError(f"Invalid --roi '{roi_str}'; expected 'x1,y1,x2,y2' in [0, 1].")
    return parts[0], parts[1], parts[2], parts[3]


def _render_frame_sheets(
    video_path: Path,
    timestamps: list[float],
    out_dir: Path,
    prefix: str,
    roi: tuple[float, float, float, float] | None = None,
    tile_w: int = 320,
    tile_h: int = 180,
    cols: int = 4,
    rows_per_sheet: int = 4,
    header_tag: str = "",
    jpeg_quality: int = 86,
) -> list[str]:
    """Extract frames at `timestamps`, optionally crop `roi`, and save tiled JPEG sheets."""
    out_dir.mkdir(parents=True, exist_ok=True)
    cap = cv2.VideoCapture(str(video_path))
    w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    if w <= 0 or h <= 0:
        cap.release()
        raise RuntimeError(f"Could not read video dimensions from {video_path}")

    if roi is not None:
        rx1, ry1, rx2, ry2 = roi
        x1 = max(0, min(w - 1, int(rx1 * w)))
        y1 = max(0, min(h - 1, int(ry1 * h)))
        x2 = max(x1 + 1, min(w, int(rx2 * w)))
        y2 = max(y1 + 1, min(h, int(ry2 * h)))
    else:
        x1, y1, x2, y2 = 0, 0, w, h

    per_sheet = cols * rows_per_sheet
    saved: list[str] = []

    for sheet_idx, start_i in enumerate(range(0, len(timestamps), per_sheet), 1):
        chunk = timestamps[start_i : start_i + per_sheet]
        tiles = []
        for idx_in_chunk, t in enumerate(chunk):
            cap.set(cv2.CAP_PROP_POS_MSEC, max(0.0, t) * 1000.0)
            ret, frame = cap.read()
            if not ret:
                frame = np.zeros((h, w, 3), dtype=np.uint8)
            crop = frame[y1:y2, x1:x2]
            tile = cv2.resize(crop, (tile_w, tile_h))
            ts_str = f"{int(t // 60):02d}:{t % 60:04.1f}"
            lbl = f"{header_tag} {ts_str}".strip() if (idx_in_chunk == 0 and header_tag) else ts_str
            box_w = min(tile_w, 12 * len(lbl) + 14)
            cv2.rectangle(tile, (0, 0), (box_w, 24), (0, 0, 0), -1)
            cv2.putText(
                tile,
                lbl,
                (5, 17),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.52,
                (0, 255, 255),
                1 if tile_w < 260 else 2,
            )
            tiles.append(tile)

        while len(tiles) % cols != 0:
            tiles.append(np.zeros((tile_h, tile_w, 3), dtype=np.uint8))
        rows = [np.hstack(tiles[i : i + cols]) for i in range(0, len(tiles), cols)]
        grid = np.vstack(rows)
        suffix = f"_p{sheet_idx}" if len(timestamps) > per_sheet else ""
        out_img = out_dir / f"{prefix}{suffix}.jpg"
        cv2.imwrite(str(out_img), grid, [cv2.IMWRITE_JPEG_QUALITY, jpeg_quality])
        saved.append(str(out_img.resolve()))

    cap.release()
    return saved


def run_coarse_scan(
    video_path: Path,
    out_dir: Path,
    start_sec: float = 0.0,
    end_sec: float | None = None,
    fps: float = 0.25,
    label: str = "coarse",
) -> list[str]:
    """Stage 1 of Two-Stage Sampling: low-FPS (default 0.25 fps = every 4s) scan for inning swaps & pitch starts."""
    dur = get_duration_sec(video_path)
    s = max(0.0, float(start_sec))
    e = min(dur, float(end_sec)) if end_sec is not None else dur
    step = 1.0 / max(0.05, float(fps))
    ts = []
    cur = s
    while cur <= e:
        ts.append(round(cur, 2))
        cur += step
    prefix = f"{label}_{int(s)}s_to_{int(e)}s"
    paths = _render_frame_sheets(
        video_path=video_path,
        timestamps=ts,
        out_dir=out_dir,
        prefix=prefix,
        roi=None,
        tile_w=240,
        tile_h=135,
        cols=6,
        rows_per_sheet=8,
        header_tag="0.25fps",
        jpeg_quality=82,
    )
    print(f"[coarse-scan] Extracted {len(ts)} frames ({fps} fps) -> {len(paths)} sheet(s) in {out_dir}")
    return paths


def run_high_fps_track(
    video_path: Path,
    out_dir: Path,
    pitch_start_sec: float,
    duration_sec: float = 14.0,
    fps: float = 2.5,
    label: str = "PA",
) -> list[str]:
    """
    Stage 2 of Two-Stage Sampling: 2–3 fps (default 2.5 fps) tracking across
    10–15 seconds (default 14s) after pitch release / ball contact.
    """
    dur = get_duration_sec(video_path)
    eff_fps = max(2.0, min(3.0, float(fps)))
    eff_dur = max(10.0, min(16.0, float(duration_sec)))
    s = max(0.0, float(pitch_start_sec))
    e = min(dur, s + eff_dur)
    step = 1.0 / eff_fps
    ts = []
    cur = s
    while cur <= e + 1e-6:
        ts.append(round(cur, 2))
        cur += step
    prefix = f"track_{label}_{int(round(s))}s_{eff_fps:.1f}fps".replace(".", "p")
    paths = _render_frame_sheets(
        video_path=video_path,
        timestamps=ts,
        out_dir=out_dir,
        prefix=prefix,
        roi=None,
        tile_w=340,
        tile_h=192,
        cols=4,
        rows_per_sheet=4,
        header_tag=f"{label} {eff_fps:.1f}fps",
        jpeg_quality=86,
    )
    print(f"[high-fps-track] {label} @ {hms(s)} (+{eff_dur:.1f}s @ {eff_fps:.1f} fps) -> {len(paths)} sheet(s)")
    return paths


def run_far_field_zoom(
    hq_video: Path,
    out_dir: Path,
    pitch_start_sec: float,
    duration_sec: float = 12.0,
    fps: float = 2.0,
    roi: tuple[float, float, float, float] | None = None,
    label: str = "PA",
) -> list[str]:
    """
    Crop and enlarge the upper half (2B/3B + outfield) of 720p/1080p HQ footage
    at 2–3 fps to resolve outfield ball landings and 2B/3B tag plays.
    """
    dur = get_duration_sec(hq_video)
    eff_fps = max(2.0, min(3.0, float(fps)))
    eff_dur = max(8.0, min(16.0, float(duration_sec)))
    s = max(0.0, float(pitch_start_sec))
    e = min(dur, s + eff_dur)
    step = 1.0 / eff_fps
    ts = []
    cur = s
    while cur <= e + 1e-6:
        ts.append(round(cur, 2))
        cur += step
    use_roi = roi or DEFAULT_ROIS["far_field_upper"]
    prefix = f"farfield_{label}_{int(round(s))}s"
    paths = _render_frame_sheets(
        video_path=hq_video,
        timestamps=ts,
        out_dir=out_dir,
        prefix=prefix,
        roi=use_roi,
        tile_w=420,
        tile_h=200,
        cols=3,
        rows_per_sheet=4,
        header_tag=f"FAR {label}",
        jpeg_quality=88,
    )
    print(f"[far-field-zoom] {label} @ {hms(s)} (+{eff_dur:.1f}s @ {eff_fps:.1f} fps, ROI={use_roi}) -> {len(paths)} sheet(s)")
    return paths


def _iter_targets_from_manifest(manifest_path: Path, only_outfield_or_runners: bool = False) -> Iterable[tuple[str, float]]:
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    for c in data.get("clips", []):
        if only_outfield_or_runners:
            et = str(c.get("event_type", "")).lower()
            runners = str(c.get("runners_on_base", ""))
            has_runners = bool(runners) and ("無人" not in runners and "壘空" not in runners)
            is_outfield_or_review = et in ("hit_extra_base", "home_run", "out_fly_or_line", "hit_single", "needs_review")
            if not (is_outfield_or_review or has_runners or c.get("has_scoring_play") or c.get("review_status") == "needs_review"):
                continue
        yield str(c.get("pa_id", "PA")), float(c.get("clip_start_sec", 0.0))


def main() -> None:
    p = argparse.ArgumentParser(
        description="Two-stage pure-visual frame extraction (0.25fps coarse -> 2-3fps 10-15s tracking) & 720p/1080p far-field upper-half zoom"
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    p_coarse = sub.add_parser("coarse-scan", help="Low-FPS (default 0.25 fps) scan for half-inning swaps and final-pitch start times")
    p_coarse.add_argument("--video", type=Path, required=True)
    p_coarse.add_argument("--out-dir", type=Path, required=True)
    p_coarse.add_argument("--start", type=float, default=0.0)
    p_coarse.add_argument("--end", type=float, default=None)
    p_coarse.add_argument("--fps", type=float, default=0.25)
    p_coarse.add_argument("--label", type=str, default="coarse")

    p_track = sub.add_parser("high-fps-track", help="High-FPS (2–3 fps, 10–15s) post-pitch/post-contact trajectory tracking sheets")
    p_track.add_argument("--video", type=Path, required=True)
    p_track.add_argument("--out-dir", type=Path, required=True)
    p_track.add_argument("--pitch-start", type=float, nargs="*", default=[], help="One or more pitch start timestamps in seconds")
    p_track.add_argument("--manifest", type=Path, default=None, help="Optional pa_clips_manifest.json to batch-process")
    p_track.add_argument("--duration", type=float, default=14.0, help="Tracking duration in seconds (clamped to 10–16s, default 14s)")
    p_track.add_argument("--fps", type=float, default=2.5, help="Tracking FPS (clamped to 2.0–3.0, default 2.5)")
    p_track.add_argument("--label", type=str, default="PA")

    p_far = sub.add_parser("far-field-zoom", help="720p/1080p upper-half (2B/3B + outfield) crop zoom @ 2–3 fps")
    p_far.add_argument("--hq-video", type=Path, required=True)
    p_far.add_argument("--out-dir", type=Path, required=True)
    p_far.add_argument("--pitch-start", type=float, nargs="*", default=[], help="One or more pitch start timestamps in seconds")
    p_far.add_argument("--manifest", type=Path, default=None, help="Optional pa_clips_manifest.json to batch-process outfield/multi-runner plays")
    p_far.add_argument("--all-manifest-pas", action="store_true", help="Process all PAs in manifest instead of filtering outfield/multi-runner plays")
    p_far.add_argument("--duration", type=float, default=12.0, help="Zoom duration in seconds (default 12s)")
    p_far.add_argument("--fps", type=float, default=2.0, help="Zoom FPS (clamped to 2.0–3.0, default 2.0)")
    p_far.add_argument("--roi", type=str, default="", help="Optional normalized crop ROI 'x1,y1,x2,y2' (default far_field_upper 0.00,0.05,1.00,0.58)")
    p_far.add_argument("--label", type=str, default="PA")

    args = p.parse_args()

    if args.cmd == "coarse-scan":
        run_coarse_scan(
            video_path=args.video.resolve(),
            out_dir=args.out_dir.resolve(),
            start_sec=args.start,
            end_sec=args.end,
            fps=args.fps,
            label=args.label,
        )
    elif args.cmd == "high-fps-track":
        targets: list[tuple[str, float]] = []
        if args.manifest:
            targets.extend(_iter_targets_from_manifest(args.manifest.resolve(), only_outfield_or_runners=False))
        for idx, t in enumerate(args.pitch_start, 1):
            lbl = args.label if len(args.pitch_start) == 1 else f"{args.label}_{idx:02d}"
            targets.append((lbl, float(t)))
        if not targets:
            raise SystemExit("Provide --pitch-start <sec>... or --manifest <pa_clips_manifest.json>.")
        for lbl, t in targets:
            run_high_fps_track(
                video_path=args.video.resolve(),
                out_dir=args.out_dir.resolve(),
                pitch_start_sec=t,
                duration_sec=args.duration,
                fps=args.fps,
                label=lbl,
            )
    elif args.cmd == "far-field-zoom":
        roi = _parse_roi(args.roi or None, default_key="far_field_upper")
        targets = []
        if args.manifest:
            targets.extend(
                _iter_targets_from_manifest(
                    args.manifest.resolve(),
                    only_outfield_or_runners=not args.all_manifest_pas,
                )
            )
        for idx, t in enumerate(args.pitch_start, 1):
            lbl = args.label if len(args.pitch_start) == 1 else f"{args.label}_{idx:02d}"
            targets.append((lbl, float(t)))
        if not targets:
            raise SystemExit("Provide --pitch-start <sec>... or --manifest <pa_clips_manifest.json>.")
        for lbl, t in targets:
            run_far_field_zoom(
                hq_video=args.hq_video.resolve(),
                out_dir=args.out_dir.resolve(),
                pitch_start_sec=t,
                duration_sec=args.duration,
                fps=args.fps,
                roi=roi,
                label=lbl,
            )


if __name__ == "__main__":
    main()
