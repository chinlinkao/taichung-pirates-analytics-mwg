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
from tools.player_reel.framing import compute_adaptive_fg_height, detect_baseball_framing
from tools.player_reel.graphics import render_lower_third
from tools.player_reel.models import ClipRecord, ProbeFingerprint, ReelRecipe, SegmentRef
from tools.player_reel.probe import has_faststart, probe_media, read_mp4_duration_fast
from tools.player_reel.storage import LocalMountBackend, fetch_clip_to_cache, frame_accurate_cut
from tools.player_reel.transcoder import _build_video_filter, measure_loudness, mix_bgm, normalize_clip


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

    # 3. Showcase 9:16 直式模式（預設 zoom_1_1、zoom_4_5 與 fill）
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
    rep_v_json = json.loads(out_v.with_suffix(".report.json").read_text(encoding="utf-8"))
    assert rep_v_json["aspect"] == "9:16"
    assert rep_v_json["vertical_fit"] == "zoom_1_1"
    assert rep_v_json["placed_clips"][0]["crop_center_x"] is not None

    for vfit in ("zoom_4_5", "fill"):
        out_vf = tmp_path / f"out_showcase_916_{vfit}.mp4"
        rep_vf = assemble_reel(
            clips[:1],
            backend=backend,
            output_path=out_vf,
            cache_dir=cache_dir,
            mode="showcase",
            aspect="9:16",
            vertical_fit=vfit,
            fps=30,
            loudnorm=False,
        )
        fp_vf = probe_media(out_vf)
        assert fp_vf.width == 1080 and fp_vf.height == 1920
        assert has_faststart(out_vf)
        assert rep_vf.duration_error_s < 0.5
        rep_vf_json = json.loads(out_vf.with_suffix(".report.json").read_text(encoding="utf-8"))
        assert rep_vf_json["vertical_fit"] == vfit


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


def test_vertical_fit_recipe_and_video_filter() -> None:
    # 舊配方無 vertical_fit 必須預設補齊 zoom_1_1
    legacy = ReelRecipe.model_validate({"scope": "player", "player_uid": "高〇展_2015-10", "clip_ids": ["1_PA01"]})
    assert legacy.vertical_fit == "zoom_1_1"
    for mode in ("zoom_1_1", "zoom_4_5", "fill", "blur"):
        r = ReelRecipe.model_validate({
            "scope": "player",
            "player_uid": "高〇展_2015-10",
            "aspect": "9:16",
            "vertical_fit": mode,
            "clip_ids": ["1_PA01"],
        })
        assert r.vertical_fit == mode

    fp = ProbeFingerprint(has_video=True, width=1280, height=720, video_duration_s=10.0, duration_s=10.0)
    f_1_1 = _build_video_filter(fp=fp, target_aspect="9:16", target_fps=30, use_tonemap=False, has_overlay=False, fade_s=0.0, vertical_fit="zoom_1_1")
    f_4_5 = _build_video_filter(fp=fp, target_aspect="9:16", target_fps=30, use_tonemap=False, has_overlay=False, fade_s=0.0, vertical_fit="zoom_4_5")
    f_fill = _build_video_filter(fp=fp, target_aspect="9:16", target_fps=30, use_tonemap=False, has_overlay=False, fade_s=0.0, vertical_fit="fill")
    f_blur = _build_video_filter(fp=fp, target_aspect="9:16", target_fps=30, use_tonemap=False, has_overlay=False, fade_s=0.0, vertical_fit="blur")

    assert "scale=1080:1080:force_original_aspect_ratio=increase" in f_1_1
    assert "crop=1080:1080" in f_1_1
    assert "scale=1080:1350:force_original_aspect_ratio=increase" in f_4_5
    assert "crop=1080:1350" in f_4_5
    assert "boxblur" not in f_fill
    assert "scale=1080:1920:force_original_aspect_ratio=increase" in f_fill
    assert "scale=1080:1920:force_original_aspect_ratio=decrease" in f_blur


