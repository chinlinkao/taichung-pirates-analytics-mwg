"""單場比賽逐打席文字紀錄複刻網頁與時間軸審核報告產生器 (src/export_pbp_review.py)。

職責：
- 嚴格遵守爬蟲安全紅線：僅讀取本地快取 (data/raw_html/matches/) 與唯讀 SQLite (data/pirates.db)，絕不重新請求網站。
- 複刻 myscore.games/show_text.php 版面結構（賽事資訊、R/H/E 計分表、兩隊先發打序、上下半局左右並排逐打席文字）。
- 於每條文字紀錄尾端附加資料庫對應的打席／投球／守備 YouTube 帶秒數連結 (&t=Xs)，對缺少影片片段的海盜攻守事件加上「⚠ 無影片片段」提示，並整合全場時間軸審核總覽。
- 嚴格遵循 Modern Web Guidance (MWG 1.0) 無障礙、響應式表格、語意化 HTML5 與系統亮／暗色主題規範。
"""

from __future__ import annotations

import argparse
import csv
import html as html_lib
import io
import json
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from bs4 import BeautifulSoup, NavigableString, Tag

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.audit_match_clips import (
    AuditFinding,
    MatchAuditReport,
    _resolve_match_id_from_args,
    audit_match,
    fmt_mmss,
    half_label_zh,
)
from src.db import DEFAULT_DB_PATH
from src.export_json import get_readonly_connection, resolve_pirate_side
from src.match_events import clean_text

DEFAULT_HTML_DIR = Path("data/raw_html/matches")
DEFAULT_GAMEDAY_DIR = Path("web/public/gameday")
DEFAULT_AUDIT_DIR = Path("data/review_pages")
DEFAULT_OUTPUT_DIR = DEFAULT_AUDIT_DIR

_GENERATED_AT_HTML_RE = re.compile(r"產出時間：\d{4}-\d{2}-\d{2} \d{2}:\d{2} UTC")


def _normalize_review_html_for_diff(html_text: str) -> str:
    """正規化審核網頁中的產出時間戳，避免無實質變動時誤判差異。"""
    return _GENERATED_AT_HTML_RE.sub("產出時間：__TS__", html_text)


def _normalize_summary_json_for_diff(raw_json: str) -> str:
    """正規化全庫彙總 JSON，排除頂層 generated_at 欄位。"""
    try:
        parsed = json.loads(raw_json)
    except Exception:
        return raw_json
    if isinstance(parsed, dict):
        parsed = dict(parsed)
        parsed.pop("generated_at", None)
    return json.dumps(parsed, ensure_ascii=False, sort_keys=True)


def _write_text_if_changed(
    path: Path,
    content: str,
    *,
    encoding: str = "utf-8",
    newline: Optional[str] = None,
    normalize_fn: Optional[Callable[[str], str]] = None,
) -> bool:
    """僅於實質內容異動時寫入檔案，回傳是否有實際寫入。"""
    if path.exists():
        try:
            with open(path, mode="r", encoding=encoding, newline=newline) as f:
                existing = f.read()
            prev_cmp = normalize_fn(existing) if normalize_fn else existing
            next_cmp = normalize_fn(content) if normalize_fn else content
            if prev_cmp == next_cmp:
                return False
        except OSError:
            pass
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, mode="w", encoding=encoding, newline=newline) as f:
        f.write(content)
    return True


def build_gameday_stem(
    league_id: int | str,
    site_match_id: str,
    team_id: int | str,
) -> str:
    """組合永久穩定的 Gameday 檔名主鍵（避免海盜內戰雙視角互相覆蓋）。"""
    return f"{league_id}_{site_match_id}_{team_id}"

_HIGHLIGHT_PILL_CSS = """    .ext-pill.ext-hl {
      --hl-bg: #f5f3ff;
      --hl-fg: #5b21b6;
      --hl-border: #8b5cf6;
      gap: 0.35rem;
      background: var(--hl-bg);
      color: var(--hl-fg);
      border-color: var(--hl-border);
      font-weight: 700;
    }

    @media (prefers-color-scheme: dark) {
      .ext-pill.ext-hl {
        --hl-bg: #241b3a;
        --hl-fg: #ddd6fe;
        --hl-border: #8b5cf6;
      }
    }

    @supports (color: light-dark(white, black)) {
      .ext-pill.ext-hl {
        --hl-bg: light-dark(#f5f3ff, #241b3a);
        --hl-fg: light-dark(#5b21b6, #ddd6fe);
        --hl-border: light-dark(#8b5cf6, #8b5cf6);
      }
    }

    .ext-icon {
      flex: none;
    }"""

_CLIP_TYPE_LABEL = {
    "batting": "打擊",
    "pitching": "投球",
    "fielding": "守備",
    "baserunning": "跑壘",
}

_CONF_LABEL = {
    "high": "高信心",
    "medium": "中信心",
    "low": "低信心",
}

_SEV_LABEL = {
    "error": "錯誤",
    "warning": "警告",
    "info": "提示",
}


def _sanitize_inline_html(raw_chunk: str) -> str:
    """僅保留安全的 <u> 與 <b> 行內強調標記，並確保標籤完整閉合。"""
    soup = BeautifulSoup(raw_chunk, "lxml")
    body = soup.body or soup

    def _serialize(node: Any) -> str:
        if isinstance(node, NavigableString):
            return html_lib.escape(str(node))
        if not isinstance(node, Tag):
            return ""
        inner = "".join(_serialize(child) for child in node.children)
        if node.name in ("u", "b", "strong"):
            tag_name = "b" if node.name == "strong" else node.name
            if not inner.strip():
                return ""
            return f"<{tag_name}>{inner}</{tag_name}>"
        return inner

    rendered = "".join(_serialize(child) for child in body.children)
    # 正規化連續空白但不破壞標籤
    return re.sub(r"\s+", " ", rendered.replace("\u3000", " ")).strip()


def _parse_cached_show_text_page(
    html_text: str,
    match_info: dict[str, Any],
) -> dict[str, Any]:
    """從本地快取 show_text.php HTML 解析比數表、先發打序與保留強調標記的逐局事件。"""
    soup = BeautifulSoup(html_text, "lxml")

    # 1. 聯賽名稱與副標資訊
    h1_el = soup.select_one("#home-section h1")
    league_heading = clean_text(h1_el.get_text(" ", strip=True)) if h1_el else str(match_info.get("league_title") or "")

    # 2. 局數計分表與先發打序表
    tables = soup.find_all("table")
    scoreboard: dict[str, Any] = {
        "headers": ["隊伍", "1", "2", "3", "4", "5", "6", "7", "R", "H", "E"],
        "rows": [],
        "footnote": "",
    }
    lineups: list[dict[str, Any]] = []

    for tbl in tables:
        if tbl.find("table") is not None:
            continue
        rows = tbl.find_all("tr")
        if not rows:
            continue
        first_cells = [clean_text(c.get_text(" ", strip=True)) for c in rows[0].find_all(["th", "td"])]
        if len(first_cells) >= 10 and "R" in first_cells and "H" in first_cells and "E" in first_cells:
            scoreboard["headers"] = ["隊伍" if c == "" else c for c in first_cells]
            for tr in rows[1:]:
                cells = [clean_text(c.get_text(" ", strip=True)) for c in tr.find_all(["th", "td"])]
                if len(cells) == 1:
                    scoreboard["footnote"] = cells[0]
                elif cells:
                    scoreboard["rows"].append(cells)
        elif first_cells[:3] == ["棒次", "球員", "守備位置"]:
            parent_td = tbl.find_parent("td")
            team_title = ""
            if parent_td:
                for child in parent_td.children:
                    if getattr(child, "name", None) == "table":
                        break
                    t = clean_text(child.get_text(" ", strip=True) if hasattr(child, "get_text") else str(child))
                    if t:
                        team_title = t
                        break
            lu_rows: list[dict[str, str]] = []
            for tr in rows[1:]:
                cells = [clean_text(c.get_text(" ", strip=True)) for c in tr.find_all(["th", "td"])]
                if len(cells) == 3:
                    lu_rows.append({"order": cells[0], "name": cells[1], "position": cells[2]})
            lineups.append({"team_name": team_title, "rows": lu_rows})

    # 3. 逐半局事件（保留 <u> 與 <b> 行內標記，且保證與 match_events.py 的 event_index 100% 對齊）
    half_innings: list[dict[str, Any]] = []
    for div in soup.select("div.col-lg-6.border-bottom"):
        inner_html = "".join(str(child) for child in div.contents)
        raw_chunks = re.split(r"<br\s*/?>", inner_html, flags=re.IGNORECASE)
        lines: list[dict[str, Any]] = []
        for chunk in raw_chunks:
            plain = clean_text(BeautifulSoup(chunk, "lxml").get_text(" ", strip=True))
            if not plain:
                continue
            safe_html = _sanitize_inline_html(chunk)
            lines.append({"plain": plain, "html": safe_html or html_lib.escape(plain)})

        if not lines:
            continue
        half_label = lines[0]["plain"]
        m_half = re.match(r"^(\d+)\s*局\s*([上下])$", half_label)
        if not m_half:
            continue
        inning_num = int(m_half.group(1))
        half_side = "TOP" if m_half.group(2) == "上" else "BOT"
        ev_items = []
        for idx, item in enumerate(lines[1:], start=1):
            ev_items.append(
                {
                    "event_index": idx,
                    "plain": item["plain"],
                    "html": item["html"],
                }
            )
        half_innings.append(
            {
                "half_label": half_label,
                "inning": inning_num,
                "half_side": half_side,
                "events": ev_items,
            }
        )

    return {
        "league_heading": league_heading,
        "scoreboard": scoreboard,
        "lineups": lineups,
        "half_innings": half_innings,
    }


