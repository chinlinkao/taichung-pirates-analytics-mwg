"""Phase 5（v3.1）跨場個人精華與影音雙索引核心資料契約 (tools/player_reel/models.py)。

設計原則：
- 以 Pydantic v2 鎖定不可變 `clip_id` 規則、4 種切片型態 `SegmentRef` 與 `ReelRecipe` v1.1（向下相容 v1.0）。
- 嚴格排除教練拋打（含 `coach_pitch_888` 與所有含「教練拋打」之紀錄）。
"""

from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

COACH_PITCH_UID = "coach_pitch_888"

DEFENSE_POS_CODES: dict[str, str] = {
    "投": "F1",
    "捕": "F2",
    "一": "F3",
    "二": "F4",
    "三": "F5",
    "游": "F6",
    "左": "F7",
    "中": "F8",
    "右": "F9",
}
_VALID_F_CODES = frozenset(DEFENSE_POS_CODES.values())

SegmentKind = Literal["single_file", "split_subparts", "multi_pa_slice", "whole_game_slice", "raw_video_slice"]
ClipRole = Literal["batting", "pitching", "defense", "baserunning"]
TimingConfidence = Literal["exact", "estimated"]
ReelMode = Literal["fast", "showcase"]
ReelAspect = Literal["16:9", "9:16"]
VerticalFitMode = Literal["zoom_1_1", "zoom_4_5", "fill", "blur"]
DEFAULT_VERTICAL_FIT: VerticalFitMode = "zoom_1_1"
ReelScope = Literal["player", "mixed"]
HwAccelMode = Literal["none", "auto", "nvenc", "videotoolbox"]


def is_coach_pitch_player(player_uid: str, masked_name: str = "") -> bool:
    """判斷是否為教練拋打佔位紀錄（必須從名冊與索引中排除）。"""
    uid = (player_uid or "").strip()
    name = (masked_name or "").strip()
    if uid == COACH_PITCH_UID:
        return True
    if "教練拋打" in uid or "教練拋打" in name:
        return True
    return False


def normalize_defense_pos_code(pos_or_code: Optional[str]) -> Optional[str]:
    """將中文守位（如「游」）或既有 F1–F9 代碼正規化為大寫純 ASCII 代碼。"""
    if pos_or_code is None:
        return None
    raw = str(pos_or_code).strip()
    if not raw:
        return None
    if raw in DEFENSE_POS_CODES:
        return DEFENSE_POS_CODES[raw]
    upper = raw.upper()
    if upper in _VALID_F_CODES:
        return upper
    raise ValueError(f"不合法的守位代碼：{pos_or_code!r}")


def make_clip_id(
    match_id: int | str,
    *,
    pa_index: Optional[int] = None,
    role: ClipRole = "batting",
    batter_seq: int = 1,
    pos_code: Optional[str] = None,
    inning: Optional[int] = None,
    half_side: Optional[str] = None,
    event_index: Optional[int] = None,
) -> str:
    """產生確定性、不可變之跨模組唯一 `clip_id`。

    契約規則：
    - 標準打擊 PA：`{match_id}_PA{pa_index:02d}`
    - 同 PA 換代打例外（`batter_seq >= 2`）：`{match_id}_PA{pa_index:02d}_B{batter_seq}`
    - 同 PA 附掛投球：`{match_id}_PA{pa_index:02d}_pitching`
    - 同 PA 附掛守備（無守位向下相容）：`{match_id}_PA{pa_index:02d}_defense`
    - 同 PA 附掛守備（帶純 ASCII 守位代碼防碰撞）：`{match_id}_PA{pa_index:02d}_defense_F{1..9}`
    - 非 PA 事件：`{match_id}_EV{inning}{T|B}_{event_index:02d}_{role}`（守備帶守位則附 `_{F1..F9}`）
    """
    mid = str(match_id).strip()
    if not mid:
        raise ValueError("match_id 不得為空")

    norm_pos = normalize_defense_pos_code(pos_code) if role == "defense" else None

    if pa_index is not None:
        if pa_index < 0:
            raise ValueError(f"pa_index 不得為負數：{pa_index}")
        base = f"{mid}_PA{int(pa_index):02d}"
        if batter_seq >= 2:
            base = f"{base}_B{int(batter_seq)}"
        if role != "batting":
            base = f"{base}_{role}"
            if role == "defense" and norm_pos:
                base = f"{base}_{norm_pos}"
        return base

    if inning is None or half_side is None or event_index is None:
        raise ValueError("非 PA 事件必須同時提供 inning、half_side 與 event_index")
    side_norm = str(half_side).strip().upper()
    if side_norm in ("TOP", "T", "上"):
        side_code = "T"
    elif side_norm in ("BOT", "B", "下"):
        side_code = "B"
    else:
        raise ValueError(f"無效的 half_side：{half_side!r}")
    base = f"{mid}_EV{int(inning)}{side_code}_{int(event_index):02d}_{role}"
    if role == "defense" and norm_pos:
        base = f"{base}_{norm_pos}"
    return base


