"""
Stage 0: Media preparation (with automatic HLS m3u8 fallback on HTTP 403,
optional --step splitting for long local/Drive videos, and lossless AAC audio
copy fast-path), high-recall dual-stream audio + wide home-plate ROI motion
prefilter, pure-visual / no-audio mode support, full-game 0.25fps half-inning
swap scan grids (for no-scoreboard half-inning boundary segmentation),
silent-segment gap bridging, opening anchor contact sheet, and
half-inning-first semantic chunked proxy video generation (<=150s cap, 18s
overlap) with burned-in raw timestamps.
"""

from __future__ import annotations

import json
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional, Sequence, Union

import cv2
import numpy as np

from config import (
    DEFAULT_ROIS,
    build_video_codec_args,
    detect_font,
    escape_drawtext_fontpath,
    get_duration_sec,
    has_audio_stream,
    hms,
    normalize_and_concat_media,
    normalize_inning_label,
    parse_hms,
    parse_youtube_urls,
    probe_media,
)


def _get_audio_codec_name(path: Path) -> str:
    """Return lowercase codec_name of the first audio stream, or empty string if unavailable."""
    try:
        info = probe_media(path)
        a_s = next((s for s in info.get("streams", []) if s.get("codec_type") == "audio"), None)
        return str((a_s or {}).get("codec_name", "") or "").lower()
    except Exception:
        return ""


def _download_single_lightweight_proxy(
    url: str,
    vid_path: Path,
    aud_path: Path,
    work_dir: Path,
    no_check_cert: bool = False,
    tag: str = "",
    do_video: bool = True,
    do_audio: bool = True,
) -> tuple[Path, Path, str]:
    """Download lightweight 360p/480p video + audio for a single YouTube URL (with HLS m3u8 fallback on HTTP 403)."""
    cert_flag = (["--no-check-certificates"] if no_check_cert else []) + ["--js-runtimes", "node"]
    common_flags = [*cert_flag, "--retries", "10", "--fragment-retries", "10", "--concurrent-fragments", "8"]
    label = f" ({tag})" if tag else ""

    title = "baseball_game"
    try:
        out = subprocess.check_output(
            ["yt-dlp", *cert_flag, "--get-title", url],
            stderr=subprocess.DEVNULL,
        ).decode("utf-8", errors="replace").strip()
        if out:
            title = out.splitlines()[0]
    except Exception:
        pass

    if do_video and not vid_path.exists():
        print(f"[Stage 0-A] Downloading lightweight proxy video (<=480p){label}...")
        try:
            subprocess.run([
                "yt-dlp", *common_flags,
                "-f", "134/bestvideo[height<=480][vcodec^=avc1][ext=mp4]/bestvideo[height<=480][ext=mp4]/best[height<=480]",
                "-o", str(vid_path),
                url,
            ], check=True)
        except subprocess.CalledProcessError:
            print(f"[Stage 0-A] Direct DASH video failed (e.g. HTTP 403){label}; falling back to HLS m3u8 video stream (230/231)...")
            vid_path.unlink(missing_ok=True)
            subprocess.run([
                "yt-dlp", *common_flags,
                "-f", "230/231/bestvideo[protocol^=m3u8][height<=480][vcodec^=avc1]/bestvideo[protocol^=m3u8][height<=480]/93/94",
                "-o", str(vid_path),
                url,
            ], check=True)

    if do_audio and not aud_path.exists():
        print(f"[Stage 0-A] Downloading audio track{label}...")
        try:
            subprocess.run([
                "yt-dlp", *common_flags,
                "-f", "140/234/233/bestaudio[ext=m4a]/bestaudio",
                "-o", str(aud_path),
                url,
            ], check=True)
        except subprocess.CalledProcessError:
            print(f"[Stage 0-A] Direct audio format failed (e.g. HTTP 403){label}; falling back to m3u8/muxed stream...")
            aud_path.unlink(missing_ok=True)
            tmp_prefix = f"raw_audio_fallback_{tag or 'single'}"
            tmp_pat = work_dir / f"{tmp_prefix}.%(ext)s"
            subprocess.run([
                "yt-dlp", *common_flags,
                "-f", "234/233/bestaudio[protocol^=m3u8]/251/18/91/92/93",
                "-o", str(tmp_pat),
                url,
            ], check=True)
            tmp_files = sorted(work_dir.glob(f"{tmp_prefix}.*"))
            if not tmp_files:
                raise RuntimeError(f"Failed to download fallback audio stream{label}.")
            subprocess.run([
                "ffmpeg", "-y", "-v", "error",
                "-i", str(tmp_files[0]),
                "-vn", "-c:a", "aac", "-b:a", "128k",
                str(aud_path),
            ], check=True)
            tmp_files[0].unlink(missing_ok=True)

    return vid_path, aud_path, title


