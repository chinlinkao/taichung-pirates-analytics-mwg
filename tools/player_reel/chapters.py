"""共用 YouTube 章節格式化、10 秒合併防呆與安全區塊替換模組 (tools/player_reel/chapters.py)。

同時支援個人精華輸出（`.chapters.txt`）與 Phase 2 YouTube 說明欄自動同步（`sync_yt_chapters.py`）。
"""

from __future__ import annotations

import hashlib
import re
from typing import Optional

from tools.player_reel.models import ChapterEntry

CHAPTER_BLOCK_START = "--- 打席章節 (Auto-Generated) ---"
CHAPTER_BLOCK_END = "--- END CHAPTERS ---"
MIN_CHAPTER_GAP_SEC = 10.0
MIN_YOUTUBE_CHAPTERS = 3
DEFAULT_MAX_CHARS = 4900

_MANUAL_ZERO_TS_RE = re.compile(r"(?m)^\s*(?:0:)?0?0:00(?:\s|[-–—:])")
_BLOCK_RE = re.compile(
    re.escape(CHAPTER_BLOCK_START) + r".*?" + re.escape(CHAPTER_BLOCK_END),
    re.DOTALL,
)


def sanitize_chapter_text(text: str) -> str:
    """清洗章節文字（將 `<` `>` 轉為全形，避免 YouTube API HTTP 400）。"""
    s = (text or "").replace("<", "＜").replace(">", "＞")
    s = re.sub(r"[\r\n\t]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def format_timestamp(seconds: float, use_hours: bool = False) -> str:
    """格式化時間戳；總片長達 1 小時以上時全段統一使用 `H:MM:SS`。"""
    total = max(0, int(round(seconds)))
    if use_hours:
        h, rem = divmod(total, 3600)
        m, s = divmod(rem, 60)
        return f"{h}:{m:02d}:{s:02d}"
    m, s = divmod(total, 60)
    return f"{m:02d}:{s:02d}"


def build_chapters(
    segments: list[tuple[float, str]],
    total_duration_s: float,
    *,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> tuple[list[ChapterEntry], str, bool, list[str]]:
    """依實測 `(start_s, label)` 清單建立合規 YouTube 章節。

    規則：
    1. 首章非 `00:00` 時自動補上 `00:00 開場`。
    2. 相鄰章節距離 `< 10s` 時合併標籤（` / ` 分隔）；第一章過短時併入第二章並保持 `00:00`。
    3. 末章距總片長 `< 10s` 時併入倒數第二章。
    4. 總章節數 `< 3` 時標記 `valid_for_youtube = False` 並附 warning。
    5. 總片長 `>= 3600s` 時全段統一輸出 `H:MM:SS`。
    6. 輸出總字數嚴控 `<= max_chars`（預設 4,900 字元）。
    """
    warnings: list[str] = []
    cleaned_total = max(0.0, float(total_duration_s))
    use_hours = cleaned_total >= 3600.0

    raw: list[tuple[float, str]] = []
    for st, lbl in segments:
        s_val = max(0.0, float(st))
        label_clean = sanitize_chapter_text(lbl)
        if not label_clean:
            label_clean = "精華"
        raw.append((s_val, label_clean))

    raw.sort(key=lambda item: item[0])

    if not raw:
        warnings.append("無任何可用章節項目")
        return [], "", False, warnings

    if raw[0][0] > 0.5:
        raw.insert(0, (0.0, "開場"))
    else:
        raw[0] = (0.0, raw[0][1])

    # 合併相同時間點或間隔 < 10s 之相鄰章節
    merged: list[list[object]] = []
    for st, lbl in raw:
        if not merged:
            merged.append([st, lbl])
            continue
        prev_st = float(merged[-1][0])  # type: ignore[arg-type]
        if st - prev_st < MIN_CHAPTER_GAP_SEC - 1e-6:
            prev_lbl = str(merged[-1][1])
            if prev_lbl == "開場":
                merged[-1][1] = f"開場 / {lbl}"
            else:
                merged[-1][1] = f"{prev_lbl} / {lbl}"
        else:
            merged.append([st, lbl])

    # 若末章距結尾 < 10s，且至少有 2 章，併入倒數第二章
    while (
        len(merged) >= 2
        and cleaned_total > 0
        and cleaned_total - float(merged[-1][0]) < MIN_CHAPTER_GAP_SEC - 1e-6  # type: ignore[arg-type]
    ):
        last_lbl = str(merged.pop()[1])
        merged[-1][1] = f"{merged[-1][1]} / {last_lbl}"

    # 建構文字並控管 4,900 字元上限
    entries = [
        ChapterEntry(
            start_s=round(float(item[0]), 3),  # type: ignore[arg-type]
            timestamp=format_timestamp(float(item[0]), use_hours=use_hours),  # type: ignore[arg-type]
            label=str(item[1]),
        )
        for item in merged
    ]

    valid = len(entries) >= MIN_YOUTUBE_CHAPTERS
    if not valid:
        warnings.append(
            f"合併後章節數僅 {len(entries)} 個（YouTube 規定至少 {MIN_YOUTUBE_CHAPTERS} 個且每章 >= 10 秒）"
        )

    def _render(items: list[ChapterEntry]) -> str:
        return "\n".join(f"{e.timestamp} {e.label}" for e in items)

    text = _render(entries)
    if len(text) > max_chars:
        # 先截斷過長標籤以保留時間戳結構
        per_line_budget = max(12, (max_chars // max(1, len(entries))) - 10)
        trimmed: list[ChapterEntry] = []
        for e in entries:
            lbl = e.label if len(e.label) <= per_line_budget else e.label[: per_line_budget - 1] + "…"
            trimmed.append(ChapterEntry(start_s=e.start_s, timestamp=e.timestamp, label=lbl))
        entries = trimmed
        text = _render(entries)
        if len(text) > max_chars:
            lines = text.splitlines()
            while lines and len("\n".join(lines)) > max_chars:
                lines.pop()
            text = "\n".join(lines)
        warnings.append(f"章節總字數已壓縮至 {len(text)} 字元（上限 {max_chars}）")

    return entries, text, valid, warnings


def has_external_manual_timestamps(description: str) -> bool:
    """檢查自動章節標記區塊之外，說明欄是否已包含既有手動時間戳（如 `0:00` / `00:00`）。"""
    stripped = _BLOCK_RE.sub("", description or "")
    return bool(_MANUAL_ZERO_TS_RE.search(stripped))


def upsert_chapter_block(description: str, chapter_body: str) -> str:
    """非破壞性替換或附加自動章節標記區塊，保留影片原有介紹文字。"""
    clean_body = sanitize_chapter_text_multiline(chapter_body)
    block = f"{CHAPTER_BLOCK_START}\n{clean_body}\n{CHAPTER_BLOCK_END}"
    src = description or ""
    if _BLOCK_RE.search(src):
        return _BLOCK_RE.sub(lambda _m: block, src, count=1)
    if src.strip():
        return f"{src.rstrip()}\n\n{block}"
    return block


def sanitize_chapter_text_multiline(text: str) -> str:
    """清洗多行章節區塊內的 `<` `>` 字元並保留換行結構。"""
    lines = [(ln.replace("<", "＜").replace(">", "＞")).rstrip() for ln in (text or "").splitlines()]
    return "\n".join(ln for ln in lines if ln.strip())


_ISO8601_DURATION_RE = re.compile(
    r"^PT(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?(?:(?P<seconds>\d+)S)?$",
    re.IGNORECASE,
)


def parse_iso8601_duration(raw: str) -> Optional[float]:
    """解析 YouTube `contentDetails.duration`（ISO-8601 如 `PT12M34S`、`PT1H2M3S`）為秒數。"""
    text = (raw or "").strip()
    if not text:
        return None
    m = _ISO8601_DURATION_RE.match(text)
    if not m:
        return None
    h = int(m.group("hours") or 0)
    mi = int(m.group("minutes") or 0)
    s = int(m.group("seconds") or 0)
    total = h * 3600 + mi * 60 + s
    if total == 0 and text.upper() not in ("PT0S", "PT0M0S", "PT0H0M0S"):
        return None
    return float(total)


def format_clip_chapter_label(
    inn: str,
    masked_name: str,
    ev: str,
    rbi: int = 0,
) -> str:
    """組合乾淨遮罩名章節標籤（如 `1上 蔡〇宇 2B (2打點)`），不含真實姓名與 `<` `>`。"""
    parts = [p for p in ((inn or "").strip(), (masked_name or "").strip(), (ev or "").strip()) if p]
    label = " ".join(parts)
    if rbi and int(rbi) > 0:
        label = f"{label} ({int(rbi)}打點)" if label else f"{int(rbi)}打點"
    return sanitize_chapter_text(label)


def compute_chapter_content_hash(chapter_text: str) -> str:
    """計算章節內容 SHA-256 雜湊（前 16 碼），供 YouTube 章節冪等同步比對。"""
    normalized = sanitize_chapter_text_multiline(chapter_text).strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]
