# QNAP TS-251A (Container Station) 部署教學

跟 `jalan_mon` 完全一致嘅隔離容器部署方式，而且 `carnorth` 採用**純輕量 HTTP 引擎（免 Chromium）**，記憶體上限只需 **256 MB**、約 1 秒完成一輪檢查、全程使用你屋企香港住宅 IP，時間精準（不會受 GitHub Actions cron 排隊延遲影響）。

---

## 步驟 1：將專案資料夾複製到 NAS

喺 QNAP **File Station** 開啟 `Container` 共用資料夾，建立 `carnorth` 資料夾（路徑：`/share/Container/carnorth`），把電腦 `carnorth` 入面**除咗 `.venv`、`logs`、`state.json` 以外**嘅必備檔案複製入去：

必備檔案清單：
- `Dockerfile`
- `docker-compose.yml`
- `qnap-container-station.yml`
- `.dockerignore`
- `requirements-http.txt`
- `carnorth_monitor.py`
- `config.json`
- `.env`（已幫你從 `jalan_mon` 複製好你嘅 `TELEGRAM_BOT_TOKEN` 與 `TELEGRAM_CHAT_ID`）

---

## 步驟 2：喺 NAS 啟動容器（二選一）

### 方法 A：透過 SSH 啟動（最穩陣、推薦）
```powershell
ssh admin@<NAS_IP>
cd /share/Container/carnorth
docker compose up -d --build
```
*(若舊版 QTS 顯示找不到 `docker compose`，改用 `docker-compose up -d --build`。)*

查看即時日誌（按 `Ctrl+C` 離開，不會停止容器）：
```bash
docker logs -f carnorth-monitor
```

### 方法 B：透過 QNAP Container Station 網頁介面（免 Build）
1. 打開 **Container Station** → 左側點選 **應用程式 (Applications)** → 按 **建立 (Create)**。
2. 應用程式名稱填 `carnorth-monitor`。
3. 直接貼上 `qnap-container-station.yml` 嘅完整內容，按建立即可（使用官方 `python:3.12-slim` 鏡像直接安裝 `requests`＋`python-dotenv` 啟動，約 15 秒完成）。

---

## 步驟 3：成功訂到某日後停止該日警報

直接在 QNAP File Station 編輯 `/Container/carnorth/config.json`，把 `"booked_dates"` 改成例如：
```json
"booked_dates": ["2026-12-25"]
```
存檔後**下一輪自動生效，不需重啟容器**。

## 日後維護小抄
- 查看執行紀錄：`/Container/carnorth/logs/monitor.log`
- 查看異常快照：`/Container/carnorth/logs/failures/`
- 重啟／停止：`cd /share/Container/carnorth && docker compose restart` 或 `docker compose down`
