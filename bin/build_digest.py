#!/usr/bin/env python3
"""公開摘要產製器（A-stage）。

把管線產出的完整報告 JSON（reports/<vid>-report.json，含逐字稿、ASR、
OCR、影格、R04 深度檔案）轉為「只含結構化股票表」的公開摘要，寫入
data/<program-date>/digest.json ＋ digest.csv，並更新 data/latest.json、
data/index.json、data/processed.json。

公開範圍鐵律（使用者已決定：只公開結構化股票表，不公開完整逐字稿）：
- 摘要只從 allowlist 欄位組裝，不複製報告全文。
- 產出後做禁制內容檢查：摘要內不得出現逐字稿、ASR、OCR、口述摘錄、
  章節重點、個股深度檔案等欄位或文字；檢查失敗即退出、不寫檔。
- 價格欄位來自節目播出時畫面表格（參考價＝表格價位眾數，停損＝參考價
  ×0.95，停利＝參考價 ×1.10），無價位證據者為 null（無資料），絕不推估。
- 自動產製不含 M07 外部查證：波段狀態維持「無最新價資料」，並於
  close_basis 明確標示。

用法：
  python3 bin/build_digest.py --report /tmp/reports/VIDEO_ID-report.json \\
      --csv /tmp/reports/VIDEO_ID-report_stocks.csv --data-dir data \\
      --program-date 2026-12-21 --video-id VIDEO_ID \\
      --video-title "節目標題" --video-url https://www.youtube.com/watch?v=VIDEO_ID \\
      --channel "理財達人秀 EBCmoneyshow" --duration-s 2930 \\
      [--listed-json evidence/tw_stock_list_isin.json] \\
      [--stock-matches evidence/VIDEO_ID/VIDEO_ID_full_stock_matches.json]

  --listed-json（選用）：TWSE 上市名錄，以名錄覆寫 market（S20 待辦第 1 項；
  缺檔即報錯，不靜默沿用報告 market）。
  --stock-matches（選用）：crosscheck 的 stock_matches JSON，以子字串誤判
  規則重算 n_mentions，全為誤判且無 Gemini 佐證者排除（S20 待辦第 6 項；
  缺檔即報錯）。兩者皆省略時行為與舊版完全相同。
"""
import argparse
import csv
import io
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = "tw-stock-show-digest/1"

# 公開摘要允許的股票欄位（超出此表者一律不寫入）。
STOCK_FIELDS = (
    "code", "name", "market",
    "first_mentioned_s", "first_mentioned", "sources",
    "context", "viewpoint", "verification_status", "n_mentions",
    "reference_price", "stop_loss", "take_profit", "risk_reward",
    "band_status", "priority_tier",
)

# 報告 CSV 的預期欄位（須與管線產出一致，否則拒絕寫入）。
EXPECTED_CSV_HEADER = [
    "代號", "名稱", "市場", "首次提及(秒)", "首次提及", "來源", "節目脈絡",
    "觀點分類", "核對狀態", "提及次數", "參考價(元)", "停損(元)",
    "停利(元)", "風險報酬比", "波段狀態", "研究優先級",
]

# 禁制內容：摘要序列化後不得出現的字串（逐字稿／ASR／OCR／深度檔案等）。
FORBIDDEN_SUBSTRINGS = (
    "transcript", "spoken_excerpts", "chapter_summary", "stock_profiles",
    "gemini_segments", "asr_segments", "ocr_text", "quick_read",
    "frames_b64", "asr_corrected", "ocr_corrected",
)

DISCLAIMER = ("本資料為節目內容整理，僅供研究參考，不構成投資建議；"
              "價格為節目播出時畫面表格價位，非即時行情。")


def fail(msg):
    print(f"build_digest 錯誤：{msg}", file=sys.stderr)
    sys.exit(2)


def _to_float(v):
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def fmt_time(s):
    """Seconds -> MM:SS or H:MM:SS（與管線 report_builder.fmt_time 同口徑）。"""
    s = int(round(float(s)))
    h, r = divmod(s, 3600)
    m, sec = divmod(r, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m:02d}:{sec:02d}"


