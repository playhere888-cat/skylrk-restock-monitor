# SKYLRK 補貨監測機器人

監測 [skylrk.com](https://skylrk.com/)（Shopify 商店）的商品補貨與上新：
缺貨 → 有貨、上新、降價時透過 **Discord Webhook 和／或 Telegram Bot** 通知，附商品頁、加入購物車與手機監測網頁連結。

## 桌面程式（推薦給一般使用者）

不用安裝 Python，下載解壓就能用：

- **Windows**：https://github.com/playhere888-cat/skylrk-restock-monitor/releases/download/desktop-v1/ShopifyMonitor-Windows.zip
- **macOS**：https://github.com/playhere888-cat/skylrk-restock-monitor/releases/download/desktop-v1/ShopifyMonitor-macOS.zip
- 下載頁：https://github.com/playhere888-cat/skylrk-restock-monitor/releases/tag/desktop-v1

第一次開啟若跳系統警告：Windows 點「其他資訊 → 仍要執行」；Mac 在程式上按右鍵選「打開」。
按「開始」即監測（間隔可調，最低 30 秒）；補貨或上新時跳卡片通知，
並可勾選「補貨自動開啟結帳頁」——自動用瀏覽器打開已加入購物車的結帳頁，
用 Shop Pay 點一下即可付款（程式不會自動付款、不儲存卡號）。
通知管道在「設定」裡填（只存在本機 settings.json，不上傳），可以只開一個或兩個都開：

- **Discord**：貼上自己的 Discord Webhook URL。
- **Telegram**：在 Telegram 找 @BotFather 建立 Bot、複製 Bot Token 貼上；接著對你的 Bot 傳一則訊息（例如 `/start`），回到設定按「自動偵測」帶入 Chat ID。
- **價格變動通知**：預設「只通知降價」（忽略 1% 以下的匯率雜訊），可改成漲跌都通知或關閉。

其他：狀態列會顯示「被商店限流中（429）」並自動把檢查間隔暫時拉長（×2、×4，最多 ×8），恢復後回到原設定；
「紀錄」按鈕可回顧最近的補貨／上新／價格變動（存在本機 `events.log`）。
不想被自動跳轉的話，取消勾選「補貨自動開啟結帳頁」即可只收通知。

## 手機監測網頁

https://playhere888-cat.github.io/skylrk-restock-monitor/
隨時看 18 件監測商品的庫存、美金價格與圖片，可加到手機主畫面。

## 監測範圍

目前監測 18 件缺貨／部分缺貨商品（37 個款式）：LED IN-EAR WIRED EARBUDS 4 色、
DOMO (S)／(M)、JUICE、USB-C／Lightning 充電線、HOODIE - SUPER BLUE、BOXER BRIEF 3-PACK 等。
商店出現新商品時會發「上新通知」並自動加入補貨監測。目標清單在 `config.json`，
每個目標可設 `quantity`（結帳連結預設加入的數量；耳機 4 色預設 5，其他商品預設 1）。

## 原理

Shopify 商店公開商品 JSON：`https://skylrk.com/products/<handle>.js`，
每個 variant 有 `available`（是否有貨）與 `price`（分）。機器人定時抓取、和上次狀態比對，
只在「缺貨變有貨」時通知一次，不洗版；同時比對商店公開目錄（`/products.json`）偵測上新。
價格統一以美金顯示。Discord 通知與網頁卡片都附商品圖片。

注意：SKYLRK 把耳機每個顏色做成獨立商品頁，所以要分開監測 4 個 handle：
`in-ear-wired-earbuds`（PAPER）、`-1`（FROG）、`-2`（PASTEL）、`-3`（LAKE）。

## 用法 A：GitHub Actions（免主機，5 分鐘一次）

1. Fork 或把這個 repo 推到自己的 GitHub。
2. Discord 建 Webhook：頻道設定 → 整合 → Webhook → 複製 URL。
3. GitHub repo → Settings → Secrets and variables → Actions → 新增 `DISCORD_WEBHOOK_URL`（不要寫進程式碼）。
   要 Telegram 通知就再加 `TELEGRAM_BOT_TOKEN` 和 `TELEGRAM_CHAT_ID`（Chat ID 可用 `python3 -m skylrk_monitor telegram-chat-id --token <token>` 查）。
4. Actions 頁籤 → 啟用 workflow。它每 5 分鐘檢查一次，也可以按 Run workflow 手動跑。
5. 先手動跑一次，確認 Discord 有收到（或 log 顯示目前庫存）。

注意：GitHub Actions 排程最短 5 分鐘且可能延遲。要 30 秒級反應，用桌面程式或用法 B。

## 用法 B：本機 / VPS（30 秒起跳）

```bash
export DISCORD_WEBHOOK_URL="https://discord.com/api/webhooks/..."   # 可選
export TELEGRAM_BOT_TOKEN="123456:ABC..."   TELEGRAM_CHAT_ID="123456789"  # 可選
python3 -m skylrk_monitor test-notify        # 先測通知通不通（Discord / Telegram）
python3 -m skylrk_monitor history            # 最近的補貨 / 上新 / 價格紀錄
python3 -m skylrk_monitor status             # 看監測目標的即時庫存
python3 -m skylrk_monitor list               # 列出監測目標
python3 -m skylrk_monitor add https://skylrk.com/products/domo   # 新增監測商品
python3 -m skylrk_monitor remove domo        # 移除監測商品
python3 -m skylrk_monitor watch --interval 60
python3 -m skylrk_monitor serve              # 網頁介面 http://127.0.0.1:8765
python3 -m skylrk_monitor gui                # 桌面 GUI
```

也可以 `pip install .` 後直接用 `skylrk-monitor` 指令。舊指令 `python3 monitor.py` 仍可使用（GitHub Actions 用它跑 check）。
間隔不要低於 30 秒，避免被商店限流（429）；機器人遇到 429 會退避重試，`watch` 也會自動拉長間隔。
價格變動通知可在 `config.json` 設 `"price_alerts": "drop"`（預設）／`"any"`／`"off"`。

桌面程式打包：`.github/workflows/build-app.yml` 已設定好，在 Actions 頁籤手動執行
「Build desktop app」即可重新打包 Windows／macOS 版並更新 Release 下載連結。

## 檔案

- `skylrk_monitor/core.py` — 核心邏輯（抓取、比對、Discord / Telegram 通知、限流狀態、事件紀錄）
- `skylrk_monitor/cli.py` — 命令列介面（check / watch / status / add / remove / serve…）
- `skylrk_monitor/web.py` — 本機網頁介面
- `skylrk_monitor/gui.py` — 桌面 GUI
- `docs/index.html` — GitHub Pages 手機監測網頁
- `config.json` — 商店與監測目標
- `state.json` — 上次庫存狀態（自動產生；Actions 會 commit 回來防重複通知）
- `.github/workflows/monitor.yml` — GitHub Actions 排程
- `.github/workflows/build-app.yml` — 桌面程式打包
- `tests/test_monitor.py` — 離線測試

## 之後可加

- 多商店監測（通用 Shopify 版）
- LINE 通知：LINE Notify 已於 2025/3/31 停止服務，要做得改用 LINE Messaging API（官方帳號，有免費則數上限）
- Email 通知
