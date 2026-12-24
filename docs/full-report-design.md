# 完整報告設計說明（VIDEO-AI 全報告／workflow 生成器）

> 版本：2026-12-24（首版；對應 build_full_report.py 1.0.0、market_data.py
> 1.0.0、verify_next_day.py 1.0.0、shows.yaml）
> 2026-12-24 增補：十九／二十節（投影片數據表／選股紀律），對應
> build_full_report.py 1.1.0，見 §9。成本仍 NT$0。
> 2026-12-24 更新（C 線）：十九／二十節改以 A 線真實輸出重驗
> （443/443 PASS），對應 build_full_report.py 1.1.1、
> slide_tables.py 1.2.1，見 §9.3。成本仍 NT$0。
> 2026-12-24 更新（S22 item 3）：二十節併入口述補充（CPO 3 條，
> ASR 逐字稿為準，逐條標「節目口述」），對應 build_full_report.py
> 1.1.2，驗證 456/456 PASS，見 §9.4。成本仍 NT$0。
> 成本：NT$0；不新增付費 API、不新增 Gemini 呼叫。

## 1. 產物與流程

```
evidence/<video_id>/ ＋ digest.json ─┐
                                     ├─→ build_full_report.py ─→ HTML（自包含）
market_data.json（B 類，可選） ──────┘        │
shows.yaml（--show 選擇節目） ───────┘        └─→ artifact（90 天，不進公開庫）
```

Workflow（daily-digest.yml，摘要成功後才跑，皆 `continue-on-error`）：

1. `解析節目設定（shows.yaml）`：依 `workflow_dispatch` 的 `show` input
   （排程時為空 → `moneyshow`）讀出 `channel_id`／`channel_name`／
   `display_name`，供偵測與摘要步驟使用。
2. `偵測最新影片`：`--channel-id` 由上一步帶入（原預設值不變）。
3. `產出公開摘要`：`--channel` 改用解析出的 `channel_name`。
4. `抓取公開市場資料（B10–B12）`：`market_data.py`（見 §4）。
5. `生成完整報告`：`build_full_report.py --evidence-dir evidence/<vid>
   --digest data/<date>/digest.json [--market-data market_data.json]
   --out full-report/<vid>-full-report.html --show <key>
   --show-config shows.yaml`。
6. `上傳完整報告（artifact，保留 90 天）`：`actions/upload-artifact@v4`，
   artifact 名稱 `full-report-<YYYY-MM-DD>-<video_id>`；下載位置見 §6。

報告失敗絕不能拖垮摘要產製（4、5 兩步皆 `continue-on-error`；
上傳步驟只在報告成功時執行）。

## 2. shows.yaml：按節目設定（非寫死理財達人秀）

位置：A-stage 根目錄 `shows.yaml`（主程式目錄亦有一份鏡像，
`~/workspace/video-ai-platform/shows.yaml`，兩份同步）。

| 欄位 | 說明 |
|---|---|
| `key` | 節目鍵值（`--show`、workflow_dispatch `show` input 用） |
| `display_name` | 報告標頭用節目名 |
| `channel_id` | YouTube 頻道 ID（偵測 `--channel-id` 用） |
| `channel_name` | 頻道顯示名稱（`build_digest.py --channel` 用） |
| `host` | 主持人姓名 |
| `airtime` | 平日播出時間（台北時間，僅供說明） |
| `analyst_mode` | `fixed` 固定班底／`rotation_pool` 輪換池／`none` 通用版 |
| `analysts` | 分析師名單，每項 `name`＋`aliases`（逐字稿常見稱呼） |
| `detect` | 偵測條件（見 §3） |
| `notes` | 補充說明 |

內建節目：

- `moneyshow` 理財達人秀（預設）：固定 3 位（朱家泓、股魚、翁士峻）。
- `fortune` 財富達給厚：東森財經台，19:00 播出，主持蔡侑達，來賓
  輪換（張甄薇、蘇威元、謝宗霖、陳唯泰）；`detect` 設
  `title_must_contain: 全集`、`max_duration_s: 7200`。
- `generic` 通用節目：無分析師名單；報告不做分析師對照。

### 加新節目

只需在 `shows.yaml` 的 `shows:` 下加一組設定（key、頻道、主持人、
分析師模式與名單、偵測條件），不必改程式。排程要跑新節目時，
另開一組排程（或手動 `workflow_dispatch` 傳 `show`）；現階段只排
理財達人秀，第二排程的時間點由裕決定。