def _fallback_parse_from_db(
    match_info: dict[str, Any],
    lineups: list[dict[str, Any]],
    events: list[dict[str, Any]],
) -> dict[str, Any]:
    """若本地尚無 _text.html 快取，改由 DB 重建相同結構。"""
    grouped: dict[tuple[int, str], list[dict[str, Any]]] = {}
    for ev in events:
        k = (int(ev["inning"]), str(ev["half_side"]))
        grouped.setdefault(k, []).append(
            {
                "event_index": int(ev["event_index"]),
                "plain": str(ev["event_text"]),
                "html": html_lib.escape(str(ev["event_text"])),
            }
        )

    half_innings: list[dict[str, Any]] = []
    for (inning_num, hside) in sorted(grouped.keys(), key=lambda x: (x[0], 0 if x[1] == "TOP" else 1)):
        half_innings.append(
            {
                "half_label": half_label_zh(inning_num, hside),
                "inning": inning_num,
                "half_side": hside,
                "events": sorted(grouped[(inning_num, hside)], key=lambda x: x["event_index"]),
            }
        )

    by_team: dict[str, list[dict[str, str]]] = {}
    for lu in lineups:
        tname = str(lu.get("roster_team_name") or match_info.get("team_name") or "球隊")
        by_team.setdefault(tname, []).append(
            {
                "order": str(lu.get("batting_order") or ""),
                "name": str(lu.get("masked_name") or ""),
                "position": str(lu.get("position") or ""),
            }
        )

    lineup_groups = [{"team_name": k, "rows": v} for k, v in by_team.items()]
    if len(lineup_groups) == 1:
        only_rows = lineup_groups[0]["rows"]
        away_team = str(match_info.get("away_team") or "").strip()
        home_team = str(match_info.get("home_team") or "").strip()
        split_idx = next(
            (i for i, r in enumerate(only_rows) if i > 0 and str(r.get("order") or "").strip() == "1"),
            None,
        )
        if split_idx is not None and away_team and home_team and away_team != home_team:
            lineup_groups = [
                {"team_name": away_team, "rows": only_rows[:split_idx]},
                {"team_name": home_team, "rows": only_rows[split_idx:]},
            ]

    return {
        "league_heading": str(match_info.get("league_title") or ""),
        "scoreboard": {
            "headers": ["隊伍", "R"],
            "rows": [
                [str(match_info["away_team"]), str(match_info.get("away_score") or "")],
                [str(match_info["home_team"]), str(match_info.get("home_score") or "")],
            ],
            "footnote": "",
        },
        "lineups": lineup_groups,
        "half_innings": half_innings,
    }


def _parse_existing_gameday_page(
    html_text: str,
    match_info: dict[str, Any],
) -> dict[str, Any]:
    """當本地缺乏原始快取時，從既有的 Gameday HTML 解析比數表、先發打序與逐半局事件。"""
    soup = BeautifulSoup(html_text, "lxml")

    kicker_el = soup.select_one("p.league-kicker")
    league_heading = (
        clean_text(kicker_el.get_text(" ", strip=True))
        if kicker_el
        else str(match_info.get("league_title") or "")
    )

    scoreboard: dict[str, Any] = {
        "headers": ["隊伍", "1", "2", "3", "4", "5", "6", "7", "R", "H", "E"],
        "rows": [],
        "footnote": "",
    }
    score_tbl = soup.select_one("table.score-table")
    if score_tbl is not None:
        thead_row = score_tbl.select_one("thead tr")
        if thead_row is not None:
            headers = [clean_text(c.get_text(" ", strip=True)) for c in thead_row.find_all(["th", "td"])]
            if headers:
                scoreboard["headers"] = headers
        tbody = score_tbl.find("tbody")
        if tbody is not None:
            for tr in tbody.find_all("tr"):
                cells = [clean_text(c.get_text(" ", strip=True)) for c in tr.find_all(["th", "td"])]
                if cells:
                    scoreboard["rows"].append(cells)
        tfoot_td = score_tbl.select_one("tfoot td")
        if tfoot_td is not None:
            scoreboard["footnote"] = clean_text(tfoot_td.get_text(" ", strip=True))

    lineups: list[dict[str, Any]] = []
    for lu_tbl in soup.select("table.lineup-table"):
        cap_el = lu_tbl.find("caption")
        cap_text = clean_text(cap_el.get_text(" ", strip=True)) if cap_el else ""
        team_title = re.sub(r"\s*先發打序$", "", cap_text).strip() or "球隊"
        lu_rows: list[dict[str, str]] = []
        tbody = lu_tbl.find("tbody")
        if tbody is not None:
            for tr in tbody.find_all("tr"):
                cells = [clean_text(c.get_text(" ", strip=True)) for c in tr.find_all(["th", "td"])]
                if len(cells) == 3:
                    lu_rows.append({"order": cells[0], "name": cells[1], "position": cells[2]})
        lineups.append({"team_name": team_title, "rows": lu_rows})

    half_innings: list[dict[str, Any]] = []
    for sec in soup.select("section.half-card"):
        classes = sec.get("class") or []
        if "half-empty" in classes:
            continue
        h3_el = sec.select_one("header.half-header h3")
        if h3_el is None:
            continue
        half_label = clean_text(h3_el.get_text(" ", strip=True))
        m_half = re.match(r"^(\d+)\s*局\s*([上下])$", half_label)
        if not m_half:
            continue
        inning_num = int(m_half.group(1))
        half_side = "TOP" if m_half.group(2) == "上" else "BOT"
        ev_items: list[dict[str, Any]] = []
        for idx, li in enumerate(sec.select("ol.pbp-list > li.pbp-event"), start=1):
            ev_text_el = li.select_one(".ev-text")
            if ev_text_el is None:
                continue
            idx_el = li.select_one(".ev-index")
            ev_idx = idx
            if idx_el is not None:
                m_idx = re.search(r"(\d+)", idx_el.get_text(" ", strip=True))
                if m_idx:
                    ev_idx = int(m_idx.group(1))
            plain = clean_text(ev_text_el.get_text(" ", strip=True))
            raw_inner = "".join(str(child) for child in ev_text_el.contents)
            safe_html = _sanitize_inline_html(raw_inner)
            ev_items.append(
                {
                    "event_index": ev_idx,
                    "plain": plain,
                    "html": safe_html or html_lib.escape(plain),
                }
            )
        half_innings.append(
            {
                "half_label": half_label,
                "inning": inning_num,
                "half_side": half_side,
                "events": ev_items,
            }
        )

    return {
        "league_heading": league_heading,
        "scoreboard": scoreboard,
        "lineups": lineups,
        "half_innings": half_innings,
    }


def _render_highlight_links_html(highlights: list[dict[str, Any]]) -> str:
    """渲染單場賽事精華超連結膠囊（支援多支分段精華，遵循無障礙與安全連結規範）。"""
    parts: list[str] = []
    for hl in highlights:
        hl_vid = str(hl.get("video_id") or "").strip()
        hl_url = str(
            hl.get("video_url")
            or hl.get("url")
            or (f"https://www.youtube.com/watch?v={hl_vid}" if hl_vid else "")
        ).strip()
        if not hl_url:
            continue
        base_label = str(hl.get("label") or "賽事精華").strip() or "賽事精華"
        dur = f" ({fmt_mmss(int(hl['duration_sec']))})" if hl.get("duration_sec") else ""
        visible_label = f"{base_label}{dur}"
        hl_title = str(hl.get("video_title") or hl.get("title") or "").strip()
        if hl_title:
            aria_label = f"{visible_label}：{hl_title}（於新分頁開啟 YouTube 賽事精華）"
            title_attr = f' title="{html_lib.escape(hl_title)}"'
        else:
            aria_label = f"{visible_label}（於新分頁開啟 YouTube 賽事精華）"
            title_attr = ""
        icon_svg = (
            '<svg class="ext-icon" viewBox="0 0 16 16" width="14" height="14" '
            'aria-hidden="true" focusable="false">'
            '<path fill="currentColor" d="M8 1.25 9.75 6 14.5 7.75 9.75 9.5 8 14.25 '
            '6.25 9.5 1.5 7.75 6.25 6 8 1.25Zm4.75.4.55 1.45 1.45.55-1.45.55-'
            '.55 1.45-.55-1.45-1.45-.55 1.45-.55.55-1.45Z"/></svg>'
        )
        parts.append(
            f'<a class="ext-pill ext-hl" href="{html_lib.escape(hl_url)}" '
            f'target="_blank" rel="noopener noreferrer"{title_attr} '
            f'aria-label="{html_lib.escape(aria_label)}">'
            f"{icon_svg}{html_lib.escape(visible_label)}</a>"
        )
    return "".join(parts)


def _extract_pos_tag(label_short: Optional[str]) -> str:
    """從 '[游] 守備處理' 擷取 '[游]' 簡標。"""
    if not label_short:
        return ""
    m = re.match(r"^(\[[^\]]+\])", str(label_short).strip())
    return m.group(1) if m else ""


def _render_clip_pill(
    clip: dict[str, Any],
    match_id: int,
    inning: int,
    half_side: str,
) -> str:
    """渲染單筆 YouTube 帶秒數影片片段膠囊與一鍵複製覆寫按鈕。"""
    vid = str(clip["video_id"])
    start_sec = int(clip["start_sec"])
    ctype = str(clip["clip_type"])
    ctype_zh = _CLIP_TYPE_LABEL.get(ctype, ctype)
    player_uid = str(clip["player_uid"])
    masked_name = str(clip.get("masked_name") or player_uid)
    pos_tag = _extract_pos_tag(clip.get("label_short")) if ctype == "fielding" else ""
    time_disp = fmt_mmss(start_sec)
    method = str(clip.get("align_method") or "")
    conf = str(clip.get("confidence") or "")
    conf_zh = _CONF_LABEL.get(conf, conf)
    star = " ✦" if method in ("dual_track", "gemini_manifest") else ""
    yt_url = f"https://www.youtube.com/watch?v={html_lib.escape(vid)}&t={start_sec}s"
    hlabel = half_label_zh(inning, half_side)

    visible_label = f"{ctype_zh} {masked_name}{pos_tag} {time_disp}"
    meta_text = f"{method}{star} · {conf_zh}"
    aria_label = f"{visible_label}（{hlabel}，對齊方式 {method}，信心度 {conf_zh}，於新分頁開啟 YouTube 影片）"

    override_csv = f"{match_id},{player_uid},{ctype},{inning},{half_side},{int(clip['event_index'])},{vid},{start_sec},"

    return (
        f'<span class="clip-item">'
        f'<a class="clip-link clip-type-{html_lib.escape(ctype)} conf-{html_lib.escape(conf)}" '
        f'href="{html_lib.escape(yt_url)}" target="_blank" rel="noopener noreferrer" '
        f'aria-label="{html_lib.escape(aria_label)}">'
        f'<svg class="play-icon" viewBox="0 0 16 16" width="12" height="12" aria-hidden="true" focusable="false">'
        f'<path fill="currentColor" d="M4.25 3.2v9.6L12.5 8 4.25 3.2Z"/></svg>'
        f'<span class="clip-main">{html_lib.escape(visible_label)}</span>'
        f'<span class="clip-meta">{html_lib.escape(meta_text)}</span>'
        f"</a>"
        f'<button type="button" class="copy-override-btn" '
        f'data-csv="{html_lib.escape(override_csv)}" '
        f'aria-label="{html_lib.escape(f"複製 {masked_name} {ctype_zh} ({time_disp}) 的覆寫 CSV 列")}">'
        f"複製CSV</button>"
        f"</span>"
    )


