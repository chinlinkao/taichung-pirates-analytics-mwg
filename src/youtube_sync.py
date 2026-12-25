"""YouTube 兩頻道「海盜」比賽影片同步與本地快取模組 (src/youtube_sync.py)。

功能職責：
- 使用 yt-dlp 列舉指定兩個 YouTube 頻道的 /streams 與 /videos 頁籤
- 篩選標題含「海盜」之影片並排除 MVP / SVP 賽後訪問短片
- 僅針對尚未快取開播時間之新影片，以 >= 1.0 秒間隔抓取 watch page
  取得精確開播時間 (liveBroadcastDetails.startTimestamp / publishDate)，
  並統一轉換為台灣時間 (UTC+8) 之 YYYY-MM-DD 與 HH:MM
- 將中繼資料快取至 data/youtube_videos.json，支援離線冪等重跑
"""

import argparse
import html as html_lib
import json
import os
import re
import sys
import time
import unicodedata
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import httpx

# 支援直接執行腳本時能匯入根目錄模組
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

DEFAULT_YT_CACHE_PATH = Path("data/youtube_videos.json")
TAIPEI_TZ = timezone(timedelta(hours=8))

YOUTUBE_CHANNELS: list[tuple[str, str, str]] = [
    (
        "UCPV6fPtF1DjGid4uxduEgYA",
        "@justbestgames6021",
        "https://www.youtube.com/@justbestgames6021",
    ),
    (
        "UCZBmgBnKf1GOFEGq1tMdJcg",
        "@就是棒-臺中桃園高雄",
        "https://www.youtube.com/@%E5%B0%B1%E6%98%AF%E6%A3%92-%E8%87%BA%E4%B8%AD%E6%A1%83%E5%9C%92%E9%AB%98%E9%9B%84",
    ),
]

REQUEST_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
}

MIN_MATCH_DURATION_SEC = 180
DEFAULT_INCREMENTAL_LIMIT = 80
REQUEST_INTERVAL_SEC = 1.0
INNERTUBE_CLIENT_VERSION = "2.20260401.01.00"

_ENGLISH_MONTH_MAP: dict[str, int] = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "sept": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}


def normalize_text(text: str) -> str:
    """正規化全形字元與臺/台異體字。"""
    return unicodedata.normalize("NFKC", text).replace("臺", "台")


def contains_pirates(title: str) -> bool:
    """判斷影片標題是否包含海盜關鍵字。"""
    return "海盜" in normalize_text(title)


def extract_part_label(title: str) -> Optional[str]:
    """從影片標題抽取分段標記（如 Part 1 / Part 2）。"""
    norm = normalize_text(title)
    m = re.search(r"(?<![A-Za-z])(?:part|pt\.?)\s*(\d+)(?![A-Za-z0-9])", norm, re.IGNORECASE)
    if m:
        return f"Part {int(m.group(1))}"
    m_p = re.search(r"(?:^|[\s\-_(\[])p(\d+)(?:$|[\s\-_)\]])", norm, re.IGNORECASE)
    if m_p:
        return f"Part {int(m_p.group(1))}"
    if re.search(r"(?:上集|上半場|\(上\))", norm):
        return "Part 1"
    if re.search(r"(?:下集|下半場|\(下\))", norm):
        return "Part 2"
    return None


def is_obvious_non_match_title(title: str) -> bool:
    """檢查標題是否明確屬於 MVP / SVP 訪問、頒獎或花絮短片。"""
    norm = normalize_text(title)
    lower = norm.lower()
    if re.search(r"(?<![a-z])(mvp|svp)\s*[-–:：#]", lower):
        return True
    has_vs = bool(re.search(r"(?:(?<![a-z])vs\.?(?![a-z])|(?<![a-z])v\.s\.?(?![a-z])|對決)", lower))
    if not has_vs and any(
        kw in lower for kw in ("mvp", "svp", "頒獎", "訪問", "花絮", "精華", "採訪")
    ):
        return True
    return False


def classify_match_video(
    title: str,
    duration_sec: Optional[int],
    is_live_content: Optional[bool],
) -> bool:
    """判定是否為正式比賽影片（排除 MVP/SVP 賽後訪問與 <3 分鐘短片）。"""
    if not contains_pirates(title):
        return False
    if is_obvious_non_match_title(title):
        return False
    if duration_sec is not None and duration_sec < MIN_MATCH_DURATION_SEC:
        return False

    lower = normalize_text(title).lower()
    has_vs = bool(re.search(r"(?:(?<![a-z])vs\.?(?![a-z])|(?<![a-z])v\.s\.?(?![a-z])|對決)", lower))
    if has_vs:
        return True
    if is_live_content is True and (duration_sec is None or duration_sec >= MIN_MATCH_DURATION_SEC):
        return True
    return False


def _parse_iso_to_taipei(raw_ts: Optional[str]) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """將 ISO8601 時間字串轉為 (broadcast_start_utc, taipei_date_iso, taipei_time)。"""
    if not raw_ts or not isinstance(raw_ts, str):
        return (None, None, None)

    text = raw_ts.strip()
    # 純日期格式 YYYY-MM-DD（無法推算開播時刻）
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return (None, text, None)

    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return (None, None, None)

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)

    dt_utc = dt.astimezone(timezone.utc)
    dt_tw = dt.astimezone(TAIPEI_TZ)
    return (
        dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        dt_tw.strftime("%Y-%m-%d"),
        dt_tw.strftime("%H:%M"),
    )