### 輪換池模式（`rotation_pool`）

設定檔列的是「可能出演者」；報告生成時以當集證據實際出現者為準
（開場介紹／逐字稿說話人標籤／交棒詞），未出演者不列入分析師對照
與選股分析。若當集無任何池內成員出現，章節退回通用版。

## 3. 偵測配合（detect_new_video.py，現階段不改）

現況：`detect_new_video.py` 已參數化 `--channel-id`（預設理財達人秀）
與 `--min-duration`（片長下限）；workflow 已改為從 `shows.yaml`
帶入 `--channel-id`。

《財富達給厚》的偵測條件已寫進 `shows.yaml`（`detect` 欄位），但
`detect_new_video.py` 尚未實作對應過濾，原因：偵測是排程關鍵路徑，
不擅自大改。未來要排程此節目時，需在 `detect_new_video.py` 的候選
篩選迴圈（約第 307–341 行，`_meta`／`best_dur` 附近）加入：

- 標題過濾：候選標題須含 `detect.title_must_contain`（例如「全集」），
  排除「愛的股勵」盤中直播 VOD；
- 片長上限：`duration <= detect.max_duration_s`（例如 7200 秒），
  與現有 `--min-duration`（下限）對稱，可命名 `--max-duration`。

在該改動完成並以 `--force-url` 實測一集之前，不排程《財富達給厚》。
手動測試方式：`workflow_dispatch` 傳 `show=fortune`＋`video_url` 為當日
全集網址（偵測的 `--force-url` 模式已可餵任何影片）。

## 4. B 類公開市場資料（market_data.py）

範圍：digest 股票中「有畫面參考價 或 Gemini 觀點非僅提及 或 ASR 有提及」
之聯集（12/23 集為 42 檔）；僅投影片列出者不抓。產物
`market_data.json`，供報告讀取；抓不到時該節標「無資料」，不編數字。

| 項目 | 來源（實測） | 覆蓋（12/23 集，2026-12-24 重跑驗證） |
|---|---|---|
| B10 股價／技術指標 | 上市：TWSE STOCK_DAY（逐月）；上櫃：Yahoo chart（`.TW` 先試、`.TWO` 再試） | 42/42（指標 42 檔皆算出） |
| B11 法人籌碼 | 上市：TWSE T86（最近 10 交易日）；上櫃：TPEx 3itrade | 30/42（30 上市皆有；12 上櫃無資料） |
| B12 財報實查 | 上市：TWSE BWIBBU（本益比／殖利率／淨值比） | 30/42（30 上市皆有；12 上櫃無資料） |

12/23 集範圍內 42 檔＝上市 30＋上櫃 12（5483 中美晶為上櫃，非上市）。
報告十四節列 32 檔（有 B 類資料的卡片；另 10 檔範圍內股票為僅投影片
列出，不進十四節）；十五節列 21 檔（有法人資料的卡片）；十六節列
全部 35 張卡片（有 BWIBBU 者 21 檔、無資料者 14 檔）。
另有 3 張卡片不在 market_data 抓取範圍內（3596 智易、2395 研華、
2303 聯電：無畫面參考價、觀點為僅提及、ASR 無配對），卡片上明確標示
「未納入本次公開資料抓取範圍」，而非靜默缺漏。

失敗原因（實測，非推測）：

- TPEx 官網（st43／3itrade）自本 VM／runner 出口被 Cloudflare 擋
  （302／525／空回應），故上櫃股價改走 Yahoo chart、上櫃法人無資料。
- MOPS 營收 ajax（`ajax_t05st10_2`）被安全頁面擋；Yahoo quoteSummary
  需 crumb。故營收年增／EPS／毛利率實查本版無資料（待辦）。
- digest 的 `market` 欄位本集全標「上櫃」（管線既有問題，連 2330
  台積電亦然）；`market_data.py` 改以 BWIBBU 名錄判定上市／上櫃，
  報告的市場別亦以該名錄校正，並在「證據與限制」註明（待辦：修
  build_digest／report 的 market 欄位）。

指標方法（寫在報告內）：均線＝收盤價簡單平均；MACD＝EMA12−EMA26、
DEA 為 DIF 的 9 日 EMA；KD＝9 日 RSV 平滑（K/D 初值 50）；RSI＝14 日
Wilder 平滑；量比＝最新量／前 20 日均量；支撐／壓力參考＝60／20 日
高低點與 20／60 日均線中最接近收盤價者，僅供對照，非預測。