def test_render_lower_third_9_16_no_right_overflow(tmp_path: Path) -> None:
    from PIL import Image

    clip = ClipRecord(
        clip_id="139_PA31_pitching",
        player_uid="高〇展_2015-10",
        masked_name="高〇展",
        match_id=139,
        date="2026-05-02",
        season=2026,
        tournament="就是棒春季聯賽（臺中U12）小聯盟",
        opponent="台中戰狼超級無敵棒球代表隊",
        pa_id="PA_31",
        pa_index=31,
        inning="3下",
        role="pitching",
        event_type="K_PITCH",
        desc="邱〇誠沒有出棒，遭到投手三振出局結束本半局",
    )
    out_png = tmp_path / "ov_916.png"
    render_lower_third(out_png, clip=clip, display_name="高〇展", aspect="9:16")

    img = Image.open(out_png).convert("RGBA")
    assert img.size == (1080, 1920)
    # 卡片右緣為 card_x1 = 1026，外部區域 x >= 1028 必須完全透明（alpha == 0）
    pixels = img.load()
    for y in range(1920):
        for x in range(1028, 1080):
            assert pixels[x, y][3] == 0, f"偵測到 9:16 Lower-Third 文字右側溢位：({x}, {y}) alpha={pixels[x, y][3]}"


def test_smart_baseball_framing_and_adaptive_height(media_fixtures: dict[str, Path], tmp_path: Path) -> None:
    # 1. 純色靜態夾具應回退至 0.5 / static_center
    res_static = detect_baseball_framing(media_fixtures["pa3a"])
    assert res_static.center_x == pytest.approx(0.5, abs=0.01)
    assert res_static.method == "static_center"

    # 2. 合成左側本壘＋中左投手、右側本壘＋中右投手影片（使用 cv2 直接畫出移動矩形，穩定且快速）
    import cv2
    import numpy as np

    left_vid = tmp_path / "sim_left.mp4"
    right_vid = tmp_path / "sim_right.mp4"

    def _write_sim_clip(out_path: Path, hp_x0: int, pit_x0: int) -> None:
        fourcc = cv2.VideoWriter_fourcc(*"mp4v")
        writer = cv2.VideoWriter(str(out_path), fourcc, 15.0, (640, 360))
        assert writer.isOpened()
        for i in range(30):
            frame = np.full((360, 640, 3), (34, 100, 34), dtype=np.uint8)
            # 模擬本壘群組移動（y=200..330）
            hx = hp_x0 + (i * 8) % 60
            cv2.rectangle(frame, (hx, 200), (hx + 50, 330), (245, 245, 245), -1)
            # 模擬投手丘移動（y=130..190）
            px = pit_x0 + (i * 4) % 30
            cv2.rectangle(frame, (px, 130), (px + 30, 190), (0, 230, 255), -1)
            writer.write(frame)
        writer.release()

    _write_sim_clip(left_vid, hp_x0=60, pit_x0=260)
    _write_sim_clip(right_vid, hp_x0=470, pit_x0=330)
    res_left = detect_baseball_framing(left_vid)
    res_right = detect_baseball_framing(right_vid)
    assert res_left.method == "motion_battery_cluster"
    assert res_left.center_x < 0.40, f"偏左夾具偵測錯誤：{res_left}"
    assert res_right.method == "motion_battery_cluster"
    assert res_right.center_x > 0.60, f"偏右夾具偵測錯誤：{res_right}"

    # 3. 自適應前景高度（一般維持基準值；超寬跨度自動降為偶數保護高度且 >= 608）
    assert compute_adaptive_fg_height("zoom_1_1", src_width=1280, src_height=720, span_w=0.45) == 1080
    assert compute_adaptive_fg_height("zoom_4_5", src_width=1280, src_height=720, span_w=0.40) == 1350
    wide_h = compute_adaptive_fg_height("zoom_4_5", src_width=1280, src_height=720, span_w=0.65)
    assert wide_h is not None and 608 <= wide_h < 1350 and wide_h % 2 == 0
    assert compute_adaptive_fg_height("fill", src_width=1280, src_height=720, span_w=0.65) is None
    assert compute_adaptive_fg_height("blur", src_width=1280, src_height=720, span_w=0.65) is None

    # 4. 濾鏡包含智慧水平裁切與自訂前景高度
    fp = ProbeFingerprint(has_video=True, width=1280, height=720, video_duration_s=10.0, duration_s=10.0)
    f_smart = _build_video_filter(
        fp=fp,
        target_aspect="9:16",
        target_fps=30,
        use_tonemap=False,
        has_overlay=False,
        fade_s=0.0,
        vertical_fit="zoom_4_5",
        crop_center_x=0.26,
        fg_height=1168,
    )
    assert "x='clip(iw*0.2600-ow/2,0,iw-ow)'" in f_smart
    assert "scale=1080:1168" in f_smart
    assert "crop=1080:1168" in f_smart