def _empty_metadata() -> dict[str, Any]:
    """回傳空白中繼資料字典模板。"""
    return {
        "title": None,
        "duration_sec": None,
        "is_live_content": None,
        "broadcast_start_utc": None,
        "broadcast_date_iso": None,
        "broadcast_time": None,
    }


def _merge_metadata(base: dict[str, Any], extra: Optional[dict[str, Any]]) -> None:
    """僅補齊 base 中仍為 None 的欄位，不覆蓋高優先級來源已取得之值。"""
    if not extra:
        return
    for k, v in extra.items():
        if base.get(k) is None and v is not None:
            base[k] = v


def _parse_iso8601_duration(raw: Optional[str]) -> Optional[int]:
    """解析 ISO 8601 片長字串（如 PT1H42M50S、P0DT1H38M17S）為整數秒數。"""
    if not raw or not isinstance(raw, str):
        return None
    m = re.fullmatch(
        r"P(?:(?P<days>\d+)D)?(?:T(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?(?:(?P<seconds>\d+(?:\.\d+)?)S)?)?",
        raw.strip().upper(),
    )
    if not m:
        return None
    d = m.group("days")
    h = m.group("hours")
    mi = m.group("minutes")
    s = m.group("seconds")
    if d is None and h is None and mi is None and s is None:
        return None
    total = (
        int(d or 0) * 86400
        + int(h or 0) * 3600
        + int(mi or 0) * 60
        + int(float(s or 0))
    )
    return total