def _render_scoreboard_table(scoreboard: dict[str, Any]) -> str:
    headers = scoreboard.get("headers") or []
    rows = scoreboard.get("rows") or []
    footnote = str(scoreboard.get("footnote") or "")
    if not headers or not rows:
        return ""

    th_html = "".join(
        f'<th scope="col">{html_lib.escape(h)}</th>' for h in headers
    )
    body_rows = []
    for row in rows:
        cells_html = []
        for idx, cell in enumerate(row):
            if idx == 0:
                cells_html.append(f'<th scope="row">{html_lib.escape(cell)}</th>')
            else:
                cells_html.append(f"<td>{html_lib.escape(cell)}</td>")
        body_rows.append(f"<tr>{''.join(cells_html)}</tr>")

    foot_html = ""
    if footnote:
        foot_html = f'<tfoot><tr><td colspan="{len(headers)}">{html_lib.escape(footnote)}</td></tr></tfoot>'

    return (
        '<div tabindex="0" role="region" aria-labelledby="scoreboard-caption" class="table-wrapper">'
        '<table class="score-table">'
        '<caption id="scoreboard-caption">各局比數與投打總計</caption>'
        f"<thead><tr>{th_html}</tr></thead>"
        f"<tbody>{''.join(body_rows)}</tbody>"
        f"{foot_html}"
        "</table>"
        "</div>"
    )


def _render_lineups_section(lineups: list[dict[str, Any]]) -> str:
    if not lineups:
        return ""
    blocks = []
    for idx, team_lu in enumerate(lineups):
        cap_id = f"lineup-caption-{idx}"
        tname = str(team_lu.get("team_name") or f"隊伍 {idx + 1}")
        rows_html = []
        for r in team_lu.get("rows") or []:
            rows_html.append(
                "<tr>"
                f'<th scope="row">{html_lib.escape(str(r.get("order") or ""))}</th>'
                f'<td>{html_lib.escape(str(r.get("name") or ""))}</td>'
                f'<td>{html_lib.escape(str(r.get("position") or ""))}</td>'
                "</tr>"
            )
        blocks.append(
            f'<div tabindex="0" role="region" aria-labelledby="{cap_id}" class="table-wrapper lineup-wrapper">'
            '<table class="lineup-table">'
            f'<caption id="{cap_id}">{html_lib.escape(tname)} 先發打序</caption>'
            '<thead><tr><th scope="col">棒次</th><th scope="col">球員</th><th scope="col">守備位置</th></tr></thead>'
            f"<tbody>{''.join(rows_html)}</tbody>"
            "</table>"
            "</div>"
        )
    return f'<div class="lineups-grid">{"".join(blocks)}</div>'


def _render_audit_table(
    findings: list[AuditFinding],
    clips_by_key: dict[tuple[int, str, int], list[dict[str, Any]]],
) -> str:
    if not findings:
        return '<p class="empty-audit">本場從頭到尾未檢出時間軸異常或漏抓事件。</p>'

    rows_html = []
    for f in findings:
        k = (f.inning, f.half_side, f.event_index)
        hlabel = half_label_zh(f.inning, f.half_side)
        ev_clips = clips_by_key.get(k, [])
        if ev_clips:
            times_text = " / ".join(
                f"{fmt_mmss(int(c['start_sec']))} ({c.get('align_method')})"
                for c in ev_clips
            )
        else:
            times_text = "無影片片段"

        sev_zh = _SEV_LABEL.get(f.severity, f.severity)
        anchor_id = f"ev-{f.inning}-{f.half_side}-{f.event_index}"
        rows_html.append(
            f'<tr class="audit-row sev-{html_lib.escape(f.severity)}" data-severity="{html_lib.escape(f.severity)}">'
            f'<th scope="row">'
            f'<a class="jump-link" href="#{anchor_id}">{html_lib.escape(hlabel)} #{f.event_index:02d}</a>'
            f"</th>"
            f'<td><span class="sev-badge sev-{html_lib.escape(f.severity)}">{html_lib.escape(sev_zh)}</span></td>'
            f'<td class="mono-cell">{html_lib.escape(times_text)}</td>'
            f'<td><strong>{html_lib.escape(f.title)}</strong><div class="audit-detail">{html_lib.escape(f.detail)}</div></td>'
            f'<td class="audit-hint">{html_lib.escape(f.pipeline_hint)}</td>'
            "</tr>"
        )

    return (
        '<div tabindex="0" role="region" aria-labelledby="audit-table-caption" class="table-wrapper audit-table-wrapper">'
        '<table class="audit-table">'
        '<caption id="audit-table-caption">全場時間軸審核異常與提醒清單（依比賽序由第 1 局排至結束）</caption>'
        "<thead><tr>"
        '<th scope="col">半局事件</th>'
        '<th scope="col">等級</th>'
        '<th scope="col">現行時間與軌道</th>'
        '<th scope="col">異常說明</th>'
        '<th scope="col">三軌辨識根因與建議</th>'
        "</tr></thead>"
        f"<tbody>{''.join(rows_html)}</tbody>"
        "</table>"
        "</div>"
    )


