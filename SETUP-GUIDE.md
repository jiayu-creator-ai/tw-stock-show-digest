# A-stage 建置指南（給非技術使用者）

目標：把自動產製流程放進你的 GitHub 公開儲存庫
`jiayu-creator-ai/tw-stock-show-digest`，讓它每天自動解析《理財達人秀》
最新一集，產出結構化股票表。

你的帳號已註冊、儲存庫已建立（main 分支，已有 README），以下步驟照順序做。
**全程不會有人跟你要密碼或金鑰**：密碼、金鑰、驗證碼都由你本人在自己的
瀏覽器裡輸入，不要貼給任何人（包括子瑜）。

---

## 步驟 0：先準備好兩樣東西

1. **子瑜給你的檔案包**：一個 zip 檔，裡面是全部要放進儲存庫的檔案
   （流程、管線程式、MCP 伺服器、說明文件）。先下載到手機或電腦，解壓縮。
2. **Gemini API 金鑰**：到 Google AI Studio（aistudio.google.com）登入 →
   左側選單點「Get API key」→ 你會看到之前建立的金鑰，點複製；
   如果找不到，就在同一頁按「Create API key」建立一把新的（免費額度）。
   金鑰只會顯示一次，複製後先貼到你自己的記事本或密碼管理工具，不要貼到對話裡。

---

## 步驟 1：把檔案放進儲存庫（兩種做法，選一種）

### 做法 A：網頁上傳（建議，手機也能做）

1. 在瀏覽器打開儲存庫：`https://github.com/jiayu-creator-ai/tw-stock-show-digest`
2. 確認上方分支是 `main`。
3. 點綠色「Code」按鈕旁邊的「Add file」→ 選「Upload files」。
4. 把步驟 0 解壓縮後的**資料夾裡面所有檔案和資料夾**（包含 `.github`、
   `bin`、`evidence`、`mcp`、`data`、`README.md` 等）一起拖進上傳區。
   你會看到檔案清單列出來，確認裡面有 `.github/workflows/daily-digest.yml`。
5. 下方 Commit message 不用改，直接點綠色「Commit changes」按鈕。
6. 回到儲存庫首頁，確認檔案都在（點進 `bin/`、`mcp/` 看得到檔案）。

注意：上傳新的 `README.md` 會取代儲存庫原本的 README，這是預期的，
新的 README 是寫給下游 AI 和訪客看的說明。

### 做法 B：用 git 指令（需要電腦）

1. 先建立一把 Personal Access Token（只用來推檔案，不用給任何人）：
   點右上角頭像 → Settings → 最下方 Developer settings →
   Personal access tokens → Fine-grained tokens → Generate new token。
   - Token name：隨便取，例如 `tw-stock-show-digest-push`
   - Expiration：選 30 天（用完就失效，安全）
   - Repository access：選「Only select repositories」，勾選
     `tw-stock-show-digest`
   - Permissions：找到 Contents，設為「Read and write」；再找到 Workflows，
     也設為「Read and write」（流程檔案放在 `.github/workflows/`，沒有
     Workflows 權限會被 GitHub 拒絕），其他不用動
   - 點 Generate token，複製那串以 `github_pat_` 開頭的 token（只顯示一次，
     存進密碼管理工具，**不要貼到對話裡，也不要給子瑜**）。
2. 在電腦終端機執行：
   ```sh
   git clone https://github.com/jiayu-creator-ai/tw-stock-show-digest.git
   cd tw-stock-show-digest
   ```
   把步驟 0 的檔案全部複製進這個資料夾（覆蓋原本的 README.md），再執行：
   ```sh
   git add -A
   git commit -m "A-stage: daily digest pipeline"
   git push
   ```
   推播時會問帳號密碼：帳號填你的 GitHub 帳號名稱，密碼貼上一步的 token
   （不是你的 GitHub 登入密碼）。

---

## 步驟 2：把 Gemini 金鑰放進 Secrets