# ------------------------------------------------------------ 市場別覆寫
# 根因（S20 待辦第 1 項）：run #15 摘要 market 全為「上櫃」，含 2330 台積電、
# 1301 台塑。管線的市場別來自 load_isin 的上市清單
# （evidence/tw_stock_list_isin.json）；A-stage 庫內缺此檔，load_isin 靜默
# 以空集合處理，全體代號皆判上櫃。已同步檔案＋load_isin 缺檔改報錯，
# 此處再加一道 digest 層防線：以 TWSE 上市名錄（BWIBBU 母體，即上市
# 清單；market_data.py 抓取的 BWIBBU_ALL 亦為同一母體）覆寫 market，
# 即使管線報告的 market 有誤，公開摘要仍正確。
def load_listed_set(path):
    """上市代號集合：接受 {代號: 名稱}（ISIN 上市清單）、{代號: {...}}
    （BWIBBU_ALL 單日對照）或 [代號, ...] 三種形狀，只取鍵／元素。"""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, dict):
        return {str(k) for k in data.keys()}
    if isinstance(data, list):
        return {str(v) for v in data}
    raise ValueError(f"上市名錄格式不支援（須為 dict 或 list）：{path}")


def derive_market(code, report_market, listed_set):
    """以 TWSE 上市名錄判定市場別（泛化規則，不寫死代號）。

    - ETF 優先保留（0050 等 ETF 代號亦在上市清單內，不可誤判為上市）。
    - 在名錄內 → 上市；不在名錄內且報告寫上市／上櫃 → 上櫃。
    - 其餘（「—」等未知）維持報告原值，不憑空推斷。
    """
    if report_market == "ETF":
        return "ETF"
    if str(code) in listed_set:
        return "上市"
    if report_market in ("上市", "上櫃"):
        return "上櫃"
    return report_market


def apply_market_override(stocks, listed_set):
    """對摘要股票表套用上市名錄覆寫。回傳 (stocks, changed_codes)。"""
    changed = []
    for s in stocks:
        new_market = derive_market(s["code"], s.get("market", ""), listed_set)
        if new_market != s.get("market", ""):
            changed.append((s["code"], s.get("market", ""), new_market))
            s["market"] = new_market
    return stocks, changed


# ------------------------------------------------------------ 子字串誤判修正
# 根因（S20 待辦第 6 項）：2908 特力被誤計——22 次 OCR 提及全在「雅特力-KY」
# 字串內、ASR 0 次、Gemini 清單無 2908。完整報告 builder 層（build_full_report
# .stock_transcript_lines）已有同一規則，此處在 digest 層落實：以 crosscheck
# 的 stock_matches（提及含原文 text＋matched_text）為依據重算 n_mentions。
def _covering_keys(name):
    """某檔股票可覆蓋短名的比對鍵：全名＋去 -KY 後的簡稱。

    OCR 常寫「雅特力」而不帶 -KY，故簡稱亦須納入覆蓋鍵，否則
    「特力」落在「雅特力MCU」內的出現判不出來。"""
    keys = set()
    if name:
        keys.add(name)
        base = re.sub(r"[-－]KY\s*$", "", name).strip()
        if base and base != name:
            keys.add(base)
    return keys


def _span_covered(span, text, keys, matched_len):
    """span 是否整個落在任一覆蓋鍵（須比 matched 更長）的出現範圍內。"""
    for k in keys:
        if len(k) <= matched_len:
            continue
        j = text.find(k)
        while j >= 0:
            if j <= span[0] and span[1] <= j + len(k):
                return True
            j = text.find(k, j + 1)
    return False