def render_pbp_review_html(
    inputs: dict[str, Any],
    report: MatchAuditReport,
    parsed_page: dict[str, Any],
) -> str:
    """渲染自包含單場文字紀錄複刻＋影片片段時間軸審核 HTML5 頁面。"""
    mi = inputs["match_info"]
    clips = inputs["clips"]
    videos = inputs["videos"]
    highlights = inputs.get("highlights") or []
    half_segments_by_vid = inputs["half_segments_by_vid"]

    match_id = report.match_id
    away_team = str(mi.get("away_team") or "")
    home_team = str(mi.get("home_team") or "")
    away_score = mi.get("away_score")
    home_score = mi.get("home_score")
    match_date_iso = str(mi.get("match_date_iso") or "")
    match_time = str(mi.get("match_time") or "")
    venue = str(mi.get("venue") or "")
    team_name = str(mi.get("team_name") or "")

    pirate_side, _ = resolve_pirate_side(team_name, away_team, home_team)
    top_role_badge = "海盜打席" if pirate_side == "away" else ("海盜守備・投球" if pirate_side == "home" else "客隊進攻")
    bot_role_badge = "海盜打席" if pirate_side == "home" else ("海盜守備・投球" if pirate_side == "away" else "主隊進攻")

    # 依 (inning, half_side, event_index) 建立片段索引與異常索引
    clips_by_key: dict[tuple[int, str, int], list[dict[str, Any]]] = {}
    clip_type_counts = {"batting": 0, "pitching": 0, "fielding": 0, "baserunning": 0}
    for c in clips:
        k = (int(c["inning"]), str(c["half_side"]), int(c["event_index"]))
        clips_by_key.setdefault(k, []).append(c)
        ct = str(c.get("clip_type") or "")
        if ct in clip_type_counts:
            clip_type_counts[ct] += 1

    findings_by_key: dict[tuple[int, str, int], list[AuditFinding]] = {}
    for f in report.findings:
        k = (f.inning, f.half_side, f.event_index)
        findings_by_key.setdefault(k, []).append(f)

    missing_set = set(report.missing_clip_keys)

    # Scorebug 半局區間參考映射
    sb_ref_by_label: dict[str, dict[str, Any]] = {}
    for vid in report.video_ids:
        for seg in half_segments_by_vid.get(vid, []):
            lbl = str(seg.get("half_label") or "")
            if lbl and lbl not in sb_ref_by_label:
                sb_ref_by_label[lbl] = seg

    # 將 half_innings 依 inning 組成「左欄上半局 / 右欄下半局」的逐局對照列
    innings_map: dict[int, dict[str, Optional[dict[str, Any]]]] = {}
    for h in parsed_page.get("half_innings") or []:
        in_num = int(h["inning"])
        hside = str(h["half_side"])
        innings_map.setdefault(in_num, {"TOP": None, "BOT": None})[hside] = h

    def _render_half_column(half_obj: Optional[dict[str, Any]], expected_side: str, in_num: int) -> str:
        if half_obj is None:
            hlabel = half_label_zh(in_num, expected_side)
            return (
                '<section class="half-card half-empty">'
                f'<header class="half-header"><h3>{html_lib.escape(hlabel)}</h3>'
                '<span class="role-badge role-none">未進行／無紀錄</span></header>'
                '<p class="half-empty-note">無此半局文字紀錄。</p>'
                "</section>"
            )

        hlabel = str(half_obj["half_label"])
        hside = str(half_obj["half_side"])
        role_text = top_role_badge if hside == "TOP" else bot_role_badge
        role_cls = "role-bat" if ((hside == "TOP" and pirate_side == "away") or (hside == "BOT" and pirate_side == "home")) else "role-def"

        sb_seg = sb_ref_by_label.get(hlabel)
        if sb_seg:
            sb_st = fmt_mmss(int(sb_seg["start_sec"]))
            sb_en = fmt_mmss(int(sb_seg["end_sec"]))
            sb_cnt = int(sb_seg.get("sample_count", 0))
            if sb_seg.get("is_interpolated"):
                sb_badge = f"Scorebug 插值 {sb_st}–{sb_en}"
            else:
                sb_badge = f"Scorebug {sb_st}–{sb_en} ({sb_cnt}幀)"
        else:
            sb_badge = "無 Scorebug 參考"

        ev_items_html: list[str] = []
        for ev in half_obj.get("events") or []:
            ev_idx = int(ev["event_index"])
            k = (in_num, hside, ev_idx)
            ev_clips = clips_by_key.get(k, [])
            ev_findings = findings_by_key.get(k, [])
            is_missing = k in missing_set

            row_sev_cls = ""
            if any(f.severity == "error" for f in ev_findings):
                row_sev_cls = " has-error"
            elif any(f.severity == "warning" for f in ev_findings):
                row_sev_cls = " has-warning"
            elif ev_findings:
                row_sev_cls = " has-info"

            pills_html = "".join(_render_clip_pill(c, match_id, in_num, hside) for c in ev_clips)
            missing_html = '<span class="missing-clip-badge">⚠ 無影片片段</span>' if (is_missing and not ev_clips) else ""

            inline_alerts = ""
            if ev_findings:
                alert_items = "".join(
                    f'<li class="inline-alert sev-{html_lib.escape(f.severity)}">'
                    f'<strong>[{html_lib.escape(_SEV_LABEL.get(f.severity, f.severity))}] {html_lib.escape(f.title)}</strong>：'
                    f'{html_lib.escape(f.detail)}'
                    f"</li>"
                    for f in ev_findings
                )
                inline_alerts = f'<ul class="inline-alerts">{alert_items}</ul>'

            ev_items_html.append(
                f'<li id="ev-{in_num}-{hside}-{ev_idx}" class="pbp-event{row_sev_cls}">'
                '<div class="ev-line">'
                f'<span class="ev-index">#{ev_idx:02d}</span>'
                f'<span class="ev-text">{ev["html"]}</span>'
                f'<span class="ev-clips">{pills_html}{missing_html}</span>'
                "</div>"
                f"{inline_alerts}"
                "</li>"
            )

        return (
            f'<section class="half-card">'
            f'<header class="half-header">'
            f'<h3>{html_lib.escape(hlabel)}</h3>'
            f'<div class="half-badges">'
            f'<span class="role-badge {role_cls}">{html_lib.escape(role_text)}</span>'
            f'<span class="sb-badge">{html_lib.escape(sb_badge)}</span>'
            f"</div>"
            f"</header>"
            f'<ol class="pbp-list">{"".join(ev_items_html)}</ol>'
            f"</section>"
        )

    innings_rows_html: list[str] = []
    for in_num in sorted(innings_map.keys()):
        pair = innings_map[in_num]
        innings_rows_html.append(
            '<div class="inning-row">'
            f'{_render_half_column(pair["TOP"], "TOP", in_num)}'
            f'{_render_half_column(pair["BOT"], "BOT", in_num)}'
            "</div>"
        )

    # 外部連結列
    ext_links: list[str] = []
    for label, url in (
        ("官網攻守數據", mi.get("boxscore_url")),
        ("官網文字紀錄", mi.get("pbp_url")),
        ("官網戰況表", mi.get("summary_url")),
    ):
        if url:
            ext_links.append(
                f'<a class="ext-pill" href="{html_lib.escape(str(url))}" target="_blank" rel="noopener noreferrer">{html_lib.escape(label)}</a>'
            )
    for v in videos:
        vid = str(v["video_id"])
        dur = f" ({fmt_mmss(int(v['duration_sec']))})" if v.get("duration_sec") else ""
        v_url = str(v.get("video_url") or f"https://www.youtube.com/watch?v={vid}")
        ext_links.append(
            f'<a class="ext-pill ext-yt" href="{html_lib.escape(v_url)}" target="_blank" rel="noopener noreferrer">'
            f"YouTube 完整賽事{html_lib.escape(dur)}</a>"
        )
    hl_links_html = _render_highlight_links_html(highlights)
    if hl_links_html:
        ext_links.append(hl_links_html)

    recs_html = ""
    if report.pipeline_recommendations:
        rec_items = "".join(
            "<li>"
            f"<strong>{html_lib.escape(r['track'])}</strong>：{html_lib.escape(r['issue'])}。"
            f"<div class=\"rec-suggest\">建議：{html_lib.escape(r['suggestion'])}</div>"
            "</li>"
            for r in report.pipeline_recommendations
        )
        recs_html = f'<ul class="rec-list">{rec_items}</ul>'
    else:
        recs_html = "<p>本場未偵測到需要回頭修正三軌管線的系統性異常。</p>"

    sc = report.summary_counts
    site_id_disp = report.site_match_id or str(match_id)
    page_title = f"{match_date_iso} {away_team} vs {home_team}｜逐打席文字紀錄與影片審核 (Gameday)"
    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    return f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <meta name="color-scheme" content="light dark">
  <title>{html_lib.escape(page_title)}</title>
  <style>
    :root {{
      color-scheme: light dark;

      --bg-light: #f6f8fb;
      --bg-dark: #0f141c;
      --surface-light: #ffffff;
      --surface-dark: #18202c;
      --surface-alt-light: #eef2f7;
      --surface-alt-dark: #202a3a;
      --text-light: #142030;
      --text-dark: #e8eef6;
      --muted-light: #516075;
      --muted-dark: #9fb0c7;
      --border-light: #d5deea;
      --border-dark: #2c394d;
      --accent-light: #0b5cab;
      --accent-dark: #58a6ff;

      --bat-bg-light: #e6f4ea;
      --bat-bg-dark: #133521;
      --bat-fg-light: #0e5a2b;
      --bat-fg-dark: #7ce2a1;

      --pitch-bg-light: #e8f0fe;
      --pitch-bg-dark: #172b4d;
      --pitch-fg-light: #13479a;
      --pitch-fg-dark: #8ab4f8;

      --field-bg-light: #f3e8fd;
      --field-bg-dark: #331c4a;
      --field-fg-light: #5c1e96;
      --field-fg-dark: #d7afff;

      --err-bg-light: #fdecea;
      --err-bg-dark: #3c1618;
      --err-fg-light: #a51d24;
      --err-fg-dark: #ff8b92;

      --warn-bg-light: #fff4e0;
      --warn-bg-dark: #3a2a0d;
      --warn-fg-light: #8a4b00;
      --warn-fg-dark: #ffd07b;

      --info-bg-light: #e7f3ff;
      --info-bg-dark: #142b42;
      --info-fg-light: #0c4d8c;
      --info-fg-dark: #8bc7ff;

      --bg: var(--bg-light);
      --surface: var(--surface-light);
      --surface-alt: var(--surface-alt-light);
      --text: var(--text-light);
      --muted: var(--muted-light);
      --border: var(--border-light);
      --accent: var(--accent-light);
      --bat-bg: var(--bat-bg-light);
      --bat-fg: var(--bat-fg-light);
      --pitch-bg: var(--pitch-bg-light);
      --pitch-fg: var(--pitch-fg-light);
      --field-bg: var(--field-bg-light);
      --field-fg: var(--field-fg-light);
      --err-bg: var(--err-bg-light);
      --err-fg: var(--err-fg-light);
      --warn-bg: var(--warn-bg-light);
      --warn-fg: var(--warn-fg-light);
      --info-bg: var(--info-bg-light);
      --info-fg: var(--info-fg-light);
    }}

    @media (prefers-color-scheme: dark) {{
      :root {{
        --bg: var(--bg-dark);
        --surface: var(--surface-dark);
        --surface-alt: var(--surface-alt-dark);
        --text: var(--text-dark);
        --muted: var(--muted-dark);
        --border: var(--border-dark);
        --accent: var(--accent-dark);
        --bat-bg: var(--bat-bg-dark);
        --bat-fg: var(--bat-fg-dark);
        --pitch-bg: var(--pitch-bg-dark);
        --pitch-fg: var(--pitch-fg-dark);
        --field-bg: var(--field-bg-dark);
        --field-fg: var(--field-fg-dark);
        --err-bg: var(--err-bg-dark);
        --err-fg: var(--err-fg-dark);
        --warn-bg: var(--warn-bg-dark);
        --warn-fg: var(--warn-fg-dark);
        --info-bg: var(--info-bg-dark);
        --info-fg: var(--info-fg-dark);
      }}
    }}

    @supports (color: light-dark(white, black)) {{
      :root {{
        --bg: light-dark(var(--bg-light), var(--bg-dark));
        --surface: light-dark(var(--surface-light), var(--surface-dark));
        --surface-alt: light-dark(var(--surface-alt-light), var(--surface-alt-dark));
        --text: light-dark(var(--text-light), var(--text-dark));
        --muted: light-dark(var(--muted-light), var(--muted-dark));
        --border: light-dark(var(--border-light), var(--border-dark));
        --accent: light-dark(var(--accent-light), var(--accent-dark));
        --bat-bg: light-dark(var(--bat-bg-light), var(--bat-bg-dark));
        --bat-fg: light-dark(var(--bat-fg-light), var(--bat-fg-dark));
        --pitch-bg: light-dark(var(--pitch-bg-light), var(--pitch-bg-dark));
        --pitch-fg: light-dark(var(--pitch-fg-light), var(--pitch-fg-dark));
        --field-bg: light-dark(var(--field-bg-light), var(--field-bg-dark));
        --field-fg: light-dark(var(--field-fg-light), var(--field-fg-dark));
        --err-bg: light-dark(var(--err-bg-light), var(--err-bg-dark));
        --err-fg: light-dark(var(--err-fg-light), var(--err-fg-dark));
        --warn-bg: light-dark(var(--warn-bg-light), var(--warn-bg-dark));
        --warn-fg: light-dark(var(--warn-fg-light), var(--warn-fg-dark));
        --info-bg: light-dark(var(--info-bg-light), var(--info-bg-dark));
        --info-fg: light-dark(var(--info-fg-light), var(--info-fg-dark));
      }}
    }}

    *, *::before, *::after {{ box-sizing: border-box; }}

    body {{
      margin: 0;
      font-family: "Noto Sans TC", "Microsoft JhengHei", system-ui, -apple-system, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.6;
    }}

    .visually-hidden:where(:not(:focus-within, :active)) {{
      position: absolute !important;
      clip-path: inset(50%) !important;
      overflow: hidden !important;
      width: 1px !important;
      height: 1px !important;
      margin: -1px !important;
      padding: 0 !important;
      border: 0 !important;
      white-space: nowrap !important;
    }}

    .skip-link:focus-visible {{
      position: fixed;
      inset-block-start: 0.75rem;
      inset-inline-start: 0.75rem;
      z-index: 100;
      padding: 0.5rem 0.9rem;
      background: var(--accent);
      color: #ffffff;
      border-radius: 6px;
      text-decoration: none;
      font-weight: 700;
    }}

    :where(a:any-link, button, summary, [tabindex]):focus-visible {{
      outline: 3px solid var(--accent);
      outline-offset: 2px;
    }}

    .container {{
      max-inline-size: 1360px;
      margin-inline: auto;
      padding: 1.25rem 1rem 3rem;
    }}

    .hero-header {{
      background: var(--surface);
      border-bottom: 1px solid var(--border);
      padding-block: 1.25rem;
    }}

    .hero-inner {{
      max-inline-size: 1360px;
      margin-inline: auto;
      padding-inline: 1rem;
    }}

    .league-kicker {{
      margin: 0 0 0.25rem;
      color: var(--muted);
      font-size: 0.95rem;
      font-weight: 600;
    }}

    h1 {{
      margin: 0;
      font-size: clamp(1.35rem, 2.5vw, 1.9rem);
      line-height: 1.3;
    }}

    .match-meta {{
      display: flex;
      flex-wrap: wrap;
      gap: 0.6rem 1.2rem;
      margin-block: 0.5rem 0.9rem;
      color: var(--muted);
      font-size: 0.92rem;
    }}

    .ext-links {{
      display: flex;
      flex-wrap: wrap;
      gap: 0.5rem;
    }}

    .ext-pill {{
      display: inline-flex;
      align-items: center;
      min-block-size: 32px;
      padding: 0.25rem 0.75rem;
      border-radius: 999px;
      border: 1px solid var(--border);
      background: var(--surface-alt);
      color: var(--text);
      text-decoration: none;
      font-size: 0.88rem;
      font-weight: 600;
    }}

    .ext-pill.ext-yt {{
      background: var(--err-bg);
      color: var(--err-fg);
      border-color: transparent;
    }}

