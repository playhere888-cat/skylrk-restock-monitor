# SKYLRK 補貨監測機器人

監測 [skylrk.com](https://skylrk.com/)（Shopify 商店）的商品補貨，
缺貨 → 有貨時透過 Discord Webhook 通知，格式比照 Shopify Monitor 截圖。

## 原理

Shopify 商店公開商品 JSON：`https://skylrk.com/products/<handle>.js`，
每個 variant 有 `available`（是否有貨）與 `price`（分）。
機器人定時抓取、和上次狀態比對，只在「缺貨變有貨」時通知一次，不洗版。
同時也會比對商店公開目錄（`/products.json`）：第一次先建立基準，
之後出現新商品會發「上新通知」（附價格、庫存、商品頁與加入購物車連結），
並自動把新商品加入補貨監測。

目前監測目標（`config.json` 可改）：`LED IN-EAR WIRED EARBUDS` 的 4 個顏色。
注意：SKYLRK 把每個顏色做成獨立商品頁，不是同一商品的 variant，所以要分開監測 4 個 handle：

- PAPER — https://skylrk.com/products/in-ear-wired-earbuds
- FROG — https://skylrk.com/products/in-ear-wired-earbuds-1
- PASTEL — https://skylrk.com/products/in-ear-wired-earbuds-2
- LAKE — https://skylrk.com/products/in-ear-wired-earbuds-3

想只盯某個顏色，刪掉其他 target 即可。價格以台幣顯示（`config.json` 的 `currency: TWD`，機器人用 `?currency=TWD` 向商店取得台幣定價，例如耳機 TWD 880.00；改回 USD 則顯示美金）。Discord 通知與網頁版卡片都會附商品圖片。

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

程式已封裝成 Python 套件 `skylrk_monitor`，提供 CLI 與本機網頁介面：

```bash
export DISCORD_WEBHOOK_URL="https://discord.com/api/webhooks/..."
python3 -m skylrk_monitor test-notify        # 先測通知通不通
python3 -m skylrk_monitor status             # 看監測目標的即時庫存
python3 -m skylrk_monitor list               # 列出監測目標
python3 -m skylrk_monitor add https://skylrk.com/products/domo   # 新增監測商品
python3 -m skylrk_monitor remove domo        # 移除監測商品
python3 -m skylrk_monitor watch --interval 60
python3 -m skylrk_monitor serve              # 網頁介面 http://127.0.0.1:8765
```

也可以 `pip install .` 後直接用 `skylrk-monitor` 指令。

## 用法 C：桌面 GUI 程式（Shopify Monitor 視窗）

```bash
python3 -m skylrk_monitor gui
```

視窗包含：監測狀態與上次檢查時間、開始/停止按鈕、補貨通知卡片列表、
檢查間隔（秒）設定、測試通知按鈕；「設定」裡可貼 Discord Webhook URL
（只存在本機 `settings.json`，不會上傳 GitHub）並新增/移除監測商品。

打包成免安裝的桌面程式（Windows `.exe` / macOS `.app`）：

```bash
pip install pyinstaller
pyinstaller --onefile --windowed --name ShopifyMonitor app.py
```

或用 GitHub Actions 自動打包：把 `packaging/build-app.yml` 複製到
`.github/workflows/build-app.yml`（在 GitHub 網頁新增檔案），
再到 Actions 頁籤手動執行，產物在該次 run 的 Artifacts 下載。
網頁介面可以看即時庫存、貼上商品網址新增監測、移除目標、立即檢查一次，
不用手改 JSON。新加入的商品第一次只會建立基準狀態（不會誤報補貨），
之後缺貨變有貨才通知，並會發一則「新增監測」摘要到 Discord。

間隔不要低於 30 秒，避免被商店限流（429）。機器人遇到 429 會退避重試，
不會硬打。舊指令 `python3 monitor.py` 仍可使用（GitHub Actions 用它跑 check）。

## 檔案

- `skylrk_monitor/core.py` — 核心邏輯（抓取、比對、Discord 通知）
- `skylrk_monitor/cli.py` — 命令列介面（check / watch / status / add / remove / serve…）
- `skylrk_monitor/web.py` — 本機網頁介面（標準庫 http.server）
- `monitor.py` — 相容入口（GitHub Actions 執行它）
- `pyproject.toml` — 套件設定（`pip install .` 後有 `skylrk-monitor` 指令）
- `config.json` — 商店與監測目標
- `state.json` — 上次庫存狀態（自動產生；Actions 會 commit 回來防重複通知）
- `.github/workflows/monitor.yml` — GitHub Actions 排程
- `tests/test_monitor.py` — 離線測試（mock 資料，驗證補貨偵測、去重、目標管理）

## 之後可加

- 多商品 / 多商店（config 加 target 即可）
- Telegram / LINE Notify / Email 通知
- 補貨時附直達結帳連結（variant 連結已附在通知裡）
- 價格變動通知