def _mention_is_substring_artifact(mention, own_code, covering_by_code):
    """單一提及是否為子字串誤判：matched_text 在原文內的所有出現，
    皆整個落在另一檔更長名稱的出現範圍內。

    - 代號錨定的表格提及（method table_code*）不判：代號本身即為證據。
    - 無原文／無 matched_text 者無法判定，保守保留。
    - 同一提及內若短名有一次獨立於長名的出現，即保留該提及。"""
    method = mention.get("method") or ""
    if method.startswith("table_code"):
        return False
    text = mention.get("text") or ""
    matched = mention.get("matched_text") or ""
    if not text or not matched:
        return False
    covering = set()
    for code, keys in covering_by_code.items():
        if code != own_code:
            covering |= keys
    start = 0
    found = False
    while True:
        i = text.find(matched, start)
        if i < 0:
            break
        found = True
        if not _span_covered((i, i + len(matched)), text, covering,
                             len(matched)):
            return False
        start = i + 1
    return found


def apply_mention_correction(stocks, stock_matches):
    """以 stock_matches 重算 n_mentions，套用子字串誤判規則。

    回傳 (stocks, info)，info 含 corrected（代號→(舊次數, 新次數)）、
    dropped（全為誤判且無 Gemini 佐證而排除的代號）、kept_zero_gemini
    （全為誤判但 Gemini 清單有列，保留、次數歸零的代號）。

    排除條件：修正後次數為 0 且 Gemini 清單無該檔——該檔在節目中
    並無獨立提及，不應出現在公開摘要；Gemini 有列者為獨立證據，
    保留該檔、次數歸零、首次提及維持報告原值。
    """
    local_verified = {}
    for e in stock_matches.get("local_verified") or []:
        if e.get("code"):
            local_verified[str(e["code"])] = e
    gemini_codes = set()
    names_by_code = {}
    for e in local_verified.values():
        names_by_code[str(e["code"])] = e.get("name", "")
    for s in (stock_matches.get("gemini") or {}).get("stocks") or []:
        if s.get("code"):
            gemini_codes.add(str(s["code"]))
            names_by_code.setdefault(str(s["code"]), s.get("name", ""))
    covering_by_code = {c: _covering_keys(n)
                        for c, n in names_by_code.items()}

    corrected, dropped, kept_zero = {}, [], []
    kept_stocks = []
    for s in stocks:
        code = str(s["code"])
        entry = local_verified.get(code)
        if entry is None:
            kept_stocks.append(s)
            continue
        mentions = entry.get("mentions") or []
        # 一致性防線：報告 n_total 即 crosscheck 的 len(mentions)，同一份
        # 檔案兩者必相等；不等表示傳入了 stale 的 stock_matches（如 nfd4
        # flat 版 5347 為 8、報告為 6），必須報錯，絕不可靜默以錯檔重算。
        n_report = s.get("n_mentions")
        if isinstance(n_report, int) and len(mentions) != n_report:
            raise ValueError(
                f"stock_matches 與報告不一致：{code} 提及數"
                f" stock_matches={len(mentions)}、報告 n_total={n_report}；"
                "請確認傳入的是產製該報告的同一份 stock_matches"
                "（per-video evidence/<vid>/<vid>_full_stock_matches.json），"
                "勿用舊版 flat 檔")
        kept = [m for m in mentions
                if not _mention_is_substring_artifact(m, code,
                                                      covering_by_code)]
        n_new = len(kept)
        n_old = s.get("n_mentions")
        if n_new == 0:
            if code in gemini_codes:
                kept_zero.append(code)
                if n_old != 0:
                    corrected[code] = (n_old, 0)
                s["n_mentions"] = 0
                kept_stocks.append(s)
            else:
                dropped.append(code)
                if n_old != 0:
                    corrected[code] = (n_old, 0)
            continue
        if n_old != n_new:
            corrected[code] = (n_old, n_new)
        s["n_mentions"] = n_new
        times = [m.get("time_s") for m in kept
                 if isinstance(m.get("time_s"), (int, float))]
        if times:
            # 保留原始精度：ASR 提及的 time_s 為浮點（如 991.9），
            # 不可四捨五入成整數，否則 CSV 的首次提及(秒)會與報告原值漂移。
            earliest = min(times)
            first_s = s.get("first_mentioned_s")
            if isinstance(first_s, (int, float)) and earliest > first_s:
                s["first_mentioned_s"] = earliest
                s["first_mentioned"] = fmt_time(earliest)
        kept_stocks.append(s)
    info = {"corrected": corrected, "dropped": dropped,
            "kept_zero_gemini": kept_zero}
    return kept_stocks, info