def download_lightweight_proxy(
    url: Union[str, Sequence[str]],
    work_dir: Path,
    no_check_cert: bool = False,
    do_video: bool = True,
    do_audio: bool = True,
) -> tuple[Path, Path, str]:
    """
    Download lightweight 360p/480p video + audio from YouTube (with HLS m3u8 fallback).
    Supports 1 or multiple URLs (comma/newline-separated string or list); when >1 URL
    is provided, downloads every part and auto-merges into continuous `raw_360p.mp4`
    + duration-aligned `raw_audio.m4a` plus `source_merge_map.json`.
    """
    urls = parse_youtube_urls(url)
    if not urls:
        raise ValueError("download_lightweight_proxy: no valid YouTube URL provided.")

    vid_path = work_dir / "raw_360p.mp4"
    aud_path = work_dir / "raw_audio.m4a"
    merge_map_path = work_dir / "source_merge_map.json"

    if len(urls) == 1:
        return _download_single_lightweight_proxy(
            urls[0],
            vid_path,
            aud_path,
            work_dir,
            no_check_cert=no_check_cert,
            do_video=do_video,
            do_audio=do_audio,
        )

    if vid_path.exists() and aud_path.exists() and merge_map_path.exists():
        print(f"[Stage 0-A] Reusing existing merged multi-URL proxy ({len(urls)} parts): {vid_path.name}")
        existing_meta = json.loads(merge_map_path.read_text(encoding="utf-8"))
        return vid_path, aud_path, str(existing_meta.get("title") or "baseball_game")

    parts_dir = work_dir / "raw_parts"
    parts_dir.mkdir(parents=True, exist_ok=True)
    part_vids: list[Path] = []
    part_auds: list[Path] = []
    titles: list[str] = []

    print(f"[Stage 0-A] Multi-URL mode detected ({len(urls)} parts): downloading & auto-merging proxies...")
    for idx, u in enumerate(urls, 1):
        pv = parts_dir / f"part{idx:02d}_360p.mp4"
        pa = parts_dir / f"part{idx:02d}_audio.m4a"
        _, _, t = _download_single_lightweight_proxy(
            u,
            pv,
            pa,
            parts_dir,
            no_check_cert=no_check_cert,
            tag=f"part{idx:02d}",
            do_video=do_video,
            do_audio=do_audio,
        )
        part_vids.append(pv)
        part_auds.append(pa)
        titles.append(t)

    primary_title = titles[0] if titles else "baseball_game"
    if not (do_video and do_audio):
        return vid_path, aud_path, primary_title

    merge_info = normalize_and_concat_media(
        part_videos=part_vids,
        out_video=vid_path,
        part_audios=part_auds,
        out_audio=aud_path,
        part_labels=urls,
        encoder="libx264",
        crf=24,
        preset="veryfast",
    )
    merge_info["title"] = primary_title
    merge_map_path.write_text(json.dumps(merge_info, indent=2, ensure_ascii=False), encoding="utf-8")

    for pv in part_vids:
        pv.unlink(missing_ok=True)
    for pa in part_auds:
        pa.unlink(missing_ok=True)

    print(
        f"[Stage 0-A] Auto-merged {len(urls)} proxy parts "
        f"(video={merge_info['video_merge_mode']}, audio={merge_info['audio_merge_mode']}, "
        f"total={merge_info['total_duration_sec']:.1f}s) -> {vid_path.name} + {aud_path.name}"
    )
    return vid_path, aud_path, primary_title


def _prepare_single_local_proxy(
    input_video: Path,
    vid_path: Path,
    aud_path: Path,
    encoder: str = "libx264",
    do_video: bool = True,
    do_audio: bool = True,
) -> tuple[Path, Path, str]:
    """Create a fast 360p 15fps proxy (-threads 2, atomic .part rename) + audio track (lossless AAC copy when possible) from a single local video file."""
    title = input_video.stem

    if do_video and not vid_path.exists():
        tmp_vid = vid_path.with_suffix(vid_path.suffix + ".part")
        tmp_vid.unlink(missing_ok=True)
        print(f"[Stage 0-A] Transcoding lightweight 360p 15fps proxy ({encoder}, threads=2) from: {input_video.name}...")
        v_args = build_video_codec_args(
            encoder=encoder,
            quality=28,
            preset="veryfast" if encoder == "h264_qsv" else "ultrafast",
            fps=15,
            high_profile=False,
        )
        # Use 2 threads for single-job local proxy transcode on 2-vCPU VM
        if encoder == "libx264":
            v_args = ["2" if (i > 0 and v_args[i - 1] == "-threads") else tok for i, tok in enumerate(v_args)]
        try:
            subprocess.run([
                "ffmpeg", "-y", "-v", "error",
                "-i", str(input_video),
                "-vf", "scale=640:-2", "-an",
                *v_args,
                "-f", "mp4",
                str(tmp_vid),
            ], check=True)
            tmp_vid.replace(vid_path)
        except Exception:
            tmp_vid.unlink(missing_ok=True)
            raise

    if do_audio and not aud_path.exists():
        tmp_aud = aud_path.with_suffix(aud_path.suffix + ".part")
        tmp_aud.unlink(missing_ok=True)
        try:
            if has_audio_stream(input_video):
                a_codec = _get_audio_codec_name(input_video)
                if a_codec == "aac":
                    print(f"[Stage 0-A] Copying AAC audio track losslessly (-vn -c:a copy) from local video: {input_video.name}...")
                    try:
                        subprocess.run([
                            "ffmpeg", "-y", "-v", "error",
                            "-i", str(input_video),
                            "-vn", "-c:a", "copy",
                            "-f", "mp4",
                            str(tmp_aud),
                        ], check=True)
                    except subprocess.CalledProcessError:
                        tmp_aud.unlink(missing_ok=True)
                        print(f"[Stage 0-A] Lossless AAC copy failed; falling back to AAC 128k re-encode: {input_video.name}...")
                        subprocess.run([
                            "ffmpeg", "-y", "-v", "error",
                            "-i", str(input_video),
                            "-vn", "-c:a", "aac", "-b:a", "128k",
                            "-f", "mp4",
                            str(tmp_aud),
                        ], check=True)
                else:
                    print(f"[Stage 0-A] Extracting audio track ({a_codec or 'unknown'} -> aac 128k) from local video: {input_video.name}...")
                    subprocess.run([
                        "ffmpeg", "-y", "-v", "error",
                        "-i", str(input_video),
                        "-vn", "-c:a", "aac", "-b:a", "128k",
                        "-f", "mp4",
                        str(tmp_aud),
                    ], check=True)
            else:
                dur = get_duration_sec(input_video)
                print(f"[Stage 0-A] No audio stream found in {input_video.name}; generating silent track...")
                subprocess.run([
                    "ffmpeg", "-y", "-v", "error",
                    "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
                    "-t", f"{dur:.3f}", "-c:a", "aac", "-b:a", "64k",
                    "-f", "mp4",
                    str(tmp_aud),
                ], check=True)
            tmp_aud.replace(aud_path)
        except Exception:
            tmp_aud.unlink(missing_ok=True)
            raise

    return vid_path, aud_path, title