def test_fetch_clip_invalidates_stale_segment_and_raw_cache(
    media_fixtures: dict[str, Path], tmp_path: Path
) -> None:
    import os
    import shutil
    import time

    from tools.player_reel.storage import ClipStorageBackend

    old_fixture = media_fixtures["pa3a"]
    new_fixture = media_fixtures["multipa"]
    old_size = old_fixture.stat().st_size
    new_size = new_fixture.stat().st_size
    assert old_size != new_size, "測試夾具大小必須不同以驗證快取失效"

    # 場景 A：LocalMountBackend 來源檔被覆蓋（即使 file_size_bytes 為 None）
    drive_root = tmp_path / "drive"
    rel_path = "mp4_segments/part01_PA01.mp4"
    src_file = drive_root / "game_a" / rel_path
    src_file.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(old_fixture, src_file)

    cache_a = tmp_path / "cache_a"
    backend_a = LocalMountBackend(drive_root)
    clip_a = _make_clip_record("200_PA01", "game_a", [rel_path], kind="single_file")

    p1, hit1 = fetch_clip_to_cache(clip_a, backend_a, cache_a)
    assert hit1 is False
    assert p1.stat().st_size == old_size

    p2, hit2 = fetch_clip_to_cache(clip_a, backend_a, cache_a)
    assert hit2 is True
    assert p2.stat().st_size == old_size

    prev_raw_mtime_ns = p2.stat().st_mtime_ns
    # 覆蓋來源檔並推進 mtime，模擬 Google Drive 上已重切更新
    shutil.copyfile(new_fixture, src_file)
    future_ts = time.time() + 10.0
    os.utime(src_file, (future_ts, future_ts))

    p3, hit3 = fetch_clip_to_cache(clip_a, backend_a, cache_a)
    assert hit3 is False
    assert p3.stat().st_size == new_size
    assert p3.stat().st_mtime_ns != prev_raw_mtime_ns
    seg_cache_a = cache_a / "segments" / "game_a" / "part01_PA01.mp4"
    assert seg_cache_a.stat().st_size == new_size

    # 場景 B：無 source_stat 的遠端後端，靠 catalog 的 file_size_bytes 觸發失效
    class _RemoteLikeBackend(ClipStorageBackend):
        name = "remote_stub"

        def __init__(self, current_file: Path) -> None:
            self.current_file = current_file

        def exists(self, folder_name: str, rel_path: str) -> bool:
            return self.current_file.is_file()

        def fetch_file(self, folder_name: str, rel_path: str, dest: Path) -> Path:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(self.current_file, dest)
            return dest

    cache_b = tmp_path / "cache_b"
    backend_b = _RemoteLikeBackend(old_fixture)
    clip_b = ClipRecord(
        clip_id="201_PA01",
        player_uid="蔡〇宇_2015-11",
        masked_name="蔡〇宇",
        match_id=201,
        date="2026-04-12",
        season=2026,
        tournament="測試盃",
        opponent="測試隊",
        pa_id="PA_01",
        pa_index=1,
        inning="1上",
        role="batting",
        event_type="HR",
        rbi=1,
        desc="HR 測試打席",
        segment=SegmentRef(
            kind="single_file",
            folder_name="game_b",
            rel_paths=[rel_path],
            file_size_bytes=old_size,
        ),
    )

    pb1, hit_b1 = fetch_clip_to_cache(clip_b, backend_b, cache_b)
    assert hit_b1 is False
    assert pb1.stat().st_size == old_size

    pb2, hit_b2 = fetch_clip_to_cache(clip_b, backend_b, cache_b)
    assert hit_b2 is True
    assert pb2.stat().st_size == old_size

    # 遠端檔案已更新且 catalog 記錄新大小
    backend_b.current_file = new_fixture
    assert clip_b.segment is not None
    clip_b.segment.file_size_bytes = new_size

    pb3, hit_b3 = fetch_clip_to_cache(clip_b, backend_b, cache_b)
    assert hit_b3 is False
    assert pb3.stat().st_size == new_size
    seg_cache_b = cache_b / "segments" / "game_b" / "part01_PA01.mp4"
    assert seg_cache_b.stat().st_size == new_size