def _parse_human_date_to_iso(
    raw_text: Optional[str],
    *,
    now_taipei: Optional[datetime] = None,
) -> Optional[str]:
    """解析 YouTube UI 日期或相對時間文案為 YYYY-MM-DD（台灣時區）。"""
    if not raw_text or not isinstance(raw_text, str):
        return None
    text = normalize_text(raw_text).strip()
    if not text:
        return None

    # 1. 中文絕對日期（例如：串流直播日期：2026年12月6日、2026年6月9日）
    m_zh = re.search(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日", text)
    if m_zh:
        try:
            dt = datetime(int(m_zh.group(1)), int(m_zh.group(2)), int(m_zh.group(3)))
            return dt.strftime("%Y-%m-%d")
        except ValueError:
            return None

    # 2. 數字日期（YYYY-MM-DD 或 YYYY/M/D）
    m_num = re.search(r"(?<!\d)(\d{4})[/-](\d{1,2})[/-](\d{1,2})(?!\d)", text)
    if m_num:
        try:
            dt = datetime(int(m_num.group(1)), int(m_num.group(2)), int(m_num.group(3)))
            return dt.strftime("%Y-%m-%d")
        except ValueError:
            return None

    # 3. 英文月份日期（例如：Streamed live on Dec 6, 2026）
    m_en = re.search(
        r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?\s+(\d{1,2}),?\s+(\d{4})\b",
        text,
        re.IGNORECASE,
    )
    if m_en:
        month = _ENGLISH_MONTH_MAP.get(m_en.group(1).lower())
        if month is not None:
            try:
                dt = datetime(int(m_en.group(3)), month, int(m_en.group(2)))
                return dt.strftime("%Y-%m-%d")
            except ValueError:
                return None

    # 4. 相對時間文案（僅於 24 小時內或近期剛結束直播時出現）
    now = now_taipei or datetime.now(TAIPEI_TZ)
    if now.tzinfo is None:
        now = now.replace(tzinfo=TAIPEI_TZ)
    else:
        now = now.astimezone(TAIPEI_TZ)

    m_rel = re.search(
        r"(\d+)\s*(?:個)?\s*(小時|分鐘|天|hours?|hrs?|minutes?|mins?|days?)\s*(?:前|ago)",
        text,
        re.IGNORECASE,
    )
    if m_rel:
        val = int(m_rel.group(1))
        unit = m_rel.group(2).lower()
        if unit.startswith(("小時", "hour", "hr")):
            return (now - timedelta(hours=val)).strftime("%Y-%m-%d")
        if unit.startswith(("分鐘", "min")):
            return (now - timedelta(minutes=val)).strftime("%Y-%m-%d")
        if unit.startswith(("天", "day")):
            return (now - timedelta(days=val)).strftime("%Y-%m-%d")

    if re.search(r"(?:正在直播|剛才|just\s+now)", text, re.IGNORECASE):
        return now.strftime("%Y-%m-%d")

    return None


def _extract_meta_content(page_html: str, attr_name: str, attr_value: str) -> Optional[str]:
    """從 HTML <meta> 標籤擷取指定屬性之 content（支援屬性正反順序與單雙引號）。"""
    attr_pat = rf"{re.escape(attr_name)}\s*=\s*(?:\"|\'){re.escape(attr_value)}(?:\"|\')"
    content_pat = r"content\s*=\s*(?:\"([^\"]*)\"|\'([^\']*)\')"
    for m in re.finditer(r"<meta\b[^>]*>", page_html, re.IGNORECASE):
        tag = m.group(0)
        if not re.search(attr_pat, tag, re.IGNORECASE):
            continue
        cm = re.search(content_pat, tag, re.IGNORECASE)
        if cm:
            raw_val = cm.group(1) if cm.group(1) is not None else cm.group(2)
            cleaned = html_lib.unescape(raw_val).strip()
            if cleaned:
                return cleaned
    return None


def _read_yt_text(obj: Any) -> Optional[str]:
    """讀取 YouTube UI JSON 物件中的 simpleText 或 runs 文字。"""
    if not isinstance(obj, dict):
        return None
    if isinstance(obj.get("simpleText"), str) and obj["simpleText"].strip():
        return obj["simpleText"].strip()
    runs = obj.get("runs")
    if isinstance(runs, list):
        joined = "".join(str(r.get("text", "")) for r in runs if isinstance(r, dict)).strip()
        if joined:
            return joined
    return None


def _extract_json_after_marker(html: str, marker_pattern: str) -> Optional[dict[str, Any]]:
    """在 HTML 中以 JSONDecoder.raw_decode 安全擷取指定標記後的 JSON 物件。"""
    m = re.search(marker_pattern, html)
    if not m:
        return None
    start = m.end()
    while start < len(html) and html[start] in " \t\r\n=":
        start += 1
    if start >= len(html) or html[start] != "{":
        return None
    try:
        decoder = json.JSONDecoder()
        obj, _ = decoder.raw_decode(html, start)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        return None
    return None


def fetch_watch_metadata(
    video_id: str,
    client: httpx.Client,
) -> dict[str, Any]:
    """抓取單支 YouTube watch page 以取得精確開播時間、片長與是否為直播。"""
    url = f"https://www.youtube.com/watch?v={video_id}"
    resp = client.get(url, headers=REQUEST_HEADERS, timeout=20.0)
    resp.raise_for_status()
    page_html = resp.text

    pr = _extract_json_after_marker(page_html, r"var\s+ytInitialPlayerResponse\s*=")
    if pr is None:
        pr = _extract_json_after_marker(page_html, r"ytInitialPlayerResponse\s*=")

    result = _empty_metadata()
    if pr:
        vd = pr.get("videoDetails") or {}
        mf = (pr.get("microformat") or {}).get("playerMicroformatRenderer") or {}
        live_details = mf.get("liveBroadcastDetails") or {}

        if vd.get("title"):
            result["title"] = str(vd["title"]).strip()

        raw_len = vd.get("lengthSeconds") or mf.get("lengthSeconds")
        if raw_len is not None:
            try:
                result["duration_sec"] = int(raw_len)
            except (TypeError, ValueError):
                pass

        if "isLiveContent" in vd:
            result["is_live_content"] = bool(vd["isLiveContent"])

        # 優先使用實際直播開播時間，再退回 publishDate / uploadDate
        for ts_candidate in (
            live_details.get("startTimestamp"),
            mf.get("publishDate"),
            mf.get("uploadDate"),
        ):
            utc_str, date_iso, time_str = _parse_iso_to_taipei(ts_candidate)
            if date_iso:
                result["broadcast_start_utc"] = utc_str
                result["broadcast_date_iso"] = date_iso
                result["broadcast_time"] = time_str
                # 若僅有 date_iso 而尚無時間，仍試著往後找有時間者覆蓋時間
                if time_str is not None:
                    break

    # 即使 ytInitialPlayerResponse 因 LOGIN_REQUIRED 缺漏欄位，仍解析同頁 <meta> 標籤補齊
    if result["title"] is None:
        result["title"] = (
            _extract_meta_content(page_html, "itemprop", "name")
            or _extract_meta_content(page_html, "property", "og:title")
        )

    if result["duration_sec"] is None:
        result["duration_sec"] = _parse_iso8601_duration(
            _extract_meta_content(page_html, "itemprop", "duration")
        )

    if result["is_live_content"] is None:
        raw_live = _extract_meta_content(page_html, "itemprop", "isLiveBroadcast")
        if raw_live is not None:
            result["is_live_content"] = raw_live.lower() == "true"

    if not result["broadcast_date_iso"] or result["broadcast_time"] is None:
        for attr_val in ("startDate", "datePublished", "uploadDate"):
            meta_ts = _extract_meta_content(page_html, "itemprop", attr_val)
            utc_str, date_iso, time_str = _parse_iso_to_taipei(meta_ts)
            if date_iso:
                if not result["broadcast_date_iso"]:
                    result["broadcast_start_utc"] = utc_str
                    result["broadcast_date_iso"] = date_iso
                    result["broadcast_time"] = time_str
                elif result["broadcast_time"] is None and time_str is not None:
                    result["broadcast_start_utc"] = utc_str
                    result["broadcast_date_iso"] = date_iso
                    result["broadcast_time"] = time_str
                if result["broadcast_time"] is not None:
                    break

    return result


def _extract_next_metadata_from_payload(
    payload: dict[str, Any],
    *,
    now_taipei: Optional[datetime] = None,
) -> dict[str, Any]:
    """從 InnerTube /youtubei/v1/next 回應結構萃取標題、台灣時區日期與直播標記。"""
    result = _empty_metadata()
    date_candidates: list[str] = []

    def _walk(obj: Any) -> None:
        if isinstance(obj, dict):
            if "videoPrimaryInfoRenderer" in obj and isinstance(obj["videoPrimaryInfoRenderer"], dict):
                vpi = obj["videoPrimaryInfoRenderer"]
                if result["title"] is None:
                    result["title"] = _read_yt_text(vpi.get("title"))
                dt_text = _read_yt_text(vpi.get("dateText"))
                if dt_text:
                    date_candidates.append(dt_text)
            if "videoDescriptionHeaderRenderer" in obj and isinstance(obj["videoDescriptionHeaderRenderer"], dict):
                vdh = obj["videoDescriptionHeaderRenderer"]
                if result["title"] is None:
                    result["title"] = _read_yt_text(vdh.get("title"))
                pub_text = _read_yt_text(vdh.get("publishDate"))
                if pub_text:
                    date_candidates.append(pub_text)
            for val in obj.values():
                _walk(val)
        elif isinstance(obj, list):
            for item in obj:
                _walk(item)

    _walk(payload)

    for cand in date_candidates:
        lower = cand.lower()
        if "直播" in cand or "streamed live" in lower:
            result["is_live_content"] = True
        if result["broadcast_date_iso"] is None:
            parsed_date = _parse_human_date_to_iso(cand, now_taipei=now_taipei)
            if parsed_date:
                result["broadcast_date_iso"] = parsed_date

    return result


def fetch_next_metadata(
    video_id: str,
    client: httpx.Client,
) -> dict[str, Any]:
    """Layer 2 備援：呼叫免登入 InnerTube /youtubei/v1/next（強制指定台灣時區）取得開播日期。"""
    resp = client.post(
        "https://www.youtube.com/youtubei/v1/next",
        headers={"Content-Type": "application/json", **REQUEST_HEADERS},
        json={
            "context": {
                "client": {
                    "clientName": "WEB",
                    "clientVersion": INNERTUBE_CLIENT_VERSION,
                    "hl": "zh-TW",
                    "gl": "TW",
                    "utcOffsetMinutes": 480,
                    "timeZone": "Asia/Taipei",
                }
            },
            "videoId": video_id,
        },
        timeout=20.0,
    )
    resp.raise_for_status()
    return _extract_next_metadata_from_payload(resp.json())


def _parse_channel_rss_xml(xml_text: str) -> dict[str, dict[str, Any]]:
    """解析 YouTube 頻道 Atom RSS XML，回傳 video_id -> 中繼資料字典。

    注意：RSS <published> 對直播影片為直播結束歸檔發佈時間而非實際開賽時刻，
    因此刻意僅填入 broadcast_date_iso，將 broadcast_start_utc 與 broadcast_time 留空，
    避免配對器誤算開賽時間差而扣分。
    """
    if not xml_text or not xml_text.strip():
        return {}
    ns = {
        "atom": "http://www.w3.org/2005/Atom",
        "yt": "http://www.youtube.com/xml/schemas/2015",
    }
    root = ET.fromstring(xml_text)
    entries_by_vid: dict[str, dict[str, Any]] = {}
    for entry in root.findall("atom:entry", ns):
        vid = (entry.findtext("yt:videoId", default="", namespaces=ns) or "").strip()
        if not vid:
            continue
        meta = _empty_metadata()
        title = (entry.findtext("atom:title", default="", namespaces=ns) or "").strip()
        if title:
            meta["title"] = title
        published = (entry.findtext("atom:published", default="", namespaces=ns) or "").strip()
        _, date_iso, _ = _parse_iso_to_taipei(published)
        meta["broadcast_date_iso"] = date_iso
        entries_by_vid[vid] = meta
    return entries_by_vid


def fetch_channel_rss_metadata(
    channel_id: str,
    client: httpx.Client,
) -> dict[str, dict[str, Any]]:
    """Layer 3 備援：抓取頻道官方 Atom RSS Feed（近期 15 支影片，完全無驗證牆）。"""
    url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
    resp = client.get(url, headers=REQUEST_HEADERS, timeout=20.0)
    resp.raise_for_status()
    return _parse_channel_rss_xml(resp.text)


def fetch_video_metadata_api(
    video_id: str,
    api_key: str,
    client: httpx.Client,
) -> dict[str, Any]:
    """Layer 4 備援（選用）：若設定 YOUTUBE_API_KEY，透過官方 YouTube Data API v3 查詢。"""
    resp = client.get(
        "https://www.googleapis.com/youtube/v3/videos",
        params={
            "part": "snippet,contentDetails,liveStreamingDetails",
            "id": video_id,
            "key": api_key,
        },
        timeout=20.0,
    )
    resp.raise_for_status()
    payload = resp.json()
    items = payload.get("items") or []
    result = _empty_metadata()
    if not items or not isinstance(items[0], dict):
        return result

    v_obj = items[0]
    snippet = v_obj.get("snippet") or {}
    content = v_obj.get("contentDetails") or {}
    live_details = v_obj.get("liveStreamingDetails") or {}

    if snippet.get("title"):
        result["title"] = str(snippet["title"]).strip()
    result["duration_sec"] = _parse_iso8601_duration(content.get("duration"))
    if "liveStreamingDetails" in v_obj:
        result["is_live_content"] = bool(live_details)

    for ts_candidate in (
        live_details.get("actualStartTime"),
        live_details.get("scheduledStartTime"),
        snippet.get("publishedAt"),
    ):
        utc_str, date_iso, time_str = _parse_iso_to_taipei(ts_candidate)
        if date_iso:
            result["broadcast_start_utc"] = utc_str
            result["broadcast_date_iso"] = date_iso
            result["broadcast_time"] = time_str
            if time_str is not None:
                break
    return result


def fetch_video_metadata_ytdlp(video_id: str) -> dict[str, Any]:
    """Layer 5 最後備援：當前述無驗證來源皆無法補齊時，才以 yt-dlp 單支抓取。"""
    import yt_dlp

    url = f"https://www.youtube.com/watch?v={video_id}"
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "ignoreerrors": True,
    }
    cookie_path = (os.getenv("YT_COOKIES_PATH") or "").strip()
    if cookie_path:
        cp = Path(cookie_path)
        if cp.is_file() and cp.stat().st_size > 0:
            opts["cookiefile"] = str(cp)

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False) or {}

    ts = info.get("release_timestamp") or info.get("timestamp")
    utc_str: Optional[str] = None
    date_iso: Optional[str] = None
    time_str: Optional[str] = None
    if isinstance(ts, (int, float)) and ts > 0:
        dt_utc = datetime.fromtimestamp(ts, tz=timezone.utc)
        dt_tw = dt_utc.astimezone(TAIPEI_TZ)
        utc_str = dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        date_iso = dt_tw.strftime("%Y-%m-%d")
        time_str = dt_tw.strftime("%H:%M")
    elif info.get("upload_date"):
        ud = str(info["upload_date"])
        if re.fullmatch(r"\d{8}", ud):
            date_iso = f"{ud[:4]}-{ud[4:6]}-{ud[6:8]}"

    dur = info.get("duration")
    duration_sec = int(dur) if isinstance(dur, (int, float)) else None
    is_live = info.get("was_live")
    if is_live is None and info.get("live_status"):
        is_live = info.get("live_status") in ("was_live", "is_live", "post_live")

    return {
        "title": info.get("title"),
        "duration_sec": duration_sec,
        "is_live_content": bool(is_live) if is_live is not None else None,
        "broadcast_start_utc": utc_str,
        "broadcast_date_iso": date_iso,
        "broadcast_time": time_str,
    }