## 5. 報告章節與方法

章節：一 盤勢分析／二 個股分析／三 選股分析／四 買賣支撐／
五 技術面總覽／六 籌碼面分析／七 基本面速覽／八 分析師觀點對照／
九 族群輪動表／十 催化劑日曆／十一 術語解釋／十二 節目時間軸／
十三 可信度說明／十四 技術指標實算／十五 法人籌碼實數／
十六 財報數字實查／附表：全檔提及清單／證據與限制／
十九 投影片數據表／二十 選股紀律（見 §9）。

方法要點（皆為確定性抽取，無 Gemini 呼叫）：

- 卡片：口頭詳解者才寫卡片（Gemini 股票清單標示「口述」，或逐字稿行
  提及，或 ASR 配對有口述）；僅投影片列出者只列名單。12/23 集：
  卡片 35 檔／僅投影片列出 45 檔／合計 80 檔（2026-12-24 修正前為
  36／44；見下「子字串誤判」）。
- 分析師歸屬（依序）：S 說話人標籤（≥2 行且一致）→ H 交棒時段
  （逐字稿「有請／廣告回來…要上場」串場句切分；12/23 集區塊為
  朱家泓 03:07–23:14、股魚 23:14–33:14、翁士峻 33:14–48:48）→
  C 投影片標題對應開場主題；無法歸屬者標「未歸屬」。歸屬依據寫在
  每張卡片上；說話人標籤覆蓋率（12/23 集 20.0%）寫在八節與證據節。
- 價位：只取節目提及（逐字稿／OCR 原文引述）或標示為 digest 畫面
  參考價；沒提到的寫「節目未提及」。digest 的機械停損／停利不採用。
  價位歸屬（2026-12-24 價位抽查後修正，build_full_report.py v1.0.1）：
  先以各檔前兩次提及為錨點、±20 秒內認領含數字＋支撐／壓力等關鍵詞
  的行；再全域裁決——同一行被多檔認領時只歸屬一檔（優先錨點在該行
  之前含行內者，其次錨點最近者，行內同名且名字在數字之前者優先）；
  未認領的行以前後最近提及為同一檔（皆 ≤120 秒、無其他可靠提及介入）
  時補歸屬（須為裸數字，排除 5%、11 月等）；歧義名稱（如「大量」）
  不參與價位錨定；四節指數行只取含萬位以上數字的行（加權指數約
  2–4 萬點，個股價位極少超過 1 萬元）。12/23 集實證：2560 支撐歸屬
  台光電（前後提及皆台光電）、前高 336 歸屬智易（原誤歸聯電／特力／
  雅特力）、587 歸屬金像電（原南亞卡片亦誤引）、34847 歸屬加權指數。
- 子字串誤判（2026-12-24 修正，影響卡片數）：逐字稿比對改為「出現
  位置」判定——某名稱的出現若整個落在另一檔更長名稱的出現範圍內
  （如「特力」落在「雅特力-KY」內）不算提及。12/23 集 2908 特力
  的 22 次 OCR 提及全為「雅特力-KY」子字串、ASR 0 次、Gemini 清單
  無 2908，故自卡片移至僅投影片列出（digest 80 檔總數不變）。同類
  問題亦存在於管線的 stock_matches（digest 的 n_mentions），屬 S20
  待辦，不在本任務修復範圍。
- 上詮（3363）等 Gemini-only 5 檔（3363、4991、5388、6223、6442）
  未計入核實數，僅列於可信度與證據節，不寫卡片。
- 3167 大量：名稱為常用詞彙，ASR／OCR 極易把一般用語誤判為股票提及
  （S6／S7 實證），A9 單獨註記。
- 術語解釋：只列逐字稿出現的英文術語，解釋取自節目本身說法，
  沒解釋的寫未解釋。
- B13 事後驗證不在報告內（見 §7）。

## 6. Artifact 下載

GitHub 儲存庫 → Actions → Daily Digest → 任一成功產製的 run →
頁面下方 Artifacts → `full-report-<YYYY-MM-DD>-<video_id>`（zip，
內含 `<video_id>-full-report.html`，保留 90 天）。首測為 2026-12-24
23:00 排程的 12/24 新片（若當晚驗證通過並推送）。

## 7. B13 事後驗證（bin/verify_next_day.py，獨立腳本）

