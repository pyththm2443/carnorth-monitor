# 港車北上「指定日子預約」只讀配額監察程式 (`carnorth`)

架構完全對齊 `jalan_mon`：支援 **純輕量 HTTP 引擎（~1 秒完成，免安裝 Chromium）**＋ **Telegram HTML 即時推送**，可直接部署到 **GitHub Actions**、**QNAP TS-251A NAS (Container Station)** 或 **屋企 Windows 電腦**。

- **純只讀、零個人資料（Zero PII）**：只查公開配額日曆 `SC-727-2-102` 與 `listPeriod` JSON，絕不接觸登入、HKID、驗證碼或遞交表單。
- **精準目標與優先次序（`Asia/Hong_Kong`）：**
  - **2026-12-25（優先，截止 `12-24 12:00 HKT`）**：`06:00 - 11:59` > `12:00 - 17:59` > `00:00 - 05:59`
  - **2026-12-24（若兩日同有位，訂完 25 號後另開無痕分頁再訂；截止 `12-23 12:00 HKT`）**：`18:00 - 23:59` > `12:00 - 17:59`
- **Telegram 通知模式：**
  - 🚨 **放位警報**：24/7 即時**響聲推送**（永不靜音），附一按即開官方入口連結及優先次序指示；如仍未滿會每 5 分鐘重提。
  - 💓 **每 3 小時定時心跳**：`23:00–07:00 HKT` 自動靜音不發送；日間以**靜音推送（`silent=True`）**回報。
  - 🌅 **07:05 通宵總結**：每日早上自動彙總昨晚檢查次數、失敗次數與放位紀錄。

---

## 一、兩種 24/7 託管方式比較（對齊 `jalan_mon`）

| 託管方式 | 優點 | 留意事項 |
| :--- | :--- | :--- |
| **方案 1：QNAP TS-251A NAS（推薦）** | **最精準 5 分鐘 ± 隨機抖動**、用你**屋企香港住宅 IP**、免 Chromium 僅佔 ~40 MB RAM、不需公開或推送 repo | 需把資料夾複製到 `/share/Container/carnorth` 啟動（詳見 [NAS_DEPLOY.md](NAS_DEPLOY.md)） |
| **方案 2：GitHub Actions（零硬件）** | 免費 24/7 雲端自動跑（`.github/workflows/monitor.yml`），開好 repo 加 2 個 Secrets 即刻開工 | GitHub 免費 `*/5 * * * *` cron 繁忙時可能會延遲到 7–15 分鐘先執行一次；雲端 IP 跑完建議手動點一次 Run workflow 驗證 |

*(亦可同時喺 Windows 雙擊 [start_monitor.bat](start_monitor.bat) 跑住先，部署好 NAS 或 GitHub Actions 後再關掉 Windows 視窗以免重複推送。)*

---

## 二、GitHub Actions 部署步驟（完全同 `jalan-monitor` 一樣）

1. 到 GitHub 建立新 Repository（建議設為 **Private**，例如 `carnorth-monitor`）。
2. 在本機 `carnorth` 資料夾執行推送：
   ```powershell
   git remote add origin https://github.com/<你的帳號>/carnorth-monitor.git
   git branch -M main
   git push -u origin main
   ```
   *(放心：`.env` 已在 `.gitignore`，絕對不會被推送上 GitHub！)*
3. 進入 GitHub repo → **Settings → Secrets and variables → Actions**：
   - 新增 **Repository secrets**（同 `jalan-monitor` 完全相同）：
     - `TELEGRAM_BOT_TOKEN`
     - `TELEGRAM_CHAT_ID`
   - *(選填)* 日後訂到 25 號時，喺 **Variables** 新增 `BOOKED_DATES` = `2026-12-25`（或直接改 `config.json` 的 `"booked_dates"`）即停止該日警報！
4. 進入 **Actions → CarNorth 5-Min Quota Monitor → Run workflow** 手動跑一次驗證綠燈，之後就會每 5 分鐘自動監察。

---

## 三、本機常用指令

```powershell
# 測試 Telegram 連線（已複製 jalan_mon 的 .env）
.\.venv\Scripts\python.exe carnorth_monitor.py --test-notify

# 即時執行一次純 HTTP 唯讀檢查（約 1 秒）
.\.venv\Scripts\python.exe carnorth_monitor.py --once --engine http

# 本機持續監察（每 5 分鐘 ± 45 秒）
.\.venv\Scripts\python.exe carnorth_monitor.py --watch

# 成功訂到 25 號後停止該日警報
.\.venv\Scripts\python.exe carnorth_monitor.py --mark-booked 2026-12-25

# 備用：如需用 Playwright 瀏覽器引擎檢查
.\.venv\Scripts\python.exe carnorth_monitor.py --once --engine browser
```

---

## 四、搶位實戰要點（從官網原始碼確認）

1. **Step 2「封閉道路通行許可證編號／電子批准信批准編號」（`resultCrpNo`，11 位）係必填欄位**（留空會觸發 `[727-E-8002]`），請確保與你最新有效電子批准信 PDF 完全一致。
2. **Step 2 名額保留時限為 10 分鐘（600 秒）**，全程綁定伺服器端 `JSESSIONID`；收到 Telegram 通知後，**直接用自己手機 5G／屋企網絡開全新無痕分頁**入 `https://qfs1.td.gov.hk/hzmbz/` 辦理，完全避開雲端瀏覽器彈回主頁問題。
3. **「確認電郵地址」欄禁止貼上（`onpaste` 被擋）**，建議手機鍵盤設定文字取代：`;;p`（車牌）、`;;e`（電郵）、`;;c`（11 位批准編號）；HKID 保持人手輸入。
4. **Telegram 半夜叫醒提醒**：喺手機 Telegram 設定把該 Bot 對話設為「自訂超響提示音」，並喺 iOS「專注模式／睡眠」或 Android「勿擾模式」把 Telegram 加入**允許通知嘅 App**，確保半夜放位一定叫得醒！