def prepare_local_proxy(
    input_video: Union[Path, Sequence[Path]],
    work_dir: Path,
    encoder: str = "libx264",
    do_video: bool = True,
    do_audio: bool = True,
) -> tuple[Path, Path, str]:
    """Create a fast 360p proxy + audio track from 1 or multiple local video files (auto-merging if >1)."""
    inputs = [Path(input_video).resolve()] if isinstance(input_video, (str, Path)) else [Path(x).resolve() for x in input_video]
    if not inputs:
        raise ValueError("prepare_local_proxy: no input video provided.")

    vid_path = work_dir / "raw_360p.mp4"
    aud_path = work_dir / "raw_audio.m4a"
    merge_map_path = work_dir / "source_merge_map.json"

    if len(inputs) == 1:
        return _prepare_single_local_proxy(
            inputs[0],
            vid_path,
            aud_path,
            encoder=encoder,
            do_video=do_video,
            do_audio=do_audio,
        )

    if vid_path.exists() and aud_path.exists() and merge_map_path.exists():
        print(f"[Stage 0-A] Reusing existing merged multi-file proxy ({len(inputs)} parts): {vid_path.name}")
        existing_meta = json.loads(merge_map_path.read_text(encoding="utf-8"))
        return vid_path, aud_path, str(existing_meta.get("title") or inputs[0].stem)

    parts_dir = work_dir / "raw_parts"
    parts_dir.mkdir(parents=True, exist_ok=True)
    part_vids: list[Path] = []
    part_auds: list[Path] = []
    for idx, inp in enumerate(inputs, 1):
        pv = parts_dir / f"part{idx:02d}_360p.mp4"
        pa = parts_dir / f"part{idx:02d}_audio.m4a"
        _prepare_single_local_proxy(
            inp,
            pv,
            pa,
            encoder=encoder,
            do_video=do_video,
            do_audio=do_audio,
        )
        part_vids.append(pv)
        part_auds.append(pa)

    if not (do_video and do_audio):
        return vid_path, aud_path, inputs[0].stem

    merge_info = normalize_and_concat_media(
        part_videos=part_vids,
        out_video=vid_path,
        part_audios=part_auds,
        out_audio=aud_path,
        part_labels=[str(x) for x in inputs],
        encoder=encoder,
        crf=24,
        preset="veryfast",
    )
    merge_info["title"] = inputs[0].stem
    merge_map_path.write_text(json.dumps(merge_info, indent=2, ensure_ascii=False), encoding="utf-8")

    for pv in part_vids:
        pv.unlink(missing_ok=True)
    for pa in part_auds:
        pa.unlink(missing_ok=True)

    return vid_path, aud_path, inputs[0].stem