介面：`--digest <digest.json> --program-date <date> [--as-of <date>]
--out <verification.json>`。取 digest 中觀點為看多／中立的股票，
基準價優先用 digest 畫面參考價（否則節目日收盤），對照驗證日收盤
（TWSE／Yahoo，與 market_data.py 同一抓法），輸出漲跌幅與是否與
觀點同向；驗證日無資料時整表標「無資料」。

待辦（隔日排程加一步）：T+1 另開排程跑本腳本 `--as-of T+1`，產物以
artifact 留存 90 天；不回寫當日報告 HTML。本次已用 12/23 集＋12/24
收盤本地驗證介面可用（見 S20 摘要），報告內不放隔日驗證表。

## 8. 已知限制與待辦

- digest `market` 欄位全標上櫃（見 §4）：待修 build_digest／report 的
  市場別來源；本報告已以 BWIBBU 名錄校正顯示。
- B12 營收年增／EPS／毛利率實查無資料（見 §4）：待接穩定來源
  （MOPS 需克服安全頁面／cookie，或其他授權來源）。
- 上櫃法人籌碼無資料（TPEx 端點被擋，見 §4）。
- 《財富達給厚》偵測過濾未實作（見 §3），現階段不排程。
- B13 隔日排程未建（見 §7）。
- 報告步驟在 runner 上的首次實測為 2026-12-24 23:00 排程（12/24 新片）。

## 9. 投影片數據表與選股紀律（十九／二十節，build_full_report.py 1.1.2）

### 9.1 資料來源與退化行為

- 來源優先順序：(1) `evidence/<video_id>/slide_tables.json`（A 線
  `bin/slide_tables.py` 產出）；(2) 無檔時，以 `slide_tables` 模組即時
  解析當集 OCR（`parse_slide_tables(ocr_results, stock_list)`，
  `ocr_results` 為修正版 OCR 的 `results`；名錄優先用完整名錄
  `<evidence-dir>/../tw_stock_list_all.json`，缺檔時才退回 digest 的
  當集名錄——僅用 digest 名錄時 CPO「環宇-KY」曾被模糊比對誤判為
  3661 世芯-KY，完整名錄可避免）；(3) 模組缺失或解析失敗時，
  十九／二十兩節顯示「本集未檢出投影片表格」，不報錯，報告其餘 18 節
  不受影響。來源寫在證據與限制節（file／live／未檢出）。
- `slide_tables.json` 結構：`{"tables": [...], "logics": [...]}`。
  每張 table：`{"title", "table_type"`（`dip_base`／`bull_picks`／
  `asic_cpo`／`cpo`，新類型直接新增，不寫死）`, "time_s"`（首幀秒數）,
  `"time_end_s", "columns", "rows": [{"code", "name", ...其餘欄位（鍵名
  即欄位標題）}], "source_frames"}`。每條 logic：`{"title", "items":
  [...]（字串或 `{"text", "time_s"}`）, "time_s", "linked_codes":
  [...], "note"（可選）}`。
- 口述補充（二十節，S22 item 3，通用機制）：選填的
  `evidence/<video_id>/oral_supplements.json`，
  `{"supplements": [{"logic_title", "time_s", "time_end_s", "text"}]}`；
  builder 以 `logic_title` 對應既有邏輯條目附加條目（`source="oral"`），
  標題對不上、無文字或無時間者略過並記警告；無檔時二十節僅呈現
  投影片內容。補充內容以 ASR 逐字稿區段為準提取、Gemini 逐字稿同區段
  交叉核對；ASR 區段找不到的內容不編造、不併入。
- 行資料鍵名即欄位標題（例如 `"今日收盤（元）": "205.5"`），數值保持
  投影片原文寫法（`"4,200"`、`"+1.05"`、`"5.85%"`、`"100/55.1"` 不重算、
  不正規化）；缺值以 `null` 表示，報告顯示「—」。

### 9.2 呈現規則（鐵律延伸）

- 十九節每張表一小節：標題、影格時間（`mm:ss`，有迄幀時為起–迄）、
  來源影格張數、欄位與全部列；表頭註明「節目投影片數據」，與十四～
  十六節的 B 類補算（報告補算）明確區分，不得把節目數字寫成報告自算。
- 缺值（`null`／空字串／單獨 `"-"`）顯示「—」；未解析出代號的列，
  代號欄顯示「未解析」，不臆測補代號。投影片本身無代號欄時（如 12/23
  集 CPO 表僅列名稱），報告補一代號欄；12/23 集 CPO 表 10 列中 3 列
  標「未解析」（聯亞／穩懋／上詮，殘字無法唯一對應），其餘 7 列已解析
  出代號。評語類邏輯附 `note` 時（如句尾疑似遭畫面裁切），報告一併
  呈現該註明。
