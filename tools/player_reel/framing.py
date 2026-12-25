"""投打捕主審智慧構圖定位模組 (tools/player_reel/framing.py)。

使用離線 OpenCV + NumPy 時間軸動態能量與棒球本壘後方機位幾何約束，
自動定位每支切片中投手、打者、捕手與主審的水平包絡區間 `[x_min, x_max]`，
供 `9:16` 直式構圖（`zoom_1_1` / `zoom_4_5` / `fill`）自動將四人置中並視需要放寬視窗。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from tools.player_reel.models import VerticalFitMode


@dataclass(frozen=True)
class FramingResult:
    """單一切片水平構圖定位結果。"""

    center_x: float = 0.5
    x_min: float = 0.0
    x_max: float = 1.0
    span_w: float = 0.0
    home_plate_x: float = 0.5
    pitcher_x: float = 0.5
    confidence: float = 0.0
    method: str = "fallback_center"


def detect_baseball_framing(
    video_path: Path | str,
    *,
    sample_frames: int = 14,
) -> FramingResult:
    """偵測投球／打擊切片中投手、打者、捕手與主審的水平重心與包絡跨度。

    - 若環境未安裝 `cv2` / `numpy` 或讀檔失敗，優雅回退至中央 `0.5`。
    - 若來源已是直式或方形，直接回傳 `center_x=0.5`。
    - 若為純色合成或靜止畫面（動態能量極低），回傳 `method="static_center"`。
    """
    try:
        import cv2  # type: ignore[import-not-found]
        import numpy as np
    except Exception:
        return FramingResult(method="fallback_no_cv2")

    path = Path(video_path)
    if not path.is_file():
        return FramingResult(method="fallback_missing_file")

    cap = cv2.VideoCapture(str(path))
    try:
        if not cap.isOpened():
            return FramingResult(method="fallback_open_failed")
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        src_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        src_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        if src_w <= 0 or src_h <= 0:
            return FramingResult(method="fallback_invalid_dims")
        if src_w <= src_h:
            return FramingResult(center_x=0.5, method="portrait_source")
        if total_frames <= 1:
            return FramingResult(center_x=0.5, method="fallback_too_short")

        target_w, target_h = 320, 180
        frames = []
        # 於 8%..85% 區間均勻抽樣，避開片尾退場畫面干擾
        n_samples = max(4, int(sample_frames))
        for frac in np.linspace(0.08, 0.85, n_samples):
            cap.set(cv2.CAP_PROP_POS_FRAMES, int(total_frames * float(frac)))
            ok, fr = cap.read()
            if ok and fr is not None:
                frames.append(cv2.resize(fr, (target_w, target_h)))
    finally:
        cap.release()

    if len(frames) < 3:
        return FramingResult(center_x=0.5, method="fallback_insufficient_frames")

    arr = np.stack(frames, axis=0).astype(np.float32)
    med = np.median(arr, axis=0)
    # 靜態計分板與商標在時間軸差值近 0，可自動抑制
    diff = np.mean(np.abs(arr - med), axis=(0, 3))

    field = diff[int(target_h * 0.30) : int(target_h * 0.96), :]
    p98 = float(np.percentile(field, 98))
    if p98 < 3.0:
        return FramingResult(center_x=0.5, confidence=0.0, method="static_center")

    thr = max(5.0, float(np.percentile(field, 82)))
    xs = np.linspace(0.0, 1.0, target_w)

    # 1. 本壘前景群組（打者＋捕手＋主審）：y ∈ [0.50, 0.96]
    ly0, ly1 = int(target_h * 0.50), int(target_h * 0.96)
    low_motion = np.maximum(0.0, diff[ly0:ly1, :] - thr)
    low_col = low_motion.sum(axis=0)
    k_hp = np.ones(71, dtype=np.float32) / 71.0
    smooth_hp = np.convolve(low_col, k_hp, mode="same")
    hp_x = float(np.argmax(smooth_hp)) / target_w

    hp_win = np.abs(xs - hp_x) <= 0.22
    hp_col_local = low_col * hp_win
    if float(hp_col_local.sum()) > 0.0:
        cdf = np.cumsum(hp_col_local) / float(hp_col_local.sum())
        hp_left = float(xs[min(target_w - 1, int(np.searchsorted(cdf, 0.08)))])
        hp_right = float(xs[min(target_w - 1, int(np.searchsorted(cdf, 0.92)))])
        hp_left = max(0.0, hp_left - 0.04)
        hp_right = min(1.0, hp_right + 0.04)
    else:
        hp_left = max(0.0, hp_x - 0.14)
        hp_right = min(1.0, hp_x + 0.14)

    # 2. 投手丘偵測（投手）：y ∈ [0.33, 0.56]
    py0, py1 = int(target_h * 0.33), int(target_h * 0.56)
    pit_band = diff[py0:py1, :]
    pit_thr = max(4.0, float(np.percentile(pit_band, 85)))
    pit_motion = np.maximum(0.0, pit_band - pit_thr)
    pit_col = pit_motion.sum(axis=0)
    k_pit = np.ones(21, dtype=np.float32) / 21.0
    smooth_pit = np.convolve(pit_col, k_pit, mode="same")

    pit_mask = (xs >= 0.22) & (xs <= 0.78)
    if hp_x > 0.58:
        pit_mask &= (xs <= hp_x - 0.13) & (xs >= hp_x - 0.45)
    elif hp_x < 0.42:
        pit_mask &= (xs >= hp_x + 0.13) & (xs <= hp_x + 0.45)
    else:
        pit_mask &= np.abs(xs - 0.50) <= 0.22

    center_prior = np.exp(-0.5 * ((xs - 0.50) / 0.15) ** 2)
    pit_score = smooth_pit * pit_mask * (0.35 + 0.65 * center_prior)
    if float(pit_score.max()) > 0.0:
        pit_x = float(np.argmax(pit_score)) / target_w
    else:
        pit_x = 0.50

    # 3. 四人聯集包絡區間
    x_min = max(0.0, min(hp_left, pit_x - 0.06))
    x_max = min(1.0, max(hp_right, pit_x + 0.06))
    center_x = (x_min + x_max) / 2.0
    span_w = max(0.0, x_max - x_min)
    confidence = min(1.0, p98 / 25.0)

    return FramingResult(
        center_x=float(center_x),
        x_min=float(x_min),
        x_max=float(x_max),
        span_w=float(span_w),
        home_plate_x=float(hp_x),
        pitcher_x=float(pit_x),
        confidence=float(confidence),
        method="motion_battery_cluster",
    )


def compute_adaptive_fg_height(
    vertical_fit: VerticalFitMode,
    *,
    src_width: int,
    src_height: int,
    span_w: float,
) -> Optional[int]:
    """當四人水平跨度大於預設裁切視窗寬度時，自動放寬前景高度以保留完整投打捕主審。"""
    if vertical_fit == "zoom_1_1":
        base_h = 1080
    elif vertical_fit == "zoom_4_5":
        base_h = 1350
    else:
        return None

    if src_width <= 0 or src_height <= 0 or src_width <= src_height or span_w <= 0.0:
        return base_h

    src_aspect = src_width / src_height
    base_w_ratio = (1080.0 / base_h) / src_aspect
    if span_w > base_w_ratio:
        target_h = int(1080.0 / (span_w * src_aspect))
        target_h = max(608, min(base_h, target_h))
        return target_h & ~1
    return base_h
