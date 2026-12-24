"""個人精華產生器離線 E2E 合成測試（使用 FFmpeg 動態合成 7 種極端夾具）。"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

from tools.player_reel.assembler import assemble_reel
from tools.player_reel.models import ClipRecord, SegmentRef
from tools.player_reel.probe import has_faststart, probe_media, read_mp4_duration_fast
from tools.player_reel.storage import LocalMountBackend, fetch_clip_to_cache, frame_accurate_cut
from tools.player_reel.transcoder import measure_loudness, mix_bgm, normalize_clip


def _ff(args: list[str]) -> None:
    cmd = ["ffmpeg", "-hide_banner", "-y", *args]
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        timeout=120,
    )
    if res.returncode != 0:
        raise RuntimeError(f"ffmpeg 夾具建立失敗：{' '.join(cmd)}\n{res.stderr[-500:]}")


def _make_clip_record(
    cid: str,
    folder: str,
    rel_paths: list[str],
    *,
    kind: str = "single_file",
    ev: str = "2B",
    rbi: int = 1,
    slice_start: float | None = None,
    slice_end: float | None = None,
    match_id: int = 100,
    pa_index: int = 1,
) -> ClipRecord:
    return ClipRecord(
        clip_id=cid,
        player_uid="蔡〇宇_2015-11",
        masked_name="蔡〇宇",
        match_id=match_id,
        date="2026-04-12",
        season=2026,
        tournament="測試盃",
        opponent="測試隊",
        pa_id=f"PA_{pa_index:02d}",
        pa_index=pa_index,
        inning=f"{pa_index}上",
        role="batting",
        event_type=ev,
        rbi=rbi,
        desc=f"{ev} 測試打席",
        segment=SegmentRef(
            kind=kind,  # type: ignore[arg-type]
            folder_name=folder,
            rel_paths=rel_paths,
            slice_start_s=slice_start,
            slice_end_s=slice_end,
        ),
    )


def _mean_volume_db(path: Path) -> float:
    res = subprocess.run(
        ["ffmpeg", "-hide_banner", "-i", str(path), "-af", "volumedetect", "-f", "null", "-"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        timeout=60,
    )
    m = re.search(r"mean_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", res.stderr or "")
    assert m is not None, f"無法量測音量：{res.stderr[-300:]}"
    return float(m.group(1))


def _sample_rgb_at(path: Path, time_s: float = 0.05) -> tuple[int, int, int]:
    res = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-ss",
            f"{time_s:.3f}",
            "-i",
            str(path),
            "-frames:v",
            "1",
            "-vf",
            "scale=1:1",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-",
        ],
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=30,
    )
    assert res.returncode == 0 and len(res.stdout) >= 3
    return res.stdout[0], res.stdout[1], res.stdout[2]


@pytest.fixture(scope="module")
def media_fixtures(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    root = tmp_path_factory.mktemp("reel_fixtures")
    game_dir = root / "game1" / "mp4_segments"
    game_dir.mkdir(parents=True)

    # 1. 1080p60 + aac 48k stereo (12s) — 使用較小解析度加速? 不，依規格合成標準規格但 short ultrafast
    f_1080p60 = game_dir / "clip_normal_1080p60.mp4"
    _ff([
        "-f", "lavfi", "-i", "color=c=navy:s=1920x1080:r=60:d=12",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=12",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-video_track_timescale", "30000",
        "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "128k",
        "-shortest", "-movflags", "+faststart", str(f_1080p60),
    ])

    # 2. 720p30 + aac 44.1k mono (11s)
    f_720p30 = game_dir / "clip_old_720p30.mp4"
    _ff([
        "-f", "lavfi", "-i", "color=c=darkgreen:s=1280x720:r=30:d=11",
        "-f", "lavfi", "-i", "sine=frequency=523:sample_rate=44100:duration=11",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-ar", "44100", "-ac", "1", "-b:a", "96k",
        "-shortest", str(f_720p30),
    ])

    # 3. 無音軌靜音 1080p60 (10s)
    f_no_audio = game_dir / "clip_silent_no_audio.mp4"
    _ff([
        "-f", "lavfi", "-i", "color=c=maroon:s=1920x1080:r=60:d=10",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-an", str(f_no_audio),
    ])

    # 4. 6 秒短片 1080p60 (6s)
    f_short = game_dir / "clip_short_6s.mp4"
    _ff([
        "-f", "lavfi", "-i", "color=c=purple:s=1920x1080:r=60:d=6",
        "-f", "lavfi", "-i", "sine=frequency=659:sample_rate=48000:duration=6",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-ar", "48000", "-ac", "2",
        "-shortest", str(f_short),
    ])

    # 5. 毀損假檔
    f_corrupt = game_dir / "clip_corrupted.mp4"
    f_corrupt.write_bytes(b"NOT_A_VALID_MP4_FILE" * 50)

    # 6. Split-Subpart: PA03a + PA03b
    f_pa3a = game_dir / "PA03a.mp4"
    f_pa3b = game_dir / "PA03b.mp4"
    for target, color in ((f_pa3a, "blue"), (f_pa3b, "teal")):
        _ff([
            "-f", "lavfi", "-i", f"color=c={color}:s=1280x720:r=30:d=6",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=6",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-video_track_timescale", "30000",
            "-c:a", "aac", "-ar", "48000", "-ac", "2",
            "-shortest", str(target),
        ])

    # 7. Multi-PA 合片（三段純色：紅 0-3s / 綠 3-6s / 藍 6-9s，GOP=250 測試 frame-accurate）
    f_multipa = game_dir / "PA01-PA03.mp4"
    _ff([
        "-f", "lavfi", "-i", "color=c=red:s=640x360:r=30:d=3",
        "-f", "lavfi", "-i", "color=c=lime:s=640x360:r=30:d=3",
        "-f", "lavfi", "-i", "color=c=blue:s=640x360:r=30:d=3",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=9",
        "-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]",
        "-map", "[v]", "-map", "3:a",
        "-c:v", "libx264", "-preset", "ultrafast", "-g", "250", "-keyint_min", "250", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-ar", "48000", "-ac", "2",
        "-shortest", str(f_multipa),
    ])

    # 8. 有音軌但全段純靜音 (10s)
    f_quiet_track = game_dir / "clip_silent_track.mp4"
    _ff([
        "-f", "lavfi", "-i", "color=c=gray:s=640x360:r=30:d=3",
        "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000:d=3",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-ar", "48000", "-ac", "2",
        "-shortest", str(f_quiet_track),
    ])

    # 9. BGM 測試音檔 (5s)
    f_bgm = root / "bgm.wav"
    _ff([
        "-f", "lavfi", "-i", "sine=frequency=220:sample_rate=48000:duration=5",
        "-c:a", "pcm_s16le", str(f_bgm),
    ])

    # 10. 視音軌相差 60ms 之夾具（供 20 段連拼漂移測試）
    f_drift = game_dir / "clip_drift_60ms.mp4"
    _ff([
        "-f", "lavfi", "-i", "color=c=orange:s=640x360:r=30:d=1.00",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=0.94",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-video_track_timescale", "30000",
        "-c:a", "aac", "-ar", "48000", "-ac", "2",
        str(f_drift),
    ])

    return {
        "root": root,
        "multipa": f_multipa,
        "quiet_track": f_quiet_track,
        "bgm": f_bgm,
        "drift": f_drift,
        "pa3a": f_pa3a,
    }


def test_e2e_fast_and_showcase_16_9_and_9_16(media_fixtures: dict[str, Path], tmp_path: Path) -> None:
    backend = LocalMountBackend(media_fixtures["root"])
    cache_dir = tmp_path / "cache"
    clips = [
        _make_clip_record("100_PA01", "game1", ["mp4_segments/clip_normal_1080p60.mp4"], ev="2B", rbi=2, pa_index=1),
        _make_clip_record("100_PA02", "game1", ["mp4_segments/clip_old_720p30.mp4"], ev="1B", rbi=0, pa_index=2),
        _make_clip_record("100_PA03", "game1", ["mp4_segments/PA03a.mp4", "mp4_segments/PA03b.mp4"], kind="split_subparts", ev="3B", rbi=1, pa_index=3),
        _make_clip_record("100_PA04", "game1", ["mp4_segments/clip_silent_no_audio.mp4"], ev="1B", rbi=0, pa_index=4),
        _make_clip_record("100_PA05", "game1", ["mp4_segments/clip_short_6s.mp4"], ev="HR", rbi=1, pa_index=5),
        _make_clip_record("100_PA06", "game1", ["mp4_segments/clip_corrupted.mp4"], ev="1B", rbi=0, pa_index=6),
    ]

    # 1. Fast 模式（異質切片混剪 + 毀損跳過）
    out_fast = tmp_path / "out_fast.mp4"
    rep_fast = assemble_reel(clips, backend=backend, output_path=out_fast, cache_dir=cache_dir, mode="fast", aspect="16:9", fps=30)
    assert rep_fast.included_clips == 5
    assert len(rep_fast.skipped_clips) == 1
    assert rep_fast.skipped_clips[0].clip_id == "100_PA06"
    assert rep_fast.has_faststart is True
    assert rep_fast.duration_error_s < 0.5
    fp_fast = probe_media(out_fast)
    assert fp_fast.has_video and fp_fast.has_audio
    assert has_faststart(out_fast)
    ch_text = out_fast.with_suffix(".chapters.txt").read_text(encoding="utf-8")
    assert ch_text.startswith("00:00 ")
    assert rep_fast.chapters_valid_for_youtube is True

    # 2. Showcase 16:9 模式
    out_sc = tmp_path / "out_showcase_169.mp4"
    rep_sc = assemble_reel(
        clips[:2],
        backend=backend,
        output_path=out_sc,
        cache_dir=cache_dir,
        mode="showcase",
        aspect="16:9",
        fps=30,
        loudnorm=True,
    )
    assert rep_sc.included_clips == 2
    fp_sc = probe_media(out_sc)
    assert fp_sc.width == 1920 and fp_sc.height == 1080
    assert fp_sc.has_video and fp_sc.has_audio
    assert has_faststart(out_sc)
    assert rep_sc.duration_error_s < 0.5

    # 3. Showcase 9:16 直式模式
    out_v = tmp_path / "out_showcase_916.mp4"
    rep_v = assemble_reel(
        clips[:1],
        backend=backend,
        output_path=out_v,
        cache_dir=cache_dir,
        mode="showcase",
        aspect="9:16",
        fps=30,
        loudnorm=False,
    )
    fp_v = probe_media(out_v)
    assert fp_v.width == 1080 and fp_v.height == 1920
    assert has_faststart(out_v)
    assert rep_v.duration_error_s < 0.5
    assert json.loads(out_v.with_suffix(".report.json").read_text(encoding="utf-8"))["aspect"] == "9:16"


def test_concat_20_clips_av_sync_drift(media_fixtures: dict[str, Path], tmp_path: Path) -> None:
    backend = LocalMountBackend(media_fixtures["root"])
    cache_dir = tmp_path / "cache_drift"
    # 18 段視音長度相差 60ms 的切片連拼（若不標準化會累積 ~1.08s 漂移）
    clips = [
        _make_clip_record(f"200_PA{i:02d}", "game1", ["mp4_segments/clip_drift_60ms.mp4"], pa_index=i)
        for i in range(1, 19)
    ]
    out_mp4 = tmp_path / "drift_out.mp4"
    rep = assemble_reel(clips, backend=backend, output_path=out_mp4, cache_dir=cache_dir, mode="fast", aspect="16:9", fps=30)
    assert rep.included_clips == 18
    fp = probe_media(out_mp4)
    av_diff = abs(fp.video_duration_s - fp.audio_duration_s)
    assert av_diff < 0.1, f"A/V 累積漂移過大：{av_diff:.3f}s"


def test_multi_pa_frame_accurate_cut(media_fixtures: dict[str, Path], tmp_path: Path) -> None:
    out_cut = tmp_path / "pa2_cut.mp4"
    # 紅(0-3s) / 綠(3-6s) / 藍(6-9s)，裁切第 2 段 3.2s..5.8s 首幀必須為綠色
    frame_accurate_cut(media_fixtures["multipa"], out_cut, start_s=3.2, end_s=5.8)
    r, g, b = _sample_rgb_at(out_cut, time_s=0.04)
    assert g > 180 and r < 80 and b < 80, f"首幀顏色非預期綠色：RGB=({r},{g},{b})"


def test_silent_audio_track_skips_loudnorm(media_fixtures: dict[str, Path], tmp_path: Path) -> None:
    stats = measure_loudness(media_fixtures["quiet_track"])
    assert stats is None  # < -60 LUFS 必須跳過 loudnorm

    out_norm = tmp_path / "quiet_norm.mp4"
    normalize_clip(media_fixtures["quiet_track"], out_norm, target_aspect="16:9", target_fps=30, loudnorm=True)
    fp = probe_media(out_norm)
    assert fp.has_video and fp.has_audio
    assert has_faststart(out_norm)


def test_bgm_preserves_clip_volume_and_faststart(media_fixtures: dict[str, Path], tmp_path: Path) -> None:
    src = media_fixtures["pa3a"]
    orig_vol = _mean_volume_db(src)
    out_bgm = tmp_path / "with_bgm.mp4"
    mix_bgm(src, media_fixtures["bgm"], out_bgm, bgm_volume=0.10, fade_out_s=1.0)
    mixed_vol = _mean_volume_db(out_bgm)
    assert has_faststart(out_bgm)
    # 採用 normalize=0 後，原音不應被預設 amix 砍半（允許小幅誤差 >= orig_vol - 1.5 dB）
    assert mixed_vol >= orig_vol - 1.5, f"原片音量異常衰減：{orig_vol:.1f} dB -> {mixed_vol:.1f} dB"


def test_atomic_cache_survives_corrupt_tmp(media_fixtures: dict[str, Path], tmp_path: Path) -> None:
    backend = LocalMountBackend(media_fixtures["root"])
    cache_dir = tmp_path / "cache_atomic"
    raw_dir = cache_dir / "raw"
    raw_dir.mkdir(parents=True)
    # 預先植入殘留 .tmp 檔與損毀的快取檔
    (raw_dir / ".300_PA01.tmp.99999.mp4").write_bytes(b"stale tmp")
    (raw_dir / "300_PA01.mp4").write_bytes(b"corrupt cache")

    clip = _make_clip_record("300_PA01", "game1", ["mp4_segments/PA03a.mp4"], pa_index=1)
    cached_path, hit = fetch_clip_to_cache(clip, backend, cache_dir)
    assert hit is False
    assert not (raw_dir / ".300_PA01.tmp.99999.mp4").exists()
    fp = probe_media(cached_path)
    assert fp.has_video and fp.duration_s > 5.0

    # 第二次抓取必須命中完好快取
    cached_path2, hit2 = fetch_clip_to_cache(clip, backend, cache_dir)
    assert hit2 is True
    assert cached_path2 == cached_path


def test_read_mp4_duration_fast_matches_ffprobe(media_fixtures: dict[str, Path]) -> None:
    target = media_fixtures["pa3a"]
    fast_dur = read_mp4_duration_fast(target)
    fp = probe_media(target)
    assert fast_dur is not None
    assert abs(fast_dur - fp.duration_s) < 0.05

