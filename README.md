# Restock Radar

監測**任何 Shopify 商店**的補貨、上新與降價，透過 **Discord 和／或 Telegram** 即時通知，
補貨時可自動打開已加入購物車的結帳頁。輕量（只用 Python 標準庫）、有桌面版、也能用 GitHub Actions 免主機運作。

> 前身是「SKYLRK 補貨監測」。SKYLRK 現在是內建的一個預設清單，舊設定會自動轉換，不用重設。

## 功能

- **多商店**：一次監測多家 Shopify 商店，每家店的狀態、限流、通知佇列各自獨立。
- **貼網址就能加**：貼商品網址 → 自動建立商店並加入監測；貼商店網址 → 監測整間店的上新。
- **上新關鍵字過濾**：每家店可設關鍵字／排除字（比對商品名稱、品牌、類型、標籤），只通知你在意的新品。
- **補貨通知**：缺貨 → 有貨時通知一次，不洗版；附商品頁與「直接結帳」連結。
- **降價通知**：每家店可選只通知降價（預設）、漲跌都通知或關閉，忽略 1% 以下匯率雜訊。
- **限流保護**：某家店回 429 時只暫停那家店幾分鐘（60 秒起、最多 10 分鐘），其他商店照常監測。
- **補貨紀錄**：本機 `events.log`，桌面版「紀錄」或 `history` 指令回顧。
- **預設清單**：一鍵加入整理好的熱門商店／商品（`presets.json`，可遠端更新，不用發新版）。
- **自動檢查新商店（桌面版）**：貼上新商店網址後自動確認是不是 Shopify、有沒有擋查詢、幣別、商品數與回應速度，跳出「建議設定」一鍵套用；商品尺寸直接點按鈕排順序；每家店可設自己的檢查間隔。
- **搶購輔助（桌面版）**：程式只幫你把結帳頁準備好，付款一律你自己按。
  - **尺寸優先順序**：每件商品（或整家店）設 `M, L, S`，補貨時挑第一個有貨的尺寸開結帳頁；都沒貨就只通知。
  - **收件資料預填**：Email、姓名、地址、電話帶進結帳頁（只存本機，不存卡號）。
  - **用自己的 Chrome / Edge 開**：可指定瀏覽器設定檔，存好的地址、Google Pay、Shop Pay 會自動跳出。
  - **發售倒數模式**：設定每週發售時間，前後幾分鐘內自動加快檢查（最快 3 秒），平常放慢。
  - **發售日曆**：記下個別商品的發售日期時間（設定 →「日曆・網頁」），到點前後同樣自動加速；開啟同步時也會顯示在網頁版。
    網址填 Shopify 商品頁的話，狀態會自動更新（還沒上架→即將發售→開賣中・有貨 x/y→已售完），真的開賣時通知；時間到了還沒開賣（店家延後）會繼續加速檢查 60 分鐘。
    每筆可記「抽籤網址」和「截止時間」：開賣前 10 分鐘、開賣時、抽籤截止前 1 小時與 10 分鐘提醒，有設定 Telegram／Discord 就推到手機。只記錄和提醒，不代你報名。
- **非 Shopify 網頁監測（桌面版）**：Nike、New Balance 等官網的商品頁，最少每 60 秒讀一次（誠實的 User-Agent，不繞過防護），依頁面標示的庫存（schema.org）或「加入購物車／Sold out」等字判斷，變成有貨時通知。不支援售票網站。
- **情報站**：GitHub 每 30 分鐘讀 Hypebeast、Sneaker News、Highsnobiety 的 RSS（各站公開給閱讀器用的格式，不爬網頁），新文章符合關鍵字就通知 Discord／Telegram，並從標題猜發售日期；網頁版「發售日曆」裡一鍵加入日曆。關鍵字在網頁上新增／移除（送出 `intel: add 關鍵字` 請求）。
- **網頁版發售日曆**：「發售日曆」按鈕記下發售時間與抽籤截止，倒數、開賣前 2 分鐘與抽籤截止前 1 小時／10 分鐘提醒（網頁開著時），可下載 .ics 加到手機行事曆（網頁關著也會提醒）；頁面附 Telegram 手機推播設定教學。
  - **計時紀錄**與**演練結帳**：記下「偵測到補貨 → 開啟結帳頁」花幾秒；演練會實際開一次結帳頁但不付款。

## 桌面程式（推薦給一般使用者）

- **Windows**：https://github.com/playhere888-cat/skylrk-restock-monitor/releases/download/desktop-v1/ShopifyMonitor-Windows.zip
- **macOS**：https://github.com/playhere888-cat/skylrk-restock-monitor/releases/download/desktop-v1/ShopifyMonitor-macOS.zip
- 使用說明：https://playhere888-cat.github.io/skylrk-restock-monitor/share.html

1. 第一次開啟若跳系統警告：Windows 點「其他資訊 → 仍要執行」；Mac 在程式上按右鍵選「打開」。
2. 「設定」→「商店與商品」：貼商品網址或商店網址；想監測 SKYLRK 就按「加入預設清單」。
3. 「設定」→「通知」：Discord Webhook 和／或 Telegram（@BotFather 建 Bot → 貼 Token → 對 Bot 傳一則訊息 → 按「自動偵測」）。
4. 「設定」→「搶購」（選用）：選瀏覽器、填收件資料、設定發售倒數；商品的尺寸優先順序在「商店與商品」選商品後設定。
5. 按「開始監測」。勾選「自動開結帳」會自動打開已加入購物車的結帳頁；程式不會自動付款、不儲存卡號。
   可先按「演練結帳」確認預填與瀏覽器設定正確。

