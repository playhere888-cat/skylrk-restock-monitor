# SKYLRK 補貨監測 — 專案規則

版本：2026-12-20。開工前先讀全域偏好，再讀本檔；衝突時本檔優先。

## 專案
- Repo：playhere888-cat/skylrk-restock-monitor；監測 skylrk.com 補貨與上新。
- 監測頁：https://playhere888-cat.github.io/skylrk-restock-monitor/

## 鐵則
- 只監測與通知，**不代搶、不自動購買、不自動付款**；桌面程式可自動開結帳頁，不可自動付款（程式會分享給朋友）。
- 耳機補貨：4 色各數量 5、直達 Shop Pay 結帳；其他商品數量 1。價格只顯示 USD。
- 結帳頁選購的包裹保護（約 US$2.98）不買，使用者手動關閉；維持直接結帳流程，不要改購物車流程。
- 只在補貨或上新時通知，不回報 GitHub 限流等基礎設施噪音；通知標可信度、附直接結帳連結。
- GitHub 排程間歇停擺是常態：備援守望永久保留、不自動退役；宣稱恢復前看連續多次執行時間戳。
- 下架商品保留狀態不當錯誤；重新上架視為補貨通知。顯示狀態與官網不一致時先查清（可能是隱藏商品頁仍可買）再解釋。
- 桌面程式發版：APP_VERSION 與 version.json 同步 bump，程式內更新提醒不可移除。
- Webhook／token 等秘密不進 repo、不進聊天。

## 驗證
- 改監測邏輯後實抓商店資料驗證 variants 與目錄零差異才回報。
- 覆蓋缺口誠實歸零並說明證據，不淡化。

## 共通 skills（2026-12-20）
- `skills/verify-before-claim/SKILL.md`：宣稱完成前附證據，分清備好／推送／上線。
- `skills/systematic-debugging/SKILL.md`：先找根源附數字，不從查不到推論。
- `skills/plan-first/SKILL.md`：多步驟先列計畫、驗證方式與紅線。

## Token 用量（2026-12-21）
- 排程／輪詢先算每日 AI 輪數與免費額度，套用「腳本先擋、AI 後判」；監控與降低方法見同步包 `02-token用量監控與降低使用.md`，不複製全文到本檔。
