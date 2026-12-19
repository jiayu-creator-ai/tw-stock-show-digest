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
      --channel "理財達人秀 EBCmoneyshow" --duration-s 2930
"""
import argparse
import csv
import json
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
    }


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
    args = ap.parse_args()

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

    digest = build_digest(report, rows[1:], args)
    if not digest["stocks"]:
        fail("摘要股票數為 0，拒絕寫入（可能為解析失敗，不靜默發佈空表）")
    check_forbidden(digest)

    outdir = Path(args.data_dir) / args.program_date
    outdir.mkdir(parents=True, exist_ok=True)
    _write_json(outdir / "digest.json", digest)
    # CSV 即為管線產出的結構化股票表（已驗證欄位），原樣寫入。
    (outdir / "digest.csv").write_text(
        Path(args.csv).read_text(encoding="utf-8-sig"), encoding="utf-8")

    n = digest["summary"]["n_stocks"]
    _write_json(Path(args.data_dir) / "latest.json", {
        "date": args.program_date,
        "video_id": args.video_id,
        "video_title": args.video_title,
        "path": f"data/{args.program_date}/digest.json",
        "csv_path": f"data/{args.program_date}/digest.csv",
        "n_stocks": n,
        "generated_at_utc": digest["generated_at_utc"],
    })
    index = _load_json(Path(args.data_dir) / "index.json", {"digests": []})
    digests = [d for d in index.get("digests", [])
               if d.get("date") != args.program_date]
    digests.append({"date": args.program_date, "video_id": args.video_id,
                    "video_title": args.video_title, "n_stocks": n,
                    "path": f"data/{args.program_date}/digest.json"})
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


if __name__ == "__main__":
    main()
