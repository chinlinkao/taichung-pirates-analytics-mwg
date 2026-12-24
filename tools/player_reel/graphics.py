"""Pillow 轉播級圖卡渲染模組 (tools/player_reel/graphics.py)。

功能：
- 跨平台 CJK 粗體字體搜尋鏈（杜絕 FFmpeg `drawtext` 中文與跳脫地雷）。
- 支援 `scope="player"`（個人片頭）與 `scope="mixed"`（團隊／精選合輯片頭）雙版型。
- 支援 `16:9` (1920x1080) 與 `9:16` (1080x1920) 片頭卡、Lower-Third 疊圖 PNG 與片尾卡。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Optional

import yaml
from PIL import Image, ImageDraw, ImageFont

from tools.player_reel.models import ClipRecord, ReelAspect, ReelScope

DEFAULT_PRESETS_PATH = Path("config/reel_presets.yaml")


def load_presets(presets_path: Path | str = DEFAULT_PRESETS_PATH) -> dict[str, Any]:
    """讀取視覺模板設定檔 `config/reel_presets.yaml`。"""
    path = Path(presets_path)
    if not path.exists():
        return {
            "template_version": "1.0",
            "colors": {
                "primary_bg": "#0F172A",
                "accent_gold": "#F59E0B",
                "text_light": "#F8FAFC",
                "text_muted": "#CBD5E1",
                "badge_bg": "#1E293B",
            },
            "font_candidates": [
                "assets/fonts/NotoSansTC-Bold.ttf",
                "C:/Windows/Fonts/msjhbd.ttc",
                "C:/Windows/Fonts/msjh.ttc",
                "/System/Library/Fonts/PingFang.ttc",
                "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
            ],
            "intro_duration_s": 3.0,
            "outro_duration_s": 3.0,
            "lower_third_margin_s": 0.3,
        }
    return yaml.safe_load(path.read_text(encoding="utf-8-sig")) or {}


def _hex_to_rgba(color: str, alpha: int = 255) -> tuple[int, int, int, int]:
    c = (color or "#0F172A").strip().lstrip("#")
    if len(c) == 6:
        return (int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16), alpha)
    return (15, 23, 42, alpha)


def load_cjk_font(size: int, presets: Optional[dict[str, Any]] = None) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """依候選清單搜尋可用 CJK 粗體字體，找不到時優雅退回預設點陣字體。"""
    candidates = (presets or {}).get("font_candidates") or [
        "assets/fonts/NotoSansTC-Bold.ttf",
        "C:/Windows/Fonts/msjhbd.ttc",
        "C:/Windows/Fonts/msjh.ttc",
        "/System/Library/Fonts/PingFang.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    ]
    for cand in candidates:
        fp = Path(str(cand))
        if fp.is_file():
            try:
                return ImageFont.truetype(str(fp), size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def aspect_size(aspect: ReelAspect) -> tuple[int, int]:
    return (1080, 1920) if aspect == "9:16" else (1920, 1080)


def compute_graphics_hash(
    *,
    template_version: str,
    display_name: str,
    aspect: str,
    payload: dict[str, Any],
) -> str:
    """計算圖卡內容雜湊供標準化片段快取鍵使用。"""
    blob = json.dumps(
        {
            "tv": template_version,
            "name": display_name,
            "aspect": aspect,
            "payload": payload,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:12]


def _draw_centered_text(
    draw: ImageDraw.ImageDraw,
    center_x: int,
    y: int,
    text: str,
    font: Any,
    fill: tuple[int, int, int, int],
) -> int:
    bbox = draw.textbbox((0, 0), text, font=font)
    w = bbox[2] - bbox[0]
    h = bbox[3] - bbox[1]
    draw.text((center_x - w // 2, y), text, font=font, fill=fill)
    return h


def render_intro_card(
    out_png: Path | str,
    *,
    scope: ReelScope,
    title: str,
    subtitle: str,
    display_name: str,
    jersey: str = "",
    stats_summary: str = "",
    aspect: ReelAspect = "16:9",
    presets: Optional[dict[str, Any]] = None,
) -> Path:
    """渲染片頭卡 PNG（支援 player 個人版型與 mixed 團隊／精選合輯版型）。"""
    cfg = presets or load_presets()
    colors = cfg.get("colors") or {}
    bg = _hex_to_rgba(colors.get("primary_bg", "#0F172A"), 255)
    gold = _hex_to_rgba(colors.get("accent_gold", "#F59E0B"), 255)
    light = _hex_to_rgba(colors.get("text_light", "#F8FAFC"), 255)
    muted = _hex_to_rgba(colors.get("text_muted", "#CBD5E1"), 255)
    badge = _hex_to_rgba(colors.get("badge_bg", "#1E293B"), 255)

    w, h = aspect_size(aspect)
    img = Image.new("RGBA", (w, h), bg)
    draw = ImageDraw.Draw(img)
    cx = w // 2

    # 頂部與底部海盜金裝飾條
    bar_h = 16 if aspect == "16:9" else 24
    draw.rectangle([0, 0, w, bar_h], fill=gold)
    draw.rectangle([0, h - bar_h, w, h], fill=gold)

    f_sub = load_cjk_font(40 if aspect == "16:9" else 42, cfg)
    f_hero = load_cjk_font(108 if aspect == "16:9" else 92, cfg)
    f_title = load_cjk_font(60 if aspect == "16:9" else 54, cfg)
    f_stats = load_cjk_font(38 if aspect == "16:9" else 36, cfg)

    y_start = int(h * (0.24 if aspect == "16:9" else 0.30))
    _draw_centered_text(draw, cx, y_start, subtitle or "台中小海盜社區棒球隊", f_sub, gold)

    if scope == "player":
        hero_text = f"#{jersey}  {display_name}" if jersey else display_name
    else:
        hero_text = "團隊精選合輯"

    y_hero = y_start + (90 if aspect == "16:9" else 110)
    _draw_centered_text(draw, cx, y_hero, hero_text, f_hero, light)

    # 金色分隔線
    line_w = 240 if aspect == "16:9" else 200
    y_line = y_hero + (155 if aspect == "16:9" else 145)
    draw.rectangle([cx - line_w // 2, y_line, cx + line_w // 2, y_line + 8], fill=gold)

    y_title = y_line + 42
    _draw_centered_text(draw, cx, y_title, title, f_title, light)

    if stats_summary:
        y_box = y_title + (125 if aspect == "16:9" else 140)
        bbox = draw.textbbox((0, 0), stats_summary, font=f_stats)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        pad_x, pad_y = 44, 22
        draw.rounded_rectangle(
            [cx - tw // 2 - pad_x, y_box - pad_y, cx + tw // 2 + pad_x, y_box + th + pad_y],
            radius=16,
            fill=badge,
            outline=gold,
            width=3,
        )
        draw.text((cx - tw // 2, y_box), stats_summary, font=f_stats, fill=light)

    out_path = Path(out_png)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, format="PNG")
    return out_path


_EVENT_ZH_LABELS: dict[str, str] = {
    # 打擊
    "HR": "全壘打",
    "3B": "三壘安打",
    "2B": "二壘安打",
    "1B": "一壘安打",
    "BB": "四壞保送",
    "HBP": "觸身球",
    "SF": "犧牲打",
    "SO": "三振",
    "E": "失誤上壘",
    "FC": "野手選擇",
    "TB": "突破僵局",
    "OUT": "出局",
    # 投球
    "K_PITCH": "奪三振",
    "OUT_PITCH": "解決打席",
    "BB_PITCH": "保送",
    "HBP_PITCH": "觸身球",
    "HIT_PITCH": "被安打",
    "ERR_PITCH": "失誤上壘",
    "PITCH": "投球",
    # 守備
    "WEB_GEM": "美技守備",
    "PUTOUT": "刺殺",
    "CATCH": "飛球接殺",
    "ERR_FIELD": "守備失誤",
    "FIELD": "守備處理",
}


def _format_lower_third_event(clip: ClipRecord, display_name: str) -> str:
    """組合不含 Emoji 之純中文轉播級事件標籤（避免 Pillow 字體豆腐方塊）。"""
    ev_zh = _EVENT_ZH_LABELS.get(clip.event_type, clip.event_type)
    if clip.role == "pitching":
        if clip.desc and clip.desc not in (clip.event_type, ev_zh):
            short_desc = clip.desc if len(clip.desc) <= 22 else clip.desc[:21] + "…"
            return f"{clip.inning}｜{display_name}  【投球】{short_desc}"
        return f"{clip.inning}｜{display_name}  【投球】{ev_zh}"
    if clip.role == "defense":
        pos_tag = f"·{clip.position}" if clip.position else ""
        if "雙殺" in (clip.desc or ""):
            ev_zh = "雙殺"
        elif "阻殺" in (clip.desc or "") or "盜壘失敗" in (clip.desc or ""):
            ev_zh = "阻殺"
        return f"{clip.inning}｜{display_name}  【守備{pos_tag}】{ev_zh}"
    # batting
    rbi_tag = f"（{clip.rbi}打點）" if clip.rbi > 0 else ""
    if clip.desc and clip.desc != clip.event_type:
        short_desc = clip.desc if len(clip.desc) <= 26 else clip.desc[:25] + "…"
        return f"{clip.inning}｜{display_name}  {short_desc}"
    return f"{clip.inning}｜{display_name}  {ev_zh}{rbi_tag}"


def render_lower_third(
    out_png: Path | str,
    *,
    clip: ClipRecord,
    display_name: str,
    aspect: ReelAspect = "16:9",
    presets: Optional[dict[str, Any]] = None,
) -> Path:
    """渲染每段打席／投球／守備 Lower-Third 透明 RGBA 疊圖 PNG。"""
    cfg = presets or load_presets()
    colors = cfg.get("colors") or {}
    bg_alpha = _hex_to_rgba(colors.get("primary_bg", "#0F172A"), 225)
    gold = _hex_to_rgba(colors.get("accent_gold", "#F59E0B"), 255)
    light = _hex_to_rgba(colors.get("text_light", "#F8FAFC"), 255)
    muted = _hex_to_rgba(colors.get("text_muted", "#CBD5E1"), 255)

    w, h = aspect_size(aspect)
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    date_disp = clip.date.replace("-", "/")
    meta_parts = [p for p in (date_disp, clip.tournament, f"vs {clip.opponent}" if clip.opponent else "") if p]
    line1 = "  ".join(meta_parts)
    line2 = _format_lower_third_event(clip, display_name)

    if aspect == "16:9":
        f_top = load_cjk_font(30, cfg)
        f_bot = load_cjk_font(40, cfg)
        b1 = draw.textbbox((0, 0), line1, font=f_top)
        b2 = draw.textbbox((0, 0), line2, font=f_bot)
        box_w = min(w - 140, max(620, max(b1[2] - b1[0], b2[2] - b2[0]) + 84))
        box_h = 128
        x0 = 70
        y0 = h - 72 - box_h
        draw.rounded_rectangle([x0, y0, x0 + box_w, y0 + box_h], radius=12, fill=bg_alpha)
        draw.rectangle([x0, y0, x0 + 14, y0 + box_h], fill=gold)
        draw.text((x0 + 36, y0 + 20), line1, font=f_top, fill=gold)
        draw.text((x0 + 36, y0 + 62), line2, font=f_bot, fill=light)
    else:
        # 9:16 上方球員標題帶＋下方賽事資訊條（避開中央主畫面）
        f_head = load_cjk_font(54, cfg)
        f_top = load_cjk_font(34, cfg)
        f_bot = load_cjk_font(42, cfg)
        draw.rounded_rectangle([54, 150, w - 54, 270], radius=18, fill=bg_alpha)
        draw.rectangle([54, 150, w - 54, 160], fill=gold)
        _draw_centered_text(draw, w // 2, 182, display_name, f_head, light)

        y_bot = h - 420
        draw.rounded_rectangle([54, y_bot, w - 54, y_bot + 160], radius=18, fill=bg_alpha)
        draw.rectangle([54, y_bot, 70, y_bot + 160], fill=gold)
        draw.text((98, y_bot + 26), line1, font=f_top, fill=muted)
        draw.text((98, y_bot + 80), line2, font=f_bot, fill=gold)

    out_path = Path(out_png)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, format="PNG")
    return out_path


def render_outro_card(
    out_png: Path | str,
    *,
    title: str,
    stats_summary: str = "",
    footer_text: str = "台中小海盜社區棒球隊｜棒球數據庫",
    aspect: ReelAspect = "16:9",
    presets: Optional[dict[str, Any]] = None,
) -> Path:
    """渲染片尾統計卡 PNG。"""
    cfg = presets or load_presets()
    colors = cfg.get("colors") or {}
    bg = _hex_to_rgba(colors.get("primary_bg", "#0F172A"), 255)
    gold = _hex_to_rgba(colors.get("accent_gold", "#F59E0B"), 255)
    light = _hex_to_rgba(colors.get("text_light", "#F8FAFC"), 255)
    muted = _hex_to_rgba(colors.get("text_muted", "#CBD5E1"), 255)

    w, h = aspect_size(aspect)
    img = Image.new("RGBA", (w, h), bg)
    draw = ImageDraw.Draw(img)
    cx = w // 2

    bar_h = 16 if aspect == "16:9" else 24
    draw.rectangle([0, 0, w, bar_h], fill=gold)
    draw.rectangle([0, h - bar_h, w, h], fill=gold)

    f_title = load_cjk_font(72 if aspect == "16:9" else 64, cfg)
    f_stats = load_cjk_font(42 if aspect == "16:9" else 38, cfg)
    f_foot = load_cjk_font(34 if aspect == "16:9" else 34, cfg)

    y_mid = int(h * 0.36)
    _draw_centered_text(draw, cx, y_mid, title, f_title, light)
    if stats_summary:
        _draw_centered_text(draw, cx, y_mid + 120, stats_summary, f_stats, gold)
    _draw_centered_text(draw, cx, int(h * 0.72), footer_text, f_foot, muted)

    out_path = Path(out_png)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, format="PNG")
    return out_path