def list_channel_pirate_entries(
    channel_id: str,
    channel_handle: str,
    base_url: str,
    full: bool = False,
) -> list[dict[str, Any]]:
    """使用 yt-dlp 列舉指定頻道 /streams 與 /videos 中標題含「海盜」的影片。"""
    import yt_dlp

    discovered: dict[str, dict[str, Any]] = {}
    for tab in ("streams", "videos"):
        tab_url = f"{base_url}/{tab}"
        ydl_opts: dict[str, Any] = {
            "extract_flat": "in_playlist",
            "quiet": True,
            "no_warnings": True,
            "ignoreerrors": True,
            "skip_download": True,
        }
        if not full:
            ydl_opts["playlistend"] = DEFAULT_INCREMENTAL_LIMIT

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(tab_url, download=False)
        except Exception as exc:
            print(f"  [WARN] 列舉 {channel_handle}/{tab} 失敗: {exc}")
            continue

        if not info or "entries" not in info:
            continue

        entries = list(info.get("entries") or [])
        pirate_hits = 0
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            vid = entry.get("id")
            title = str(entry.get("title") or "").strip()
            if not vid or not title or not contains_pirates(title):
                continue

            pirate_hits += 1
            raw_dur = entry.get("duration")
            duration_sec = int(raw_dur) if isinstance(raw_dur, (int, float)) else None
            live_status = entry.get("live_status")
            is_live_hint = (
                True
                if (tab == "streams" or live_status in ("was_live", "is_live", "post_live"))
                else None
            )

            existing = discovered.get(vid)
            if existing is None:
                discovered[vid] = {
                    "video_id": vid,
                    "channel_id": channel_id,
                    "channel_handle": channel_handle,
                    "source_tab": tab,
                    "title": title,
                    "url": f"https://www.youtube.com/watch?v={vid}",
                    "duration_sec": duration_sec,
                    "is_live_content": is_live_hint,
                }
            else:
                if existing["duration_sec"] is None and duration_sec is not None:
                    existing["duration_sec"] = duration_sec
                if existing["is_live_content"] is None and is_live_hint is not None:
                    existing["is_live_content"] = is_live_hint

        print(
            f"  - {channel_handle}/{tab}: 掃描 {len(entries)} 筆，含「海盜」 {pirate_hits} 筆"
        )

    return list(discovered.values())


