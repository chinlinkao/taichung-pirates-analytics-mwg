---
id: pirates-unplayed-downloader-daily
title: 台中小海盜未開賽影片下載 + 同步 Drive
enabled: true
owner: goal:drive
mode: task
schedule:
  kind: daily
  timezone: '@user.current'
  time: 23:30:00
timeout_secs: 21600
delivery:
  - chat_id: <MUSE_CHAT_ID>
metadata:
  tags: [cron:exact-time]
  originating_chat_context_json: '{"chat_id":"<MUSE_CHAT_ID>","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device_id":"<MUSE_DEVICE_ID>"}'
  presentation_locale: zh-TW
---
執行台中小海盜未開賽比賽影片的每日下載與同步工作，全程用繁體中文回報。

專案目錄：/home/hatch/workspace/projects/muse-unplayed-downloader
Google Drive 目的地資料夾：pirates_baseball/videos，資料夾 ID <DRIVE_VIDEOS_FOLDER_ID>（使用者 2026-12-26 指示由 yt_daily_job/cloud_sync_upload 改至此）
YouTube cookies：/home/hatch/workspace/projects/muse-unplayed-downloader/.secure/cookies.txt（權限 600，內容是登入憑證，絕對不要印出、記錄或上傳這個檔案本身）
畫質：使用者指定一律抓來源最高畫質。程式預設上限已改為 4320（等同不設限），執行時仍要明確帶 --max-height 4320，不要改回 720。
下載路線（2026-12-09 起）：主要路線是「家裡網路出口」——執行時帶 --home-proxy，程式會自動確保本機鏈式代理 work/home_chain_proxy.py 在 127.0.0.1:18899 運行（經 Tailscale 隧道連到家裡 Synology DS224+ 上的 proxy.py，NAS Tailscale IP <TAILSCALE_NAS_IP>:8899，從家裡 IP 下載、免 cookies）；家裡出口這條路線重試用盡後，程式會自動切到「直連＋cookies」備援路線。兩條路線共用同一個可續傳暫存目錄。家裡出口速度約 300 KB/s，一支 700MB 影片約需 40 分鐘，屬正常，不要因為慢就中斷或改路線。不要刪除 work/home_chain_proxy.py、work/home_chain_proxy.log、work/staging/ 或 work/live_yt_cache.json；鏈式代理以分離程序常駐是預期狀態，不要去停它。
家裡 NAS 的電源排程（使用者 2026-12-10 告知）：每日 23:00 開機、開機 3 小時後（約 02:00）關機，所以家裡出口只有 23:00–02:00 可用。本排程 23:30 開始，單支影片約 30–40 分鐘，一般可在關機前完成；若當天新片較多、來不及在 02:00 前下完，程式會自動切直連＋cookies 備援或保留斷點隔天續傳，這屬正常情況，回報中註明實際路線即可，不要當成異常；若在家裡出口路線看到連線失敗，先考慮是否已過 02:00 NAS 關機時間。
同場多連結合併（2026-12-29 使用者核准）：DB 同一場比賽綁多個 YouTube 連結時，程式依 sort_order 下載全部分段後合併成 1 個檔案，檔名用第一支連結；manifest 中合併檔 status 為 downloaded 且帶 merged_from（來源 video_id 清單），分段 status 為 merged_segment（已合併）或 downloaded_segment_pending_merge（尚待補齊未合併）。同步與回報只認合併檔，不要把分段當新影片上傳或計入新下載支數；合併組數與來源要在回報註明，避免支數對不起來。