def _render_digest_csv(stocks):
    """由修正後的摘要股票表重建 digest.csv（欄位與管線報告 CSV 完全一致，
    寫法與 run_analysis.py 的 CSV 寫入同口徑；僅在有修正時使用，
    無修正時沿用報告 CSV 原文，避免無謂差異）。"""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(EXPECTED_CSV_HEADER)
    for s in stocks:
        w.writerow([
            s["code"], s["name"], s["market"], s["first_mentioned_s"],
            s["first_mentioned"], "+".join(s["sources"]), s["context"],
            s["viewpoint"], s["verification_status"], s["n_mentions"],
            s["reference_price"]
            if s["reference_price"] is not None else "無資料",
            s["stop_loss"] if s["stop_loss"] is not None else "—",
            s["take_profit"] if s["take_profit"] is not None else "—",
            s["risk_reward"] or "—",
            s["band_status"] or "無資料",
            s["priority_tier"] or "資料不足，不分級",
        ])
    return buf.getvalue()


def build_digest(report, csv_rows, args):
    stocks_in = report.get("stocks") or []
    trading = (report.get("trading_reference") or {}).get("items") or []
    by_code = {str(t.get("code")): t for t in trading if t.get("code")}

    stocks = []
    for s in stocks_in:
        code = str(s.get("ticker", ""))
        if not code:
            continue
        t = by_code.get(code, {})
        stocks.append({
            "code": code,
            "name": s.get("name", ""),
            "market": s.get("market", ""),
            "first_mentioned_s": s.get("first_time_s"),
            "first_mentioned": s.get("first_timestamp", ""),
            "sources": s.get("sources") or [],
            "context": s.get("context", ""),
            "viewpoint": s.get("viewpoint", ""),
            "verification_status": s.get("crosscheck", ""),
            "n_mentions": s.get("n_total"),
            "reference_price": _to_float(t.get("reference_price")),
            "stop_loss": _to_float(t.get("stop_loss")),
            "take_profit": _to_float(t.get("take_profit")),
            "risk_reward": t.get("risk_reward", ""),
            "band_status": t.get("band_status", "無最新價資料"),
            "priority_tier": t.get("priority_tier", ""),
        })

    corrections = {"market_changed": [], "mentions": {"corrected": {},
                                                      "dropped": [],
                                                      "kept_zero_gemini": []}}
    listed_set = getattr(args, "listed_set", None)
    if listed_set is not None:
        stocks, changed = apply_market_override(stocks, listed_set)
        corrections["market_changed"] = changed
    stock_matches = getattr(args, "stock_matches", None)
    if stock_matches is not None:
        stocks, info = apply_mention_correction(stocks, stock_matches)
        corrections["mentions"] = info

    n_with_price = sum(1 for s in stocks if s["reference_price"] is not None)
    n_priority = sum(1 for s in stocks if s["priority_tier"] == "優先研究")
    n_watch = sum(1 for s in stocks if s["priority_tier"] == "觀察")

    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "program_date": args.program_date,
        "video_id": args.video_id,
        "video_title": args.video_title,
        "channel": args.channel,
        "duration_s": args.duration_s,
        "source_url": args.video_url,
        "close_basis": "未含 M07 外部查證：自動產製不含外部查核，波段狀態為無最新價資料",
        "disclaimer": DISCLAIMER,
        "summary": {
            "n_stocks": len(stocks),
            "n_with_reference_price": n_with_price,
            "n_without_reference_price": len(stocks) - n_with_price,
            "n_priority": n_priority,
            "n_watch": n_watch,
        },
        "stocks": stocks,
    }, corrections