def _extract_search_videos_and_cont(
    obj: Any,
    vids: list[dict[str, Any]],
    conts: list[str],
) -> None:
    """遞迴萃取 YouTube 頻道搜尋回應中的 videoRenderer 與下一頁 token。"""
    if isinstance(obj, dict):
        if "videoRenderer" in obj:
            vr = obj["videoRenderer"]
            vid = vr.get("videoId")
            title = "".join(r.get("text", "") for r in (vr.get("title") or {}).get("runs", []))
            if not title:
                title = (vr.get("title") or {}).get("simpleText", "")
            length_text = (vr.get("lengthText") or {}).get("simpleText", "")
            dur_sec: Optional[int] = None
            if length_text and re.fullmatch(r"\d+(?::\d{2}){1,2}", length_text.strip()):
                parts = [int(p) for p in length_text.strip().split(":")]
                if len(parts) == 2:
                    dur_sec = parts[0] * 60 + parts[1]
                elif len(parts) == 3:
                    dur_sec = parts[0] * 3600 + parts[1] * 60 + parts[2]
            pub_text = (vr.get("publishedTimeText") or {}).get("simpleText", "")
            is_live_hint = True if "直播" in pub_text else None
            if vid and title:
                vids.append(
                    {
                        "video_id": vid,
                        "title": title.strip(),
                        "duration_sec": dur_sec,
                        "is_live_content": is_live_hint,
                    }
                )
        if "continuationItemRenderer" in obj:
            tok = (
                ((obj["continuationItemRenderer"].get("continuationEndpoint") or {}).get("continuationCommand"))
                or {}
            ).get("token")
            if tok:
                conts.append(tok)
        for v in obj.values():
            _extract_search_videos_and_cont(v, vids, conts)
    elif isinstance(obj, list):
        for item in obj:
            _extract_search_videos_and_cont(item, vids, conts)