{_HIGHLIGHT_PILL_CSS}

    section.card-section {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 1.1rem 1.2rem;
      margin-block-start: 1.25rem;
    }}

    h2 {{
      margin: 0 0 0.85rem;
      font-size: 1.2rem;
      border-bottom: 2px solid var(--border);
      padding-bottom: 0.45rem;
    }}

    h3 {{
      margin: 0;
      font-size: 1.05rem;
    }}

    .overview-grid {{
      display: grid;
      grid-template-columns: minmax(0, 1fr);
      gap: 1rem;
    }}

    @media (min-width: 960px) {{
      .overview-grid {{
        grid-template-columns: minmax(0, 1.05fr) minmax(0, 1.25fr);
        align-items: start;
      }}
    }}

    .lineups-grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(230px, 1fr));
      gap: 0.85rem;
    }}

    .table-wrapper {{
      overflow: auto;
      max-inline-size: 100%;
      container-type: inline-size;
      border: 1px solid var(--border);
      border-radius: 8px;
      background: var(--surface);
    }}

    table {{
      width: 100%;
      border-collapse: separate;
      border-spacing: 0;
      font-size: 0.9rem;
    }}

    caption {{
      text-align: left;
      font-weight: 700;
      padding: 0.5rem 0.7rem;
      background: var(--surface-alt);
      border-bottom: 1px solid var(--border);
    }}

    th, td {{
      padding: 0.45rem 0.6rem;
      border-bottom: 1px solid var(--border);
      border-right: 1px solid var(--border);
      vertical-align: top;
      text-align: left;
    }}

    thead th {{
      position: sticky;
      inset-block-start: 0;
      z-index: 1;
      background: var(--surface-alt);
      font-weight: 700;
    }}

    tbody th {{
      position: sticky;
      inset-inline-start: 0;
      background: var(--surface);
      font-weight: 700;
      white-space: nowrap;
    }}

    .score-table th, .score-table td {{
      text-align: center;
      white-space: nowrap;
    }}
    .score-table th:first-child, .score-table tbody th {{
      text-align: left;
    }}
    .score-table tfoot td {{
      text-align: left;
      font-size: 0.85rem;
      color: var(--muted);
      background: var(--surface-alt);
    }}

    .kpi-grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
      gap: 0.75rem;
      margin-block-end: 1rem;
    }}

    .kpi-card {{
      background: var(--surface-alt);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 0.7rem 0.85rem;
      display: flex;
      flex-direction: column;
      gap: 0.15rem;
    }}

    .kpi-label {{
      font-size: 0.82rem;
      color: var(--muted);
    }}

    .kpi-value {{
      font-size: 1.45rem;
      font-weight: 800;
      line-height: 1.2;
    }}

    .kpi-sub {{
      font-size: 0.8rem;
      color: var(--muted);
    }}

    .filter-toolbar {{
      display: flex;
      flex-wrap: wrap;
      gap: 0.5rem;
      margin-block-end: 0.85rem;
    }}

    .filter-btn {{
      min-block-size: 32px;
      padding: 0.25rem 0.75rem;
      border-radius: 999px;
      border: 1px solid var(--border);
      background: var(--surface-alt);
      color: var(--text);
      font: inherit;
      font-size: 0.88rem;
      font-weight: 600;
      cursor: pointer;
    }}

    .filter-btn[aria-pressed="true"] {{
      background: var(--accent);
      color: #ffffff;
      border-color: var(--accent);
    }}

    .audit-table-wrapper {{
      max-block-size: min(520px, 75vh);
    }}

    .audit-table {{
      --label-1: "半局事件";
      --label-2: "等級";
      --label-3: "現行時間與軌道";
      --label-4: "異常說明";
      --label-5: "三軌辨識根因與建議";
    }}

    @container (width < 680px) {{
      .audit-table,
      .audit-table thead,
      .audit-table tbody,
      .audit-table tr,
      .audit-table th,
      .audit-table td {{
        display: block;
      }}
      .audit-table thead {{
        display: none;
      }}
      .audit-table tr {{
        margin: 0.65rem;
        border: 1px solid var(--border);
        border-radius: 8px;
        overflow: hidden;
      }}
      .audit-table tbody th {{
        position: sticky;
        inset-block-start: 0;
        z-index: 2;
        background: var(--surface-alt);
      }}
      .audit-table td {{
        border-right: none;
      }}
      .audit-table td:nth-child(2)::before {{ content: var(--label-2) "："; font-weight: 700; }}
      .audit-table td:nth-child(3)::before {{ content: var(--label-3) "："; font-weight: 700; }}
      .audit-table td:nth-child(4)::before {{ content: var(--label-4) "："; font-weight: 700; display: block; }}
      .audit-table td:nth-child(5)::before {{ content: var(--label-5) "："; font-weight: 700; display: block; }}
    }}

    .sev-badge {{
      display: inline-block;
      padding: 0.15rem 0.5rem;
      border-radius: 6px;
      font-size: 0.8rem;
      font-weight: 700;
      white-space: nowrap;
    }}

    .sev-error {{ background: var(--err-bg); color: var(--err-fg); }}
    .sev-warning {{ background: var(--warn-bg); color: var(--warn-fg); }}
    .sev-info {{ background: var(--info-bg); color: var(--info-fg); }}

    .audit-detail, .audit-hint {{
      font-size: 0.86rem;
      color: var(--muted);
      margin-top: 0.2rem;
    }}

    .mono-cell {{
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 0.83rem;
      white-space: nowrap;
    }}

    .jump-link {{
      color: var(--accent);
      text-decoration: none;
      font-weight: 700;
    }}
    .jump-link:hover {{ text-decoration: underline; }}

    .pbp-columns-header {{
      display: none;
    }}
    @media (min-width: 900px) {{
      .pbp-columns-header {{
        display: grid;
        grid-template-columns: repeat(2, minmax(0, 1fr));
        gap: 1rem;
        text-align: center;
        font-weight: 800;
        font-size: 1.05rem;
        margin-block-end: 0.75rem;
        padding: 0.4rem 0;
        background: var(--surface-alt);
        border-radius: 8px;
      }}
    }}

    .inning-row {{
      display: grid;
      grid-template-columns: minmax(0, 1fr);
      gap: 1rem;
      margin-block-end: 1.15rem;
    }}

    @media (min-width: 900px) {{
      .inning-row {{
        grid-template-columns: repeat(2, minmax(0, 1fr));
      }}
    }}

    .half-card {{
      border: 1px solid var(--border);
      border-radius: 10px;
      background: var(--surface);
      overflow: hidden;
    }}

    .half-header {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 0.45rem;
      padding: 0.6rem 0.85rem;
      background: var(--surface-alt);
      border-bottom: 1px solid var(--border);
    }}

    .half-badges {{
      display: flex;
      flex-wrap: wrap;
      gap: 0.35rem;
      align-items: center;
    }}

    .role-badge, .sb-badge {{
      display: inline-block;
      padding: 0.12rem 0.5rem;
      border-radius: 999px;
      font-size: 0.78rem;
      font-weight: 700;
    }}

    .role-bat {{ background: var(--bat-bg); color: var(--bat-fg); }}
    .role-def {{ background: var(--pitch-bg); color: var(--pitch-fg); }}
    .role-none {{ background: var(--surface); color: var(--muted); border: 1px solid var(--border); }}
    .sb-badge {{ background: var(--surface); color: var(--muted); border: 1px solid var(--border); }}

    .half-empty-note {{
      padding: 0.85rem;
      margin: 0;
      color: var(--muted);
      font-size: 0.9rem;
    }}

    ol.pbp-list {{
      list-style: none;
      margin: 0;
      padding: 0;
    }}

    li.pbp-event {{
      padding: 0.55rem 0.8rem;
      border-bottom: 1px solid var(--border);
      transition: background-color 0.25s ease;
    }}
    li.pbp-event:last-child {{ border-bottom: none; }}
    li.pbp-event.has-error {{ border-inline-start: 4px solid var(--err-fg); background: color-mix(in srgb, var(--err-bg) 42%, transparent); }}
    li.pbp-event.has-warning {{ border-inline-start: 4px solid var(--warn-fg); background: color-mix(in srgb, var(--warn-bg) 38%, transparent); }}
    li.pbp-event.has-info {{ border-inline-start: 4px solid var(--info-fg); }}
    li.pbp-event.is-highlighted {{ outline: 3px solid var(--accent); outline-offset: -3px; }}

    .ev-line {{
      display: flex;
      flex-wrap: wrap;
      align-items: baseline;
      gap: 0.35rem 0.5rem;
    }}

    .ev-index {{
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 0.78rem;
      color: var(--muted);
      min-inline-size: 2.1rem;
    }}

    .ev-text {{
      flex: 1 1 220px;
    }}

    .ev-clips {{
      display: inline-flex;
      flex-wrap: wrap;
      gap: 0.35rem;
      align-items: center;
    }}

    .clip-item {{
      display: inline-flex;
      align-items: stretch;
      border-radius: 7px;
      overflow: hidden;
      border: 1px solid var(--border);
    }}

    .clip-link {{
      display: inline-flex;
      align-items: center;
      gap: 0.3rem;
      min-block-size: 26px;
      padding: 0.15rem 0.55rem;
      font-size: 0.81rem;
      font-weight: 700;
      text-decoration: none;
    }}

    .clip-link:hover {{ text-decoration: underline; }}
    .clip-type-batting {{ background: var(--bat-bg); color: var(--bat-fg); }}
    .clip-type-pitching {{ background: var(--pitch-bg); color: var(--pitch-fg); }}
    .clip-type-fielding {{ background: var(--field-bg); color: var(--field-fg); }}

    .clip-meta {{
      font-weight: 500;
      opacity: 0.9;
      font-size: 0.76rem;
    }}

    .copy-override-btn {{
      display: none;
      min-block-size: 26px;
      padding: 0.12rem 0.45rem;
      border: none;
      border-inline-start: 1px solid var(--border);
      background: var(--surface-alt);
      color: var(--text);
      font: inherit;
      font-size: 0.74rem;
      cursor: pointer;
    }}

    :root[data-debug="1"] .copy-override-btn {{
      display: inline-flex;
      align-items: center;
    }}

    .copy-override-btn:hover {{
      background: var(--accent);
      color: #ffffff;
    }}

    .missing-clip-badge {{
      display: inline-flex;
      align-items: center;
      min-block-size: 24px;
      padding: 0.1rem 0.5rem;
      border-radius: 6px;
      background: var(--warn-bg);
      color: var(--warn-fg);
      font-size: 0.8rem;
      font-weight: 700;
    }}

    ul.inline-alerts {{
      list-style: none;
      margin: 0.4rem 0 0 2.4rem;
      padding: 0;
      display: flex;
      flex-direction: column;
      gap: 0.25rem;
    }}

    li.inline-alert {{
      padding: 0.25rem 0.55rem;
      border-radius: 6px;
      font-size: 0.82rem;
    }}

    details.audit-details > summary,
    details.rec-details > summary {{
      cursor: pointer;
      font-weight: 700;
      padding: 0.35rem 0;
    }}

    details.audit-details[open] > summary {{
      margin-block-end: 0.85rem;
    }}

    ul.rec-list {{
      margin: 0.5rem 0 0;
      padding-inline-start: 1.3rem;
      display: flex;
      flex-direction: column;
      gap: 0.55rem;
    }}

    .rec-suggest {{
      font-size: 0.9rem;
      color: var(--muted);
      margin-top: 0.15rem;
    }}

    footer.page-footer {{
      margin-block-start: 1.5rem;
      text-align: center;
      color: var(--muted);
      font-size: 0.85rem;
    }}

    @media (pointer: coarse) {{
      .clip-link, .copy-override-btn, .filter-btn, .ext-pill {{
        min-block-size: 36px;
      }}
    }}

    @media (prefers-reduced-motion: reduce) {{
      li.pbp-event {{ transition: none; }}
    }}
  </style>
