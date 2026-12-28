#!/usr/bin/env python3
"""
Stage 3: Lossless Google Drive Segmented Packager (<= 6.2 MB per MP4 part).

Packages high-quality per-PA clips (`clips_hq/PA_XX.mp4`, rendered at CRF 17 +
preset=fast + 2s fixed GOP) into directly playable, 100% lossless (`-c copy`)
MP4 segments under the Google Drive 6.5 MB binary upload cap:

  1. Consecutive PAs that each fit within `--max-mb` (default 6.2 MB) are
     greedily concatenated (`-c copy -movflags +faststart`) into
     `<prefix>_partXX_PA01-PA04.mp4` (or `<prefix>_partXX_PA05.mp4` for 1 PA).
  2. Any single oversized PA (`> --max-mb`, common in high-bitrate 1080p60/4K
     footage) is losslessly split at keyframe boundaries (`-c copy -f segment`)
     into directly playable sub-parts named `<prefix>_partXX_PA05a.mp4`,
     `<prefix>_partXX_PA05b.mp4`, ... until every sub-part is `<= --max-mb`.
  3. Generates a matching `concat_list.txt` (in exact playback order) and
     `segments_manifest.json` so all uploaded Drive segments can be losslessly
     rejoined (`ffmpeg -f concat -safe 0 -i concat_list.txt -c copy full.mp4`)
     with zero quality loss.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from config import get_duration_sec, verify_stream_uniformity


def _pa_short_tag(pa_id: str) -> str:
    """Normalize 'PA_01' -> 'PA01' for concise Drive segment filenames."""
    m = re.match(r"^PA_?(\d+)$", str(pa_id).strip(), re.I)
    if m:
        return f"PA{int(m.group(1)):02d}"
    return re.sub(r"[^A-Za-z0-9]+", "", str(pa_id)) or "PA"


def _sub_suffix(idx_zero: int) -> str:
    """Return 'a', 'b', ..., 'z', or '_s27' for sub-parts of a single split PA."""
    if 0 <= idx_zero < 26:
        return chr(ord("a") + idx_zero)
    return f"_s{idx_zero + 1:02d}"


def _file_mb(path: Path) -> float:
    return path.stat().st_size / (1024.0 * 1024.0)


def _concat_lossless(inputs: list[Path], out_mp4: Path) -> float:
    """Concatenate one or more MP4s losslessly (-c copy + faststart) and return output size in MB."""
    if len(inputs) == 1:
        subprocess.run(
            [
                "ffmpeg", "-y", "-v", "error",
                "-i", str(inputs[0]),
                "-c", "copy", "-movflags", "+faststart",
                str(out_mp4),
            ],
            check=True,
        )
        return _file_mb(out_mp4)

    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as tf:
        list_path = Path(tf.name)
        for p in inputs:
            p_posix = p.resolve().as_posix().replace("'", "'\\''")
            tf.write(f"file '{p_posix}'\n")
    try:
        subprocess.run(
            [
                "ffmpeg", "-y", "-v", "error",
                "-f", "concat", "-safe", "0",
                "-i", str(list_path),
                "-c", "copy", "-movflags", "+faststart",
                str(out_mp4),
            ],
            check=True,
        )
    finally:
        list_path.unlink(missing_ok=True)
    return _file_mb(out_mp4)


def _split_single_pa_lossless(
    clip_path: Path,
    max_mb: float,
    min_seg_sec: float = 2.0,
) -> list[Path]:
    """
    Losslessly split a single oversized PA MP4 at keyframe boundaries into
    playable MP4 parts each <= max_mb. Returns paths inside a temporary folder
    (caller moves them to final destination).
    """
    size_mb = _file_mb(clip_path)
    dur_sec = max(1.0, get_duration_sec(clip_path))
    target_parts = max(2, math.ceil(size_mb / (max_mb * 0.85)))
    seg_sec = max(min_seg_sec, dur_sec / float(target_parts))

    work_tmp = Path(tempfile.mkdtemp(prefix="pa_split_"))
    best_parts: list[Path] = []

    for attempt in range(1, 8):
        attempt_dir = work_tmp / f"try_{attempt}"
        attempt_dir.mkdir(parents=True, exist_ok=True)
        out_pattern = attempt_dir / "sub_%03d.mp4"
        subprocess.run(
            [
                "ffmpeg", "-y", "-v", "error",
                "-i", str(clip_path),
                "-map", "0:v:0", "-map", "0:a:0?",
                "-c", "copy",
                "-f", "segment",
                "-segment_time", f"{seg_sec:.2f}",
                "-reset_timestamps", "1",
                "-segment_format_options", "movflags=+faststart",
                str(out_pattern),
            ],
            check=True,
        )
        parts = sorted(attempt_dir.glob("sub_*.mp4"))
        if not parts:
            raise RuntimeError(f"FFmpeg segment produced 0 parts for {clip_path}")
        max_part_mb = max(_file_mb(p) for p in parts)
        best_parts = parts
        if max_part_mb <= max_mb:
            return parts
        if seg_sec <= min_seg_sec + 0.05:
            break
        # Tighten segment duration proportionally and retry
        ratio = (max_mb * 0.85) / max_part_mb
        seg_sec = max(min_seg_sec, min(seg_sec * 0.72, seg_sec * ratio))

    max_part_mb = max(_file_mb(p) for p in best_parts)
    raise RuntimeError(
        f"單打席 {clip_path.name} ({size_mb:.2f} MB) 即使以 {seg_sec:.2f}s 關鍵幀無損切分，仍有子片段達 {max_part_mb:.2f} MB (> {max_mb:.2f} MB)。"
        f"請確認 Stage 2A 是否啟用 --keyframe-sec 2.0（或改用 --keyframe-sec 1.0）。"
    )


def build_lossless_segments(
    clips_dir: Path,
    manifest_path: Path,
    out_dir: Path,
    prefix: str,
    max_mb: float = 6.2,
    overhead_mb: float = 0.08,
    auto_normalize_audio: bool = False,
) -> dict:
    """Group and/or keyframe-split all PA clips into <= max_mb lossless MP4 segments."""
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    clips = manifest.get("clips", [])
    if not clips:
        raise ValueError(f"No clips found in {manifest_path}")

    ordered_clip_paths: list[Path] = []
    for c in clips:
        cp = clips_dir / f"{c['pa_id']}.mp4"
        if not cp.exists():
            raise FileNotFoundError(f"Missing rendered clip: {cp}")
        ordered_clip_paths.append(cp)

    uniformity = verify_stream_uniformity(
        ordered_clip_paths,
        auto_normalize_audio=auto_normalize_audio,
    )
    a_sig = uniformity["audio_signature"]
    v_sig = uniformity["video_signature"]
    norm_note = f" (auto-normalized {len(uniformity['normalized_files'])} clip(s))" if uniformity["normalized_files"] else ""
    print(
        f"[Stage 3] Stream uniformity gate PASSED ({uniformity['total_clips']} clips): "
        f"video={v_sig['codec_name']} {v_sig['width']}x{v_sig['height']} {v_sig['r_frame_rate']}, "
        f"audio={a_sig['codec_name']} {a_sig['sample_rate']}Hz/{a_sig['channels']}ch{norm_note}"
    )

    out_dir.mkdir(parents=True, exist_ok=True)
    for old in out_dir.glob(f"{prefix}_part*.mp4"):
        old.unlink(missing_ok=True)

    segments_info: list[dict] = []
    part_num = 0
    batch: list[tuple[str, Path, float]] = []

    def _flush_batch() -> None:
        nonlocal part_num, batch
        if not batch:
            return

        # Emit batch; if MP4 mux overhead pushes a multi-PA batch over max_mb, pop tail & emit separately
        pending = list(batch)
        batch = []
        while pending:
            cur = list(pending)
            while True:
                pa_tags = [_pa_short_tag(pa_id) for pa_id, _, _ in cur]
                pa_range = pa_tags[0] if len(pa_tags) == 1 else f"{pa_tags[0]}-{pa_tags[-1]}"
                seg_name = f"{prefix}_part{part_num + 1:02d}_{pa_range}.mp4"
                seg_path = out_dir / seg_name
                actual_mb = _concat_lossless([p for _, p, _ in cur], seg_path)
                if actual_mb <= max_mb or len(cur) == 1:
                    if actual_mb > max_mb:
                        seg_path.unlink(missing_ok=True)
                        # Single PA unexpectedly exceeded max_mb after faststart -> keyframe split
                        _emit_oversized_pa(cur[0][0], cur[0][1])
                    else:
                        part_num += 1
                        segments_info.append({
                            "part": part_num,
                            "filename": seg_name,
                            "path": str(seg_path.resolve()),
                            "size_mb": round(actual_mb, 3),
                            "pa_ids": [pa_id for pa_id, _, _ in cur],
                            "split_subpart": False,
                        })
                    pending = pending[len(cur):]
                    break
                # Pop last PA and retry smaller batch
                seg_path.unlink(missing_ok=True)
                cur.pop()

    def _emit_oversized_pa(pa_id: str, clip_path: Path) -> None:
        nonlocal part_num
        pa_tag = _pa_short_tag(pa_id)
        sub_parts = _split_single_pa_lossless(clip_path, max_mb=max_mb)
        tmp_root = sub_parts[0].parent.parent
        try:
            for idx, sp in enumerate(sub_parts):
                part_num += 1
                sub_tag = f"{pa_tag}{_sub_suffix(idx)}"
                seg_name = f"{prefix}_part{part_num:02d}_{sub_tag}.mp4"
                seg_path = out_dir / seg_name
                shutil.move(str(sp), str(seg_path))
                actual_mb = _file_mb(seg_path)
                segments_info.append({
                    "part": part_num,
                    "filename": seg_name,
                    "path": str(seg_path.resolve()),
                    "size_mb": round(actual_mb, 3),
                    "pa_ids": [pa_id],
                    "split_subpart": True,
                    "subpart_index": idx + 1,
                    "subpart_total": len(sub_parts),
                })
        finally:
            shutil.rmtree(tmp_root, ignore_errors=True)

    for c in clips:
        pa_id = str(c["pa_id"])
        clip_path = clips_dir / f"{pa_id}.mp4"
        if not clip_path.exists():
            raise FileNotFoundError(f"Missing rendered clip: {clip_path}")
        sz = _file_mb(clip_path)

        if sz > max_mb:
            _flush_batch()
            _emit_oversized_pa(pa_id, clip_path)
            continue

        projected = sum(x[2] for x in batch) + sz + overhead_mb
        if batch and projected > max_mb:
            _flush_batch()
        batch.append((pa_id, clip_path, sz))

    _flush_batch()

    concat_path = out_dir / "concat_list.txt"
    with open(concat_path, "w", encoding="utf-8") as f:
        for seg in segments_info:
            safe_name = seg["filename"].replace("'", "'\\''")
            f.write(f"file '{safe_name}'\n")

    summary = {
        "prefix": prefix,
        "max_mb": max_mb,
        "total_pas": len(clips),
        "total_segments": len(segments_info),
        "total_size_mb": round(sum(s["size_mb"] for s in segments_info), 3),
        "split_oversized_pas": sorted({s["pa_ids"][0] for s in segments_info if s["split_subpart"]}),
        "stream_uniformity": uniformity,
        "concat_list": str(concat_path.resolve()),
        "segments": segments_info,
    }
    manifest_out = out_dir / "segments_manifest.json"
    manifest_out.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    print(
        f"[Stage 3 Lossless Segment] Packed {len(clips)} PAs -> {len(segments_info)} lossless segment(s) "
        f"(total {summary['total_size_mb']:.2f} MB, all <= {max_mb:.2f} MB) in {out_dir}"
    )
    if summary["split_oversized_pas"]:
        print(f"  Keyframe-split oversized PAs: {', '.join(summary['split_oversized_pas'])}")
    for s in segments_info:
        print(f"  - {s['filename']} ({s['size_mb']:.2f} MB)")
    return summary


def main() -> None:
    p = argparse.ArgumentParser(
        description="Stage 3: Losslessly pack and/or keyframe-split PA clips into <=6.2 MB Google Drive MP4 segments (-c copy)"
    )
    p.add_argument("--clips-dir", type=Path, required=True, help="Directory containing rendered clips_hq/PA_XX.mp4")
    p.add_argument("--manifest", type=Path, required=True, help="Path to pa_clips_manifest.json")
    p.add_argument("--out-dir", type=Path, required=True, help="Output directory for mp4_segments & concat_list.txt")
    p.add_argument("--prefix", type=str, required=True, help="Strict per-game folder prefix (<YYYYMMDD>_[<official_id>_]<yt_id>_<game_name>)")
    p.add_argument("--max-mb", type=float, default=6.2, help="Max size per segment in MB (default 6.2 MB for <=6.5 MB Drive upload cap)")
    p.add_argument("--auto-normalize-audio", action="store_true", help="If clips_hq has mixed audio sample rates/channels, losslessly copy video and normalize audio to 44100Hz/2ch AAC before segmenting")
    args = p.parse_args()

    build_lossless_segments(
        clips_dir=args.clips_dir.resolve(),
        manifest_path=args.manifest.resolve(),
        out_dir=args.out_dir.resolve(),
        prefix=args.prefix.strip(),
        max_mb=args.max_mb,
        auto_normalize_audio=args.auto_normalize_audio,
    )


if __name__ == "__main__":
    main()