def check_forbidden(digest):
    """禁制內容檢查：欄位 allowlist＋序列化文字掃描。"""
    def walk(obj, path=""):
        if isinstance(obj, dict):
            for k, v in obj.items():
                if path == "" and k not in (
                        "schema_version", "generated_at_utc", "program_date",
                        "video_id", "video_title", "channel", "duration_s",
                        "source_url", "close_basis", "disclaimer", "summary",
                        "stocks"):
                    fail(f"頂層出現非 allowlist 欄位：{k}")
                if path == "stocks" and k not in STOCK_FIELDS:
                    fail(f"股票欄位出現非 allowlist 欄位：{k}")
                walk(v, k if path == "" else path)
        elif isinstance(obj, list):
            for item in obj:
                walk(item, path)
    walk(digest)
    text = json.dumps(digest, ensure_ascii=False).lower()
    for bad in FORBIDDEN_SUBSTRINGS:
        if bad in text:
            fail(f"摘要含禁制內容字串：{bad}")
    size = len(json.dumps(digest, ensure_ascii=False).encode("utf-8"))
    if size > 500 * 1024:
        fail(f"摘要過大（{size} bytes），疑似混入非結構化內容")


def _load_json(path, default):
    p = Path(path)
    if not p.exists():
        return default
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return default


def _write_json(path, data):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                 encoding="utf-8")