</head>
<body>
  <a href="#main-content" class="skip-link visually-hidden">跳至主要內容</a>

  <header class="hero-header">
    <div class="hero-inner">
      <p class="league-kicker">{html_lib.escape(str(parsed_page.get("league_heading") or ""))}</p>
      <h1 id="main-content" tabindex="-1">
        {html_lib.escape(away_team)} {html_lib.escape(str(away_score if away_score is not None else ""))} － {html_lib.escape(str(home_score if home_score is not None else ""))} {html_lib.escape(home_team)}
      </h1>
      <div class="match-meta">
        <span>比賽日期：{html_lib.escape(match_date_iso)} {html_lib.escape(match_time)}</span>
        <span>場地：{html_lib.escape(venue or "未提供")}</span>
        <span>內部編號：match_id={match_id} / 官網 id={html_lib.escape(site_id_disp)} (game_id={report.league_id})</span>
      </div>
      <nav aria-label="賽事相關外部連結" class="ext-links">
        {"".join(ext_links)}
      </nav>
    </div>
  </header>

  <main class="container">
    <section class="card-section" aria-labelledby="sec-overview">
      <h2 id="sec-overview">賽事比數與先發打序</h2>
      <div class="overview-grid">
        <div>{_render_scoreboard_table(parsed_page.get("scoreboard") or {})}</div>
        <div>{_render_lineups_section(parsed_page.get("lineups") or [])}</div>
      </div>
    </section>

    <section class="card-section" aria-labelledby="sec-audit">
      <h2 id="sec-audit">全場時間軸審核總覽</h2>
      <details class="audit-details">
        <summary>展開全場時間軸審核總覽（事件 {sc.get("total_events", 0)} · 影片片段 {sc.get("total_clips", 0)} · 錯誤 {sc.get("error", 0)} · 警告 {sc.get("warning", 0)} · 提示 {sc.get("info", 0)}）</summary>
        <div class="kpi-grid">
          <article class="kpi-card">
            <span class="kpi-label">文字紀錄總事件</span>
            <strong class="kpi-value">{sc.get("total_events", 0)}</strong>
            <span class="kpi-sub">已對應影片事件：{sc.get("linked_events", 0)}</span>
          </article>
          <article class="kpi-card">
            <span class="kpi-label">資料庫影片片段數</span>
            <strong class="kpi-value">{sc.get("total_clips", 0)}</strong>
            <span class="kpi-sub">打擊 {clip_type_counts["batting"]} · 投球 {clip_type_counts["pitching"]} · 守備 {clip_type_counts["fielding"]} · 跑壘 {clip_type_counts["baserunning"]}</span>
          </article>
          <article class="kpi-card">
            <span class="kpi-label">⛔ 嚴重錯誤 (Error)</span>
            <strong class="kpi-value">{sc.get("error", 0)}</strong>
            <span class="kpi-sub">物理衝突／換局過短／壓縮</span>
          </article>
          <article class="kpi-card">
            <span class="kpi-label">⚠ 警告 (Warning)</span>
            <strong class="kpi-value">{sc.get("warning", 0)}</strong>
            <span class="kpi-sub">含早標／越界／無片段事件 {sc.get("missing_clips", 0)} 筆</span>
          </article>
          <article class="kpi-card">
            <span class="kpi-label">ℹ 一致性提示 (Info)</span>
            <strong class="kpi-value">{sc.get("info", 0)}</strong>
            <span class="kpi-sub">接傳參與／細部提醒</span>
          </article>
        </div>

        <div class="filter-toolbar" role="group" aria-label="審核等級篩選">
          <button type="button" class="filter-btn" data-filter="all" aria-pressed="true">全部 ({len(report.findings)})</button>
          <button type="button" class="filter-btn" data-filter="error" aria-pressed="false">錯誤 ({sc.get("error", 0)})</button>
          <button type="button" class="filter-btn" data-filter="warning" aria-pressed="false">警告 ({sc.get("warning", 0)})</button>
          <button type="button" class="filter-btn" data-filter="info" aria-pressed="false">提示 ({sc.get("info", 0)})</button>
        </div>

        {_render_audit_table(report.findings, clips_by_key)}
      </details>
    </section>

    <section class="card-section" aria-labelledby="sec-pbp">
      <h2 id="sec-pbp">上下半局逐打席文字紀錄與影片連結</h2>
      <div class="pbp-columns-header" aria-hidden="true">
        <div>{html_lib.escape(away_team)}（上半局・{html_lib.escape(top_role_badge)}）</div>
        <div>{html_lib.escape(home_team)}（下半局・{html_lib.escape(bot_role_badge)}）</div>
      </div>
      {"".join(innings_rows_html)}
    </section>

    <section class="card-section" aria-labelledby="sec-recs">
      <h2 id="sec-recs">對三軌影片片段辨識邏輯之檢討與改進建議</h2>
      <details class="rec-details">
        <summary>檢視本場審核萃取出之系統性根因與修正建議</summary>
        {recs_html}
      </details>
    </section>
  </main>

  <footer class="page-footer">
    <p>台中小海盜數據庫 · 單場文字紀錄複刻與三軌時間軸審核頁 · 產出時間：{html_lib.escape(generated_at)}</p>
    <p>開發者除錯：於網址尾端加上 <code>?debug=1</code> 可展開審核總覽並顯示複製覆寫 CSV 按鈕。</p>
  </footer>

  <div class="visually-hidden" role="status" aria-live="polite" id="copy-status"></div>

  <script>
    (function () {{
      var isDebug = new URLSearchParams(window.location.search).get('debug') === '1';
      if (isDebug) {{
        document.documentElement.setAttribute('data-debug', '1');
        document.querySelectorAll('details.audit-details, details.rec-details').forEach(function (el) {{
          el.open = true;
        }});
      }}

      var filterButtons = document.querySelectorAll('.filter-btn');
      var auditRows = document.querySelectorAll('.audit-row');
      filterButtons.forEach(function (btn) {{
        btn.addEventListener('click', function () {{
          var mode = btn.getAttribute('data-filter') || 'all';
          filterButtons.forEach(function (other) {{
            other.setAttribute('aria-pressed', other === btn ? 'true' : 'false');
          }});
          auditRows.forEach(function (row) {{
            var sev = row.getAttribute('data-severity');
            row.hidden = (mode !== 'all' && sev !== mode);
          }});
        }});
      }});

      var statusEl = document.getElementById('copy-status');
      document.querySelectorAll('.copy-override-btn').forEach(function (btn) {{
        btn.addEventListener('click', function () {{
          var csv = btn.getAttribute('data-csv') || '';
          if (!csv) return;
          var done = function () {{
            var oldText = btn.textContent;
            btn.textContent = '已複製';
            if (statusEl) statusEl.textContent = '已複製覆寫 CSV 列至剪貼簿：' + csv;
            setTimeout(function () {{ btn.textContent = oldText; }}, 1600);
          }};
          if (navigator.clipboard && navigator.clipboard.writeText) {{
            navigator.clipboard.writeText(csv).then(done).catch(function () {{}});
          }} else {{
            var ta = document.createElement('textarea');
            ta.value = csv;
            document.body.appendChild(ta);
            ta.select();
            try {{ document.execCommand('copy'); done(); }} catch (e) {{}}
            document.body.removeChild(ta);
          }}
        }});
      }});

      document.querySelectorAll('.jump-link').forEach(function (link) {{
        link.addEventListener('click', function () {{
          var id = (link.getAttribute('href') || '').replace(/^#/, '');
          var target = id ? document.getElementById(id) : null;
          if (!target) return;
          document.querySelectorAll('.pbp-event.is-highlighted').forEach(function (el) {{
            el.classList.remove('is-highlighted');
          }});
          target.classList.add('is-highlighted');
          setTimeout(function () {{ target.classList.remove('is-highlighted'); }}, 2400);
        }});
      }});
    }})();
  </script>
</body>
</html>
"""


def generate_pbp_review(
    db_path: Path = DEFAULT_DB_PATH,
    match_id: Optional[int] = None,
    site_match_id: Optional[str] = None,
    game_id: Optional[str] = None,
    html_dir: Path = DEFAULT_HTML_DIR,
    output_dir: Optional[Path] = None,
    out_path: Optional[Path] = None,
    write_audit_json: bool = True,
    html_output_dir: Path = DEFAULT_GAMEDAY_DIR,
    audit_output_dir: Path = DEFAULT_AUDIT_DIR,
    conn: Optional[sqlite3.Connection] = None,
) -> tuple[Path, Optional[Path], MatchAuditReport]:
    """產出單場複刻文字紀錄＋影片連結審核網頁與選用 JSON 報表。"""
    own_conn = conn is None
    active_conn = conn or get_readonly_connection(db_path)
    try:
        mid = _resolve_match_id_from_args(active_conn, match_id, site_match_id, game_id)
        inputs, report = audit_match(active_conn, mid)
    finally:
        if own_conn:
            active_conn.close()

    mi = inputs["match_info"]
    resolved_site_id = report.site_match_id or str(mid)
    resolved_game_id = str(mi.get("league_id") or game_id or "0")
    stem = build_gameday_stem(resolved_game_id, resolved_site_id, mi["team_id"])

    target_html_dir = output_dir if output_dir is not None else html_output_dir
    target_audit_dir = output_dir if output_dir is not None else audit_output_dir
    final_html_path = out_path or (target_html_dir / f"{stem}.html")

    cached_html_path = html_dir / f"{resolved_game_id}_{resolved_site_id}_text.html"
    if cached_html_path.exists():
        parsed_page = _parse_cached_show_text_page(
            cached_html_path.read_text(encoding="utf-8", errors="replace"),
            mi,
        )
    else:
        parsed_page = None
        for existing_candidate in (final_html_path, html_output_dir / f"{stem}.html"):
            if existing_candidate.exists():
                candidate_parsed = _parse_existing_gameday_page(
                    existing_candidate.read_text(encoding="utf-8", errors="replace"),
                    mi,
                )
                candidate_ev_count = sum(len(h["events"]) for h in candidate_parsed.get("half_innings") or [])
                if candidate_ev_count == len(inputs["events"]):
                    parsed_page = candidate_parsed
                    break
        if parsed_page is None:
            parsed_page = _fallback_parse_from_db(mi, inputs["lineups"], inputs["events"])

    # 驗證 HTML 拆行與 DB match_events 數量一致（若不一致不應靜默忽略）
    html_ev_count = sum(len(h["events"]) for h in parsed_page.get("half_innings") or [])
    db_ev_count = len(inputs["events"])
    if html_ev_count != db_ev_count:
        raise ValueError(
            f"本地快取拆行事件數 ({html_ev_count}) 與資料庫 match_events ({db_ev_count}) 不一致"
        )

    rendered_html = render_pbp_review_html(inputs, report, parsed_page)
    _write_text_if_changed(
        final_html_path,
        rendered_html,
        encoding="utf-8",
        normalize_fn=_normalize_review_html_for_diff,
    )

    audit_json_path: Optional[Path] = None
    if write_audit_json:
        if out_path is not None:
            audit_json_path = out_path.with_name(f"{out_path.stem}_audit.json")
        else:
            audit_json_path = target_audit_dir / f"{stem}_audit.json"
        _write_text_if_changed(
            audit_json_path,
            json.dumps(report.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    return final_html_path, audit_json_path, report


def generate_all_pbp_reviews(
    db_path: Path = DEFAULT_DB_PATH,
    html_dir: Path = DEFAULT_HTML_DIR,
    html_output_dir: Path = DEFAULT_GAMEDAY_DIR,
    audit_output_dir: Path = DEFAULT_AUDIT_DIR,
    write_audit_json: bool = True,
) -> dict[str, Any]:
    """批次產出資料庫全部有事件比賽的 Gameday 網頁、單場審核 JSON 與全庫彙總報表。"""
    conn = get_readonly_connection(db_path)
    try:
        rows = conn.execute(
            """
            SELECT m.id, m.team_id, m.league_id, m.match_date_iso, m.away_team, m.home_team,
                   m.away_score, m.home_score, m.pbp_url, m.boxscore_url, t.team_name,
                   (SELECT COUNT(*) FROM match_events me WHERE me.match_id = m.id) AS ev_cnt
            FROM matches m
            JOIN teams t ON m.team_id = t.team_id
            ORDER BY m.id ASC
            """
        ).fetchall()

        generated_rows: list[dict[str, Any]] = []
        skipped_matches: list[dict[str, Any]] = []

        for r in rows:
            mid = int(r["id"])
            ev_cnt = int(r["ev_cnt"])
            url = str(r["pbp_url"] or r["boxscore_url"] or "")
            m_site = re.search(r"[?&]id=(\d+)", url)
            site_id = m_site.group(1) if m_site else str(mid)

            if ev_cnt == 0:
                skipped_matches.append(
                    {
                        "match_id": mid,
                        "league_id": int(r["league_id"]),
                        "site_match_id": site_id,
                        "team_id": int(r["team_id"]),
                        "team_name": str(r["team_name"]),
                        "match_date_iso": r["match_date_iso"],
                        "away_team": str(r["away_team"]),
                        "home_team": str(r["home_team"]),
                        "reason": "no_match_events",
                    }
                )
                continue

            html_path, _, report = generate_pbp_review(
                db_path=db_path,
                match_id=mid,
                html_dir=html_dir,
                html_output_dir=html_output_dir,
                audit_output_dir=audit_output_dir,
                write_audit_json=write_audit_json,
                conn=conn,
            )
            sc = report.summary_counts
            generated_rows.append(
                {
                    "match_id": mid,
                    "league_id": int(r["league_id"]),
                    "site_match_id": site_id,
                    "team_id": int(r["team_id"]),
                    "team_name": str(r["team_name"]),
                    "match_date_iso": r["match_date_iso"],
                    "away_team": str(r["away_team"]),
                    "home_team": str(r["home_team"]),
                    "away_score": r["away_score"],
                    "home_score": r["home_score"],
                    "pirate_side": report.pirate_side,
                    "video_ids": ",".join(report.video_ids),
                    "total_events": sc.get("total_events", 0),
                    "total_clips": sc.get("total_clips", 0),
                    "linked_events": sc.get("linked_events", 0),
                    "error": sc.get("error", 0),
                    "warning": sc.get("warning", 0),
                    "info": sc.get("info", 0),
                    "missing_clips": sc.get("missing_clips", 0),
                    "html_file": html_path.name,
                    "gameday_url": f"./gameday/{html_path.name}",
                }
            )
    finally:
        conn.close()

    generated_rows.sort(
        key=lambda x: (
            -int(x["error"]),
            -int(x["warning"]),
            -int(x["missing_clips"]),
            -(int(str(x["match_date_iso"] or "").replace("-", "")) if x["match_date_iso"] else 0),
            int(x["match_id"]),
        )
    )

    totals = {
        "total_matches_in_db": len(generated_rows) + len(skipped_matches),
        "generated_matches": len(generated_rows),
        "skipped_matches": len(skipped_matches),
        "total_events": sum(int(x["total_events"]) for x in generated_rows),
        "total_clips": sum(int(x["total_clips"]) for x in generated_rows),
        "total_error": sum(int(x["error"]) for x in generated_rows),
        "total_warning": sum(int(x["warning"]) for x in generated_rows),
        "total_info": sum(int(x["info"]) for x in generated_rows),
        "total_missing_clips": sum(int(x["missing_clips"]) for x in generated_rows),
        "matches_with_error": sum(1 for x in generated_rows if int(x["error"]) > 0),
        "matches_clean": sum(1 for x in generated_rows if int(x["error"]) == 0 and int(x["warning"]) == 0),
    }

    summary_payload = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "totals": totals,
        "skipped_matches": skipped_matches,
        "matches": generated_rows,
    }

    audit_output_dir.mkdir(parents=True, exist_ok=True)
    summary_json_path = audit_output_dir / "all_matches_audit_summary.json"
    _write_text_if_changed(
        summary_json_path,
        json.dumps(summary_payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
        normalize_fn=_normalize_summary_json_for_diff,
    )

    summary_csv_path = audit_output_dir / "all_matches_audit_summary.csv"
    csv_fields = [
        "match_id",
        "league_id",
        "site_match_id",
        "team_id",
        "team_name",
        "match_date_iso",
        "away_team",
        "home_team",
        "away_score",
        "home_score",
        "pirate_side",
        "video_ids",
        "total_events",
        "total_clips",
        "linked_events",
        "error",
        "warning",
        "info",
        "missing_clips",
        "html_file",
        "gameday_url",
    ]
    csv_buf = io.StringIO()
    writer = csv.DictWriter(csv_buf, fieldnames=csv_fields)
    writer.writeheader()
    for row in generated_rows:
        writer.writerow(row)
    _write_text_if_changed(
        summary_csv_path,
        csv_buf.getvalue(),
        encoding="utf-8-sig",
        newline="",
    )

    return {
        "totals": totals,
        "summary_json_path": summary_json_path,
        "summary_csv_path": summary_csv_path,
        "skipped_matches": skipped_matches,
    }


_NAV_EXT_LINKS_RE = re.compile(
    r'(<nav\b[^>]*\bclass="[^"]*\bext-links\b[^"]*"[^>]*>)(.*?)(</nav>)',
    re.DOTALL | re.IGNORECASE,
)
_EXT_HL_LINK_RE = re.compile(
    r'<a\b[^>]*\bclass="[^"]*\bext-hl\b[^"]*"[^>]*>.*?</a>',
    re.DOTALL | re.IGNORECASE,
)
_EXT_YT_LINK_RE = re.compile(
    r'<a\b[^>]*\bclass="[^"]*\bext-yt\b[^"]*"[^>]*>.*?</a>',
    re.DOTALL | re.IGNORECASE,
)
_ANY_LINK_RE = re.compile(
    r'<a\b[^>]*>.*?</a>',
    re.DOTALL | re.IGNORECASE,
)
_EXT_YT_CSS_RE = re.compile(r"(\.ext-pill\.ext-yt\s*\{[^}]*\})")


def _patch_gameday_html_highlights(
    html_text: str,
    highlights: list[dict[str, Any]],
) -> str:
    """冪等更新既有 Gameday HTML 的賽事精華連結（緊接於 YouTube 完整賽事右方）與所需 CSS。"""
    m_nav = _NAV_EXT_LINKS_RE.search(html_text)
    if m_nav is None:
        return html_text

    nav_open, nav_inner, nav_close = m_nav.group(1), m_nav.group(2), m_nav.group(3)
    cleaned_inner = _EXT_HL_LINK_RE.sub("", nav_inner)
    hl_html = _render_highlight_links_html(highlights)

    if hl_html:
        yt_matches = list(_EXT_YT_LINK_RE.finditer(cleaned_inner))
        if yt_matches:
            insert_pos = yt_matches[-1].end()
            new_inner = f"{cleaned_inner[:insert_pos]}{hl_html}{cleaned_inner[insert_pos:]}"
        else:
            any_matches = list(_ANY_LINK_RE.finditer(cleaned_inner))
            if any_matches:
                insert_pos = any_matches[-1].end()
                new_inner = f"{cleaned_inner[:insert_pos]}{hl_html}{cleaned_inner[insert_pos:]}"
            else:
                m_trail = re.search(r"(\s*)$", cleaned_inner)
                trail = m_trail.group(1) if m_trail else ""
                head = cleaned_inner[: len(cleaned_inner) - len(trail)] if trail else cleaned_inner
                new_inner = f"{head}{hl_html}{trail}"
    else:
        new_inner = cleaned_inner

    patched_html = (
        f"{html_text[:m_nav.start()]}{nav_open}{new_inner}{nav_close}{html_text[m_nav.end():]}"
    )

    if hl_html and ".ext-pill.ext-hl" not in patched_html:
        if _EXT_YT_CSS_RE.search(patched_html):
            patched_html = _EXT_YT_CSS_RE.sub(
                lambda m: f"{m.group(1)}\n\n{_HIGHLIGHT_PILL_CSS}",
                patched_html,
                count=1,
            )
        elif "</style>" in patched_html:
            patched_html = patched_html.replace(
                "</style>",
                f"{_HIGHLIGHT_PILL_CSS}\n  </style>",
                1,
            )

    return patched_html


def sync_gameday_highlights(
    db_path: Path = DEFAULT_DB_PATH,
    gameday_dir: Path = DEFAULT_GAMEDAY_DIR,
) -> dict[str, int]:
    """就地同步所有既有 Gameday HTML 的賽事精華超連結，完整保留原始計分表、打序與審核資訊。"""
    if not gameday_dir.exists() or not gameday_dir.is_dir():
        return {"scanned": 0, "updated": 0, "with_highlights": 0}

    conn = get_readonly_connection(db_path)
    try:
        has_hl_tables = (
            conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name IN ('highlight_videos', 'match_highlights')"
            ).fetchone()[0]
            == 2
        )
        highlights_by_mid: dict[int, list[dict[str, Any]]] = {}
        if has_hl_tables:
            hl_rows = conn.execute(
                """
                SELECT mh.match_id, mh.video_id, mh.label, mh.sort_order,
                       hv.title AS video_title, hv.url AS video_url, hv.duration_sec
                FROM match_highlights mh
                JOIN highlight_videos hv ON mh.video_id = hv.video_id
                ORDER BY mh.match_id ASC, mh.sort_order ASC, mh.video_id ASC
                """
            ).fetchall()
            for r in hl_rows:
                highlights_by_mid.setdefault(int(r["match_id"]), []).append(dict(r))

        matches = conn.execute(
            """
            SELECT id, team_id, league_id, pbp_url, boxscore_url
            FROM matches
            ORDER BY id ASC
            """
        ).fetchall()
    finally:
        conn.close()

    scanned = 0
    updated = 0
    with_highlights = 0
    for m in matches:
        mid = int(m["id"])
        src_url = str(m["pbp_url"] or m["boxscore_url"] or "")
        m_site = re.search(r"[?&]id=(\d+)", src_url)
        site_id = m_site.group(1) if m_site else str(mid)
        stem = build_gameday_stem(m["league_id"], site_id, m["team_id"])
        html_path = gameday_dir / f"{stem}.html"
        if not html_path.exists():
            continue
        scanned += 1
        hl_list = highlights_by_mid.get(mid, [])
        if hl_list:
            with_highlights += 1
        original_html = html_path.read_text(encoding="utf-8", errors="replace")
        patched_html = _patch_gameday_html_highlights(original_html, hl_list)
        if _write_text_if_changed(html_path, patched_html, encoding="utf-8"):
            updated += 1

    return {
        "scanned": scanned,
        "updated": updated,
        "with_highlights": with_highlights,
    }


def main(argv: Optional[list[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="單場與全庫文字紀錄複刻網頁與影片審核產生器")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH, help="SQLite 資料庫路徑")
    parser.add_argument("--all", action="store_true", help="批次產出全庫所有有逐打席事件的比賽")
    parser.add_argument("--sync-highlights", action="store_true", help="就地同步既有 Gameday 網頁的賽事精華超連結")
    parser.add_argument("--match-id", type=int, default=None, help="資料庫內部 match_id")
    parser.add_argument("--match-ids", type=str, default=None, help="批次產出指定之 match_id 清單（逗號分隔）")
    parser.add_argument("--site-match-id", type=str, default=None, help="官網單場 id 參數（如 9685）")
    parser.add_argument("--game-id", type=str, default=None, help="官網聯賽 game_id 參數（如 468）")
    parser.add_argument("--html-dir", type=Path, default=DEFAULT_HTML_DIR, help="本地快取 HTML 目錄")
    parser.add_argument("--html-output-dir", type=Path, default=DEFAULT_GAMEDAY_DIR, help="輸出 Gameday HTML 目錄")
    parser.add_argument("--audit-output-dir", type=Path, default=DEFAULT_AUDIT_DIR, help="輸出審核報表 JSON/CSV 目錄")
    parser.add_argument("--output-dir", type=Path, default=None, help="同時指定單場 HTML 與 JSON 輸出目錄")
    parser.add_argument("--out", type=Path, default=None, help="指定單場完整 HTML 輸出路徑")
    parser.add_argument("--no-audit-json", action="store_true", help="不額外寫出 *_audit.json")
    args = parser.parse_args(argv)

    if args.sync_highlights:
        stats = sync_gameday_highlights(
            db_path=args.db,
            gameday_dir=args.output_dir or args.html_output_dir,
        )
        print(
            f"已完成 Gameday 賽事精華同步："
            f"掃描 {stats['scanned']} 份，含精華 {stats['with_highlights']} 份，更新 {stats['updated']} 份。"
        )
        return

    if args.all:
        res = generate_all_pbp_reviews(
            db_path=args.db,
            html_dir=args.html_dir,
            html_output_dir=args.output_dir or args.html_output_dir,
            audit_output_dir=args.output_dir or args.audit_output_dir,
            write_audit_json=not args.no_audit_json,
        )
        print(f"已完成全庫批次產出：{res['totals']}")
        print(f"全庫彙總 JSON：{res['summary_json_path']}")
        print(f"全庫彙總 CSV ：{res['summary_csv_path']}")
        return

    if args.match_ids:
        id_list = [int(x.strip()) for x in args.match_ids.split(",") if x.strip()]
        totals = {
            "matches": 0,
            "total_events": 0,
            "total_clips": 0,
            "error": 0,
            "warning": 0,
            "info": 0,
            "missing_clips": 0,
        }
        for mid in id_list:
            html_path, json_path, report = generate_pbp_review(
                db_path=args.db,
                match_id=mid,
                html_dir=args.html_dir,
                output_dir=args.output_dir,
                write_audit_json=not args.no_audit_json,
                html_output_dir=args.html_output_dir,
                audit_output_dir=args.audit_output_dir,
            )
            sc = report.summary_counts
            totals["matches"] += 1
            totals["total_events"] += int(sc.get("total_events", 0))
            totals["total_clips"] += int(sc.get("total_clips", 0))
            totals["error"] += int(sc.get("error", 0))
            totals["warning"] += int(sc.get("warning", 0))
            totals["info"] += int(sc.get("info", 0))
            totals["missing_clips"] += int(sc.get("missing_clips", 0))
            print(f"[match_id={mid}] 網頁={html_path} | 摘要={sc}")
        print(f"已完成 {totals['matches']} 場批次產出彙總：{totals}")
        return

    html_path, json_path, report = generate_pbp_review(
        db_path=args.db,
        match_id=args.match_id,
        site_match_id=args.site_match_id,
        game_id=args.game_id,
        html_dir=args.html_dir,
        output_dir=args.output_dir,
        out_path=args.out,
        write_audit_json=not args.no_audit_json,
        html_output_dir=args.html_output_dir,
        audit_output_dir=args.audit_output_dir,
    )
    print(f"已產出審核網頁：{html_path}")
    if json_path:
        print(f"已產出審核報表：{json_path}")
    print(f"審核摘要：{report.summary_counts}")


if __name__ == "__main__":
    main()