class SegmentRef(BaseModel):
    """私有切片實體定位資訊（僅存於 .gitignore 的 private_clip_catalog.json）。"""

    model_config = ConfigDict(extra="ignore")

    kind: SegmentKind
    folder_name: str
    rel_paths: list[str] = Field(min_length=1)
    slice_start_s: Optional[float] = None
    slice_end_s: Optional[float] = None
    file_size_bytes: Optional[int] = None


class MediaSpec(BaseModel):
    """目標轉碼標準規格。"""

    model_config = ConfigDict(extra="ignore")

    width: int = 1920
    height: int = 1080
    fps: int = 30
    video_track_timescale: int = 30000
    vcodec: str = "libx264"
    preset: str = "fast"
    crf: int = 20
    pix_fmt: str = "yuv420p"
    color_space: str = "bt709"
    acodec: str = "aac"
    audio_bitrate: str = "192k"
    sample_rate: int = 48000
    channels: int = 2


class ProbeFingerprint(BaseModel):
    """FFprobe 強化媒體指紋，供 Fast 無損拼接相容性與 A/V 同步驗證。"""

    model_config = ConfigDict(extra="ignore")

    path: str = ""
    file_size_bytes: int = 0
    has_video: bool = False
    vcodec: str = ""
    profile: str = ""
    codec_tag_string: str = ""
    width: int = 0
    height: int = 0
    sar: str = "1:1"
    pix_fmt: str = ""
    color_transfer: str = ""
    color_space: str = ""
    is_hdr: bool = False
    avg_frame_rate: str = "0/1"
    r_frame_rate: str = "0/1"
    fps: float = 0.0
    is_vfr: bool = False
    video_time_base: str = ""
    start_time: float = 0.0
    video_duration_s: float = 0.0
    has_audio: bool = False
    acodec: str = ""
    sample_rate: int = 0
    channels: int = 0
    audio_duration_s: float = 0.0
    duration_s: float = 0.0


class ClipRecord(BaseModel):
    """私有切片總表單筆紀錄（對應 data/private_clip_catalog.json）。"""

    model_config = ConfigDict(extra="ignore")

    clip_id: str
    player_uid: str
    masked_name: str
    match_id: int
    date: str
    season: int
    tournament: str = ""
    team_name: str = ""
    opponent: str = ""
    pa_id: str = ""
    pa_index: Optional[int] = None
    inning: str = ""
    role: ClipRole = "batting"
    position: Optional[str] = None
    event_type: str = "OUT"
    rbi: int = 0
    tags: list[str] = Field(default_factory=list)
    desc: str = ""
    highlight_yt_id: Optional[str] = None
    highlight_start_s: Optional[float] = None
    highlight_duration_s: Optional[float] = None
    raw_yt_id: Optional[str] = None
    raw_start_s: Optional[float] = None
    raw_end_s: Optional[float] = None
    timing_confidence: TimingConfidence = "exact"
    segment: Optional[SegmentRef] = None

    def effective_duration_s(self) -> float:
        """回傳最可靠之切片秒數估計。"""
        if self.highlight_duration_s is not None and self.highlight_duration_s > 0:
            return float(self.highlight_duration_s)
        if (
            self.segment is not None
            and self.segment.slice_start_s is not None
            and self.segment.slice_end_s is not None
            and self.segment.slice_end_s > self.segment.slice_start_s
        ):
            return float(self.segment.slice_end_s - self.segment.slice_start_s)
        if (
            self.raw_start_s is not None
            and self.raw_end_s is not None
            and self.raw_end_s > self.raw_start_s
        ):
            return float(self.raw_end_s - self.raw_start_s)
        return 0.0


class ClipTrimSpec(BaseModel):
    """單一片段之起訖秒數微調規格（負 start＝提早開始，正 end＝延後結束）。"""

    model_config = ConfigDict(extra="ignore")

    start_delta_s: float = Field(default=0.0, ge=-30.0, le=30.0)
    end_delta_s: float = Field(default=0.0, ge=-30.0, le=30.0)

    def is_nonzero(self) -> bool:
        """判斷是否包含實質微調偏移量。"""
        return abs(self.start_delta_s) > 1e-6 or abs(self.end_delta_s) > 1e-6