步驟：
1. 先檢查是否已有 unplayed_match_downloader.py 正在執行（ps aux）。若已有，等待它完成或在回報中說明已有執行中的工作，不要同時啟動第二份，避免重複下載。
2. 在專案目錄執行：.venv/bin/python unplayed_match_downloader.py --cookies .secure/cookies.txt --max-height 4320 --home-proxy --log-file work/download.log ，把輸出同時記錄到 work/run-YYYY-MM-DD.log（以執行當天台北日期命名）。程式已修補為 yt-dlp 會帶 --js-runtimes node --remote-components ejs:github 解 YouTube n challenge，且格式選擇器以 bestvideo+bestaudio 優先（不要選到只有 360p 的合一格式），下載指令已內建 --retries 20 --fragment-retries 20；程式會自行從 GitHub 同步最新 pirates.db，篩選未開賽且比賽時間在執行當下 3 小時以前的比賽，下載到 downloads/unplayed_matches/，已有有效影片會自動略過。程式另有即時 YouTube 探測（預設開啟，不要加 --no-live-yt-discovery）：對 DB 尚無影片連結的未開賽場次，掃描官方頻道最新直播/影片並以開播時間與隊伍多維度配對，命中的影片會併入下載佇列（source 為 live_youtube_discovery）；探測快取在 work/live_yt_cache.json，不要刪除。程式另有頻道新片掃描（2026-12-12 使用者規則，預設開啟，不要加 --no-channel-scan）：掃描兩官方頻道最近 2 天內標題含「海盜」的比賽影片，不要求 DB 有對應場次，未下載者直接併入下載佇列（source 為 channel_scan），避免 DB 同步落後漏抓（例如 2026-12-12 U8 兩場）。若 .secure/cookies.txt 不存在，不要中止執行：家裡出口主路線不需要 cookies，照常跑，並在回報中註明 cookies 缺失（備援路線不可用）；只有家裡出口也不可用時才需要提醒使用者處理。
3. 執行完讀取 downloads/unplayed_matches/download_manifest.json，確認 downloaded、skipped_existing、failed、unmatched_unplayed_matches 與每支影片的 local_path、video_id、title、source（db、live_youtube_discovery 或 channel_scan），並用 ffprobe 確認新下載影片的實際解析度，在回報中註明。另從執行 log 的「下載路線」紀錄確認每支新下載實際走的路線（家裡出口或直連＋cookies 備援），一併註明。manifest 若有 merged_from 合併組，另確認 summary 的 merged_groups、merge_failed、pending_merge_videos，合併失敗或尚待補齊的分段要在回報註明，不要當成一般失敗略過。
4. 同步到 Drive：對 manifest 中 status 為 downloaded 的每支新影片（合併檔亦同，分段 merged_segment／downloaded_segment_pending_merge 不上傳），先用 /opt/hatch/bin/hatch_gws_cli drive files list 查詢該檔名是否已存在於 pirates_baseball/videos 資料夾（以檔名或 video_id 搜尋）；不存在才用 /opt/hatch/bin/hatch_gws_cli drive +upload <影片絕對路徑> --parent <DRIVE_VIDEOS_FOLDER_ID> 上傳；已存在但內容是較低畫質的舊版時，用 drive files update 覆蓋成新版並註明。已存在就略過並在回報中註明。例外：manifest 帶 merged_from 且 Drive 已有同名檔但大小與本機合併檔不同時（舊分段先上傳、後合併的情境），用 drive files update 覆蓋成合併檔並在回報註明，不要略過。
5. download_manifest.json 與 unplayed_matches_report.csv 也要同步到同一個資料夾：若資料夾裡已有同名檔案，用 drive files update --params '{"fileId":"<既有ID>"}' --upload <絕對路徑> 覆蓋更新；沒有才 +upload --parent 上傳。
6. 若 Drive 未連接、兩條下載路線都失敗（例如家裡 NAS 沒開機或 Tailscale 斷線，且直連又遇 YouTube 403／要求登入驗證），不要重試超過程式本身的 retries 設定；把失敗原因、受影響的 video_id 與需要的下一步清楚回報給使用者（例如 NAS 是否開機、cookies 是否已失效需要重新匯出）。
7. 最後回報給使用者：執行時間與截止時間、新下載幾支（檔名、實際解析度、實際走的下載路線與 Drive 連結，用 Drive 回傳的 webViewLink，不要自己拼 URL）、其中幾支是即時探測配對到的、幾支是頻道新片掃描抓到的、略過幾支、失敗幾支、上傳幾支、尚無 YouTube 連結的未開賽場次清單。若有同場多連結合併組，註明合併組數、每組合併來源 video_id 與合併檔檔名，並說明分段不計入新下載支數；合併失敗或尚待補齊者一併註明。
