#!/usr/bin/env python3
"""B 類公開市場資料抓取（VIDEO-AI 全報告用，NT$0、無付費 API）。

抓取範圍（見 docs/full-report-design.md）：digest 股票中符合任一條件者
  - 有畫面參考價（reference_price 非空），或
  - Gemini 觀點非「僅提及」（看多／看空／中立），或
  - sources 含 ASR（口述提及）。
僅投影片列出的股票不抓（B 類只做滿卡股票）。

資料來源（皆為公開頁面，無需登入；失敗時該股標「無資料」，不編數字）：
  B10 股價／技術指標：
    上市：證交所個股日成交資訊 JSON（STOCK_DAY，逐月抓，3 個月）
    上櫃：Yahoo Finance chart API（.TW 先試、再試 .TWO；TPEx 官網
          自 2026-12 實測被 Cloudflare 擋 302／525，無法穩定抓取）
    上市抓不到時亦退回 Yahoo chart。
  B11 法人籌碼：
    上市：證交所三大法人買賣超日報（T86，逐日抓最近 10 個交易日）
    上櫃：櫃買 3itrade 端點實測回空／被擋，標「無資料」。
  B12 財報數字實查：
    上市：證交所個股日本益比／殖利率／股價淨值比（BWIBBU_ALL）。
    營收年增／EPS／毛利率：MOPS ajax 實測被安全頁面擋、Yahoo
    quoteSummary 需 crumb，皆無法穩定抓取，本版標「無資料」並列待辦；
    節目說法的數字對照改由 build_full_report.py 從卡片摘錄抽取並列。

輸出：market_data.json（供 build_full_report.py --market-data 讀取）。
本程式只做抓取與指標計算，不寫報告、不呼叫 Gemini。
"""
import gzip
import http.client
import json
import math
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import date, timedelta
from pathlib import Path

VERSION = "1.0.0"
UA = {"User-Agent": ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                     "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")}
TIMEOUT = 25
SLEEP_S = 0.15
MAX_RETRIES = 3


def log(msg):
    print(f"[market_data] {msg}", flush=True)


def http_get_json(url, retries=MAX_RETRIES):
    """GET JSON（gzip＋容錯分塊讀取＋重試）；失敗回傳 (None, 錯誤訊息)。

    2026-12-25 實測：T86 單日回應解壓後 1,669,077 bytes，經 egress 代理
    plain fetch 在約 1.0–1.2MB 處 IncompleteRead 截斷，3 次重試皆敗；
    改送 Accept-Encoding: gzip 後壓縮僅 245,526 bytes，一次成功。
    分塊讀取遇 IncompleteRead 時保留 partial，不直接丟棄。
    """
    last_err = ""
    for i in range(retries):
        try:
            headers = dict(UA)
            headers["Accept-Encoding"] = "gzip"
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                chunks = []
                while True:
                    try:
                        c = r.read(65536)
                    except http.client.IncompleteRead as e:
                        chunks.append(e.partial)
                        break
                    if not c:
                        break
                    chunks.append(c)
                raw = b"".join(chunks)
                if r.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
            return json.loads(raw.decode("utf-8", "replace")), ""
        except Exception as e:  # noqa: BLE001 - 任何失敗都視為無資料
            last_err = f"{type(e).__name__}: {e}"
            time.sleep(1.5 * (i + 1))
    return None, last_err