設定只存在本機（Windows `%APPDATA%\RestockRadar`、macOS `~/Library/Application Support/RestockRadar`），
舊版的 `SKYLRKMonitor` 資料夾第一次開啟時會自動複製過來。

## 用法 A：GitHub Actions（免主機，5 分鐘一次）

1. Fork 這個 repo，編輯 `config.json` 的 `stores`（或在本機用指令改好再 commit）。
2. Settings → Secrets and variables → Actions：新增 `DISCORD_WEBHOOK_URL`，和／或 `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID`。
3. Actions 頁籤啟用 workflow，先按 Run workflow 手動跑一次確認收到通知。

GitHub Actions 排程最短 5 分鐘且可能延遲；要 30 秒級反應請用桌面版或用法 B。

## 用法 B：本機 / VPS

```bash
export DISCORD_WEBHOOK_URL="https://discord.com/api/webhooks/..."          # 可選
export TELEGRAM_BOT_TOKEN="123456:ABC..."  TELEGRAM_CHAT_ID="123456789"    # 可選

python3 -m skylrk_monitor add https://shop.example.com/products/cool-tee   # 加商品（自動建立商店）
python3 -m skylrk_monitor store add shop.example.com                        # 只加商店（監測上新）
python3 -m skylrk_monitor store set example --keywords "collab, limited" --exclude kids
python3 -m skylrk_monitor store set example --price-alerts any              # drop | any | off
python3 -m skylrk_monitor preset list && python3 -m skylrk_monitor preset add skylrk
python3 -m skylrk_monitor list                                              # 所有商店與商品
python3 -m skylrk_monitor test-notify                                       # 測試通知
python3 -m skylrk_monitor watch --interval 60                               # 持續監測
python3 -m skylrk_monitor status | history | serve | gui
python3 -m skylrk_monitor telegram-chat-id --token <token>
```

`pip install .` 後可直接用 `restock-radar` 指令（舊的 `skylrk-monitor` 仍可用）。間隔建議 30 秒以上。

## config.json（v2）

```json
{
  "version": 2,
  "stores": [
    {
      "id": "skylrk", "domain": "skylrk.com", "currency": "USD",
      "watch_new": true, "keywords": [], "exclude_keywords": [], "price_alerts": "drop",
      "size_priority": ["M", "L"], "interval": 60,
      "targets": [{ "handle": "domo", "label": "DOMO (S)", "variants": [], "quantity": 1,
                    "size_priority": ["L", "M", "S"] }]
    }
  ],
  "pages": [
    { "url": "https://www.nike.com/tw/t/...", "name": "Air X", "interval": 120,
      "in_words": ["加入購物車"], "out_words": ["售完"] }
  ]
}
```

`pages`（選填）是非 Shopify 網頁監測；`in_words`／`out_words` 不填就用內建的常見字。

舊格式（`{"store": ..., "targets": [...]}`）載入時自動轉換；`state.json` 也會自動轉成每家店一個區塊。

## 原理

Shopify 商店公開商品 JSON：`https://<商店>/products/<handle>.js`（每個款式有 `available` 與 `price`），
以及公開目錄 `/products.json`（偵測上新）。程式定時抓取、和上次狀態比對，只在狀態改變時通知。
結帳連結用 Shopify 通用的 `/cart/<variant_id>:<數量>?checkout`。
部分商店會開防護擋自動查詢，這類商店無法監測（新增時程式會提示）。

## 手機監測網頁

https://playhere888-cat.github.io/skylrk-restock-monitor/ （目前顯示 SKYLRK 商店的即時庫存）

店家擋網頁直接讀取時，資料改從這兩個地方來：

- **交給 GitHub 監測**：網頁上的按鈕會開一則 `watch: 網域` 的 issue，`web-watch.yml` 把店加進 `config.json`（只讀商品清單、不發上新通知）並回覆結果；讀不到的店會自動移除並記在 `state.json` 的 `_web_blocked`。
- **桌面程式同步**：桌面版「設定 → 通知 → 同步到網頁版」填一個只給這個專案 Contents 讀寫權限的 GitHub 權杖，每 10 分鐘（有變化才）把電腦讀到的商品清單寫進 `relay.json`。擋機房網路的店（例：humanmade.jp）通常從家裡的網路讀得到。

店家只擋商品清單（`/products.json`）時，會改讀它公開給搜尋引擎的 sitemap，再逐一讀商品頁（每輪最多 25 頁，其餘用快取）。不偽裝瀏覽器、不換 IP、不解驗證碼。

## 檔案

- `skylrk_monitor/core.py` — 核心：多商店設定與遷移、抓取、比對、Discord / Telegram 通知、限流、紀錄
- `skylrk_monitor/presets.py`、`presets.json` — 預設清單（內建一份，遠端 `presets.json` 可更新）
- `skylrk_monitor/cli.py` — 命令列；`gui.py` — 桌面版；`web.py` — 本機網頁介面
- `docs/` — GitHub Pages（手機監測網頁、下載說明）
- `config.json` / `state.json` — 監測設定與狀態（Actions 會 commit `state.json` 防重複通知）
- `tests/test_monitor.py` — 離線測試

## 發版

1. 改 `skylrk_monitor/core.py` 的 `APP_VERSION` 和 `packaging/release.json`（版號與更新說明）。
2. Actions → 「Build desktop app」重新打包（下載連結不變）。Mac 機器排不到時，每 3 小時會自動重試，只重做比程式舊的檔案。
3. 三個平台都更新後，workflow 會自動把 `version.json` 改成新版號，已安裝的使用者才會收到更新提醒。

## 注意

本工具只讀取商店公開資料並提供通知與結帳連結，不會自動付款或繞過商店防護。請自行遵守各商店的使用條款。
