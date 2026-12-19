# tw-stock-show-digest｜理財達人秀每日結構化股票表

每天自動解析 YouTube 股票節目《理財達人秀》，產出**只含結構化股票表**的
公開摘要，供其他 AI 作選股及停損停利參考。

## 公開內容（只有這些）

- `data/<日期>/digest.json`：當日結構化股票表（代號、名稱、參考價、停損、
  停利、波段狀態、研究優先級、首次提及、觀點、核對狀態）
- `data/<日期>/digest.csv`：同上，CSV 形式
- `data/latest.json`：最新一日的指標
- `data/index.json`：歷史摘要清單
- `data/status.json`：最近一次執行狀態（產出／跳過／失敗）
- `data/processed.json`：已處理影片紀錄

**不公開完整逐字稿、ASR、OCR、影格。** 價格為節目播出時畫面表格價位，
非即時行情；本資料為節目內容整理，僅供研究參考，**不構成投資建議**。

## 下游 AI 如何使用

- 最省額度：讀 `data/latest.json` 找到最新日期，再讀該日 `digest.json`
  （約數千 tokens）；不要餵完整逐字稿。
- MCP 伺服器：見 `mcp/`（Cloudflare Worker，部署後提供 tools：
  `list_digests`、`get_digest`、`query_stock`）。
- 直接讀 JSON：
  `https://raw.githubusercontent.com/jiayu-creator-ai/tw-stock-show-digest/main/data/latest.json`

## 自動產製

- 每天週一至週五 23:00（台北時間）由 GitHub Actions 自動執行
  （`.github/workflows/daily-digest.yml`）：偵測頻道最新一集 → 執行管線
  （Gemini 主線＋本機 ASR／OCR 核對線）→ 產出摘要 → 提交回儲存庫。
- 休市日無新片為正常跳過；執行失敗會自動重試一次，仍失敗則開 issue 告警。
- 每週一看門狗檢查摘要新鮮度（`.github/workflows/check-freshness.yml`）。

## 檔案說明

- `bin/`：管線程式（解析、ASR／OCR、核對、報告、摘要產製）
- `evidence/tw_etf_list.json`：台股 ETF 完整名錄（381 檔，證交所公開 ISIN 資料）
- `.github/workflows/`：每日摘要與新鮮度看門狗
- `mcp/`：MCP 伺服器程式碼與部署說明
- `SETUP-GUIDE.md`：建置步驟（給非技術使用者）

## 免責聲明

本專案內容來自公開節目資訊整理，不構成投資建議；投資有風險，請自行判斷。
YouTube 影片內容著作權歸原創作者所有，本專案不轉載完整逐字稿。
