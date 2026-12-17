# SKYLRK monitor speed trigger

Cloudflare Worker，每 5 分鐘（24 小時）觸發 `monitor.yml` 的 workflow_dispatch，
補 GitHub 內建 `*/5` 排程的間歇空窗。備援守望與通知規則不變。

## 部署（Workers Builds Git 整合）
1. Cloudflare Dashboard → Workers & Pages → Create → Import a repository，
   選 `playhere888-cat/skylrk-restock-monitor`，Root directory 填 `speed-trigger`。
2. 部署後到該 Worker → Settings → Variables and Secrets，新增 Secret：
   名稱 `GH_TOKEN`，值為 GitHub fine-grained PAT
   （只選此 repo，Repository permissions → Actions: Read and write）。
3. 打開 Worker 網址應回 `dispatched` 或 `skip: ...`；之後每 5 分鐘自動觸發。
