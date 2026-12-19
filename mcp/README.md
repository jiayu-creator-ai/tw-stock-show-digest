# MCP 伺服器部署說明（Cloudflare Workers，免費層）

## 狀態

**程式碼已備妥，尚未部署。** 部署需要一個 Cloudflare 免費帳號（不用綁卡），
以下步驟須由使用者本人操作，約 10 分鐘。

## 部署步驟

1. 到 dash.cloudflare.com 用 Email 註冊免費帳號（不用綁卡），登入後點左側
   Workers & Pages。
2. 在本機（或任何有 Node.js 的電腦）安裝 Wrangler：
   `npm install -g wrangler`
3. 登入：`npx wrangler login`（會開瀏覽器，請按 Allow 授權）。
4. 進到本儲存庫的 `mcp/` 目錄，執行：`npx wrangler deploy`
5. 部署成功後會得到一個網址，例如
   `https://tw-stock-show-digest-mcp.<你的子網域>.workers.dev`，
   MCP 端點為該網址＋`/mcp`（例如
   `https://tw-stock-show-digest-mcp.xxx.workers.dev/mcp`）。

## 下游 AI 如何接

- Claude Desktop／Claude Code：在 MCP 設定加一個 Streamable HTTP 伺服器，
  URL 填上面 `/mcp` 端點。
- Cursor／ChatGPT（支援 MCP 者）：同樣以遠端 MCP 伺服器方式加入。
- 沒有 MCP 能力的 AI：直接讀公開 JSON，
  `https://raw.githubusercontent.com/jiayu-creator-ai/tw-stock-show-digest/main/data/latest.json`。

## 免費額度與限制

- Workers 免費層每天 100,000 次請求、每請求 CPU 10 毫秒；本 Worker 只做
  輕量查詢（讀公開 JSON、過濾），遠低於上限。
- Worker 不存任何金鑰、不存任何機密；資料本身就是公開的。

## 測試

部署後可用 curl 測試（把網址換成實際部署網址）：

```sh
curl -X POST https://<你的 worker 網址>/mcp \
  -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}'
```

應回傳三個工具（list_digests、get_digest、query_stock）。
