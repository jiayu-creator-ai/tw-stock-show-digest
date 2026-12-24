#!/usr/bin/env python3
"""B13 事後驗證（骨架＋可用實作，獨立腳本，不進當日報告）。

用途：節目看好的股票，隔日實際漲跌驗證表。
介面：
  --digest <digest.json>        當集公開摘要（取看多／中立股票與畫面參考價）
  --program-date YYYY-MM-DD     節目日期（預設取 digest 的 program_date）
  --as-of YYYY-MM-DD            驗證基準日（預設＝節目日後第一個交易日；
                                須為已有收盤資料的日子，否則報無資料）
  --out <verification.json>     輸出 JSON（不進公開庫，artifact 或本機留存）

邏輯：
  1. 取 digest 中 viewpoint 為「看多（Gemini 觀點）」或「中立（Gemini 觀點）」
     的股票（節目給方向者；僅提及者不驗證）。
  2. 抓節目日收盤（基準價：優先 digest 畫面參考價，否則 TWSE／Yahoo
     當日收盤）與驗證日收盤（TWSE STOCK_DAY／Yahoo chart，與
     market_data.py 同一抓法）。
  3. 算漲跌幅，輸出每檔：節目觀點／基準價／驗證日收盤／漲跌幅／是否與
     觀點同向（看多→漲為同向；中立不判定方向，僅列漲跌）。
  4. 驗證日無資料（假日、尚未收盤、端點失敗）時整表標「無資料」，不編數字。

排程介面（待辦，見 docs/full-report-design.md）：隔日（T+1）排程另加一步，
跑本腳本 --as-of T+1，產物以 artifact 留存 90 天；不回寫當日報告 HTML。
本腳本不呼叫 Gemini、不寫公開庫。
"""
import json
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from market_data import fetch_price_history, log  # noqa: E402

VERSION = "1.0.0"


def next_trading_day(d):
    """下一個週一至週五（國定假日無法事先得知，以抓得到資料為準）。"""
    nxt = d + timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += timedelta(days=1)
    return nxt


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description="B13 事後驗證：節目看好股隔日漲跌")
    ap.add_argument("--digest", required=True, help="digest.json 路徑")
    ap.add_argument("--program-date", default="",
                    help="節目日期 YYYY-MM-DD（預設取 digest）")
    ap.add_argument("--as-of", default="",
                    help="驗證基準日 YYYY-MM-DD（預設＝節目日後第一個交易日）")
    ap.add_argument("--out", required=True, help="verification.json 輸出路徑")
    args = ap.parse_args(argv)

    digest = json.loads(Path(args.digest).read_text(encoding="utf-8"))
    prog = date.fromisoformat(args.program_date or digest["program_date"])
    as_of = (date.fromisoformat(args.as_of) if args.as_of
             else next_trading_day(prog))
    targets = [s for s in digest.get("stocks", [])
               if (s.get("viewpoint") or "").startswith(
                   ("看多（Gemini 觀點）", "中立（Gemini 觀點）"))]
    log(f"B13：節目日 {prog}，驗證日 {as_of}，驗證對象 {len(targets)} 檔")

    rows = []
    for s in targets:
        code, name = s["code"], s["name"]
        base = s.get("reference_price")
        base_src = "digest 畫面參考價"
        hist, src = fetch_price_history(code, as_of)
        by_date = {r[0]: r[4] for r in hist}
        prog_close = by_date.get(prog)
        asof_close = by_date.get(as_of)
        if base is None:
            base = prog_close
            base_src = f"節目日收盤（{src}）" if prog_close else "無資料"
        if base is None or asof_close is None:
            rows.append({"code": code, "name": name,
                         "viewpoint": s.get("viewpoint"),
                         "base_price": base, "base_source": base_src,
                         "asof_close": asof_close,
                         "change_pct": None,
                         "status": "無資料（基準價或驗證日收盤抓不到）"})
            log(f"  {code} {name}：無資料")
            continue
        chg = round((asof_close - base) / base * 100, 2)
        vp = s.get("viewpoint", "")
        if vp.startswith("看多"):
            direction = "同向（漲）" if chg > 0 else (
                "反向（跌）" if chg < 0 else "持平")
        else:
            direction = "中立，不判定方向"
        rows.append({"code": code, "name": name, "viewpoint": vp,
                     "base_price": round(base, 2),
                     "base_source": base_src,
                     "asof_close": round(asof_close, 2),
                     "change_pct": chg,
                     "direction": direction, "status": "已驗證"})
        log(f"  {code} {name}：{base} → {asof_close}（{chg}%），{direction}")

    n_ok = sum(1 for r in rows if r["status"] == "已驗證")
    out = {
        "schema_version": "next-day-verification/1",
        "program_date": prog.isoformat(),
        "as_of": as_of.isoformat(),
        "n_targets": len(targets),
        "n_verified": n_ok,
        "note": ("基準價優先用 digest 畫面參考價（節目播出時表格價位），"
                 "無參考價者用節目日收盤；驗證日收盤取自 TWSE／Yahoo 公開"
                 "資料；本表不進當日報告，僅供隔日驗證留存。"),
        "rows": rows,
    }
    p = Path(args.out)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(out, ensure_ascii=False, indent=2),
                 encoding="utf-8")
    log(f"寫出 {p}（已驗證 {n_ok}/{len(targets)} 檔）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
