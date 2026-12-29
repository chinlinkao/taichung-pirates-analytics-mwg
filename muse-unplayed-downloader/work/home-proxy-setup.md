# 家裡網路出口設定步驟（Tailscale + 代理）

目的：讓下載程式的流量改走家裡網路，YouTube 看到的是你家 IP，不再被機房 IP 擋，也不再依賴 cookies。

架構：`yt-dlp（VM）→ Tailscale 隧道 → 家裡設備的代理（port 8899）→ YouTube`

## 0. 先批准 VM 加入你的 Tailscale 網路

我已產生批准連結（在對話裡），點開、用你的 Tailscale 帳號登入批准即可。
連結 5 天內有效。批准後跟我說一聲，我會確認連線狀態。

## 1. 家裡設備：裝 Tailscale（電腦和 NAS 都要做）

- 到 tailscale.com/download，依設備下載安裝（Windows / Mac / Synology / QNAP 都有對應版本）。
- 用**同一個 Tailscale 帳號**登入（跟批准 VM 的那個帳號相同）。
- 登入後記下這台設備的 Tailscale IP（Tailscale 圖示點開就看得到，格式是 `100.x.x.x`），等一下設定代理和回報給我都要用它。

### 1a. Synology NAS 安裝 Tailscale（DSM 7）

1. 登入 DSM → 開「套件中心」→ 搜尋 `Tailscale` → 點「安裝」（發行者是 Tailscale Inc. 的官方套件，免費）。
2. 安裝完從 DSM 主選單開啟 Tailscale 應用程式 → 點登入，它會給一個登入連結（或 QR code），用**同一個 Tailscale 帳號**登入並批准這台 NAS。
3. 登入成功後，NAS 就加入了你的 tailnet。它的 Tailscale IP 可以在 Tailscale 管理頁（login.tailscale.com/admin/machines）或套件介面看到，格式 `100.x.x.x`，記下來。
4. 備案：若套件中心搜不到（舊版 DSM），到 Tailscale 官方套件站下載 Synology 的 .spk 檔，再回套件中心用「手動安裝」裝上。
5. 不需要開任何額外設定：不用開 subnet router、不用開 exit node、不用改 DSM 防火牆。我們的用法是 VM 主動連進 NAS 的代理，Synology 套件預設模式就支援。

## 2a. 如果用常開的電腦（Windows / Mac）：裝 proxy.py

proxy.py 是輕量代理軟體，只做轉送，不攔截、不改內容，YouTube 連線仍是加密的。

Windows（在命令提示字元或 PowerShell）：

```
py -m venv %USERPROFILE%\proxy-venv
%USERPROFILE%\proxy-venv\Scripts\pip install proxy.py
%USERPROFILE%\proxy-venv\Scripts\python -m proxy --hostname 100.x.x.x --port 8899
```

Mac（在終端機）：

```
python3 -m venv ~/proxy-venv
~/proxy-venv/bin/pip install proxy.py
~/proxy-venv/bin/python -m proxy --hostname 100.x.x.x --port 8899
```

- 把 `100.x.x.x` 換成步驟 1 記下的 Tailscale IP。只綁 Tailscale IP，代理不會對外網或家裡區網開放。
- 執行後視窗要保持開著（之後可再設成開機自動啟動）。
- 看到 `proxy.py` 啟動訊息、沒有報錯，就是成功了。
- Windows 若還沒裝 Python：先到 python.org 下載安裝，安裝時勾選 Add Python to PATH。

## 2b. 如果用 NAS（Synology / QNAP）：用 Docker 跑 proxy.py

1. 先在 NAS 上裝好 Tailscale（步驟 1），記下 Tailscale IP。
2. 在 NAS 上開啟 Docker（Synology 叫 Container Manager，QNAP 叫 Container Station），用 SSH 或容器的指令功能執行：

