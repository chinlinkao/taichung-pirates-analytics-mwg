"""格式降級守門測試（2026-12-09 patch）。

測試 1（純函式，無網路）：_video_only_heights 對健康格式清單應回傳
  純視訊高度（含 720），對降級清單（只有 storyboard + format 18）應回傳 []。
測試 2（即時網路）：目前 YouTube 對此 VM IP 的格式清單處於降級狀態，
  對 HcKxIQOQRtc 呼叫 download_single_video 應拒絕下載 360p、回傳失敗，
  且不產生正式檔案。

用法：python3 work/test_guard.py
"""
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import unplayed_match_downloader as m

VID = "HcKxIQOQRtc"
OUT = Path("work/test-out3")

# --- 測試 1：解析邏輯 ---
healthy = {"formats": [
    {"format_id": "sb3", "vcodec": "none", "acodec": "none", "height": None},
    {"format_id": "136", "vcodec": "avc1.4d401f", "acodec": "none", "height": 720},
    {"format_id": "140", "vcodec": "none", "acodec": "mp4a.40.2", "height": None},
    {"format_id": "18", "vcodec": "avc1.42001E", "acodec": "mp4a.40.2", "height": 360},
]}
degraded = {"formats": [
    {"format_id": "sb3", "vcodec": "none", "acodec": "none", "height": None},
    {"format_id": "18", "vcodec": "avc1.42001E", "acodec": "mp4a.40.2", "height": 360},
]}
h1 = m._video_only_heights(healthy)
h2 = m._video_only_heights(degraded)
print(f"測試 1a 健康清單 -> {h1}（期望含 720）：{'PASS' if 720 in h1 else 'FAIL'}")
print(f"測試 1b 降級清單 -> {h2}（期望 []）：{'PASS' if h2 == [] else 'FAIL'}")

# --- 測試 2：即時降級守門 ---
shutil.rmtree(Path("work/staging"), ignore_errors=True)
shutil.rmtree(OUT, ignore_errors=True)
res = m.download_single_video(
    VID, "2026-12-06", OUT,
    max_height=4320, retries=0, working_cookies=Path(".secure/cookies.txt"),
    skip_ffprobe=False,
)
final = OUT / f"2026-12-06_{VID}.mp4"
guarded = (not res.get("ok")) and ("360p 合併格式" in str(res.get("error", "")))
print(f"測試 2 結果：{res}")
print(f"測試 2 未產生正式檔：{not final.exists()}")
print(f"測試 2 守門生效：{'PASS' if guarded and not final.exists() else 'FAIL'}")
print("ALL PASS" if (720 in h1 and h2 == [] and guarded and not final.exists()) else "SOME FAILED")