def list_channel_search_pirate_entries(
    channel_id: str,
    channel_handle: str,
    base_url: str,
    full: bool = False,
) -> list[dict[str, Any]]:
    """透過頻道 /search?query=海盜 補齊 /streams 偶發遺漏的近期或特定狀態直播。"""
    search_url = f"{base_url}/search?query=%E6%B5%B7%E7%9B%9C"
    discovered: dict[str, dict[str, Any]] = {}
    max_pages = 30 if full else 5

    try:
        with httpx.Client(follow_redirects=True, timeout=20.0) as client:
            resp = client.get(search_url, headers=REQUEST_HEADERS)
            resp.raise_for_status()
            html = resp.text

            data = _extract_json_after_marker(html, r"var\s+ytInitialData\s*=")
            if data is None:
                data = _extract_json_after_marker(html, r"ytInitialData\s*=")
            if not data:
                return []

            m_key = re.search(r'"INNERTUBE_API_KEY":"([^"]+)"', html)
            m_ver = re.search(r'"INNERTUBE_CLIENT_VERSION":"([^"]+)"', html)

            vids, conts = [], []
            _extract_search_videos_and_cont(data, vids, conts)
            for item in vids:
                if contains_pirates(item["title"]):
                    vid = item["video_id"]
                    discovered[vid] = {
                        "video_id": vid,
                        "channel_id": channel_id,
                        "channel_handle": channel_handle,
                        "source_tab": "search",
                        "title": item["title"],
                        "url": f"https://www.youtube.com/watch?v={vid}",
                        "duration_sec": item["duration_sec"],
                        "is_live_content": item["is_live_content"],
                    }

            page = 1
            seen_tokens: set[str] = set()
            while conts and page < max_pages and m_key and m_ver:
                tok = conts[0]
                if tok in seen_tokens:
                    break
                seen_tokens.add(tok)
                page += 1
                time.sleep(0.5)
                cont_resp = client.post(
                    f"https://www.youtube.com/youtubei/v1/browse?key={m_key.group(1)}",
                    headers={"Content-Type": "application/json", **REQUEST_HEADERS},
                    json={
                        "context": {
                            "client": {
                                "clientName": "WEB",
                                "clientVersion": m_ver.group(1),
                                "hl": "zh-TW",
                                "gl": "TW",
                            }
                        },
                        "continuation": tok,
                    },
                )
                if cont_resp.status_code != 200:
                    break
                j = cont_resp.json()
                vids, conts = [], []
                _extract_search_videos_and_cont(j, vids, conts)
                if not vids:
                    break
                for item in vids:
                    if contains_pirates(item["title"]):
                        vid = item["video_id"]
                        discovered.setdefault(
                            vid,
                            {
                                "video_id": vid,
                                "channel_id": channel_id,
                                "channel_handle": channel_handle,
                                "source_tab": "search",
                                "title": item["title"],
                                "url": f"https://www.youtube.com/watch?v={vid}",
                                "duration_sec": item["duration_sec"],
                                "is_live_content": item["is_live_content"],
                            },
                        )

        print(f"  - {channel_handle}/search: 補充掃描含「海盜」 {len(discovered)} 筆")
    except Exception as exc:
        print(f"  [WARN] 掃描 {channel_handle}/search 失敗: {exc}")

    return list(discovered.values())


def load_youtube_cache(cache_path: Path | str = DEFAULT_YT_CACHE_PATH) -> dict[str, Any]:
    """讀取本地 YouTube 影片快取 JSON。"""
    path = Path(cache_path)
    if not path.exists():
        return {"updated_at": None, "videos": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("videos"), dict):
            return data
    except Exception as exc:
        print(f"  [WARN] 讀取快取 {path} 失敗，將以空快取重建: {exc}")
    return {"updated_at": None, "videos": {}}