```
docker run -d --name home-proxy --network host --restart unless-stopped abhinavsingh/proxy.py:latest --hostname 100.x.x.x --port 8899
```

- 把 `100.x.x.x` 換成 NAS 的 Tailscale IP。
- `--network host` 是讓容器直接用 NAS 的網卡、綁上 Tailscale IP；`--restart unless-stopped` 讓 NAS 重開後代理自動回來。
- 檢查容器狀態是 running，就是成功了。

## 2c. DS224+ 專屬完整步驟（x86 機型，Tailscale + Docker 都支援）

VM 已於 2026-12-09 批准加入 tailnet（VM 的 Tailscale IP：<TAILSCALE_VM_IP>）。DS224+ 這邊依序做：

**A. 安裝 Tailscale**
1. 到 Tailscale 官方套件頁下載 Synology DSM 7、架構 x86_64 的 .spk 檔（套件中心的版本已被官方宣告不再維護，用 SPK 手動安裝）。
2. DSM → 套件中心 → 右上角「手動安裝」→ 選剛下載的 .spk → 同意條款 → 完成。
3. 從 DSM 主選單開啟 Tailscale → 點 Log in → 瀏覽器會開授權頁 → 用同一個 Tailscale 帳號登入批准。
4. 在 Tailscale 管理頁（login.tailscale.com/admin/machines）或 DSM 的 Tailscale 介面記下 NAS 的 Tailscale IP（100.x.x.x）。
5. 不需要 DSM 7 的 configure-host 排程修正（那是給 NAS 主動連出去用的；我們是 VM 連進來，預設就通）。

**B. 用 Container Manager 跑代理**
1. 套件中心安裝 Container Manager（若尚未安裝）。
2. 開啟 SSH（控制台 → 終端機及 SNMP → 啟動 SSH 服務），用 SSH 登入 NAS，執行（100.x.x.x 換成 NAS 的 Tailscale IP）：

```
docker run -d --name home-proxy --network host --restart unless-stopped abhinavsingh/proxy.py:latest --hostname 100.x.x.x --port 8899
```

3. 若容器啟動失敗、日誌出現 bind 相關錯誤（Synology 的 Tailscale 是 userspace 模式，100.x 不是主機上的真實介面位址）：把 --hostname 改成 0.0.0.0 重跑。Tailscale 套件會把連進 100.x 的連線轉送給 NAS 本機的服務，一樣通；此時代理也會聽家裡區網，可在 DSM 防火牆加規則把 8899 埠限制為只允許來源 100.64.0.0/10。
4. Container Manager → 容器 → home-proxy 狀態是 Running 即成功。
5. GUI 替代做法：Container Manager → 註冊表搜尋 abhinavsingh/proxy.py 下載 latest → 映像 → 啟動 → 勾自動重啟、網路選 host、在執行命令欄位填 `--hostname 100.x.x.x --port 8899`。

**C. 回報**：把 NAS 的 Tailscale IP 給 Muse，接手 VM 端轉接與實測。

## 3. 告訴我這兩樣，我接手 VM 這邊

1. 家裡設備的 Tailscale IP（`100.x.x.x`）
2. 是電腦還是 NAS（萬一卡住，我好對症）

我會在 VM 這邊做好轉接、改下載程式帶代理設定，並實測抓一支影片驗證：來源 IP 變成你家的、且不需要 cookies 也能抓到完整格式。驗證通過後，明天 07:15 的排程就會改走這條路。

## 注意事項

- 每天 07:15 排程時，家裡那台設備必須是開著的，睡著或關機那天會下載失敗。
- 下載速度上限變成你家網路的上傳頻寬；600MB 的影片經家裡轉送一次，清晨跑影響不大。
- 代理只處理下載流量，不會動到你其他的上網行為；Tailscale 帳號免費版就夠用。
- 若之後發現家裡 IP 也被擋，備案是換專用帳號的 cookies（之前討論過的方案 1），兩條路可以並存。