1. 在儲存庫頁面點上方的「Settings」。
2. 左側選單點「Secrets and variables」→「Actions」。
3. 點綠色「New repository secret」按鈕。
4. Name 欄填：`GEMINI_API_KEY`（一字不差，全部大寫加底線）。
5. Secret 欄貼上步驟 0 準備好的 Gemini 金鑰。
6. 點「Add secret」。存好之後金鑰就看不到了（只顯示已設定），這是正常的。
   如果以後要換金鑰，在同一頁點 Update 重新貼上即可。

---

## 步驟 3：第一次手動測試

1. 在儲存庫頁面點上方的「Actions」。
2. 左側點「Daily Digest」。
3. 右邊點「Run workflow」按鈕 → 會跳出一個小視窗，`video_url` 留空
   （空白就是自動偵測最新一集）→ 點綠色「Run workflow」。
4. 等待執行：頁面會出現一筆新的執行紀錄，點進去可以看到步驟進度。
   第一次執行比較久（要安裝依賴、下載語音模型），**約 30–60 分鐘以上**，
   不用一直盯著，跑完會顯示綠色勾勾或紅色叉叉。

## 步驟 4：確認產出

執行成功（綠色勾勾）後，回到儲存庫首頁：

1. 點進 `data/` 資料夾，應該出現一個今天日期的資料夾
   （例如 `data/2026-12-21/`），裡面有 `digest.json` 和 `digest.csv`。
2. 點開 `data/latest.json`，確認 `n_stocks` 有數字（例如 60 幾檔）。
3. 點開 `data/status.json`，確認 `outcome` 是 `"produced"`。
4. 點開 `digest.json` 瞄一下：應該只有股票欄位（代號、名稱、參考價、
   停損、停利），**不應該出現逐字稿或大段文字**。

如果看到紅色叉叉（失敗），點進執行紀錄看是哪一步紅掉，對照下方常見原因。

## 步驟 5：排程自動啟用（不用另外開關）

只要 `daily-digest.yml` 在 `main` 分支上，排程就自動生效：
每週一至週五 23:00（台北時間）自動執行，不用按任何開關。
（GitHub 排程只在預設分支生效，`main` 就是預設分支，已經符合。）

---

## 常見問題

| 狀況 | 原因與做法 |
|---|---|
| 執行紀錄顯示 skipped，沒有產出 | 正常：當天沒有新片（休市日）或最新一集已處理過。看 `data/status.json` 的 `reason` 會寫原因。 |
| 步驟「檢查 Gemini 金鑰」失敗 | `GEMINI_API_KEY` 還沒設定或名字打錯，回到步驟 2 檢查。 |
| 偵測或下載失敗（403） | YouTube 暫時阻擋，流程會自動重試一次；仍失敗會開 issue 告警，隔一段時間按步驟 3 手動重跑一次即可。 |
| Gemini 503／429 | Gemini 容量或額度問題，流程會自動重試；若當天免費額度用完（500 次／天），隔天會自動恢復。 |
| 執行很久都沒結束 | 正常：全片管線在免費 runner 上約需 30–60 分鐘以上；超過 5 小時才算超時（流程會自動停止並告警）。 |
| 收到「摘要缺失」issue | 當天產製失敗的告警，點進 issue 看執行紀錄連結，按上表排查；修好後手動重跑一次，產出後 issue 可以關掉。 |
| 收到「摘要停滯」issue | 超過 12 天沒有新摘要（可能是排程被停用或長期失敗），按 issue 裡的連結檢查 Actions 紀錄。 |

## 之後要做的事（不用現在做）

- MCP 伺服器部署：`mcp/README.md` 有步驟，需要一個 Cloudflare 免費帳號；
  等每日摘要跑順了再部署也可以，公開 JSON 本身就已經能給其他 AI 讀取。
- ETF 名錄更新：`evidence/tw_etf_list.json` 目前是 381 檔；00417A 募集期
  結束（2026/12/21–24）後與 009837 掛牌（預計 2027/1）後再重抓更新。
- 金鑰輪替：若 Gemini 金鑰外洩或失效，到 AI Studio 重新產生一把，
  再到步驟 2 的 Secrets 頁面按 Update 換掉即可。