def extract_signals(vid_path: Path, aud_path: Path, work_dir: Path) -> Path:
    """
    Compute 1-second resolution audio peak Z-score + 1fps frame-to-frame ROI motion
    (home_plate, batter, catcher, pitcher, field) and save to stage0_signals.npz.
    """
    sig_path = work_dir / "stage0_signals.npz"
    if sig_path.exists():
        d = np.load(sig_path)
        if "home_plate_mot" in d.files:
            print(f"[Stage 0-B] Reusing existing signals: {sig_path.name}")
            return sig_path

    t0 = time.time()
    dur = int(get_duration_sec(vid_path))
    print(f"[Stage 0-B] Extracting 1s audio peaks + 1fps ROI motion for {dur}s video...")

    pcm = subprocess.check_output([
        "ffmpeg", "-v", "error",
        "-i", str(aud_path),
        "-ac", "1", "-ar", "16000", "-f", "s16le", "pipe:1",
    ])
    samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
    sr = 16000
    n_sec = min(dur, len(samples) // sr)
    aud_peak = np.zeros(n_sec, dtype=np.float32)
    step = sr // 10
    for s in range(n_sec):
        seg = samples[s * sr : (s + 1) * sr]
        chunks = seg[: step * 10].reshape(10, step)
        rms = np.sqrt(np.mean(chunks * chunks, axis=1))
        aud_peak[s] = float(np.max(rms))

    med = float(np.median(aud_peak))
    mad = float(np.median(np.abs(aud_peak - med))) * 1.4826 + 1e-6
    aud_z = (aud_peak - med) / mad

    cap = cv2.VideoCapture(str(vid_path))
    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))

    roi_keys = ("home_plate", "batter", "catcher", "pitcher", "field")
    roi_px = {}
    for name in roi_keys:
        x1, y1, x2, y2 = DEFAULT_ROIS[name]
        roi_px[name] = (int(x1 * w), int(y1 * h), int(x2 * w), int(y2 * h))

    mot = {k: np.zeros(n_sec, dtype=np.float32) for k in roi_keys}
    prev_gray = None
    frame_idx = 0
    stride = max(1, int(round(fps)))

    while True:
        ret, frame = cap.read()
        if not ret:
            break
        if frame_idx % stride == 0:
            sec = frame_idx // stride
            if sec >= n_sec:
                break
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            gray = cv2.GaussianBlur(gray, (5, 5), 0)
            if prev_gray is not None:
                diff = cv2.absdiff(gray, prev_gray)
                for name, (x1, y1, x2, y2) in roi_px.items():
                    mot[name][sec] = float(np.mean(diff[y1:y2, x1:x2]))
            prev_gray = gray
        frame_idx += 1
    cap.release()

    np.savez_compressed(
        sig_path,
        aud_z=aud_z,
        home_plate_mot=mot["home_plate"],
        batter_mot=mot["batter"],
        catcher_mot=mot["catcher"],
        pitcher_mot=mot["pitcher"],
        field_mot=mot["field"],
    )
    print(f"[Stage 0-B] Signals extracted in {time.time() - t0:.1f}s -> {sig_path.name}")
    return sig_path


def detect_silent_segments(sig_path: Path, min_duration_sec: int = 15) -> list[dict]:
    """Detect continuous flat/muted audio segments (>= min_duration_sec) for audit awareness."""
    d = np.load(sig_path)
    aud_z = d["aud_z"]
    n = len(aud_z)
    if n == 0:
        return []
    min_val = float(np.min(aud_z))
    is_flat = np.abs(aud_z - min_val) < 0.05

    segments: list[dict] = []
    i = 0
    while i < n:
        if is_flat[i]:
            j = i
            while j < n and is_flat[j]:
                j += 1
            if j - i >= min_duration_sec:
                segments.append({
                    "start_sec": int(i),
                    "end_sec": int(j),
                    "duration_sec": int(j - i),
                })
            i = j
        else:
            i += 1
    return segments


def build_candidate_windows(
    sig_path: Path,
    skip_start_sec: int = 0,
    aud_z_thr: float = 1.2,
    pad_before: int = 6,
    pad_after: int = 6,
    merge_gap: int = 20,
    max_drop_gap: int = 12,
    silent_segments: Optional[list[dict]] = None,
    pure_visual: bool = False,
) -> list[tuple[int, int]]:
    """
    Apply high-recall composite trigger (wide home_plate ROI covering 0.00-0.78 +
    automatic silent-segment bridging + 20s merge_gap). In `pure_visual=True`
    mode (muted/no-audio video), audio Z-score is ignored and active play is
    kept purely via visual motion + silent-segment bridging.
    """
    d = np.load(sig_path)
    aud_z = d["aud_z"]
    bm = d["batter_mot"]
    cm = d["catcher_mot"]
    pm = d["pitcher_mot"]
    fm = d["field_mot"]
    hm = d["home_plate_mot"] if "home_plate_mot" in d.files else np.maximum(bm, cm)
    n = len(aud_z)

    hm_thr = np.percentile(hm, 75 if pure_visual else 80)
    hm_med = np.percentile(hm, 50)
    pm_thr = np.percentile(pm, 72 if pure_visual else 78)
    fm_thr = np.percentile(fm, 82 if pure_visual else 86)

    if pure_visual:
        trig = (
            (hm >= hm_thr)
            | (fm >= fm_thr)
            | ((hm >= hm_med) & (pm >= pm_thr))
        )
    else:
        trig = (
            (aud_z >= aud_z_thr)
            | (hm >= hm_thr)
            | (fm >= fm_thr)
            | ((hm >= hm_med) & (pm >= pm_thr))
        )

    skip = max(0, min(n, int(skip_start_sec)))
    if skip > 0:
        trig[:skip] = False

    mask = np.zeros(n, dtype=bool)
    for t in np.where(trig)[0]:
        mask[max(skip, t - pad_before) : min(n, t + pad_after + 1)] = True

    for ss in (silent_segments or []):
        ss_s = max(skip, int(ss["start_sec"]))
        ss_e = min(n, int(ss["end_sec"]))
        if ss_e > ss_s:
            seg_hm = hm[ss_s:ss_e]
            if len(seg_hm) > 0 and float(np.percentile(seg_hm, 65)) >= hm_med * 0.85:
                mask[ss_s:ss_e] = True

    if max_drop_gap > 0:
        i = skip
        while i < n:
            if not mask[i]:
                j = i
                while j < n and not mask[j]:
                    j += 1
                gap_len = j - i
                if gap_len > max_drop_gap:
                    seg_hm = hm[i:j]
                    if len(seg_hm) > 0 and float(np.percentile(seg_hm, 70)) >= hm_med:
                        peak_rel = int(np.argmax(seg_hm))
                        t_peak = i + peak_rel
                        mask[max(skip, t_peak - 6) : min(n, t_peak + 8)] = True
                i = j
            else:
                i += 1

    wins: list[tuple[int, int]] = []
    in_w = False
    s = 0
    for i, v in enumerate(mask):
        if v and not in_w:
            if wins and i - wins[-1][1] <= merge_gap:
                s = wins.pop()[0]
            else:
                s = i
            in_w = True
        elif not v and in_w:
            wins.append((s, i))
            in_w = False
    if in_w:
        wins.append((s, n))
    return wins


