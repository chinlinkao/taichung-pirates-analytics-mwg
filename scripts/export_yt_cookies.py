"""YouTube Cookies 本機匯出與格式驗證輔助腳本 (scripts/export_yt_cookies.py)。

用途：
1. 於本機從已登入 YouTube 的瀏覽器匯出 Netscape 格式 cookies.txt（透過 yt-dlp）。
2. 驗證 cookies.txt 是否符合 Netscape 格式、是否涵蓋 `.youtube.com` 網域與登入憑證欄位。
3. 絕不於終端機輸出任何 Cookie 實際數值，避免憑證外洩。

常用指令：
  .venv\\Scripts\\python.exe scripts/export_yt_cookies.py --verify
  .venv\\Scripts\\python.exe scripts/export_yt_cookies.py --browser firefox
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path
from typing import Any

DEFAULT_COOKIES_PATH = Path("data/cookies.txt")
_TEST_YT_URL = "https://www.youtube.com/watch?v=_L0x_dlWv1o"
_YOUTUBE_AUTH_COOKIE_NAMES: tuple[str, ...] = (
    "SAPISID",
    "__Secure-3PSID",
    "SID",
    "LOGIN_INFO",
)
_NETSCAPE_HEADER_PREFIXES: tuple[str, ...] = (
    "# Netscape HTTP Cookie File",
    "# HTTP Cookie File",
)


def _is_youtube_domain(domain: str) -> bool:
    d = domain.strip().lower().lstrip(".")
    return d == "youtube.com" or d.endswith(".youtube.com")


def verify_cookies_file(path: Path | str = DEFAULT_COOKIES_PATH) -> dict[str, Any]:
    """驗證 Netscape cookies.txt 格式與 YouTube 網域完整度（絕不回傳或印出 Cookie 數值）。"""
    p = Path(path)
    result: dict[str, Any] = {
        "path": str(p),
        "exists": p.is_file(),
        "non_empty": False,
        "has_header": False,
        "total_cookies": 0,
        "youtube_cookies": 0,
        "auth_cookie_names_found": [],
        "valid": False,
        "errors": [],
        "warnings": [],
    }

    if not result["exists"]:
        result["errors"].append(f"找不到檔案：{p}")
        return result

    raw_text = p.read_text(encoding="utf-8", errors="replace")
    if not raw_text.strip() or p.stat().st_size == 0:
        result["errors"].append("cookies.txt 為空白檔案")
        return result

    result["non_empty"] = True
    lines = raw_text.splitlines()
    for line in lines[:5]:
        stripped = line.strip()
        if any(stripped.startswith(prefix) for prefix in _NETSCAPE_HEADER_PREFIXES):
            result["has_header"] = True
            break

    total_cookies = 0
    yt_cookies = 0
    auth_names_found: set[str] = set()
    invalid_row_count = 0

    for raw_line in lines:
        stripped = raw_line.strip()
        if not stripped:
            continue
        # Netscape 格式允許 #HttpOnly_ 前綴的網域行，其餘 # 開頭視為註解
        if stripped.startswith("#") and not stripped.startswith("#HttpOnly_"):
            continue
        parts = raw_line.split("\t")
        if len(parts) < 7:
            invalid_row_count += 1
            continue
        domain = parts[0].removeprefix("#HttpOnly_").strip()
        cookie_name = parts[5].strip()
        if not domain or not cookie_name:
            invalid_row_count += 1
            continue
        total_cookies += 1
        if _is_youtube_domain(domain):
            yt_cookies += 1
            if cookie_name in _YOUTUBE_AUTH_COOKIE_NAMES:
                auth_names_found.add(cookie_name)

    result["total_cookies"] = total_cookies
    result["youtube_cookies"] = yt_cookies
    result["auth_cookie_names_found"] = sorted(auth_names_found)

    if total_cookies == 0:
        result["errors"].append("未解析到任何有效 7 欄 tab 分隔之 Netscape Cookie 紀錄")
    if not result["has_header"] and total_cookies > 0:
        result["warnings"].append("缺少 `# Netscape HTTP Cookie File` 檔頭（但具備合法 7 欄格式）")
    if invalid_row_count > 0:
        result["warnings"].append(f"偵測到 {invalid_row_count} 行非標準 7 欄格式之資料列")
    if yt_cookies == 0:
        result["errors"].append("檔案中未包含 `.youtube.com` 或 `youtube.com` 網域 Cookie")
    elif not auth_names_found:
        result["warnings"].append(
            "未偵測到常見 YouTube 登入識別欄位（SAPISID / __Secure-3PSID / SID / LOGIN_INFO），"
            "若為未登入訪客 Cookie 仍可能被 Colab 機房 IP 擋下"
        )

    result["valid"] = (
        result["exists"]
        and result["non_empty"]
        and total_cookies > 0
        and yt_cookies > 0
        and len(result["errors"]) == 0
    )
    return result


def print_manual_extension_guide(output_path: Path) -> None:
    """印出 Windows Chrome/Edge App-Bound Encryption 受限時的手動安全匯出指引。"""
    print("\n" + "=" * 64)
    print("【建議改用瀏覽器擴充功能手動匯出 YouTube Cookies】")
    print("=" * 64)
    print("Windows 版 Chrome / Edge 已啟用 App-Bound Encryption 或檔案鎖定，")
    print("常會導致命令列無法直接解密瀏覽器 Cookie。請依以下安全步驟操作：")
    print("1. 於 Chrome / Edge 安裝開源擴充功能「Get cookies.txt LOCALLY」。")
    print("2. 開啟「無痕／InPrivate 視窗」（建議啟用該擴充功能於無痕模式執行）。")
    print("3. 在無痕視窗登入 YouTube（建議使用專用副帳號），開啟任一支球隊影片頁面。")
    print("4. 點擊「Get cookies.txt LOCALLY」→ 選擇 Netscape 格式匯出為：")
    print(f"   {output_path.resolve()}")
    print("5. **立刻關閉該無痕視窗**（避免日後瀏覽自動刷新或作廢工作階段），")
    print("   再將 cookies.txt 上傳至 Google Drive：")
    print("   MyDrive/pirates_baseball/data/cookies.txt")
    print("6. 可執行下列指令驗證格式無誤：")
    print(f"   .venv\\Scripts\\python.exe scripts/export_yt_cookies.py --verify {output_path}")
    print("=" * 64 + "\n")


def _print_verify_summary(res: dict[str, Any]) -> None:
    status = "✅ 驗證通過" if res["valid"] else "❌ 驗證失敗"
    print(f"{status}：{res['path']}")
    print(
        f"  - Netscape 檔頭：{'有' if res['has_header'] else '無'} | "
        f"總 Cookie 數：{res['total_cookies']} | "
        f"YouTube 網域 Cookie 數：{res['youtube_cookies']}"
    )
    auth_names = ", ".join(res["auth_cookie_names_found"]) if res["auth_cookie_names_found"] else "無"
    print(f"  - 偵測到登入識別欄位（僅顯示欄位名）：{auth_names}")
    for w in res["warnings"]:
        print(f"  ⚠️ 警告：{w}")
    for e in res["errors"]:
        print(f"  ❌ 錯誤：{e}")


def export_cookies_from_browser(browser: str, output_path: Path) -> int:
    """呼叫 yt-dlp 從指定瀏覽器匯出 cookies.txt，並執行格式驗證。"""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--cookies-from-browser",
        browser,
        "--cookies",
        str(output_path),
        "--skip-download",
        "--no-warnings",
        _TEST_YT_URL,
    ]
    print(f"正在嘗試從 {browser} 匯出 YouTube Cookies 至 {output_path} ...")
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        err_msg = (proc.stderr or proc.stdout or "").strip()
        print(f"❌ yt-dlp 匯出失敗（exit={proc.returncode}）")
        if err_msg:
            last_lines = err_msg.splitlines()[-4:]
            for ln in last_lines:
                print(f"   {ln}")
        print_manual_extension_guide(output_path)
        return 1

    res = verify_cookies_file(output_path)
    _print_verify_summary(res)
    if not res["valid"]:
        print_manual_extension_guide(output_path)
        return 1
    print("\n✅ 完成！請將此檔案上傳至 Google Drive：MyDrive/pirates_baseball/data/cookies.txt")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="YouTube Cookies 本機匯出與格式驗證工具")
    parser.add_argument(
        "--verify",
        nargs="?",
        const=str(DEFAULT_COOKIES_PATH),
        default=None,
        metavar="PATH",
        help=f"驗證 cookies.txt 格式與 YouTube 網域（預設 {DEFAULT_COOKIES_PATH}）",
    )
    parser.add_argument(
        "--browser",
        choices=["firefox", "edge", "chrome"],
        default=None,
        help="從本機指定瀏覽器嘗試匯出 Netscape cookies.txt",
    )
    parser.add_argument(
        "--output",
        type=str,
        default=str(DEFAULT_COOKIES_PATH),
        help=f"匯出目標路徑（預設 {DEFAULT_COOKIES_PATH}）",
    )
    args = parser.parse_args()

    if args.verify is not None:
        res = verify_cookies_file(Path(args.verify))
        _print_verify_summary(res)
        return 0 if res["valid"] else 1

    if args.browser is not None:
        return export_cookies_from_browser(args.browser, Path(args.output))

    parser.print_help()
    print_manual_extension_guide(Path(args.output))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