def save_youtube_cache(
    cache_data: dict[str, Any],
    cache_path: Path | str = DEFAULT_YT_CACHE_PATH,
) -> Path:
    """儲存本地 YouTube 影片快取 JSON（依 video_id 穩定排序）。"""
    path = Path(cache_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    sorted_videos = {
        vid: cache_data["videos"][vid]
        for vid in sorted(cache_data["videos"].keys())
    }
    payload = {
        "updated_at": cache_data.get("updated_at"),
        "videos": sorted_videos,
    }
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return path


def sync_youtube_videos(
    cache_path: Path | str = DEFAULT_YT_CACHE_PATH,
    full: bool = False,
    strict: bool = False,
) -> dict[str, Any]:
    """同步兩個 YouTube 頻道含「海盜」之影片至本地快取，具斷網容錯保護。"""
    path = Path(cache_path)
    cache_data = load_youtube_cache(path)
    old_videos_raw = cache_data.get("videos", {})
    # 在任何就地修改內層 dict 之前，先序列化原始 videos 快照作為實質變更比對基準
    old_videos_canonical = json.dumps(
        {vid: old_videos_raw[vid] for vid in sorted(old_videos_raw.keys())},
        ensure_ascii=False,
        sort_keys=True,
    )
    videos: dict[str, dict[str, Any]] = dict(old_videos_raw)

    mode_label = "全量掃描" if full else f"增量掃描 (各頁籤前 {DEFAULT_INCREMENTAL_LIMIT} 筆)"
    print(f"[*] 開始同步 YouTube 頻道海盜影片 ({mode_label})...")

    all_entries_by_vid: dict[str, dict[str, Any]] = {}
    try:
        for channel_id, handle, base_url in YOUTUBE_CHANNELS:
            tab_entries = list_channel_pirate_entries(
                channel_id=channel_id,
                channel_handle=handle,
                base_url=base_url,
                full=full,
            )
            search_entries = list_channel_search_pirate_entries(
                channel_id=channel_id,
                channel_handle=handle,
                base_url=base_url,
                full=full,
            )
            for item in tab_entries + search_entries:
                vid = item["video_id"]
                existing = all_entries_by_vid.get(vid)
                if existing is None:
                    all_entries_by_vid[vid] = item
                else:
                    if existing.get("duration_sec") is None and item.get("duration_sec") is not None:
                        existing["duration_sec"] = item["duration_sec"]
                    if existing.get("is_live_content") is None and item.get("is_live_content") is not None:
                        existing["is_live_content"] = item["is_live_content"]
        all_entries = list(all_entries_by_vid.values())
    except Exception as exc:
        if strict:
            raise
        print(f"  [WARN] YouTube 頻道掃描發生錯誤，沿用本地快取 ({len(videos)} 筆): {exc}")
        return cache_data

    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    need_detail: list[dict[str, Any]] = []

    for item in all_entries:
        vid = item["video_id"]
        cached = videos.get(vid)

        if cached is None:
            # 明確短片且已知短於 3 分鐘者，不浪費額外請求抓開播時刻
            if is_obvious_non_match_title(item["title"]) and (
                item["duration_sec"] is not None and item["duration_sec"] < MIN_MATCH_DURATION_SEC
            ):
                videos[vid] = {
                    **item,
                    "broadcast_start_utc": None,
                    "broadcast_date_iso": None,
                    "broadcast_time": None,
                    "part_label": extract_part_label(item["title"]),
                    "is_match_video": 0,
                    "fetched_at": now_utc,
                }
            else:
                need_detail.append(item)
        else:
            # 若已有快取但標題更新或尚缺時間資訊（且非已判定短片），補齊資訊
            cached["title"] = item["title"]
            cached["channel_handle"] = item["channel_handle"]
            cached["part_label"] = extract_part_label(item["title"])
            if cached.get("duration_sec") is None and item.get("duration_sec") is not None:
                cached["duration_sec"] = item["duration_sec"]
            if cached.get("is_match_video") == 1 and not cached.get("broadcast_date_iso"):
                need_detail.append(item)
            elif (
                cached.get("broadcast_date_iso") is None
                and not is_obvious_non_match_title(item["title"])
                and (cached.get("duration_sec") is None or cached["duration_sec"] >= MIN_MATCH_DURATION_SEC)
            ):
                need_detail.append(item)

    if need_detail:
        print(f"[*] 補全 {len(need_detail)} 筆新增／缺漏開播時間之影片中繼資料（間隔 >= {REQUEST_INTERVAL_SEC:.1f}s）...")

    last_req_ts = 0.0
    failed_count = 0
    rss_cache_by_channel: dict[str, dict[str, dict[str, Any]]] = {}
    yt_api_key = os.getenv("YOUTUBE_API_KEY", "").strip()

    with httpx.Client(follow_redirects=True) as client:
        for idx, item in enumerate(need_detail, start=1):
            vid = item["video_id"]
            # 若先判定明確屬 MVP/SVP 標題（即使 flat 無片長），直接標記排除，節省大量請求
            if is_obvious_non_match_title(item["title"]):
                videos[vid] = {
                    **item,
                    "broadcast_start_utc": None,
                    "broadcast_date_iso": None,
                    "broadcast_time": None,
                    "part_label": extract_part_label(item["title"]),
                    "is_match_video": 0,
                    "fetched_at": now_utc,
                }
                continue

            elapsed = time.monotonic() - last_req_ts
            if last_req_ts > 0 and elapsed < REQUEST_INTERVAL_SEC:
                time.sleep(REQUEST_INTERVAL_SEC - elapsed)

            meta = _empty_metadata()
            last_exc: Optional[Exception] = None
            last_req_ts = time.monotonic()

            # Layer 1：watch page HTML (ytInitialPlayerResponse + <meta> 標籤)
            try:
                _merge_metadata(meta, fetch_watch_metadata(vid, client))
            except Exception as exc:
                last_exc = exc

            # Layer 2：InnerTube /youtubei/v1/next（強制指定台灣時區，抗雲端機房 Bot 牆）
            if not meta.get("broadcast_date_iso"):
                try:
                    _merge_metadata(meta, fetch_next_metadata(vid, client))
                    if meta.get("broadcast_date_iso"):
                        print(
                            f"  -> [Fallback] {vid} 透過 /youtubei/v1/next 補齊開播日期: {meta['broadcast_date_iso']}"
                        )
                except Exception as exc:
                    last_exc = exc

            # Layer 3：頻道 Atom RSS Feed（官方無驗證 XML，同頻道僅抓一次）
            if not meta.get("broadcast_date_iso"):
                cid = item["channel_id"]
                if cid not in rss_cache_by_channel:
                    try:
                        rss_cache_by_channel[cid] = fetch_channel_rss_metadata(cid, client)
                    except Exception as exc:
                        last_exc = exc
                        rss_cache_by_channel[cid] = {}
                rss_meta = rss_cache_by_channel[cid].get(vid)
                if rss_meta:
                    _merge_metadata(meta, rss_meta)
                    if meta.get("broadcast_date_iso"):
                        print(
                            f"  -> [Fallback] {vid} 透過頻道 RSS 補齊開播日期: {meta['broadcast_date_iso']}"
                        )

            effective_duration = (
                meta.get("duration_sec")
                if meta.get("duration_sec") is not None
                else item.get("duration_sec")
            )

            # Layer 4：選用 YouTube Data API v3（僅在設定 YOUTUBE_API_KEY 且仍缺欄位時啟用）
            if yt_api_key and (not meta.get("broadcast_date_iso") or effective_duration is None):
                try:
                    _merge_metadata(meta, fetch_video_metadata_api(vid, yt_api_key, client))
                except Exception as exc:
                    last_exc = exc

            effective_duration = (
                meta.get("duration_sec")
                if meta.get("duration_sec") is not None
                else item.get("duration_sec")
            )

            # Layer 5：yt-dlp 最後備援（僅在仍缺開播日期或片長時呼叫，避免無謂觸發 Bot 驗證）
            if not meta.get("broadcast_date_iso") or effective_duration is None:
                try:
                    _merge_metadata(meta, fetch_video_metadata_ytdlp(vid))
                except Exception as exc:
                    last_exc = exc

            if not meta.get("broadcast_date_iso") and last_exc is not None:
                failed_count += 1
                if strict:
                    raise last_exc
                print(f"  [WARN] 取得影片 {vid} 詳細資訊失敗 ({last_exc})")

            title = meta.get("title") or item["title"]
            duration_sec = (
                meta.get("duration_sec")
                if meta.get("duration_sec") is not None
                else item.get("duration_sec")
            )
            is_live_content = (
                meta.get("is_live_content")
                if meta.get("is_live_content") is not None
                else item.get("is_live_content")
            )
            is_match = 1 if classify_match_video(title, duration_sec, is_live_content) else 0

            videos[vid] = {
                "video_id": vid,
                "channel_id": item["channel_id"],
                "channel_handle": item["channel_handle"],
                "source_tab": item["source_tab"],
                "title": title,
                "url": item["url"],
                "duration_sec": duration_sec,
                "is_live_content": (
                    1 if is_live_content is True else (0 if is_live_content is False else None)
                ),
                "broadcast_start_utc": meta.get("broadcast_start_utc"),
                "broadcast_date_iso": meta.get("broadcast_date_iso"),
                "broadcast_time": meta.get("broadcast_time"),
                "part_label": extract_part_label(title),
                "is_match_video": is_match,
                "fetched_at": now_utc,
            }

            if idx % 20 == 0 or idx == len(need_detail):
                print(f"  - 中繼資料進度: [{idx}/{len(need_detail)}]")

    # 對既有快取全部重新套用最新分類規則（確保規則調整後離線也一致）
    for vid, v in videos.items():
        live_flag = (
            True if v.get("is_live_content") == 1 else (False if v.get("is_live_content") == 0 else None)
        )
        v["part_label"] = extract_part_label(v["title"])
        v["is_match_video"] = 1 if classify_match_video(v["title"], v.get("duration_sec"), live_flag) else 0

    new_videos_canonical = json.dumps(
        {vid: videos[vid] for vid in sorted(videos.keys())},
        ensure_ascii=False,
        sort_keys=True,
    )
    match_cnt = sum(1 for v in videos.values() if v.get("is_match_video") == 1)
    excluded_cnt = len(videos) - match_cnt

    if (
        path.exists()
        and cache_data.get("updated_at") is not None
        and new_videos_canonical == old_videos_canonical
    ):
        result_cache = {"updated_at": cache_data.get("updated_at"), "videos": videos}
        print(
            f"[=] YouTube 快取無實質異動，保留既有更新時間與檔案: {path} "
            f"(總海盜影片 {len(videos)} 筆：比賽影片 {match_cnt} 筆、排除短片 {excluded_cnt} 筆"
            + (f"、失敗 {failed_count} 筆" if failed_count else "")
            + ")"
        )
        return result_cache

    result_cache = {"updated_at": now_utc, "videos": videos}
    save_youtube_cache(result_cache, path)

    print(
        f"[+] YouTube 快取更新完成: {path} "
        f"(總海盜影片 {len(videos)} 筆：比賽影片 {match_cnt} 筆、排除短片 {excluded_cnt} 筆"
        + (f"、失敗 {failed_count} 筆" if failed_count else "")
        + ")"
    )
    return result_cache


def main() -> None:
    parser = argparse.ArgumentParser(description="同步兩個就是棒 YouTube 頻道的台中海盜比賽影片")
    parser.add_argument(
        "--full",
        action="store_true",
        help="完整掃描兩頻道歷史所有直播與影片（預設為增量掃描最新 80 筆）",
    )
    parser.add_argument(
        "--cache",
        type=str,
        default=str(DEFAULT_YT_CACHE_PATH),
        help="指定 YouTube 影片快取 JSON 路徑 (預設: data/youtube_videos.json)",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="遇到網路或解析錯誤時立即中止並回傳失敗",
    )
    args = parser.parse_args()
    sync_youtube_videos(cache_path=args.cache, full=args.full, strict=args.strict)


if __name__ == "__main__":
    main()