def render_opening_anchor_grid(
    vid_path: Path,
    wins: list[tuple[int, int]],
    work_dir: Path,
    scan_sec: int = 360,
    step_sec: int = 4,
) -> Path:
    """Generate a dense 4s-interval (0.25 fps) contact sheet of the first 6 minutes with [IN]/[DROP] labels."""
    dur = int(get_duration_sec(vid_path))
    limit = min(dur, scan_sec)
    cap = cv2.VideoCapture(str(vid_path))
    tw, th = 240, 135
    tiles = []
    for t in range(0, limit, step_sec):
        cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000)
        ret, frame = cap.read()
        if not ret:
            frame = np.zeros((360, 640, 3), dtype=np.uint8)
        tile = cv2.resize(frame, (tw, th))
        in_win = any(s <= t <= e for s, e in wins)
        color = (0, 255, 0) if in_win else (0, 0, 255)
        cv2.rectangle(tile, (0, 0), (138, 20), (0, 0, 0), -1)
        lbl = f"{t//60:02d}:{t%60:02d} {'[IN]' if in_win else '[DROP]'}"
        cv2.putText(tile, lbl, (4, 15), cv2.FONT_HERSHEY_SIMPLEX, 0.45, color, 1)
        tiles.append(tile)
    cap.release()

    cols = 6
    while len(tiles) % cols != 0:
        tiles.append(np.zeros((th, tw, 3), dtype=np.uint8))
    rows = [np.hstack(tiles[i : i + cols]) for i in range(0, len(tiles), cols)]
    grid = np.vstack(rows)
    out_img = work_dir / "opening_anchor_grid.jpg"
    cv2.imwrite(str(out_img), grid, [cv2.IMWRITE_JPEG_QUALITY, 82])
    print(f"[Stage 0-D] Saved opening anchor grid: {out_img.name} ({grid.shape[1]}x{grid.shape[0]})")
    return out_img


def render_half_inning_scan_grids(
    vid_path: Path,
    work_dir: Path,
    step_sec: int = 8,
    cols: int = 6,
    rows_per_sheet: int = 10,
) -> list[str]:
    """
    Generate full-game low-FPS contact sheets (`half_inning_scan/inning_scan_grid_XX.jpg`)
    so half-inning-first semantic chunking can segment all half-inning boundaries
    strictly via team jersey-color / defensive-lineup swaps + catcher gear transitions
    (or scoreboard inning transitions) before rendering Stage 1 chunks.
    """
    dur = int(get_duration_sec(vid_path))
    if dur <= 0:
        return []
    out_dir = work_dir / "half_inning_scan"
    out_dir.mkdir(parents=True, exist_ok=True)
    cap = cv2.VideoCapture(str(vid_path))
    tw, th = 220, 124
    per_sheet = cols * rows_per_sheet
    all_times = list(range(0, dur, max(1, int(step_sec))))
    saved_paths: list[str] = []

    for sheet_idx, start_i in enumerate(range(0, len(all_times), per_sheet), 1):
        chunk_times = all_times[start_i : start_i + per_sheet]
        tiles = []
        for t in chunk_times:
            cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000.0)
            ret, frame = cap.read()
            if not ret:
                frame = np.zeros((360, 640, 3), dtype=np.uint8)
            tile = cv2.resize(frame, (tw, th))
            cv2.rectangle(tile, (0, 0), (96, 18), (0, 0, 0), -1)
            cv2.putText(tile, hms(t), (4, 14), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 255, 255), 1)
            tiles.append(tile)
        while len(tiles) % cols != 0:
            tiles.append(np.zeros((th, tw, 3), dtype=np.uint8))
        rows = [np.hstack(tiles[i : i + cols]) for i in range(0, len(tiles), cols)]
        grid = np.vstack(rows)
        out_img = out_dir / f"inning_scan_grid_{sheet_idx:02d}.jpg"
        cv2.imwrite(str(out_img), grid, [cv2.IMWRITE_JPEG_QUALITY, 80])
        saved_paths.append(str(out_img.resolve()))

    cap.release()
    print(f"[Stage 0-E] Saved {len(saved_paths)} full-game half-inning scan grid(s) (step={step_sec}s) in {out_dir.name}/")
    return saved_paths


