"""可續傳重修測試：驗證 work/staging 固定暫存 + 已合併檔直接驗收寫入。

用法：python3 work/test_resume.py
測試 1（無網路）：把已下載完成的影片放進 work/staging/<id>/ 當作
「上次嘗試已合併」的狀態，呼叫 download_single_video，應該不發任何
yt-dlp 請求就直接驗收寫入 /tmp/resume-test/out。
"""
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import unplayed_match_downloader as m

VID = "HcKxIQOQRtc"
SRC = Path("downloads/unplayed_matches/2026-12-06_HcKxIQOQRtc.mp4")
STAGING = Path("work/staging") / VID
OUT = Path("work/test-out")  # 注意：本機 /tmp 只有 512M tmpfs，放不下 700MB 測試檔，改用 work/ 下

if not SRC.is_file():
    print(f"SKIP: 找不到來源影片 {SRC}")
    sys.exit(2)

shutil.rmtree(Path("work/staging"), ignore_errors=True)
shutil.rmtree(OUT, ignore_errors=True)
STAGING.mkdir(parents=True)
shutil.copy2(SRC, STAGING / f"{VID}.mp4")
print(f"已預置暫存合併檔：{STAGING / (VID + '.mp4')}")

res = m.download_single_video(
    VID, "2026-12-06", OUT,
    max_height=4320, retries=0, skip_ffprobe=False,
)
print("結果：", res)
final = OUT / f"2026-12-06_{VID}.mp4"
print("正式檔存在：", final.is_file(),
      "大小一致：", final.is_file() and final.stat().st_size == SRC.stat().st_size)
print("暫存目錄已清除：", not STAGING.exists())
print("PASS" if res.get("ok") and final.is_file() and not STAGING.exists() else "FAIL")