def test_reel_recipe_clip_trims_validation() -> None:
    """驗證 ReelRecipe.clip_trims 解析、歸零過濾、範圍檢查與向下相容。"""
    from pydantic import ValidationError

    from tools.player_reel.models import ClipTrimSpec

    # 無 clip_trims 向下相容
    legacy = ReelRecipe.model_validate(
        {"player_uid": "蔡〇宇_2015-11", "clip_ids": ["100_PA01"]}
    )
    assert legacy.clip_trims == {}

    # 過濾空白 key 與雙 0 項目，正規化 -0.0
    parsed = ReelRecipe.model_validate(
        {
            "player_uid": "蔡〇宇_2015-11",
            "clip_ids": ["100_PA01", "100_PA02"],
            "clip_trims": {
                "100_PA01": {"start_delta_s": -2.5, "end_delta_s": 0.0},
                "100_PA02": {"start_delta_s": 0.0, "end_delta_s": -0.0},
                "   ": {"start_delta_s": 1.0, "end_delta_s": 1.0},
            },
        }
    )
    assert list(parsed.clip_trims.keys()) == ["100_PA01"]
    assert parsed.clip_trims["100_PA01"] == ClipTrimSpec(
        start_delta_s=-2.5, end_delta_s=0.0
    )

    # 超出 [-30, 30] 範圍應拒絕
    with pytest.raises(ValidationError):
        ReelRecipe.model_validate(
            {
                "player_uid": "蔡〇宇_2015-11",
                "clip_ids": ["100_PA01"],
                "clip_trims": {
                    "100_PA01": {"start_delta_s": -31.0, "end_delta_s": 0.0}
                },
            }
        )