def main():
    ap = argparse.ArgumentParser(description="產出只含結構化股票表的公開摘要")
    ap.add_argument("--report", required=True, help="完整報告 JSON 路徑")
    ap.add_argument("--csv", required=True, help="報告股票 CSV 路徑")
    ap.add_argument("--data-dir", required=True, help="公開資料目錄（data/）")
    ap.add_argument("--program-date", required=True, help="節目日期 YYYY-MM-DD")
    ap.add_argument("--video-id", required=True)
    ap.add_argument("--video-title", default="")
    ap.add_argument("--video-url", default="")
    ap.add_argument("--channel", default="理財達人秀 EBCmoneyshow")
    ap.add_argument("--duration-s", type=int, default=None)
    ap.add_argument("--listed-json", default=None,
                    help="TWSE 上市名錄 JSON（ISIN 上市清單 {代號: 名稱}、"
                         "BWIBBU_ALL {代號: {...}} 或 [代號, ...]）；"
                         "提供時以名錄覆寫 market（S20 待辦第 1 項）")
    ap.add_argument("--stock-matches", dest="stock_matches_path", default=None,
                    help="crosscheck 的 stock_matches JSON；提供時以"
                         "子字串誤判規則重算 n_mentions（S20 待辦第 6 項）")
    args = ap.parse_args()

    args.listed_set = None
    if args.listed_json:
        if not Path(args.listed_json).exists():
            fail(f"上市名錄缺檔：{args.listed_json}（拒絕靜默以報告 market 為準）")
        try:
            args.listed_set = load_listed_set(args.listed_json)
        except (OSError, json.JSONDecodeError, ValueError) as e:
            fail(f"上市名錄讀取失敗：{e}")
    args.stock_matches = None
    if args.stock_matches_path:
        if not Path(args.stock_matches_path).exists():
            fail(f"stock_matches 缺檔：{args.stock_matches_path}（"
                 "管線成功產製後應存在，拒絕靜默以報告 n_total 為準）")
        try:
            args.stock_matches = json.loads(
                Path(args.stock_matches_path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            fail(f"stock_matches 讀取失敗：{e}")

    try:
        report = json.loads(Path(args.report).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        fail(f"讀取報告 JSON 失敗：{e}")

    try:
        with open(args.csv, encoding="utf-8-sig", newline="") as f:
            rows = list(csv.reader(f))
    except OSError as e:
        fail(f"讀取報告 CSV 失敗：{e}")
    if not rows or rows[0] != EXPECTED_CSV_HEADER:
        fail(f"CSV 欄位與預期不符（首行：{rows[0] if rows else '空'}），拒絕寫入")
    if len(rows) - 1 != len(report.get("stocks") or []):
        fail(f"CSV 資料列數（{len(rows) - 1}）與報告股票數"
             f"（{len(report.get('stocks') or [])}）不一致，拒絕寫入")

    try:
        digest, corrections = build_digest(report, rows[1:], args)
    except ValueError as e:
        fail(str(e))
    if not digest["stocks"]:
        fail("摘要股票數為 0，拒絕寫入（可能為解析失敗，不靜默發佈空表）")
    check_forbidden(digest)

    outdir = Path(args.data_dir) / args.program_date
    outdir.mkdir(parents=True, exist_ok=True)
    _write_json(outdir / "digest.json", digest)
    # CSV：無修正時沿用管線報告 CSV 原文；有修正（市場覆寫／提及重算／
    # 排除）時由修正後的摘要表重建，否則 JSON 與 CSV 會不一致。
    mentions_info = corrections["mentions"]
    changed = bool(corrections["market_changed"]
                   or mentions_info["corrected"]
                   or mentions_info["dropped"])
    if changed:
        (outdir / "digest.csv").write_text(
            _render_digest_csv(digest["stocks"]), encoding="utf-8")
    else:
        (outdir / "digest.csv").write_text(
            Path(args.csv).read_text(encoding="utf-8-sig"), encoding="utf-8")

    n = digest["summary"]["n_stocks"]
    # 公開路徑前綴取自 --data-dir（向後相容：data-dir=data 時與舊版
    # 寫死的 "data/<date>/digest.json" 完全一致；data-dir=data/fortune
    # 時正確指向 data/fortune/<date>/digest.json，否則 fortune 的
    # latest.json／index.json 會誤指 moneyshow 的目錄）。
    public_prefix = Path(args.data_dir).as_posix()
    _write_json(Path(args.data_dir) / "latest.json", {
        "date": args.program_date,
        "video_id": args.video_id,
        "video_title": args.video_title,
        "path": f"{public_prefix}/{args.program_date}/digest.json",
        "csv_path": f"{public_prefix}/{args.program_date}/digest.csv",
        "n_stocks": n,
        "generated_at_utc": digest["generated_at_utc"],
    })
    index = _load_json(Path(args.data_dir) / "index.json", {"digests": []})
    digests = [d for d in index.get("digests", [])
               if d.get("date") != args.program_date]
    digests.append({"date": args.program_date, "video_id": args.video_id,
                    "video_title": args.video_title, "n_stocks": n,
                    "path": f"{public_prefix}/{args.program_date}/digest.json"})
    digests.sort(key=lambda d: d["date"], reverse=True)
    _write_json(Path(args.data_dir) / "index.json",
                {"digests": digests[:365]})
    processed = _load_json(Path(args.data_dir) / "processed.json", {"videos": {}})
    processed.setdefault("videos", {})[args.video_id] = {
        "date": args.program_date,
        "title": args.video_title,
        "processed_at_utc": digest["generated_at_utc"],
    }
    _write_json(Path(args.data_dir) / "processed.json", processed)

    print(f"公開摘要完成：{args.program_date}／{args.video_id}，"
          f"{n} 檔（含價 {digest['summary']['n_with_reference_price']} 檔），"
          f"寫入 {outdir}")
    if corrections["market_changed"]:
        print(f"市場別覆寫 {len(corrections['market_changed'])} 檔："
              + "、".join(f"{c} {o}→{m}"
                          for c, o, m in corrections["market_changed"]))
    if mentions_info["corrected"]:
        print("提及次數修正："
              + "、".join(f"{c} {o}→{m}"
                          for c, (o, m) in mentions_info["corrected"].items()))
    if mentions_info["dropped"]:
        print(f"子字串誤判排除 {len(mentions_info['dropped'])} 檔："
              + "、".join(mentions_info["dropped"]))
    if mentions_info["kept_zero_gemini"]:
        print("提及全為誤判但 Gemini 有列、保留歸零："
              + "、".join(mentions_info["kept_zero_gemini"]))


if __name__ == "__main__":
    main()