class ReelRecipe(BaseModel):
    """精華挑片配方檔契約 v1.1（向下相容 v1.0 與 player_id 別名）。"""

    model_config = ConfigDict(extra="ignore")

    schema_version: str = "1.1"
    created_at: str = ""
    scope: ReelScope = "player"
    player_uid: Optional[str] = None
    title: str = "台中小海盜 個人精華"
    subtitle: str = "台中小海盜"
    mode: ReelMode = "showcase"
    aspect: ReelAspect = "16:9"
    vertical_fit: VerticalFitMode = DEFAULT_VERTICAL_FIT
    fps: int = 30
    loudnorm: bool = True
    include_intro: bool = True
    include_outro: bool = True
    overlay: bool = True
    clip_ids: list[str] = Field(default_factory=list)
    clip_trims: dict[str, ClipTrimSpec] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _normalize_legacy_fields(cls, raw: Any) -> Any:
        if not isinstance(raw, dict):
            return raw
        data = dict(raw)
        # 相容 v1.0 player_id 別名
        if "player_uid" not in data and "player_id" in data:
            data["player_uid"] = data.pop("player_id")
        elif "player_id" in data:
            data.pop("player_id", None)
        # 相容 v1.0 overlay 字串（如 "lower_third"）
        if isinstance(data.get("overlay"), str):
            data["overlay"] = data["overlay"].strip().lower() not in ("", "none", "false", "0")
        # 自動推導 scope
        if not data.get("scope"):
            data["scope"] = "player" if data.get("player_uid") else "mixed"
        if data.get("fps") is None:
            data["fps"] = 30
        if not data.get("vertical_fit"):
            data["vertical_fit"] = DEFAULT_VERTICAL_FIT
        return data

    @model_validator(mode="after")
    def _validate_scope(self) -> "ReelRecipe":
        if self.scope == "player" and not (self.player_uid or "").strip():
            raise ValueError("scope='player' 時必須提供非空的 player_uid")
        if self.scope == "mixed":
            self.player_uid = None
        if self.fps not in (24, 25, 30, 50, 60):
            raise ValueError(f"不支援的 fps：{self.fps}")
        cleaned_trims: dict[str, ClipTrimSpec] = {}
        for raw_cid, spec in self.clip_trims.items():
            cid = str(raw_cid or "").strip()
            if not cid or not spec.is_nonzero():
                continue
            sd = 0.0 if spec.start_delta_s == 0 else float(spec.start_delta_s)
            ed = 0.0 if spec.end_delta_s == 0 else float(spec.end_delta_s)
            cleaned_trims[cid] = ClipTrimSpec(start_delta_s=sd, end_delta_s=ed)
        self.clip_trims = cleaned_trims
        return self


class SkippedClip(BaseModel):
    """建置過程跳過或遺失之切片紀錄。"""

    clip_id: str
    reason: str
    stage: str = "fetch"


class ChapterEntry(BaseModel):
    """單條 YouTube 章節紀錄。"""

    start_s: float
    timestamp: str
    label: str


class PlacedClipReport(BaseModel):
    """成片內各段精準起訖秒數紀錄。"""

    clip_id: str
    player_uid: str
    date: str
    opponent: str
    event_type: str
    output_start_s: float
    output_end_s: float
    duration_s: float
    cache_hit: bool = False
    reencoded: bool = False
    crop_center_x: Optional[float] = None


class BuildReport(BaseModel):
    """精華影片建置完整報告（對應 <output>.report.json）。"""

    schema_version: str = "1.0"
    run_id: str
    created_at: str
    scope: ReelScope
    player_uid: Optional[str] = None
    display_name_mode: str = "masked"
    mode: ReelMode
    aspect: ReelAspect
    vertical_fit: Optional[VerticalFitMode] = None
    fps: int
    encoder: str = "libx264"
    loudnorm: bool
    output_path: str
    chapters_path: str
    requested_clips: int
    included_clips: int
    skipped_clips: list[SkippedClip] = Field(default_factory=list)
    cache_hits: int = 0
    cache_hit_rate: float = 0.0
    total_encode_s: float = 0.0
    expected_duration_s: float = 0.0
    output_duration_s: float = 0.0
    duration_error_s: float = 0.0
    has_faststart: bool = False
    chapters_valid_for_youtube: bool = False
    chapter_warnings: list[str] = Field(default_factory=list)
    trim_warnings: list[str] = Field(default_factory=list)
    placed_clips: list[PlacedClipReport] = Field(default_factory=list)