def test_clip_trims_single_file_and_multi_pa_e2e(
    media_fixtures: dict[str, Path],
    tmp_path: Path,
) -> None:
    """驗證 single_file 內縮不覆寫原快取、single_file 外擴警告、以及 multi_pa_slice 外擴精準裁切。"""
    from tools.player_reel.models import ClipTrimSpec

    backend = LocalMountBackend(media_fixtures["root"])
    cache_dir = tmp_path / "cache_trim"

    # 1. single_file（12s）先建立未微調快取
    single_clip = _make_clip_record(
        "100_PA01",
        "game1",
        ["mp4_segments/clip_normal_1080p60.mp4"],
        kind="single_file",
        pa_index=1,
    )
    base_path, hit_base = fetch_clip_to_cache(single_clip, backend, cache_dir)
    assert hit_base is False
    base_size_before = base_path.stat().st_size
    base_dur_before = probe_media(base_path).duration_s
    assert abs(base_dur_before - 12.0) < 0.3

    # 2. single_file 往內縮短：start=+2, end=-3 -> 約 7.0s，且未覆寫原快取
    out_shrink = tmp_path / "single_shrink.mp4"
    rep_shrink = assemble_reel(
        [single_clip],
        backend=backend,
        output_path=out_shrink,
        cache_dir=cache_dir,
        mode="fast",
        aspect="16:9",
        clip_trims={"100_PA01": ClipTrimSpec(start_delta_s=2.0, end_delta_s=-3.0)},
    )
    assert rep_shrink.trim_warnings == []
    assert abs(rep_shrink.output_duration_s - 7.0) < 0.4
    assert base_path.stat().st_size == base_size_before

    # 3. single_file 往外擴展：start=-4, end=+2 -> 維持原長並產生 trim_warnings
    out_expand_warn = tmp_path / "single_expand_warn.mp4"
    rep_expand_warn = assemble_reel(
        [single_clip],
        backend=backend,
        output_path=out_expand_warn,
        cache_dir=cache_dir,
        mode="fast",
        aspect="16:9",
        clip_trims={"100_PA01": ClipTrimSpec(start_delta_s=-4.0, end_delta_s=2.0)},
    )
    assert abs(rep_expand_warn.output_duration_s - 12.0) < 0.4
    assert len(rep_expand_warn.trim_warnings) == 2
    assert any("起點微調" in w for w in rep_expand_warn.trim_warnings)
    assert any("終點微調" in w for w in rep_expand_warn.trim_warnings)

    # 4. multi_pa_slice（12s 原區間 [4, 8]）往外擴展 start=-2, end=+2 -> 精準切出 [2, 10] 約 8.0s
    multi_clip = _make_clip_record(
        "100_PA02",
        "game1",
        ["mp4_segments/clip_normal_1080p60.mp4"],
        kind="multi_pa_slice",
        slice_start=4.0,
        slice_end=8.0,
        pa_index=2,
    )
    out_multi = tmp_path / "multi_expand.mp4"
    rep_multi = assemble_reel(
        [multi_clip],
        backend=backend,
        output_path=out_multi,
        cache_dir=cache_dir,
        mode="fast",
        aspect="16:9",
        clip_trims={"100_PA02": ClipTrimSpec(start_delta_s=-2.0, end_delta_s=2.0)},
    )
    assert rep_multi.trim_warnings == []
    assert abs(rep_multi.output_duration_s - 8.0) < 0.4


def test_build_player_reel_cli_dry_run_with_clip_trims(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """驗證 build_player_reel.py --dry-run 可讀取 recipe.clip_trims 並顯示微調後秒數。"""
    from scripts.build_player_reel import main as cli_main

    catalog_path = tmp_path / "catalog.json"
    recipe_path = tmp_path / "recipe.json"
    roster_path = tmp_path / "roster.json"

    roster_path.write_text(
        json.dumps({"schema_version": "1.0", "players": []}, ensure_ascii=False),
        encoding="utf-8",
    )
    catalog_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "clips": {
                    "100_PA01": {
                        "clip_id": "100_PA01",
                        "player_uid": "蔡〇宇_2015-11",
                        "masked_name": "蔡〇宇",
                        "match_id": 100,
                        "date": "2026-04-12",
                        "season": 2026,
                        "tournament": "測試盃",
                        "opponent": "測試隊",
                        "pa_id": "PA_01",
                        "pa_index": 1,
                        "inning": "1上",
                        "role": "batting",
                        "event_type": "2B",
                        "highlight_duration_s": 12.0,
                        "segment": {
                            "kind": "multi_pa_slice",
                            "folder_name": "game1",
                            "rel_paths": ["full.mp4"],
                            "slice_start_s": 10.0,
                            "slice_end_s": 22.0,
                        },
                    }
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    recipe_path.write_text(
        json.dumps(
            {
                "schema_version": "1.1",
                "scope": "player",
                "player_uid": "蔡〇宇_2015-11",
                "title": "測試微調精華",
                "clip_ids": ["100_PA01"],
                "clip_trims": {
                    "100_PA01": {"start_delta_s": -2.0, "end_delta_s": 1.0}
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    rc = cli_main(
        [
            "--recipe",
            str(recipe_path),
            "--catalog",
            str(catalog_path),
            "--roster",
            str(roster_path),
            "--cache-dir",
            str(tmp_path / "cache"),
            "--dry-run",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "含微調：1 支" in out
    assert "15.0" in out
    assert "起-2s 終+1s" in out