def _split_long_windows(
    wins: list[tuple[int, int]],
    max_win_sec: int = 150,
    overlap_sec: int = 18,
) -> list[tuple[int, int]]:
    """Split long candidate windows into <= max_win_sec sub-windows with configurable overlap (default 18s)."""
    eff_max = max(45, int(max_win_sec))
    eff_ov = max(0, min(int(overlap_sec), eff_max // 3))
    out: list[tuple[int, int]] = []
    for s, e in wins:
        if e - s <= eff_max:
            out.append((s, e))
            continue
        cur = s
        while cur < e:
            nxt = min(e, cur + eff_max)
            out.append((cur, nxt))
            if nxt >= e:
                break
            cur = max(cur + 1, nxt - eff_ov)
    return out


def _ascii_inning_tag(inning_half: str) -> str:
    """Convert canonical Chinese half-inning label ('1上'/'1下') into ASCII overlay tag ('1T'/'1B')."""
    norm = normalize_inning_label(inning_half)
    if not norm:
        return ""
    return norm.replace("上", "T").replace("下", "B")


def _load_half_innings_spec(half_innings_json: Path, raw_dur: float) -> list[dict]:
    """Load and validate half-inning boundaries from JSON (list or {'half_innings': [...]})."""
    raw = json.loads(half_innings_json.read_text(encoding="utf-8"))
    items = raw.get("half_innings", []) if isinstance(raw, dict) else raw
    parsed: list[dict] = []
    for idx, item in enumerate(items, 1):
        inn = normalize_inning_label(item.get("inning_half") or item.get("inning") or f"{idx}")
        s = item.get("start_sec")
        e = item.get("end_sec")
        if s is None and item.get("start_hms"):
            s = parse_hms(str(item["start_hms"]))
        if e is None and item.get("end_hms"):
            e = parse_hms(str(item["end_hms"]))
        if s is None or e is None:
            raise ValueError(f"Half-inning entry #{idx} ({inn}) missing start_sec/end_sec.")
        s_i = max(0, int(round(float(s))))
        e_i = min(int(round(raw_dur)), int(round(float(e))))
        if e_i <= s_i:
            continue
        parsed.append({
            "inning_half": inn,
            "start_sec": s_i,
            "end_sec": e_i,
            "offense_jersey": str(item.get("offense_jersey", "") or "").strip(),
            "defense_jersey": str(item.get("defense_jersey", "") or "").strip(),
        })
    parsed.sort(key=lambda x: x["start_sec"])
    return parsed


def _clip_windows_to_interval(
    raw_wins: list[tuple[int, int]],
    start_sec: int,
    end_sec: int,
) -> list[tuple[int, int]]:
    """Intersect candidate windows with a half-inning [start_sec, end_sec], falling back to full interval if empty."""
    clipped: list[tuple[int, int]] = []
    for ws, we in raw_wins:
        cs = max(start_sec, ws)
        ce = min(end_sec, we)
        if ce - cs >= 4:
            clipped.append((cs, ce))
    if not clipped:
        return [(start_sec, end_sec)]
    return clipped


def build_proxy_chunks(
    vid_path: Path,
    aud_path: Path,
    sig_path: Path,
    work_dir: Path,
    skip_start_sec: int = 0,
    num_chunks: int = 0,
    max_chunk_sec: int = 150,
    overlap_sec: int = 18,
    workers: int = 4,
    encoder: str = "libx264",
    en_font: Optional[str] = None,
    source_meta: Optional[dict] = None,
    pure_visual: bool = False,
    inning_scan_step: int = 8,
    scan_only: bool = False,
    half_innings_json: Optional[Path] = None,
) -> Path:
    """
    Render opening anchor grid, full-game half-inning scan grids, and timestamp-burned
    short proxy chunks (<=150s default, 18s overlap).

    Supports two-pass Half-Inning-First semantic chunking:
      - Pass 0A (`scan_only=True`): extracts signals & renders scan grids only,
        writing `stage0_scan_meta.json` so half-inning boundaries can be inspected first.
      - Pass 0B (`half_innings_json=<path>`): segments every chunk strictly within
        half-inning boundaries (never mixing two half-innings in one chunk), splitting
        long half-innings (>max_chunk_sec) with `overlap_sec` overlap.
    """
    t0 = time.time()
    raw_dur = get_duration_sec(vid_path)
    silent_segments = detect_silent_segments(sig_path, min_duration_sec=15)
    total_silent = sum(ss["duration_sec"] for ss in silent_segments)
    auto_pure_visual = pure_visual or (raw_dur > 0 and (total_silent / raw_dur) >= 0.85)
    if auto_pure_visual and not pure_visual:
        print(f"[Stage 0-C] Auto-detected pure-visual / muted video ({total_silent:.0f}s / {raw_dur:.0f}s silent); enabling pure_visual_mode.")

    raw_wins = build_candidate_windows(
        sig_path,
        skip_start_sec=skip_start_sec,
        silent_segments=silent_segments,
        pure_visual=auto_pure_visual,
    )

    render_opening_anchor_grid(vid_path, raw_wins, work_dir)
    inning_scan_grids = render_half_inning_scan_grids(vid_path, work_dir, step_sec=inning_scan_step) if inning_scan_step > 0 else []

    if scan_only:
        scan_meta = {
            "source": source_meta or {},
            "raw_duration_sec": round(raw_dur, 3),
            "pure_visual_mode": bool(auto_pure_visual),
            "silent_segments": silent_segments,
            "opening_anchor_grid": str((work_dir / "opening_anchor_grid.jpg").resolve()),
            "half_inning_scan_grids": inning_scan_grids,
            "candidate_window_count": len(raw_wins),
            "next_step": "Inspect opening_anchor_grid.jpg & half_inning_scan/inning_scan_grid_*.jpg, write half_innings.json, then re-run stage0_vm_proxy.py with --half-innings-json <work_dir>/half_innings.json --max-chunk-sec 150 --overlap-sec 18.",
        }
        meta_path = work_dir / "stage0_scan_meta.json"
        meta_path.write_text(json.dumps(scan_meta, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"[Stage 0 --scan-only] Complete in {time.time() - t0:.1f}s -> {meta_path.name}")
        return meta_path

    seg_dir = work_dir / "proxy_segs"
    chunk_dir = work_dir / "proxy_chunks"
    seg_dir.mkdir(parents=True, exist_ok=True)
    chunk_dir.mkdir(parents=True, exist_ok=True)
    # Clean stale proxy segments/chunks when regenerating (e.g., switching to half-inning-first)
    for old_f in seg_dir.glob("W*.mp4"):
        old_f.unlink(missing_ok=True)
    for old_f in chunk_dir.glob("proxy_chunk_*.mp4"):
        old_f.unlink(missing_ok=True)
    for old_f in chunk_dir.glob("chunk_*.txt"):
        old_f.unlink(missing_ok=True)

    eff_max_sec = max(60, int(max_chunk_sec))
    eff_ov_sec = max(0, min(int(overlap_sec), eff_max_sec // 3))

    # Build chunk plans: list of dicts with metadata + list of (wid, raw_s, raw_e, dur, ascii_tag)
    chunk_plans: list[dict] = []
    all_render_tasks: list[tuple[int, int, int, str]] = []
    wid_counter = 0

    if half_innings_json and half_innings_json.exists():
        chunk_mode = "half_inning_first"
        half_innings = _load_half_innings_spec(half_innings_json, raw_dur)
        if not half_innings:
            raise ValueError(f"No valid half-inning intervals found in {half_innings_json}")
        print(f"[Stage 0-C] Half-Inning-First mode: {len(half_innings)} half-innings, max_chunk_sec={eff_max_sec}s, overlap_sec={eff_ov_sec}s")
        for hi in half_innings:
            inn = hi["inning_half"]
            ascii_tag = _ascii_inning_tag(inn)
            clipped = _clip_windows_to_interval(raw_wins, hi["start_sec"], hi["end_sec"])
            split_wins = _split_long_windows(clipped, max_win_sec=eff_max_sec, overlap_sec=eff_ov_sec)

            # Group sub-windows strictly within this half-inning into <= eff_max_sec chunks
            inn_chunks: list[list[tuple[int, int, int, float]]] = []
            cur_chunk: list[tuple[int, int, int, float]] = []
            cur_dur = 0.0
            for raw_s, raw_e in split_wins:
                wid_counter += 1
                dur = float(raw_e - raw_s)
                all_render_tasks.append((wid_counter, raw_s, raw_e, ascii_tag))
                if cur_chunk and cur_dur + dur > eff_max_sec:
                    inn_chunks.append(cur_chunk)
                    cur_chunk = []
                    cur_dur = 0.0
                cur_chunk.append((wid_counter, raw_s, raw_e, dur))
                cur_dur += dur
            if cur_chunk:
                inn_chunks.append(cur_chunk)

            part_total = len(inn_chunks)
            for p_idx, c_items in enumerate(inn_chunks, 1):
                chunk_plans.append({
                    "inning_half": inn,
                    "part_index": p_idx,
                    "part_total": part_total,
                    "offense_jersey": hi["offense_jersey"],
                    "defense_jersey": hi["defense_jersey"],
                    "items": c_items,
                })
    else:
        chunk_mode = f"time_capped_{eff_max_sec}s"
        wins = _split_long_windows(raw_wins, max_win_sec=eff_max_sec, overlap_sec=eff_ov_sec)
        total_dur_tmp = sum(e - s for s, e in wins)
        print(f"[Stage 0-C] {len(wins)} candidate windows ({eff_ov_sec}s split overlap, max={eff_max_sec}s, pure_visual={auto_pure_visual}), total={total_dur_tmp}s ({total_dur_tmp / 60:.1f} min), silent_segs={len(silent_segments)}, encoder={encoder}")

        raw_chunks: list[list[tuple[int, int, int, float]]] = []
        cur_chunk = []
        cur_dur = 0.0
        if num_chunks and num_chunks > 0:
            actual_chunks = max(1, min(num_chunks, len(wins)))
            target_chunk_sec = total_dur_tmp / float(actual_chunks) if total_dur_tmp > 0 else 1.0
            for raw_s, raw_e in wins:
                wid_counter += 1
                dur = float(raw_e - raw_s)
                all_render_tasks.append((wid_counter, raw_s, raw_e, ""))
                if cur_chunk and cur_dur + dur > target_chunk_sec * 1.12 and len(raw_chunks) < actual_chunks - 1:
                    raw_chunks.append(cur_chunk)
                    cur_chunk = []
                    cur_dur = 0.0
                cur_chunk.append((wid_counter, raw_s, raw_e, dur))
                cur_dur += dur
        else:
            for raw_s, raw_e in wins:
                wid_counter += 1
                dur = float(raw_e - raw_s)
                all_render_tasks.append((wid_counter, raw_s, raw_e, ""))
                if cur_chunk and cur_dur + dur > eff_max_sec:
                    raw_chunks.append(cur_chunk)
                    cur_chunk = []
                    cur_dur = 0.0
                cur_chunk.append((wid_counter, raw_s, raw_e, dur))
                cur_dur += dur
        if cur_chunk:
            raw_chunks.append(cur_chunk)

        for c_items in raw_chunks:
            chunk_plans.append({
                "inning_half": "",
                "part_index": 1,
                "part_total": 1,
                "offense_jersey": "",
                "defense_jersey": "",
                "items": c_items,
            })

    total_dur = sum(raw_e - raw_s for _, raw_s, raw_e, _ in all_render_tasks)
    font_arg = escape_drawtext_fontpath(detect_font(prefer_cjk=False, override=en_font))
    font_clause = f"fontfile='{font_arg}':" if font_arg else ""
    v_args = build_video_codec_args(
        encoder=encoder,
        quality=28,
        preset="veryfast" if encoder == "h264_qsv" else "ultrafast",
        high_profile=False,
    )
    eff_workers = min(max(1, workers), 4) if encoder == "h264_qsv" else max(1, workers)

    def _render_seg(args):
        wid, raw_s, raw_e, ascii_tag = args
        dur = raw_e - raw_s
        out_seg = seg_dir / f"W{wid:03d}.mp4"
        prefix = f"{ascii_tag} | " if ascii_tag else ""
        vf = (
            f"scale=640:360,fps=15,"
            f"drawtext={font_clause}text='{prefix}W{wid:03d} | %{{pts\\:hms\\:{raw_s}}}':"
            f"x=10:y=10:fontsize=20:fontcolor=yellow:box=1:boxcolor=black@0.75:boxborderw=4"
        )
        cmd = [
            "ffmpeg", "-y", "-v", "error",
            "-ss", f"{raw_s:.3f}", "-t", f"{dur:.3f}", "-i", str(vid_path),
            "-ss", f"{raw_s:.3f}", "-t", f"{dur:.3f}", "-i", str(aud_path),
            "-map", "0:v:0", "-map", "1:a:0",
            "-vf", vf,
            *v_args,
            "-c:a", "aac", "-b:a", "64k", "-ac", "1", "-ar", "22050",
            "-shortest",
            str(out_seg),
        ]
        subprocess.run(cmd, check=True)
        return wid, out_seg

    with ThreadPoolExecutor(max_workers=eff_workers) as ex:
        list(ex.map(_render_seg, all_render_tasks))
    print(f"[Stage 0-C] Rendered {len(all_render_tasks)} proxy segments in {time.time() - t0:.1f}s")

    proxy_map = {
        "source": source_meta or {},
        "raw_duration_sec": round(raw_dur, 3),
        "pure_visual_mode": bool(auto_pure_visual),
        "chunk_mode": chunk_mode,
        "max_chunk_sec": eff_max_sec,
        "overlap_sec": eff_ov_sec,
        "total_windows": len(all_render_tasks),
        "total_proxy_sec": total_dur,
        "silent_segments": silent_segments,
        "half_inning_scan_grids": inning_scan_grids,
        "chunks": [],
    }
    for c_idx, plan in enumerate(chunk_plans, 1):
        c_items = plan["items"]
        concat_txt = chunk_dir / f"chunk_{c_idx:02d}.txt"
        out_mp4 = chunk_dir / f"proxy_chunk_{c_idx:02d}.mp4"
        with open(concat_txt, "w", encoding="utf-8") as f:
            for wid, _, _, _ in c_items:
                seg_posix = (seg_dir / f"W{wid:03d}.mp4").resolve().as_posix().replace("'", "'\\''")
                f.write(f"file '{seg_posix}'\n")
        subprocess.run([
            "ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0",
            "-i", str(concat_txt), "-c", "copy", "-movflags", "+faststart",
            str(out_mp4),
        ], check=True)

        p_cursor = 0.0
        mappings = []
        for wid, raw_s, raw_e, dur in c_items:
            mappings.append({
                "window_id": wid,
                "proxy_start": round(p_cursor, 3),
                "proxy_end": round(p_cursor + dur, 3),
                "raw_start": raw_s,
                "raw_end": raw_e,
            })
            p_cursor += dur

        size_mb = out_mp4.stat().st_size / (1024 * 1024)
        inn_note = f" [{plan['inning_half']} {plan['part_index']}/{plan['part_total']}]" if plan["inning_half"] else ""
        print(f"  Chunk {c_idx:02d}{inn_note}: {len(c_items)} wins, proxy={p_cursor:.0f}s ({p_cursor/60:.1f}m), {size_mb:.1f} MB")
        chunk_entry = {
            "chunk_id": c_idx,
            "file": str(out_mp4.resolve()),
            "proxy_duration_sec": round(p_cursor, 3),
            "size_mb": round(size_mb, 2),
            "raw_start": c_items[0][1],
            "raw_end": c_items[-1][2],
            "windows": mappings,
        }
        if plan["inning_half"]:
            chunk_entry["inning_half"] = plan["inning_half"]
            chunk_entry["part_index"] = plan["part_index"]
            chunk_entry["part_total"] = plan["part_total"]
            if plan["offense_jersey"]:
                chunk_entry["offense_jersey"] = plan["offense_jersey"]
            if plan["defense_jersey"]:
                chunk_entry["defense_jersey"] = plan["defense_jersey"]
        proxy_map["chunks"].append(chunk_entry)

    map_path = work_dir / "proxy_map.json"
    map_path.write_text(json.dumps(proxy_map, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"[Stage 0] Complete! Saved {map_path.name} ({len(proxy_map['chunks'])} chunks, mode={chunk_mode}) in {time.time() - t0:.1f}s")
    return map_path