def _num(x):
    """TWSE/Yahoo 數字欄位轉 float（'--'、含逗號、空值皆回 None）。"""
    if x is None:
        return None
    if isinstance(x, (int, float)):
        return float(x) if math.isfinite(float(x)) else None
    s = str(x).strip().replace(",", "").replace("+", "")
    if s in ("", "--", "---", "N/A"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _roc_date(roc_str):
    """民國日期 '115/12/23' -> date；失敗回 None。"""
    m = re.match(r"(\d+)/(\d+)/(\d+)", str(roc_str or "").strip())
    if not m:
        return None
    y, mo, d = int(m.group(1)) + 1911, int(m.group(2)), int(m.group(3))
    try:
        return date(y, mo, d)
    except ValueError:
        return None


# ------------------------------------------------------------------ B10 股價
def fetch_twse_stock_day(code, yyyymm):
    """證交所 STOCK_DAY 單月。回傳 [(date, open, high, low, close, vol)]。"""
    url = ("https://www.twse.com.tw/exchangeReport/STOCK_DAY"
           f"?response=json&date={yyyymm}01&stockNo={code}")
    data, err = http_get_json(url)
    if not data or data.get("stat") != "OK":
        return [], f"TWSE STOCK_DAY {yyyymm}: {err or data.get('stat') if data else '無回應'}"
    rows = []
    for r in data.get("data", []):
        d = _roc_date(r[0])
        close = _num(r[6])
        if d is None or close is None:
            continue
        rows.append((d, _num(r[3]), _num(r[4]), _num(r[5]), close,
                     _num(r[1])))
    return rows, ""


def fetch_yahoo_chart(code):
    """Yahoo chart 3 個月日線；.TW 先試、再試 .TWO。"""
    for suffix in ("TW", "TWO"):
        url = (f"https://query1.finance.yahoo.com/v8/finance/chart/"
               f"{code}.{suffix}?range=3mo&interval=1d")
        data, err = http_get_json(url)
        if not data:
            continue
        try:
            res = (data.get("chart") or {}).get("result") or []
            if not res:
                continue
            q = res[0]
            ts = q.get("timestamp") or []
            quote = (q.get("indicators") or {}).get("quote") or [{}]
            q0 = quote[0]
            rows = []
            for i, t in enumerate(ts):
                c = q0.get("close", [None] * len(ts))[i]
                if c is None:
                    continue
                d = date.fromtimestamp(t)
                rows.append((d, _num(q0.get("open", [None] * len(ts))[i]),
                             _num(q0.get("high", [None] * len(ts))[i]),
                             _num(q0.get("low", [None] * len(ts))[i]),
                             float(c),
                             _num(q0.get("volume", [None] * len(ts))[i])))
            if rows:
                return rows, f"Yahoo chart {code}.{suffix}"
        except (KeyError, IndexError, TypeError, ValueError):
            continue
    return [], "Yahoo chart .TW／.TWO 皆無資料"


def fetch_price_history(code, end_date, is_listed=None, months=4):
    """抓約 3 個月日線。上市（is_listed=True）走 TWSE 逐月；
    上櫃（False）走 Yahoo；未知（None）時兩邊都試、取較長者。
    注意：digest 的 market 欄位本集全標上櫃（管線既有問題），
    不可直接作為上市／上櫃判斷，呼叫端應以 BWIBBU 名錄判定。"""
    twse_rows, yahoo_rows = [], []
    y, m = end_date.year, end_date.month
    if is_listed is not False:
        for _ in range(months):
            part, _ = fetch_twse_stock_day(code, f"{y}{m:02d}")
            time.sleep(SLEEP_S)
            twse_rows.extend(part)
            m -= 1
            if m == 0:
                y, m = y - 1, 12
    if is_listed is not True:
        yahoo_rows, _ = fetch_yahoo_chart(code)
    if is_listed is True:
        rows, src = twse_rows, "TWSE STOCK_DAY"
        if len(rows) < 30 and len(yahoo_rows) > len(rows):
            rows, src = yahoo_rows, "Yahoo chart"
    elif is_listed is False:
        rows, src = yahoo_rows, "Yahoo chart"
        if len(rows) < 30 and len(twse_rows) > len(rows):
            rows, src = twse_rows, "TWSE STOCK_DAY"
    else:
        if len(twse_rows) >= len(yahoo_rows):
            rows, src = twse_rows, "TWSE STOCK_DAY"
        else:
            rows, src = yahoo_rows, "Yahoo chart"
    rows = sorted({r[0]: r for r in rows if r[0] <= end_date}.values())
    return rows, src


def _ema(values, period):
    out = []
    k = 2.0 / (period + 1)
    prev = None
    for i, v in enumerate(values):
        if prev is None:
            prev = sum(values[:period]) / period if i == period - 1 else v
            if i < period - 1:
                out.append(None)
                continue
        else:
            prev = v * k + prev * (1 - k)
        out.append(prev)
    return out


def _sma(values, period):
    out = []
    for i in range(len(values)):
        if i + 1 < period:
            out.append(None)
        else:
            out.append(sum(values[i + 1 - period:i + 1]) / period)
    return out


def compute_indicators(rows):
    """rows: [(date, o, h, l, c, vol)]（已按日期排序）。回傳指標 dict。"""
    closes = [r[4] for r in rows]
    highs = [r[2] for r in rows]
    lows = [r[3] for r in rows]
    vols = [r[5] for r in rows]
    n = len(closes)
    if n < 5:
        return None
    last = closes[-1]
    prev = closes[-2] if n >= 2 else None
    ma = {p: _sma(closes, p)[-1] for p in (5, 10, 20, 60)}
    # MACD（12/26/9）：EMA 以前 26 日均線為種子
    e12, e26 = _ema(closes, 12), _ema(closes, 26)
    dif = [None if (a is None or b is None) else a - b
           for a, b in zip(e12, e26)]
    dif_vals = [d for d in dif if d is not None]
    dea_series = _ema(dif_vals, 9) if len(dif_vals) >= 9 else []
    dea = dea_series[-1] if dea_series else None
    dif_last = dif_vals[-1] if dif_vals else None
    hist = (dif_last - dea) if (dif_last is not None and dea is not None) else None
    # KD（9 日 RSV，K/D 初值 50）
    k = d = 50.0
    for i in range(len(closes)):
        if i < 8:
            continue
        hi = max(h for h in highs[i - 8:i + 1] if h is not None)
        lo = min(l for l in lows[i - 8:i + 1] if l is not None)
        rsv = 0.0 if hi == lo else (closes[i] - lo) / (hi - lo) * 100
        k = (2 * k + rsv) / 3
        d = (2 * d + k) / 3
    # RSI（14 日 Wilder 平滑）
    rsi = None
    if n >= 15:
        gains, losses = [], []
        for i in range(1, 15):
            ch = closes[i] - closes[i - 1]
            gains.append(max(ch, 0.0))
            losses.append(max(-ch, 0.0))
        ag = sum(gains) / 14
        al = sum(losses) / 14
        for i in range(15, n):
            ch = closes[i] - closes[i - 1]
            ag = (ag * 13 + max(ch, 0.0)) / 14
            al = (al * 13 + max(-ch, 0.0)) / 14
        rsi = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
    # 量比：最新量／前 20 日均量（不含最新日）
    vol_ratio = None
    if n >= 21 and vols[-1] is not None:
        prev_vols = [v for v in vols[-21:-1] if v is not None]
        if prev_vols and sum(prev_vols) > 0:
            vol_ratio = vols[-1] / (sum(prev_vols) / len(prev_vols))
    hi60 = max(h for h in highs[-60:] if h is not None)
    lo60 = min(l for l in lows[-60:] if l is not None)
    hi20 = max(h for h in highs[-20:] if h is not None)
    lo20 = min(l for l in lows[-20:] if l is not None)
    # 支撐／壓力參考：以近期低／高點與均線位置機械列出，非預測
    supports = sorted({x for x in (lo60, lo20, ma[20], ma[60])
                       if x is not None and x < last})
    resistances = sorted({x for x in (hi60, hi20, ma[20], ma[60])
                          if x is not None and x > last})

    def _r(x):
        return round(x, 2) if x is not None else None

    return {
        "n_days": n,
        "last_date": rows[-1][0].isoformat(),
        "close": last,
        "prev_close": prev,
        "change_pct": (round((last - prev) / prev * 100, 2)
                       if prev else None),
        "ma5": _r(ma[5]), "ma10": _r(ma[10]), "ma20": _r(ma[20]),
        "ma60": _r(ma[60]),
        "macd_dif": _r(dif_last), "macd_dea": _r(dea), "macd_hist": _r(hist),
        "k9": round(k, 2), "d9": round(d, 2),
        "rsi14": round(rsi, 2) if rsi is not None else None,
        "vol_ratio_20": round(vol_ratio, 2) if vol_ratio is not None else None,
        "high_60d": _r(hi60), "low_60d": _r(lo60),
        "high_20d": _r(hi20), "low_20d": _r(lo20),
        "support_refs": [round(x, 2) for x in supports[-3:]],
        "resistance_refs": [round(x, 2) for x in resistances[:3]],
        "method": ("均線＝收盤價簡單平均；MACD＝EMA12−EMA26、DEA 為 DIF 的 9 日 EMA；"
                   "KD＝9 日 RSV 平滑（K/D 初值 50）；RSI＝14 日 Wilder 平滑；"
                   "量比＝最新量／前 20 日均量；支撐／壓力參考＝60／20 日高低點與"
                   "20／60 日均線中最接近收盤價者，僅供對照，非預測"),
    }


# ------------------------------------------------------------- B11 法人籌碼
def _t86_fields(data):
    fields = data.get("fields", [])
    idx = {}
    for name, key in (("外陸資買賣超", "foreign"),
                      ("投信買賣超", "trust"),
                      ("自營商買賣超", "dealer")):
        for i, f in enumerate(fields):
            if name in f and "股數" in f and "買進" not in f and "賣出" not in f:
                idx[key] = i
                break
    return idx


def fetch_t86_day(d):
    """T86 單日：回傳 {code: {foreign, trust, dealer}（股數）}。"""
    url = ("https://www.twse.com.tw/fund/T86?response=json"
           f"&date={d.strftime('%Y%m%d')}&selectType=ALL")
    data, err = http_get_json(url)
    if not data or data.get("stat") != "OK":
        return None, f"T86 {d}: {err or 'stat != OK'}"
    idx = _t86_fields(data)
    out = {}
    for r in data.get("data", []):
        code = str(r[0]).strip()
        out[code] = {k: _num(r[i]) for k, i in idx.items()}
    return out, ""


def fetch_institutional(codes, end_date, n_days=10):
    """最近 n 個交易日的法人買賣超；回傳 {code: {...}} 與實際天數。"""
    days = []
    d = end_date
    tries = 0
    while len(days) < n_days and tries < n_days + 12:
        if d.weekday() < 5:  # 週一至週五；假日以無資料跳過
            data, err = fetch_t86_day(d)
            time.sleep(SLEEP_S)
            if data:
                days.append((d, data))
            else:
                log(f"  T86 無資料 {d}（{err}），跳過")
        d -= timedelta(days=1)
        tries += 1
    days.sort()
    present = set()
    for _, data in days:
        present.update(data.keys())
    result = {}
    for code in codes:
        if code not in present:
            continue  # 不在 T86 資料內（上櫃或無資料），不列入
        entry = {"source": "TWSE T86", "n_days": len(days),
                 "dates": [d.isoformat() for d, _ in days]}
        for key, label in (("foreign", "外資"), ("trust", "投信"),
                           ("dealer", "自營商")):
            vals = []
            for _, data in days:
                v = (data.get(code) or {}).get(key)
                vals.append(v if v is not None else 0.0)
            # 連買／連賣天數（自最新日往回，同一方向）
            streak, direction = 0, ""
            if vals:
                last = vals[-1]
                if last > 0:
                    direction = "買超"
                elif last < 0:
                    direction = "賣超"
                if direction:
                    for v in reversed(vals):
                        if (v > 0 and direction == "買超") or \
                           (v < 0 and direction == "賣超"):
                            streak += 1
                        else:
                            break
            entry[key] = {
                "label": label,
                "streak_days": streak,
                "streak_direction": direction or "無",
                "streak_shares": (round(sum(vals[-streak:]))
                                  if streak else 0),
                "total_shares": round(sum(vals)),
                "latest_shares": round(vals[-1]) if vals else 0,
            }
        result[code] = entry
    return result, len(days)


# ------------------------------------------------------------- B12 財報數字
def fetch_bwibbu(d):
    """BWIBBU_ALL 單日：{code: {pe, yield_pct, pb}}（上市）。"""
    url = ("https://www.twse.com.tw/exchangeReport/BWIBBU_ALL"
           f"?response=json&date={d.strftime('%Y%m%d')}")
    data, err = http_get_json(url)
    if not data or data.get("stat") != "OK":
        return {}, f"BWIBBU {d}: {err or 'stat != OK'}"
    out = {}
    for r in data.get("data", []):
        out[str(r[0]).strip()] = {
            "pe": _num(r[2]), "yield_pct": _num(r[3]), "pb": _num(r[4]),
        }
    return out, ""


def fetch_tpex_institutional(d):
    """櫃買 3itrade（最佳努力；實測回空／被擋，失敗即回 None）。"""
    url = ("https://www.tpex.org.tw/web/stock/3insti/daily_trade/"
           "3itrade_hedge.php?l=zh-tw&se=EW&t=D"
           f"&d={d.strftime('%Y/%m/%d')}&s=0,0,0")
    data, err = http_get_json(url, retries=2)
    if not data or not data.get("aaData"):
        return None, f"TPEx 3itrade 無資料（{err or '空回應'}）"
    return data, ""


# --------------------------------------------------------------------- 主程式
def select_scope(digest):
    """B 類範圍：有畫面參考價 或 Gemini 觀點非僅提及 或 ASR 有提及。"""
    codes = []
    for s in digest.get("stocks", []):
        if s.get("reference_price") is not None:
            codes.append(s["code"])
        elif (s.get("viewpoint") or "").startswith(("看多", "看空", "中立")):
            codes.append(s["code"])
        elif "ASR" in (s.get("sources") or []):
            codes.append(s["code"])
    seen = set()
    out = []
    for c in codes:
        if c not in seen:
            seen.add(c)
            out.append(c)
    return out


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description="抓取 B 類公開市場資料")
    ap.add_argument("--digest", required=True, help="digest.json 路徑")
    ap.add_argument("--program-date", default="",
                    help="節目日期 YYYY-MM-DD（預設取 digest 的 program_date）")
    ap.add_argument("--out", required=True, help="market_data.json 輸出路徑")
    ap.add_argument("--codes", default="",
                    help="只抓指定代號（逗號分隔；預設依範圍規則）")
    args = ap.parse_args(argv)

    digest = json.loads(Path(args.digest).read_text(encoding="utf-8"))
    prog = args.program_date or digest.get("program_date", "")
    end_date = date.fromisoformat(prog)
    by_code = {s["code"]: s for s in digest.get("stocks", [])}
    codes = ([c.strip() for c in args.codes.split(",") if c.strip()]
             or select_scope(digest))
    log(f"節目日期 {prog}，B 類範圍 {len(codes)} 檔：{','.join(codes)}")

    from datetime import datetime, timezone
    result = {
        "schema_version": "market-data/1",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "program_date": prog,
        "basis_note": "基準日為節目日期當日收盤（若當日休市則為前一交易日，以各股實際最後一筆資料為準）",
        "sources": {
            "prices_listed": "TWSE 個股日成交資訊 STOCK_DAY（上市），失敗退回 Yahoo Finance chart",
            "prices_otc": "Yahoo Finance chart（.TW／.TWO）；TPEx 官網實測被 Cloudflare 擋，無法穩定抓取",
            "institutional_listed": "TWSE 三大法人買賣超日報 T86（最近 10 個交易日）",
            "institutional_otc": "TPEx 3itrade（實測無資料，標示無資料）",
            "bwibbu": "TWSE 個股日本益比／殖利率／股價淨值比 BWIBBU_ALL（上市）",
            "financials": ("營收年增／EPS／毛利率：MOPS ajax 實測被安全頁面擋、"
                           "Yahoo quoteSummary 需 crumb，本版無資料（待辦）"),
        },
        "scope_rule": ("有畫面參考價 或 Gemini 觀點非僅提及 或 ASR 有提及"
                       "之聯集；僅投影片列出者不抓"),
        "coverage": {},
        "failures": [],
        "stocks": {},
    }

    # 上市／上櫃判定：以 BWIBBU 名錄（TWSE 上市名單）為準判定上市；
    # digest 的 market 欄位自 S20 待辦修復後已正確，此處仍以 BWIBBU
    # 交叉核對（BWIBBU 缺失時才退回 digest 原值）。
    bwibbu, bw_err = fetch_bwibbu(end_date)
    if not bwibbu:
        log(f"  BWIBBU：{bw_err}")
        result["failures"].append(f"bwibbu: {bw_err}")
    else:
        log(f"  BWIBBU 抓到 {len(bwibbu)} 檔（上市名錄）")
    listed_set = set(bwibbu.keys())

    # B11：先抓法人（T86 逐日，一次含全部上市股票）
    inst, n_inst_days = {}, 0
    log(f"抓 T86 法人（最近 10 交易日）…")
    inst, n_inst_days = fetch_institutional(codes, end_date)
    log(f"  T86 實際抓到 {n_inst_days} 個交易日，含 {len(inst)} 檔")
    if n_inst_days == 0:
        # 整批抓不到時記一筆總原因，否則逐檔只會寫「T86 無此代號資料」
        # 讓人誤以為是個股問題（2026-12-24 run #31 即因此整節空白）。
        result["failures"].append(
            "institutional_listed: T86 最近 10 交易日皆抓不到"
            "（回應過大遭截斷或端點異常；見 http_get_json gzip 說明）")
    tpex_inst, tpex_err = fetch_tpex_institutional(end_date)
    if tpex_inst is None:
        log(f"  TPEx 法人：{tpex_err}")
        result["failures"].append(f"institutional_otc: {tpex_err}")

    n_price = n_inst = n_bw = 0
    for code in codes:
        s = by_code.get(code) or {}
        market = s.get("market", "")
        is_listed = code in listed_set if listed_set else None
        exchange = ("上市" if is_listed else
                    "上櫃" if listed_set else market)
        entry = {"name": s.get("name", ""), "market": market,
                 "exchange": exchange}
        rows, src = fetch_price_history(code, end_date, is_listed)
        time.sleep(SLEEP_S)
        if rows:
            ind = compute_indicators(rows)
            entry["prices"] = {"source": src, "n_days": len(rows),
                               "last_date": rows[-1][0].isoformat(),
                               "close": rows[-1][4]}
            entry["indicators"] = ind
            n_price += 1
        else:
            entry["prices"] = {"status": "無資料",
                               "reason": "TWSE／Yahoo 皆抓不到股價"}
            entry["indicators"] = None
            result["failures"].append(f"{code} 股價無資料")
        if code in inst:
            entry["institutional"] = inst[code]
            n_inst += 1
        else:
            entry["institutional"] = {
                "status": "無資料",
                "reason": ("上櫃：TPEx 法人端點無法穩定抓取"
                           if exchange == "上櫃" else "T86 無此代號資料"),
            }
        entry["bwibbu"] = bwibbu.get(code)
        if bwibbu.get(code):
            n_bw += 1
        result["stocks"][code] = entry
        log(f"  {code} {entry['name']}：股價 {'OK' if rows else '無資料'}"
            f"（{src or ''}），法人 {'OK' if code in inst else '無資料'}，"
            f"BWIBBU {'OK' if bwibbu.get(code) else '無資料'}")

    result["coverage"] = {
        "n_requested": len(codes),
        "n_with_prices": n_price,
        "n_with_institutional": n_inst,
        "n_with_bwibbu": n_bw,
        "n_inst_days": n_inst_days,
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    log(f"寫出 {out}（股價 {n_price}/{len(codes)}、法人 {n_inst}、"
        f"BWIBBU {n_bw}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