- 表格欄多時以橫向捲動容器（`.scroll-x`）呈現，不撐破版面；報告仍為
  單一自包含 HTML，無新增外部請求（無 `<script>`／`<link>`／`src`）。
- 二十節每條紀律成小節：標題、來源影格時間、規則條列（附各項時間點
  者標 `mm:ss`）、連結股票（代號連結到附表全檔清單錨點
  `#stock-<code>`；附表無該檔時只顯示代號與名稱、不硬連）。口述補充
  條目另標「節目口述 `mm:ss`」，該條小節附註明「標「節目口述」者為節目
  口頭補充（ASR 逐字稿），非投影片文字」；標頭段落與證據節註明口述補充
  條數與來源檔。
- 附表每列加 `id="stock-<code>"` 錨點，供二十節連結；不改變附表其餘內容。

### 9.3 12/23 集驗證（2026-12-24，C 線以 A 線真實輸出重驗）

- 驗證檔：`full-report-work/slide-tables/report-with-tables.html`
  （154,096 位元組，20 節，build_full_report.py 1.1.1，來源 file），
  逐項核對腳本
  `full-report-work/slide-tables/verify_slide_tables.py`，443/443 PASS。
  唯一標準為 `bin/test_slide_tables.py`（14/14 通過；解析器差異集合
  與 `EXPECTED_DIFFS` 完全相等，25 項）。B 線手寫範例檔（舊 365/365）
  已退役。
- 4 張表：跌深打底 8 行（600–700s）、多頭可用之兵 10 行（790–880s）、
  ASIC 8 行（1340–1370s）、CPO 10 行（1610–1700s），共 36 行；五大紀律
  5 條、跌深打底三條件 3 條、ASIC／CPO 評語各 1 條（皆截斷句，各附 1 則
  裁切註明）；卡片 35／僅投影片列出 45／合計 80 檔與 18 節版一致，
  s1–s16 逐字不變。
- 備援路徑實測：移開 `slide_tables.json` 後即時解析（來源 live），
  s19／s20 與檔案版逐字一致；從非 bin/ 工作目錄執行亦通過。模組缺失
  時兩節顯示未檢出、其餘 18 節不受影響。
- Ground-truth 差異 25 項（皆已裁決）：GT 漏列 7（解析器正確）、CPO EPS
  與 GT 牴觸 4（大立光 188.7、玉晶光 38.4、上詮 12.5、波若威 10.2，
  OCR 全幀一致，解析器為準）、CPO 代號未解析 3、殘字名 3、ASIC 類別
  OCR 片段 2、紀律缺首字「嚴」2、評語截斷 2、標點 1、GT 寫「-」1。
  手寫範例與真實輸出的主要出入：CPO 未解析 10 列→3 列、五大紀律標題
  與條文為人工潤飾版→解析器原文、CPO 評語 4 項（含口述補充）→1 項
  截斷句（口述補充非 A 線輸出，不混入）。

### 9.4 口述補充併入（S22 item 3，2026-12-24）

- 12/23 集 CPO 評語：投影片條文 1 項之外，併入 ASR 逐字稿
  1655–1717 秒（27:35–28:37）區段提取的口述補充 3 條——(1) 整體動能
  往中游移動，今年聚焦上游磊晶、明年中游出貨動能提高（27:37）；
  (2) 中游公司有相同問題，就是跌爛（28:16）；(3) 中游今年以送樣為主、
  無明確營收，營收開始出來時現價有委屈的機會（28:21）。Gemini 逐字稿
  同區段逐行交叉核對一致；同音字以 Gemini 校正（磊晶／營收／零組件）。
- B 線手寫版另有一條「3成資金做這種股票」，ASR 與 Gemini 在該區段皆無
  此內容（僅見於多頭表影格 OCR 的燒錄字幕），故不併入。
- 驗證：`full-report-work/slide-tables/report-with-tables.html`
  （155,010 位元組，20 節，build_full_report.py 1.1.2，來源 file），
  逐項核對 456/456 PASS（S21 的 443/443＋新增 13 項口述檢查）；
  s1–s17、s19 與 v1.1.1 版逐字一致，僅 s18、s20 因口述補充而異；
  即時解析（來源 live）s19／s20 與檔案版逐字一致；回歸
  `--skip-rebuild` 285/286、0 FAIL（與 S21 基準一致）。
