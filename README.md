# SKYLRK 補貨監測機器人

監測 [skylrk.com](https://skylrk.com/)（Shopify 商店）的商品補貨，
缺貨 → 有貨時透過 Discord Webhook 通知，格式比照 Shopify Monitor 截圖。

## 原理

Shopify 商店公開商品 JSON：`https://skylrk.com/products/<handle>.js`，
每個 variant 有 `available`（是否有貨）與 `price`（分）。
機器人定時抓取、和上次狀態比對，只在「缺貨變有貨」時通知一次，不洗版。

目前監測目標（`config.json` 可改）：`LED IN-EAR WIRED EARBUDS` 的 4 個顏色。
注意：SKYLRK 把每個顏色做成獨立商品頁，不是同一商品的 variant，所以要分開監測 4 個 handle：

- PAPER — https://skylrk.com/products/in-ear-wired-earbuds
- FROG — https://skylrk.com/products/in-ear-wired-earbuds-1
- PASTEL — https://skylrk.com/products/in-ear-wired-earbuds-2
- LAKE — https://skylrk.com/products/in-ear-wired-earbuds-3

想只盯某個顏色，刪掉其他 target 即可。價格以商店 JSON 回傳的 USD 顯示（目前 25.00 USD；網站本地化顯示約 TWD 880）。

## 用法 A：GitHub Actions（免主機，5 分鐘一次）

1. 把這個 repo 推到 GitHub（private 也可以）。
2. Discord 建 Webhook：頻道設定 → 整合 → Webhook → 複製 URL。
3. GitHub repo → Settings → Secrets and variables → Actions →
   新增 `DISCORD_WEBHOOK_URL`（貼上 Webhook URL，不要寫進程式碼）。
4. Actions 頁籤 → 啟用 workflow。它每 5 分鐘檢查一次，
   也可以按 Run workflow 手動跑。
5. 先手動跑一次，確認 Discord 有收到（或 log 顯示目前庫存）。

注意：GitHub Actions 最短間隔 5 分鐘且可能延遲，熱門補貨可能被搶完。
要 30 秒級反應，用法 B。

## 用法 B：本機 / VPS（30 秒起跳，像截圖那樣）

```bash
export DISCORD_WEBHOOK_URL="https://discord.com/api/webhooks/..."
python3 monitor.py --test-notify     # 先測通知通不通
python3 monitor.py --watch --interval 60
```

間隔不要低於 30 秒，避免被商店限流（429）。機器人遇到 429 會報錯並退避，
不會硬打。

## 檔案

- `monitor.py` — 監測主程式（純 Python 標準庫，免安裝套件）
- `config.json` — 商店與監測目標
- `state.json` — 上次庫存狀態（自動產生；Actions 會 commit 回來防重複通知）
- `.github/workflows/monitor.yml` — GitHub Actions 排程
- `tests/test_monitor.py` — 離線測試（mock 資料，驗證補貨偵測與去重）

## 之後可加

- 多商品 / 多商店（config 加 target 即可）
- Telegram / LINE Notify / Email 通知
- 補貨時附直達結帳連結（variant 連結已附在通知裡）
- 價格變動通知
