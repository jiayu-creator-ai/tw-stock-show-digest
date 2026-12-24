#!/usr/bin/env python3
"""VIDEO-AI 管線共用函式庫（pipeline_lib v1.0.1）。

修補內容（2026-12-19，S0-E 後；v1.0.1，2026-12-18 S1 冒煙測試）：
- 臭蟲三：parse_gemini_raw() 只讀 parts[0]；Gemini 回應文字可能分在多個
  parts（seg0-300 為 2 parts，句中切開），舊版會漏掉大半逐字稿與全部
  股票清單。現改為串接全部 parts 的 text。
修補內容（2026-12-19，S0-E 後）：
- 臭蟲一：OpenCC s2t 把「台」轉成「臺」→ to_traditional() 在 s2t 後把
  「臺」還原為「台」，且 ISIN 清單的名稱也做同樣正規化後再比對，
  使台積電、台光電、台燿、台勝科等台字股名不再漏比對。
- 臭蟲二：OCR time_s 曾存影格序號 → fix_ocr_times() 以
  time_s = (frame_idx - 1) * 10 換算，並保留 time_s_orig / frame_idx。
- 新增財經詞典校正層：apply_dict() 套用 bin/finance_dict.json，
  支援 scope / require_context / forbid_context / require_context_window。
- 股票比對：match_asr_segments()（口述，名稱比對＋排除規則）、
  match_ocr_frames()（表格代號鄰接配對＋名稱比對＋僅代號表格列＋
  疑似清單），符合 D2 資料模型（StockMention 欄位語義）。

本檔不含任何金鑰或憑證；不做下載、不呼叫任何 API。
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
import difflib
from collections import Counter
from pathlib import Path

try:
    from opencc import OpenCC
except ImportError:  # pragma: no cover
    OpenCC = None

_CC = None


def _get_cc():
    global _CC
    if _CC is None:
        if OpenCC is None:
            raise RuntimeError("opencc 未安裝；請在 video-ai-platform/venv 內執行")
        _CC = OpenCC("s2t")
    return _CC


def to_traditional(text: str) -> str:
    """簡轉繁，並把 OpenCC 產出的「臺」還原為台灣慣用的「台」。

    影響範圍：所有台字股名（台積電、台光電、台燿、台勝科……）與
    一般用字（台灣、台股）。ISIN 清單中僅 6 個名稱含「臺」
    （臺鹽、麗臺、臺企銀、臺慶科、臺龍、昱臺國際），正規化後
    與口語／OCR 文字一致，比對不再漏。
    """
    return _get_cc().convert(text).replace("臺", "台")


def load_etf(etf_path):
    """載入台股 ETF 清單（S5 G11；v2.0.0 為自證交所公開 ISIN 頁抓取的
    完整名錄，見 bin/update_etf_list.py；未列入 ISIN 的募集／待掛牌
    ETF 以種子資料保留，isin_listed=false）。

    回傳 (etf_name_to_code, etf_code_to_name, etf_code_to_market)：
    名稱以 to_traditional 正規化後為鍵；market 固定為 "ETF"。
    檔案不存在時回傳三個空 dict（呼叫端以降級旗標分級處理，不報錯）。
    """
    p = Path(etf_path)
    if not p.exists():
        return {}, {}, {}
    data = json.loads(p.read_text(encoding="utf-8"))
    name_to_code, code_to_name, code_to_market = {}, {}, {}
    for code, info in (data.get("etfs") or {}).items():
        name = info.get("name", "") if isinstance(info, dict) else str(info)
        norm = to_traditional(str(name))
        name_to_code[norm] = str(code)
        code_to_name[str(code)] = str(name)
        code_to_market[str(code)] = "ETF"
        # S5 G11：官方全名（full_name）亦為名稱鍵——Gemini 常輸出全名
        # （如「台新日本AI機器人ETF證券投資信託基金」）。
        full = info.get("full_name") if isinstance(info, dict) else None
        if full:
            name_to_code[to_traditional(str(full))] = str(code)
    return name_to_code, code_to_name, code_to_market


# 台股 ETF 代號格式（S5 G11）：6 碼（被動式，如 009837）或 5 碼＋字母
# （主動式，如 00417A）。股票代號為 4 碼；此格式判定僅用於旗標分級，
# 不作為 ETF 存在的證明（未在清單內者標「疑似 ETF」，不編造名稱）。
_ETF_CODE_RE = re.compile(r"^([0-9]{6}|[0-9]{5}[A-Za-z])$")


def is_etf_code_format(code):
    """代號是否為 ETF 代號格式（6 碼／5 碼＋字母）。"""
    return bool(code and _ETF_CODE_RE.match(str(code)))


def gemini_stock_kind(code, name, name_to_code, code_to_name,
                      etf_name_to_code, etf_code_to_name):
    """S5 G11：Gemini 清單項目的旗標分級（通用規則）。

    回傳 (kind, resolved_code, flag)：
    - ("etf", code, None)：代號或名稱在 ETF 清單內——非股票，不計入台股核實數。
    - ("stock", code, None)：台股股票，名稱與 ISIN 一致。
    - ("stock", code, flag)：台股股票但名稱不符（flag 說明差異）。
    - ("etf-format-unknown", code, flag)：ETF 代號格式但未在清單內——疑似 ETF。
    - ("foreign-or-unknown", code, flag)：其餘（外股名／查無此股）。
    名稱比對前皆以 to_traditional 正規化。
    """
    name = to_traditional(name or "")
    if code is None:
        # 無代號：先查 ETF 名，再查股票名（ETF 名較長、較具辨識度）。
        if name in etf_name_to_code:
            return "etf", etf_name_to_code[name], None
        if name in name_to_code:
            return "stock", name_to_code[name], None
        return ("foreign-or-unknown", None,
                f"名稱「{name}」不在台股 ISIN 清單（可能為外股／ETF）")
    code = str(code)
    if code in etf_code_to_name:
        etf_name = to_traditional(etf_code_to_name[code])
        if name and name != etf_name:
            return ("etf", code,
                    f"ETF 名稱不符：Gemini「{name}」vs 清單「{etf_name}」（{code}）")
        return "etf", code, None
    if is_etf_code_format(code):
        return ("etf-format-unknown", code,
                f"ETF 代號格式（{code}），未在 ETF 清單內，疑似 ETF（非股票）")
    if code not in code_to_name:
        return ("foreign-or-unknown", code,
                f"代號 {code} 不在台股 ISIN 清單")
    isin_name = to_traditional(code_to_name[code])
    if name and name != isin_name:
        return ("stock", code,
                f"名稱不符：Gemini「{name}」vs ISIN「{isin_name}」（{code}）")
    return "stock", code, None


def load_isin(isin_all_path, isin_listed_path=None):
    """載入 ISIN 清單。

    回傳 (name_to_code, code_to_name, code_to_market)：
    - 名稱與代號皆以正規化後（to_traditional）的名稱為鍵；
      code_to_name 保留原始 ISIN 名稱供輸出顯示。
    - market：上市（在 tw_stock_list_isin.json 內）／上櫃／—（不在清單內）。
    - 上市清單缺檔時直接報錯，不靜默退回空集合：空集合會讓全體代號
      皆判為「上櫃」（run #15 摘要即因此全標上櫃，A-stage 庫內缺
      evidence/tw_stock_list_isin.json）。isin_listed_path 為 None
      時維持舊行為（全判上櫃），僅用於明確不需要市場別的呼叫端。
    """
    all_map = json.loads(Path(isin_all_path).read_text(encoding="utf-8"))
    listed = {}
    if isin_listed_path is not None:
        listed_path = Path(isin_listed_path)
        if not listed_path.exists():
            raise ValueError(
                f"上市清單缺檔：{listed_path}（市場別將全判為上櫃，"
                "拒絕靜默錯判；請確認檔案已同步，見 S20 待辦第 1 項）")
        listed = json.loads(listed_path.read_text(encoding="utf-8"))
    name_to_code = {}
    code_to_name = {}
    code_to_market = {}
    for code, name in all_map.items():
        norm = to_traditional(str(name))
        name_to_code[norm] = str(code)
        code_to_name[str(code)] = str(name)
        code_to_market[str(code)] = "上市" if str(code) in listed else "上櫃"
    return name_to_code, code_to_name, code_to_market


def load_dict(dict_path):
    data = json.loads(Path(dict_path).read_text(encoding="utf-8"))
    entries = sorted(data.get("replacements", []),
                     key=lambda e: len(e["wrong"]), reverse=True)
    exclusions = data.get("exclusions", [])
    compiled = []
    for ex in exclusions:
        compiled.append({**ex, "_re": re.compile(ex["pattern"])})
    # S20-A：同音通用詞門檻（homographs）：名稱同時為財經常用詞的股名
    # （如 3167「大量」＝成交量），名稱比對須另有個股語境線索才計入。
    # 條目由詞典驅動（code／前後線索／窗口字數），新增股名只加詞典，
    # 不改程式。見 _has_stock_context()。
    homographs = {}
    for h in data.get("homographs", []):
        homographs[h["code"]] = {
            "name": h["name"],
            "after_cues": list(h.get("after_cues", [])),
            "before_cues": list(h.get("before_cues", [])),
            "window": int(h.get("window", 2)),
            "reason": h.get("reason", ""),
        }
    return {"entries": entries, "exclusions": compiled, "raw": data,
            "homographs": homographs}


def apply_dict(text, dict_data, scope, window_texts=None,
               segment_context=None):
    """對一段已轉繁文字套用財經詞典。

    scope: "asr" 或 "ocr"。window_texts：ASR 用，相鄰段落的文字
    （供 require_context_window 檢查，如「天息」需鄰段出現除息）。
    segment_context：ASR 用，(full_texts, index)——全片已轉繁段落
    清單與本段索引；有 require_context_window 的條目依該條目的
    窗口半徑自 full_texts 取鄰段（半徑預設 2，與 window_texts 的
    ±2 一致；半徑 >2 時取更寬的鄰段，如「中電」需 ±4 段內的 LBF
    才認定為景碩誤聽）。無 segment_context 時沿用 window_texts。
    回傳 (corrected_text, applications)，applications 為
    [{wrong, correct, count}]。
    """
    window_texts = window_texts or []
    out = text
    apps = []
    for e in dict_data["entries"]:
        entry_scope = e.get("scope", ["both"])
        if scope not in entry_scope and "both" not in entry_scope:
            continue
        wrong, correct = e["wrong"], e["correct"]
        if wrong not in out:
            continue
        if any(f in out for f in e.get("forbid_context", [])):
            continue
        req = e.get("require_context", [])
        if req:
            # S20-todo：require_context_window 終於生效（此前詞典
            # 註解與本函式文件皆提及此鍵，但程式未實作，一律以 ±2
            # 檢查；「天息」設 2 故行為不變，僅半徑 >2 的條目取寬窗）。
            w = int(e.get("require_context_window", 2))
            if segment_context is not None:
                full, i = segment_context
                pool_texts = (full[max(0, i - w):i]
                              + full[i + 1:i + 1 + w])
            else:
                pool_texts = window_texts
            pool = out + "\n" + "\n".join(pool_texts)
            if not any(r in pool for r in req):
                continue
        n = out.count(wrong)
        out = out.replace(wrong, correct)
        apps.append({"wrong": wrong, "correct": correct, "count": n})
    return out, apps


def compile_exclusions(dict_data):
    return dict_data["exclusions"]


def _is_excluded(code, text, exclusions):
    """排除規則：同一段／影格文字含特定 pattern 時，該代號不計入。

    同時檢查去空白版文字，因為 OCR 行常把詞切開（如「統一 黑馬基金」、
    「甚至 上漲」），去空白後才能命中「統一黑馬基金」「甚至上」。

    注意：match_names_in_text 已改用逐次出現位置判定
    （_is_excluded_at，S7-1）；本函式僅保留供整段文字判定使用。
    """
    text_nospace = text.replace(" ", "")
    for ex in exclusions:
        if ex["code"] == code and (
                ex["_re"].search(text) or ex["_re"].search(text_nospace)):
            return ex["reason"]
    return None


def _spans_overlap(a, b, pad=2):
    """兩區間 [start, end) 是否重疊或相鄰 ≤pad 字。"""
    return a[0] < b[1] + pad and b[0] < a[1] + pad


def _is_excluded_at(code, text, span, exclusions, pad=2):
    """逐次出現位置判定（S7-1）：僅當排除規則的 pattern 命中與該次
    出現位置重疊（或相鄰 ≤pad 字）時才排除；同一段／影格內其他
    位置的量能語境不影響本次出現。

    背景：舊版以整段文字判定，「3167 大量今天漲停，底部大量收黑」
    會因後半的量能語境整段排除，連股名語境的出現也一併誤殺
    （S7-1 合成案例已確認）。排除規則的 pattern 皆為含名稱本身
    或緊鄰名稱的短語（如「底部大量」「全世界」「第一金全球」），
    故以命中是否與本次出現重疊／相鄰判定即可；去空白版文字同步
    以去空白後的座標判定（OCR 常把詞切開）。
    例外（S8-2）：附 "scope"=="segment" 的排除規則（基金名稱類純語境
    pattern，如 8054 的「基金|ETF」）不在此處理，改由
    match_names_in_text 在整段層級判定；此類 pattern 不含名稱本身，
    逐次位置判定會因距離過遠而放過誤判。
    """
    s, e = span
    text_nospace = text.replace(" ", "")
    ns = len(text[:s].replace(" ", ""))
    ne = ns + len(text[s:e].replace(" ", ""))
    for ex in exclusions:
        if ex["code"] != code:
            continue
        if ex.get("scope") == "segment":
            continue  # S8-2：整段判定類規則由呼叫端在段層級處理
        rx = ex["_re"]
        for m in rx.finditer(text):
            if _spans_overlap((s, e), m.span(), pad):
                return ex["reason"]
        for m in rx.finditer(text_nospace):
            if _spans_overlap((ns, ne), m.span(), pad):
                return ex["reason"]
    return None


def _edit_distance(a, b):
    if a == b:
        return 0
    la, lb = len(a), len(b)
    if abs(la - lb) > 2:
        return 99
    prev = list(range(lb + 1))
    for i, ca in enumerate(a, 1):
        cur = [i] + [0] * lb
        for j, cb in enumerate(b, 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1,
                         prev[j - 1] + (0 if ca == cb else 1))
        prev = cur
    return prev[lb]


def _is_subsequence(short, long):
    it = iter(long)
    return all(c in it for c in short)


def _has_stock_context(code, text, span, rule):
    """S20-A：同音通用詞的個股語境檢查（允許清單，非 denylist）。

    背景：run #15 的 runner 以全新 ASR 重跑同一集，「大量」以 S6
    denylist 未見過的措辭出現 5 次而漏網——denylist 只能擋見過的
    語境。改為預設不採信：名稱比對僅在鄰近（去空白後 ≤window 字）
    出現個股線索時才計入。
    線索分方向（避免「漲停，底部大量」這類遠處線索誤判為股名）：
    - 名稱之後：這檔／這支／這家／股價／漲停／跌停／收盤／開盤
      （「大量今天漲停」「大量股價創高」）；
    - 名稱之前：代號本身（「3167 大量」）、買進／賣出
      （「買進大量」＝動詞＋受詞為該檔）。
    漲停等述語線索只認名稱之後，不認之前（「XX 漲停，底部大量」
    的漲停不是大量的述語）。代號鄰接配對（表格列）不走本函式，
    不受影響。
    """
    window = int(rule.get("window", 2))
    text_nospace = text.replace(" ", "")
    ns = len(text[:span[0]].replace(" ", ""))
    ne = ns + len(text[span[0]:span[1]].replace(" ", ""))
    for cue in [code] + list(rule.get("after_cues", [])):
        for m in re.finditer(re.escape(cue), text_nospace):
            if m.start() >= ne and m.start() - ne <= window:
                return True
    for cue in [code] + list(rule.get("before_cues", [])):
        for m in re.finditer(re.escape(cue), text_nospace):
            if m.end() <= ns and ns - m.end() <= window:
                return True
    return False


def match_names_in_text(text, name_to_code, code_to_name, exclusions,
                        used_spans=None, homographs=None):
    """名稱比對（長名優先、重疊跳過、排除規則）。

    排除規則為逐次出現位置判定（S7-1）：每一次名稱出現各自依鄰近
    語境判定，同一段內其他位置的量能語境不影響本次出現。
    例外（S8-2）：附 "scope"=="segment" 的排除規則（基金名稱類純語境
    pattern，如 8054 的「基金|ETF」）以整段判定：pattern 在整段
    文字任一處命中即排除該代號全部出現，不受逐次距離限制。
    同音通用詞（S20-A，homographs 參數）：名稱同時為財經常用詞的
    股名（如 3167「大量」），排除規則通過後還須另有個股語境線索
    （見 _has_stock_context），否則不計入；代號鄰接配對不走本函式，
    不受影響。homographs 為 None 時維持舊行為（僅排除規則）。

    回傳 (matches, fuzzy_suggests)：
    matches: [{code, name, method: "name", span, matched_text}]
    fuzzy_suggests: 僅記錄、不計入（供人工檢視）。
    """
    used = sorted(used_spans or [])
    matches = []
    first_chars = set(text)
    # S8-2：整段判定的排除規則先在段層級判定（pattern 命中整段文字
    # 任一處即排除該代號；同時檢查去空白版，因為 OCR 常把詞切開）。
    text_nospace = text.replace(" ", "")
    segment_excluded = set()
    for ex in exclusions:
        if ex.get("scope") == "segment":
            if ex["_re"].search(text) or ex["_re"].search(text_nospace):
                segment_excluded.add(ex["code"])
    names_sorted = sorted(
        (n for n in name_to_code if n and n[0] in first_chars),
        key=len, reverse=True)
    for name in names_sorted:
        if len(name) < 2:
            continue
        code = name_to_code[name]
        if code in segment_excluded:
            continue
        for m in re.finditer(re.escape(name), text):
            s, e = m.span()
            if any(s < ue and e > us for us, ue in used):
                continue
            reason = _is_excluded_at(code, text, (s, e), exclusions)
            if reason:
                continue
            # S20-A：同音通用詞須另有個股語境線索才計入（預設不採信）。
            rule = (homographs or {}).get(code)
            if rule is not None and not _has_stock_context(
                    code, text, (s, e), rule):
                continue
            matches.append({"code": code, "name": code_to_name[code],
                            "method": "name", "span": [s, e],
                            "matched_text": name})
            used.append((s, e))
    return matches, used


# ---------------------------------------------------------------- OCR 時間修正
def fix_ocr_times(results, duration_s=None):
    """修正 OCR time_s：影格序號 → 秒數 (序號-1)*10。

    自動判斷：若 time_s 為 1..N 連續整數且 (N-1)*10 接近影片長度，
    視為影格序號；若首值為 0 且為 10 的倍數，視為已是正確秒數。
    回傳 (fixed_results, mode, changed_count)。
    每筆保留 time_s_orig（原始值）與 frame_idx（影格序號）。
    """
    if not results:
        return results, "empty", 0
    times = [r.get("time_s") for r in results]
    n = len(results)
    is_index = (times[0] == 1 and times[-1] == n
                and all(times[i] == i + 1 for i in range(n)))
    if not is_index:
        return results, "already_seconds", 0
    fixed = []
    for r in results:
        r2 = dict(r)
        idx = int(r["time_s"])
        r2["time_s_orig"] = idx
        r2["frame_idx"] = idx
        r2["time_s"] = (idx - 1) * 10
        fixed.append(r2)
    return fixed, "frame_index_to_seconds", n


# ---------------------------------------------------------------- ASR 比對
def match_asr_segments(segments, name_to_code, code_to_name,
                       code_to_market, dict_data):
    """ASR 口述比對：逐段轉繁 → 詞典校正 → 名稱比對。

    回傳 (matches_by_code, corrected_segments, all_applications)。
    matches_by_code: {code: {"code","name","market","mentions":[{time_s,
    start,end,text,matched_text}], "first_time_s","n"}}
    corrected_segments: D2 TranscriptSegment 語義
    （source_start_ms/end_ms, raw_text, corrected_text, corrections）。
    """
    trad = [to_traditional(s["text"]) for s in segments]
    corrected = []
    all_apps = []
    matches = {}
    for i, seg in enumerate(segments):
        window = trad[max(0, i - 2):i] + trad[i + 1:i + 3]
        corr, apps = apply_dict(trad[i], dict_data, "asr",
                                window_texts=window,
                                segment_context=(trad, i))
        corrected.append({
            "source_start_ms": int(seg["start"] * 1000),
            "source_end_ms": int(seg["end"] * 1000),
            "raw_text": seg["text"],
            "corrected_text": corr,
            "source_kind": "ASR",
            "speaker": "unknown",
            "confidence": seg.get("avg_logprob"),
            "engine": "faster-whisper base (CPU int8)",
            "evidence_ref": seg.get("evidence_ref", ""),
            "corrections": apps,
        })
        all_apps.extend(apps)
        ms, _used = match_names_in_text(
            corr, name_to_code, code_to_name, dict_data["exclusions"],
            homographs=dict_data.get("homographs", {}))
        for m in ms:
            e = matches.setdefault(m["code"], {
                "code": m["code"], "name": m["name"],
                "market": code_to_market.get(m["code"], "—"),
                "mentions": [], "source_kind": "ASR",
                "mention_type": "口述提及"})
            e["mentions"].append({
                "time_s": round(seg["start"], 1),
                "start": round(seg["start"], 1),
                "end": round(seg["end"], 1),
                "text": corr, "matched_text": m["matched_text"]})
    for e in matches.values():
        e["first_time_s"] = e["mentions"][0]["time_s"]
        e["n"] = len(e["mentions"])
    return matches, corrected, all_apps


# ---------------------------------------------------------------- OCR 比對
_TABLE_HEADER = re.compile(r"股號|股名|代號|收盤|漲跌幅|本益比")
_CODE_LINE = re.compile(r"^(\d{4})$")
_CODE_NAME_LINE = re.compile(r"^(\d{4})\s+(\S.*)$")
# S5 G11：ETF 代號行（6 碼被動式／5 碼＋字母主動式）；僅在鄰接名稱
# 通過 ETF 清單驗證時才計入（裸 6 位數字多為表格數值，不單獨採信）。
_ETF_CODE_LINE = re.compile(r"^(\d{6}|\d{5}[A-Za-z])$")
_ETF_CODE_NAME_LINE = re.compile(r"^(\d{6}|\d{5}[A-Za-z])\s+(\S.*)$")
_NUMERIC_LINE = re.compile(r"^[\d\.\,\%\+\-\(\)\/\s]+$")
# S13-1c：價位 token 須容納千分位逗號（舊版 (\d+\.?\d*) 會把「1,660」
# 截成「1」、「3,915」截成「3」——兩片實測皆有此誤讀，見 S13 報告）。
_PRICE_TOKEN = re.compile(r"([\d,]+\.?\d*)")


def _price_value(token):
    """價位 token 正規化：去千分位逗號；非純數字回傳 None。

    孤逗號等無效 token 回傳 None，呼叫端應繼續往下一行找，而非
    以 None 定案。
    """
    if token is None:
        return None
    v = token.replace(",", "").strip()
    if not re.fullmatch(r"\d+(\.\d+)?", v):
        return None
    return v

# S6-1a：年份欄頭判定（通用規則）：財報表／營收圖的年份欄頭（如 2022、
# 2023）與股票代號字面相同。裸 4 位數字若為合理年份（1900–2099），
# 且影格具年份表語境，不得單獨匹配為代號。僅作用於「僅代號」路徑
# （無鄰接名稱驗證）；代號＋名稱配對成功者不受影響。
_YEAR_LIKE = re.compile(r"^(?:19|20)\d{2}$")
_YEAR_TABLE_MARKERS = ("年/月", "年/季")


def _is_year_table_frame(joined_lines, joined_text):
    """年份表語境判定：影格含 ≥2 個不同年份裸碼，或含「年/月」／
    「年/季」／YOY 欄頭，視為年份表（財報表／營收圖）。"""
    years = {ln.strip() for ln in joined_lines
             if _YEAR_LIKE.match(ln.strip())}
    if len(years) >= 2:
        return True
    if any(m in joined_text for m in _YEAR_TABLE_MARKERS):
        return True
    if re.search(r"yoy", joined_text, re.IGNORECASE):
        return True
    return False


def _clean_name_token(line_text):
    """從表格名稱行抽出股名部分（去掉價格、漲跌幅等數字）。"""
    t = line_text.strip()
    t = re.sub(r"[\d\.\,\%\+\-\(\)\/\s]+$", "", t)
    t = re.sub(r"[\d\.\,\%]+", "", t)
    return t.strip()


def _validate_pair(ocr_name, isin_name):
    """代號鄰接配對驗證：回傳 (ok, method)。

    單字截斷名（康→康霈、鴻→儒鴻、南→南電、視→視陽）只接受
    前綴／子序列驗證，不走模糊距離；模糊距離僅用於 ≥2 字名，
    且 2 字名距離須 ≤1（S0-E 回歸發現：距離 2 的 2 字名幾乎都是
    誤配，如「大量」vs「華泰」；圖表年份後的殘字「F」亦由此排除）。
    """
    if not ocr_name:
        return False, "empty_name"
    if ocr_name == isin_name:
        return True, "exact"
    if isin_name.startswith(ocr_name):
        return True, "prefix_truncated"
    if _is_subsequence(ocr_name, isin_name):
        return True, "subsequence"
    if len(ocr_name) < 2 or len(isin_name) < 2:
        return False, "name_mismatch"
    d = _edit_distance(ocr_name, isin_name)
    if len(ocr_name) == 2 or len(isin_name) == 2:
        if d <= 1:
            return True, "fuzzy_dist<=1"
        return False, "name_mismatch"
    if d <= 2 and (ocr_name[0] == isin_name[0]
                   or len(set(ocr_name) & set(isin_name)) >= 2):
        return True, "fuzzy_dist<=2"
    return False, "name_mismatch"


def match_ocr_frames(frames, name_to_code, code_to_name, code_to_market,
                     dict_data, etf_name_to_code=None,
                     etf_code_to_name=None, etf_code_to_market=None):
    """OCR 影格比對（時間須先經 fix_ocr_times 修正）。

    流程：逐影格轉繁＋詞典校正 → 代號鄰接配對（表格列）→
    僅代號表格列（有表頭時）→ 其餘文字名稱比對（長名優先＋排除）。
    S5 G11：ETF 代號（6 碼／5 碼＋字母）僅在鄰接名稱通過 ETF 清單驗證
    時計入 etf_matches（market="ETF"，不計入台股核實數）；ETF 名稱比對
    亦寫入 etf_matches。
    回傳 (matches_by_code, corrected_frames, all_applications, suspects,
           fuzzy_suggests, etf_matches)。
    """
    etf_name_to_code = etf_name_to_code or {}
    etf_code_to_name = etf_code_to_name or {}
    etf_code_to_market = etf_code_to_market or {}
    etf_matches = {}
    matches = {}
    corrected_frames = []
    all_apps = []
    suspects = []
    fuzzy_suggests = []

    for fr in frames:
        t = fr.get("time_s")
        lines_raw = [l.get("text", "") for l in fr.get("lines", [])]
        joined_trad = to_traditional(" ".join(lines_raw))
        # 詞典校正：以整影格文字為語境（代號門檻條目需同影格出現代號）
        joined_corr, frame_apps = apply_dict(joined_trad, dict_data, "ocr")
        all_apps.extend(frame_apps)

        # 逐行校正（保留 raw / corrected，供 FrameEvidence）
        corr_lines = []
        for l in fr.get("lines", []):
            lt = to_traditional(l.get("text", ""))
            lc, lapps = apply_dict(lt, dict_data, "ocr",
                                   window_texts=[joined_trad])
            corr_lines.append({
                "text_raw": l.get("text", ""),
                "text_corrected": lc,
                "conf": l.get("conf"),
                "corrections": lapps,
            })
        corrected_frames.append({
            "source_time_ms": int(t * 1000),
            "time_s": t,
            "frame_idx": fr.get("frame_idx", fr.get("time_s_orig")),
            "file": fr.get("file", ""),
            "lines": corr_lines,
            "source_kind": "OCR",
            "engine": "EasyOCR (original frames)",
            "evidence_ref": fr.get("file", ""),
        })

        joined_lines = [cl["text_corrected"] for cl in corr_lines]
        # 拆行：OCR 常把上一列的數值與下一列的代號＋名稱併成一行
        # （如「2329 3081 聯亞 1,695」），在「代號＋中文名」前切開，
        # 否則後一列會被前一列的誤配吞掉。僅用於比對，不改原始行。
        split_lines = []
        for _ln in joined_lines:
            split_lines.extend(
                re.split(r"(?<=\s)(?=\d{4}\s+[\u4e00-\u9fff])", _ln))
        joined_lines = split_lines
        has_table = bool(_TABLE_HEADER.search(" ".join(joined_lines)))
        # S6-1a：年份表語境（影格層級，僅「僅代號」路徑使用）
        is_year_table = _is_year_table_frame(joined_lines, joined_corr)
        used_line_idx = set()
        used_code_lines = set()  # 已配對／已採用的代號行
        pure_name_lines = set()  # 配對成功的純名稱行（不含數字，如「聯發科」）
        used_spans = []

        # ---- 1) 代號鄰接配對
        for li, ltext in enumerate(joined_lines):
            if li in used_line_idx:
                continue
            code = None
            inline_name = None
            m = _CODE_LINE.match(ltext.strip())
            if m:
                code = m.group(1)
            else:
                m2 = _CODE_NAME_LINE.match(ltext.strip())
                if m2 and m2.group(1) in code_to_name:
                    code, inline_name = m2.group(1), m2.group(2)
            if not code and etf_code_to_name:
                # S5 G11：ETF 代號行（6 碼／5 碼＋字母）；須鄰接名稱通過
                # ETF 清單驗證才計入，否則忽略（裸 6 位數字多為表格數值）。
                em = _ETF_CODE_LINE.match(ltext.strip())
                if em and em.group(1) in etf_code_to_name:
                    _etf_code = em.group(1)
                else:
                    em2 = _ETF_CODE_NAME_LINE.match(ltext.strip())
                    if em2 and em2.group(1) in etf_code_to_name:
                        _etf_code, inline_name = em2.group(1), em2.group(2)
                    else:
                        _etf_code = None
                if _etf_code:
                    _etf_name_line = None
                    _etf_ocr_name = None
                    if inline_name:
                        _etf_ocr_name = _clean_name_token(inline_name)
                        if _etf_ocr_name:
                            _etf_name_line = li
                    if _etf_name_line is None:
                        for lj in range(li + 1, min(li + 3, len(joined_lines))):
                            if lj in used_line_idx:
                                continue
                            cand = joined_lines[lj].strip()
                            if not cand or _NUMERIC_LINE.match(cand):
                                continue
                            _etf_ocr_name = _clean_name_token(cand)
                            if _etf_ocr_name:
                                _etf_name_line = lj
                                break
                    if _etf_name_line is not None:
                        _ok, _method = _validate_pair(
                            _etf_ocr_name,
                            to_traditional(etf_code_to_name[_etf_code]))
                        if _ok:
                            e = etf_matches.setdefault(_etf_code, {
                                "code": _etf_code,
                                "name": etf_code_to_name[_etf_code],
                                "market": "ETF",
                                "mentions": [], "source_kind": "OCR",
                                "mention_type": "ETF 提及"})
                            e["mentions"].append({
                                "time_s": t, "frame_idx": fr.get("frame_idx"),
                                "text": joined_corr,
                                "matched_text": _etf_ocr_name,
                                "method": f"table_code_name:{_method}"})
                            used_line_idx.add(li)
                            used_code_lines.add(li)
                            if _etf_name_line != li:
                                used_line_idx.add(_etf_name_line)
                    continue
            if not code:
                continue
            if code not in code_to_name:
                # 4 位數字但非股票代號（年份、K 線刻度等）：僅在表格影格記錄
                if has_table:
                    suspects.append({"code": code, "time_s": t,
                                     "reason": "代號不在 ISIN 清單",
                                     "frame_text": ltext[:80]})
                used_line_idx.add(li)
                continue
            # 找名稱行：同行（inline）或其後 2 行內
            name_line_idx = None
            ocr_name = None
            if inline_name:
                ocr_name = _clean_name_token(inline_name)
                if ocr_name:
                    name_line_idx = li
                # inline 為純數字（如「3532 181.5」）→ 視為僅代號，往下走
            if name_line_idx is None:
                for lj in range(li + 1, min(li + 3, len(joined_lines))):
                    if lj in used_line_idx:
                        continue
                    cand = joined_lines[lj].strip()
                    if not cand or _NUMERIC_LINE.match(cand):
                        continue
                    ocr_name = _clean_name_token(cand)
                    if ocr_name:
                        name_line_idx = lj
                        break
            isin_name = to_traditional(code_to_name[code])
            if name_line_idx is None:
                # S6-1a：年份欄頭——裸 4 位數字為合理年份且影格為年份表
                # 語境時，視為財報表年份、非股票代號（僅「僅代號」路徑；
                # 代號＋名稱配對成功者不受影響）。
                if _YEAR_LIKE.match(code) and is_year_table:
                    suspects.append({"code": code, "time_s": t,
                                     "reason": "疑為年份欄頭（年份表語境），非股票代號",
                                     "frame_text": ltext[:80]})
                    used_line_idx.add(li)
                    continue
                # 規則 A：前一行是已採用的代號行或純名稱行 → 此 4 位數是
                # 該列的收盤價（如 T0 表「聯發科」後的 3605、2454 後的
                # 3605），不是代號。
                if (li - 1) in used_code_lines or (li - 1) in pure_name_lines:
                    used_line_idx.add(li)
                    continue
                # 規則 B：僅代號表格列須其後連續 ≥3 行為數字行（一列的
                # 價格／漲跌幅／月增／年增…）；否則為表格內的數值欄位
                # （如 AI 股表零壹列的買超值 3045，後僅 1 行數字）。
                if has_table:
                    n_numeric = 0
                    for lj in range(li + 1, len(joined_lines)):
                        nxt = joined_lines[lj].strip()
                        if _CODE_LINE.match(nxt) or _CODE_NAME_LINE.match(nxt):
                            break
                        if _NUMERIC_LINE.match(nxt) or (
                                re.search(r"\d", nxt) and not
                                re.search(r"[\u4e00-\u9fff]", nxt)):
                            n_numeric += 1
                            continue
                        break
                    if n_numeric < 3:
                        suspects.append({"code": code, "time_s": t,
                                         "reason": "僅代號、後續數字行不足 3 行，疑為表格數值",
                                         "frame_text": ltext[:80]})
                        used_line_idx.add(li)
                        continue
                    price = None
                    for lj in range(li + 1, min(li + 3, len(joined_lines))):
                        pm = _PRICE_TOKEN.search(joined_lines[lj])
                        if pm:
                            price = _price_value(pm.group(1))
                            if price is not None:
                                break
                    e = matches.setdefault(code, {
                        "code": code, "name": code_to_name[code],
                        "market": code_to_market.get(code, "—"),
                        "mentions": [], "source_kind": "OCR",
                        "mention_type": "表格提及"})
                    e["mentions"].append({
                        "time_s": t, "frame_idx": fr.get("frame_idx"),
                        "text": joined_corr, "matched_text": code,
                        "method": "table_code_only",
                        "first_price": price})
                    used_line_idx.add(li)
                    used_code_lines.add(li)
                else:
                    # 非表格影格的裸代號多為 K 線刻度，不計入也不記錄
                    used_line_idx.add(li)
                continue
            ok, method = _validate_pair(ocr_name, isin_name)
            if ok:
                price = None
                src = joined_lines[name_line_idx]
                pm = _PRICE_TOKEN.search(src)
                if pm:
                    price = _price_value(pm.group(1))
                if price is None:
                    for lj in range(name_line_idx + 1,
                                    min(name_line_idx + 3, len(joined_lines))):
                        pm = _PRICE_TOKEN.search(joined_lines[lj])
                        if pm:
                            price = _price_value(pm.group(1))
                            if price is not None:
                                break
                e = matches.setdefault(code, {
                    "code": code, "name": code_to_name[code],
                    "market": code_to_market.get(code, "—"),
                    "mentions": [], "source_kind": "OCR",
                    "mention_type": "表格提及"})
                e["mentions"].append({
                    "time_s": t, "frame_idx": fr.get("frame_idx"),
                    "text": joined_corr, "matched_text": ocr_name,
                    "method": f"table_code_name:{method}",
                    "first_price": price})
                used_line_idx.add(li)
                used_code_lines.add(li)
                if name_line_idx != li:
                    used_line_idx.add(name_line_idx)
                    if not re.search(r"\d", joined_lines[name_line_idx]):
                        pure_name_lines.add(name_line_idx)
            else:
                # 配對失敗：只標記代號行已用，名稱行保留——它可能屬於
                # 下一列的代號（如 AI 股表「2329」後誤取「聯亞」為名，
                # 聯亞實為下一列 3081 的名稱；舊版把名稱行一併標記，
                # 導致 3081 遺失）。
                suspects.append({"code": code, "time_s": t,
                                 "reason": f"代號鄰接名稱不符：OCR「{ocr_name}」vs ISIN「{isin_name}」",
                                 "frame_text": ltext[:80]})
                used_line_idx.add(li)

        # ---- 2) 其餘文字名稱比對（排除已配對行）
        rest_text = " ".join(
            lt for li, lt in enumerate(joined_lines)
            if li not in used_line_idx)
        ms, used_spans = match_names_in_text(
            rest_text, name_to_code, code_to_name,
            dict_data["exclusions"],
            homographs=dict_data.get("homographs", {}))
        for m in ms:
            e = matches.setdefault(m["code"], {
                "code": m["code"], "name": m["name"],
                "market": code_to_market.get(m["code"], "—"),
                "mentions": [], "source_kind": "OCR",
                "mention_type": "表格提及" if has_table else "畫面提及"})
            e["mentions"].append({
                "time_s": t, "frame_idx": fr.get("frame_idx"),
                "text": joined_corr, "matched_text": m["matched_text"],
                "method": "name"})
        # ---- 2b) S5 G11：ETF 名稱比對（不計入台股核實數，寫入 etf_matches）
        if etf_name_to_code:
            ems, _ = match_names_in_text(
                rest_text, etf_name_to_code, etf_code_to_name, [])
            for m in ems:
                e = etf_matches.setdefault(m["code"], {
                    "code": m["code"], "name": m["name"],
                    "market": "ETF",
                    "mentions": [], "source_kind": "OCR",
                    "mention_type": "ETF 提及"})
                e["mentions"].append({
                    "time_s": t, "frame_idx": fr.get("frame_idx"),
                    "text": joined_corr, "matched_text": m["matched_text"],
                    "method": "name"})
        # ---- 3) 模糊安全網（僅建議、不計入）：未被比對到的 2-4 字詞
        #     若其 ISIN 代號出現在同影格，列為 fuzzy_suggests 供人工檢視。
        for tok in set(re.findall(r"[\u4e00-\u9fff]{2,4}", rest_text)):
            if any(tok == mm["matched_text"] for mm in ms):
                continue
            cands = [n for n in name_to_code
                     if n.startswith(tok[0]) and abs(len(n) - len(tok)) <= 1]
            best = difflib.get_close_matches(tok, cands, n=1, cutoff=0.8)
            if best:
                code = name_to_code[best[0]]
                if code in joined_corr:
                    fuzzy_suggests.append({
                        "time_s": t, "token": tok,
                        "suggested": best[0], "code": code,
                        "reason": "模糊近似且同影格出現該代號"})

    for e in matches.values():
        e["first_time_s"] = e["mentions"][0]["time_s"]
        e["n"] = len(e["mentions"])
        e["methods"] = sorted({mm.get("method", "name")
                               for mm in e["mentions"]})
        if e["mentions"][0].get("first_price"):
            e["first_price"] = e["mentions"][0]["first_price"]
    for e in etf_matches.values():
        e["first_time_s"] = e["mentions"][0]["time_s"]
        e["n"] = len(e["mentions"])
        e["methods"] = sorted({mm.get("method", "name")
                               for mm in e["mentions"]})
        if e["mentions"][0].get("first_price"):
            e["first_price"] = e["mentions"][0]["first_price"]
    return matches, corrected_frames, all_apps, suspects, fuzzy_suggests, etf_matches


# ---------------------------------------------------------------- S13 交易參考水位
# M06 R05／R06：進場區間、停利停損、風險報酬比、研究優先排序。
# 參考價來源：節目畫面表格的價位（OCR 讀取）。單一影格的 first_price
# 有已知雜訊（S13 實測）：千分位逗號截斷（本輪已修 _PRICE_TOKEN）、
# 鄰列代號竄入價位欄（2524 京城取到 2548、2548 華固取到 5508）、
# 漲跌幅誤作價位（3037 欣興取到 3.51）、非表格影格的無關數字
# （5508 永信建取到 1）。故參考價不用單一 first_price，而以眾數規則
# 自全部價位提及中選出；first_price 保留供稽核對照。
# 眾數規則（通用，不寫死代號／價位）：
#   (1) 只採計提及文字含表格標記的影格——表頭含代號／股名類字樣且含
#       「（元）」價位欄標記；非表格影格的價位來自無關行，不採信；
#   (2) 剔除數值等於同片任一核實代號者（鄰列代號竄入價位欄）；
#   (3) 取眾數；平手時取最早出現者；眾數仍可能為雜訊時以 first_price
#       對照揭露；單一價位來源者標示未經多影格交叉比對；
#   (4) 無剩餘價位者為無資料，不推估、不以外插補數。
#   (5) S20-A 小數點合理性檢查：同檔價位讀數差約 10 倍／100 倍時
#       視為同一價位的小數點脫漏／誤植，先併組再於組內選可信度最高者
#       （讀數多→有小數點→方法可信→最早），衝突以 price_flags 揭露。
# 停損／停利為統一機械公式（台股漲跌幅限制 10%：停利取一個漲停板
# +10%，停損取半個跌停板 −5%；風險報酬比 1:2 係公式推導），非個股
# 分析，不構成投資建議。
_TABLE_CODE_WORDS = ("股名", "股號", "代號", "代碼")
_TABLE_PRICE_MARK = ("（元）", "(元)")
STOP_LOSS_RATE = 0.05
TAKE_PROFIT_RATE = 0.10


def _is_table_frame_text(text):
    """影格文字是否含表格表頭（代號／股名類字樣＋價位欄標記）。"""
    if not text:
        return False
    return (any(w in text for w in _TABLE_CODE_WORDS)
            and any(w in text for w in _TABLE_PRICE_MARK))


def _decimal_shift_ratio(a, b):
    """S20-A：兩價位是否差約 10 倍／100 倍（OCR 小數點脫漏／誤植的
    典型型態）。回傳倍率（10.0／100.0）或 None。容差 2%。

    例：1485／148.5＝10、225／2.25＝100。非此倍率的差異（如
    416／116＝3.59，runner 5347 誤讀）不是小數點問題，不認定。
    """
    if a <= 0 or b <= 0:
        return None
    r = max(a, b) / min(a, b)
    for k in (10.0, 100.0):
        if abs(r - k) / k <= 0.02:
            return k
    return None


_PRICE_METHOD_TIER = {
    "table_code_name:exact": 0,
    "table_code_only": 1,
    "table_code_name:prefix_truncated": 2,
    "table_code_name:subsequence": 2,
    "table_code_name:fuzzy_dist<=1": 3,
    "table_code_name:fuzzy_dist<=2": 4,
    "name": 5,
}


def _price_method_tier(method):
    """S20-A：價位提及方法的可靠度等級（數字越小越可信；未知方法最末）。"""
    return _PRICE_METHOD_TIER.get(str(method or ""), 6)


def select_reference_price(mentions, verified_codes):
    """自提及清單選出參考價（眾數規則，見本節說明）。

    mentions: [{time_s, first_price, text, method, ...}]。
    verified_codes: 同片核實代號集合（字串）。
    無任何價位提及回傳 None；有價位提及但全數被剔除時，回傳
    reference_price 為 None 的 dict（附剔除原因），供呼叫端標示無資料。
    S20-A：回傳含 price_flags（小數點 10 倍／100 倍衝突時非空）。
    """
    priced = []
    for m in mentions or []:
        p = _price_value(m.get("first_price"))
        if p is None:
            continue
        priced.append({"time_s": m.get("time_s"), "price": p,
                       "value": float(p), "method": m.get("method", ""),
                       "text": m.get("text", "")})
    if not priced:
        return None
    priced.sort(key=lambda x: (x["time_s"] is None, x["time_s"]))
    first = priced[0]
    excluded = []
    kept = []
    for p in priced:
        if not _is_table_frame_text(p["text"]):
            excluded.append({"value": p["price"], "time_s": p["time_s"],
                             "reason": "非表格影格"})
            continue
        if p["price"] in verified_codes:
            excluded.append({"value": p["price"], "time_s": p["time_s"],
                             "reason": "數值等於同片核實代號，疑為鄰列代號"})
            continue
        kept.append(p)
    base = {"n_priced": len(priced), "n_used": len(kept),
            "first_price": first["price"],
            "first_price_time_s": first["time_s"],
            "excluded": excluded}
    if not kept:
        return {**base, "reference_price": None,
                "reference_price_str": None,
                "reference_price_time_s": None, "method": None,
                "status": "無資料", "price_flags": []}
    # S20-A：小數點合理性檢查——同檔價位讀數差約 10 倍／100 倍時，
    # 視為同一價位的小數點脫漏／誤植（OCR 常見：148.5→1485、
    # 2.25→225），先把此類讀數併為一組，再於組內選可信度最高者。
    # 組內排序：讀數多者優先（眾數）→ 有小數點者優先（OCR 脫漏
    # 小數點遠比憑空生出小數點常見）→ 方法可信度高者優先 →
    # 最早出現者。組間仍取眾數（提及最多組勝出；平手取最早）。
    # 無衝突時行為與舊版眾數規則完全一致。衝突組以 price_flags
    # 揭露（另見 first_price 對照）。系統性誤讀（各影格皆錯成
    # 同一值，如 runner 5347 的 416）無內部衝突可供比對，不在
    # 此檢查範圍，須外部收盤價對照（見 S20-A 報告）。
    values = sorted({p["value"] for p in kept})
    parent = {v: v for v in values}

    def _find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i, a in enumerate(values):
        for b in values[i + 1:]:
            if _decimal_shift_ratio(a, b) is not None:
                ra, rb = _find(a), _find(b)
                if ra != rb:
                    parent[rb] = ra
    clusters = {}
    for p in kept:
        clusters.setdefault(_find(p["value"]), []).append(p)
    price_flags = []
    cluster_choices = []
    for members in clusters.values():
        # 同一數值不同字串（如 "40.4"／"40.40"）視為同一讀數，不構成衝突。
        by_value = {}
        for m in members:
            by_value.setdefault(m["value"], []).append(m)
        distinct_values = sorted(by_value)

        def _rep_str(v, _by_value=by_value):
            ms = _by_value[v]
            dotted = [m for m in ms if "." in m["price"]]
            pool = dotted if dotted else ms
            return min(pool,
                       key=lambda x: (x["time_s"] is None,
                                      x["time_s"]))["price"]

        def _rank(v, _by_value=by_value):
            ms = _by_value[v]
            return (-len(ms),
                    0 if any("." in m["price"] for m in ms) else 1,
                    min(_price_method_tier(m["method"]) for m in ms),
                    min((m["time_s"] is None, m["time_s"]) for m in ms))

        canonical_value = min(distinct_values, key=_rank)
        canonical_str = _rep_str(canonical_value)
        canon_members = [m for m in by_value[canonical_value]
                         if m["price"] == canonical_str]
        chosen_in = min(canon_members,
                        key=lambda x: (x["time_s"] is None, x["time_s"]))
        cluster_choices.append((len(members), chosen_in))
        if len(distinct_values) > 1:
            price_flags.append({
                "type": "decimal_shift_suspect",
                "values": [_rep_str(v) for v in distinct_values],
                "chosen": canonical_str,
                "alternates": [_rep_str(v) for v in distinct_values
                               if v != canonical_value],
                "reason": ("同檔價位讀數差約 10 倍／100 倍，疑為 OCR "
                           "小數點脫漏／誤植，已選可信度較高者；"
                           "另見 first_price 對照")})
    top_n = max(n for n, _ in cluster_choices)
    cands = [c for n, c in cluster_choices if n == top_n]
    chosen = min(cands, key=lambda x: (x["time_s"] is None, x["time_s"]))
    return {**base, "reference_price": chosen["value"],
            "reference_price_str": chosen["price"],
            "reference_price_time_s": chosen["time_s"],
            "method": chosen["method"], "status": "ok",
            "price_flags": price_flags}


def load_price_corrections(path=None):
    """S20-A：載入人工核實價位更正表（bin/price_corrections.json）。

    回傳 {code: correction_entry}；檔案不存在時回傳 {}（舊行為不變）。
    action 目前僅支援 "unset_reference_price"，其餘值報錯（避免
    打錯字被靜默忽略）。條目以代號為鍵、全片通用。
    """
    p = Path(path) if path else Path(__file__).resolve().parent / "price_corrections.json"
    if not p.exists():
        return {}
    data = json.loads(p.read_text(encoding="utf-8"))
    out = {}
    for entry in data.get("corrections", []):
        action = entry.get("action")
        if action != "unset_reference_price":
            raise ValueError(
                f"price_corrections.json：不支援的 action {action!r}"
                f"（代號 {entry.get('code')}），目前僅支援"
                " unset_reference_price")
        out[str(entry["code"])] = entry
    return out


def _apply_price_correction(out, corr):
    """S20-A：對單檔交易參考水位套用人工核實價位更正。

    action == "unset_reference_price"：參考價未定——不論 OCR 讀數為何，
    參考價／停損／停利皆改為無資料，附原因與外部查核收盤價對照；
    first_price（OCR 觀測值）維持不變，僅供稽核。
    """
    if corr.get("action") != "unset_reference_price":
        return out
    out["reference_price"] = None
    out["reference_price_time_s"] = None
    out["reference_price_method"] = None
    out["n_reference_mentions"] = 0
    out["stop_loss"] = None
    out["take_profit"] = None
    out["risk_reward"] = None
    out["band_status"] = "無參考價，無法判定"
    out["priority_tier"] = "資料不足，不分級"
    out["status"] = "無資料"
    reason = corr.get("reason", "")
    reads = corr.get("conflicting_reads") or []
    out.setdefault("price_flags", []).append({
        "type": "cross_run_decimal_shift_unresolved",
        "values": list(reads),
        "chosen": None,
        "alternates": list(reads),
        "reason": (f"{reason}，無法判定畫面表格價，參考價未定"
                   f"（查核收盤 {corr.get('verified_close')}，"
                   f"{corr.get('close_date', '')}）"),
    })
    note = f"價位存疑未定：{reason}，參考價未定、不填數字"
    if note not in out.get("no_entry_reasons", []):
        out.setdefault("no_entry_reasons", []).append(note)
    return out


def compute_trading_reference(entry, verified_codes, latest_close=None,
                              viewpoint="", confidence="strong",
                              price_corrections=None):
    """單檔交易參考水位（機械式計算，非投資建議）。

    entry: crosscheck local_verified 條目（含 mentions、n_asr）。
    latest_close: M07 外部查證的最新收盤價（float 或 None）。
    price_corrections: 人工核實價位更正表（見 load_price_corrections；
    None 表不套用）。有更正條目者，參考價改為未定（見
    _apply_price_correction），first_price 維持 OCR 觀測值供稽核。
    回傳 dict：reference_price／stop_loss／take_profit／risk_reward／
    band_status／priority_tier／no_entry_reasons／status。
    「等待回檔／不追價」兩級須以最新行情與走勢判定，本函式不分級
    （見回傳的 priority_note）。
    """
    sel = select_reference_price(entry.get("mentions", []), verified_codes)
    out = {"code": entry.get("code"), "name": entry.get("name"),
           "first_price": sel["first_price"] if sel else None,
           "first_price_time_s": (sel["first_price_time_s"]
                                  if sel else None),
           "reference_price": None, "reference_price_time_s": None,
           "reference_price_method": None,
           "n_priced_mentions": sel["n_priced"] if sel else 0,
           "n_reference_mentions": sel["n_used"] if sel else 0,
           "excluded_prices": sel["excluded"] if sel else [],
           # S20-A：小數點 10 倍／100 倍衝突旗標（無衝突為空清單）。
           "price_flags": sel.get("price_flags", []) if sel else [],
           "stop_loss": None, "take_profit": None, "risk_reward": None,
           "band_status": "無參考價，無法判定",
           "priority_tier": "資料不足，不分級",
           "priority_note": "「等待回檔／不追價」須以最新行情與走勢判定，"
                            "本報告不分級。",
           "no_entry_reasons": [], "status": "無資料"}
    reasons = []
    if confidence == "single-suspect":
        reasons.append("單次提及存疑（無表格／Gemini 佐證）")
    if (viewpoint or "").startswith("僅提及"):
        reasons.append("節目僅提及，無看多／看空觀點")
    if sel is None or sel.get("reference_price") is None:
        reasons.append("無節目畫面價位證據")
        out["no_entry_reasons"] = reasons
        corr = (price_corrections or {}).get(entry.get("code"))
        if corr is not None:
            _apply_price_correction(out, corr)
        return out
    ref = sel["reference_price"]
    out.update({
        "reference_price": ref,
        "reference_price_time_s": sel["reference_price_time_s"],
        "reference_price_method": sel["method"],
        "stop_loss": round(ref * (1 - STOP_LOSS_RATE), 2),
        "take_profit": round(ref * (1 + TAKE_PROFIT_RATE), 2),
        "risk_reward": "1:2",
        "status": "ok",
    })
    if latest_close is None:
        out["band_status"] = "無最新價資料"
    elif latest_close > out["take_profit"]:
        out["band_status"] = "已漲逾停利帶"
    elif latest_close < out["stop_loss"]:
        out["band_status"] = "已跌破停損帶"
    else:
        out["band_status"] = "仍在參考帶內"
    out["no_entry_reasons"] = reasons
    if ((viewpoint or "").startswith("看多") and confidence == "strong"
            and entry.get("n_asr", 0) >= 1):
        out["priority_tier"] = "優先研究"
    else:
        out["priority_tier"] = "觀察"
    corr = (price_corrections or {}).get(entry.get("code"))
    if corr is not None:
        _apply_price_correction(out, corr)
    return out


# ---------------------------------------------------------------- Gemini 解析
def parse_gemini_raw(raw):
    """解析 Gemini 原始回應 JSON → (transcript_segments, stocks)。

    transcript_segments: [{time_s, text}]（逐字稿區 [MM:SS] 標記）。
    stocks: [{name, code, viewpoint}]（股票清單區「名稱 (代號)」）。
    """
    try:
        # FIX (S1 冒煙測試發現)：回應文字可能分在多個 parts（2026-12-18
        # seg0-300 回應為 2 parts：89＋2,588 字元，句中切開）；舊版只讀
        # parts[0]，會漏掉大半逐字稿與全部股票清單。現改為串接全部 parts。
        parts = raw["candidates"][0]["content"]["parts"]
        text = "".join(p.get("text", "") for p in parts)
        if not text:
            raise ValueError("empty")
    except (KeyError, IndexError, TypeError, ValueError):
        raise ValueError("Gemini 原始回應缺少 candidates[0].content.parts[].text")
    segments = []
    stocks = []
    in_transcript = False
    in_stock = False
    pending = None  # S2：變體格式的待填股票名（名稱獨行、代號在下一行）
    pending_view = ""  # S2：待填股票的觀點（在代號行之前就出現時暫存）
    block_open = False  # S2：最後一檔股票的區塊是否仍開著（觀點只歸屬同區塊）

    def flush_pending():
        """把待填股票寫入清單（無代號行時 code 為 None）。"""
        nonlocal pending, pending_view, block_open
        if pending:
            stocks.append({"name": pending, "code": None,
                           "viewpoint": pending_view})
            pending = None
            pending_view = ""
            # S2：結案股票的觀點已在 pending_view 內寫入，區塊即關閉；
            # 否則下一檔的「- 觀點：」行會錯歸給上一檔（q2 v2 廣明遺失案）。
            block_open = False
    for line in text.splitlines():
        s = line.strip()
        # S2：裸標題變體（如 q2 重跑「股票清單：」，無序號、無 ###）
        bare = re.match(r"^(#{1,6}\s*)?(逐字稿|股票清單)\s*[：:]?\s*$", s)
        if bare:
            if bare.group(2) == "逐字稿":
                in_transcript, in_stock = True, False
            else:
                in_transcript, in_stock = False, True
            flush_pending()
            pending = None
            pending_view = ""
            block_open = False
            continue
        # 章節標題：有 ## 前綴（如 seg1「### 三、股票清單」）或無前綴
        # （如 seg2「三、股票清單」）皆認；首行簡介同時含多詞、長度較長，
        # 以長度排除。非目標章節（如「二、畫面文字」）須把旗標清掉，
        # 否則其 [MM:SS] 行會被誤算為逐字稿段落。
        header = re.match(r"^(#{1,6}\s*)?[一二三四五]、", s)
        if header and len(s) < 30:
            if "逐字稿" in s:
                in_transcript, in_stock = True, False
            elif "股票清單" in s:
                in_transcript, in_stock = False, True
            else:
                in_transcript = in_stock = False
            flush_pending()
            pending = None
            pending_view = ""
            block_open = False
            continue
        if s.startswith("#"):
            in_transcript = in_stock = False
            flush_pending()
            pending = None
            pending_view = ""
            block_open = False
            continue
        m = re.match(r"\[(\d+):(\d+)\]\s*(.*)", s)
        if m and in_transcript:
            mm_, ss_ = int(m.group(1)), int(m.group(2))
            if m.group(3).strip():
                segments.append({"time_s": mm_ * 60 + ss_,
                                 "text": m.group(3).strip()})
            continue
        if in_stock and re.match(r"^(信心程度|理由)\s*[:：]", s):
            # S2：清單後的「信心程度／理由」行不是股票，關閉清單區，
            # 否則其內文的括號代號（如「台新日本AI機器人 ETF（009837）」）
            # 會被 m2 誤解析為第 4 檔股票。
            flush_pending()
            pending = None
            pending_view = ""
            block_open = False
            in_stock = False
            continue
        if in_stock:
            # S2：清單行前常帶時間戳前綴（如「[00:00] 盟立，提及時間…」），
            # 統一先去掉，避免各模式各自處理。
            s = re.sub(r"^\[\d+:\d+(?::\d+)?\]\s*", "", s)
            # (a) 單行格式：台積電 (2330)／1. 台積電 (2330)／台新日本AI機器人（009837）
            #   代號可為 4 碼（股票）、6 碼（ETF，如 009837）或 5 碼＋字母
            #   （主動式 ETF，如 00417A）。
            #   名稱須短（<=12 字、無空白、無冒號），避免誤食說明句。
            m2 = re.match(r"^[-•\d\.\)、]*\s*\*?\*?([^\(（：]+?)\s*[\(（]([0-9]{4,6}[A-Za-z]?)[\)）]", s)
            if m2:
                name = m2.group(1).replace("*", "").strip()
                name = re.sub(r"^\[\d+:\d+\]\s*", "", name)
                if name and len(name) <= 12 and " " not in name:
                    # S2：先把待填股票結案（如 q2 v2 廣明），否則 pending
                    # 會被下一行的 pending = None 靜默丟棄
                    flush_pending()
                    stocks.append({"name": name,
                                   "code": m2.group(2),
                                   "viewpoint": s})
                    block_open = True
                    continue
            # (e) 後續待辦 G12 第二次觀測發現的第 9 種變體：編號＋粗體名＋
            #   全形括號「代號：NNNN」＋全形豎線分隔欄位，如
            #   1. **京城**（代號：2524）｜提及時間：06:09｜畫面表格｜觀點：僅提及
            #   代號前有「代號：」前綴，m2（括號後緊接數字）認不出；
            #   名稱可能含半形括號英文名，如 輝達 (NVIDIA)。
            m9 = re.match(
                r"^[-*•]?\s*(?:\d+[\.\)、]?\s*)?\*?\*?"
                r"([^\(（\*：｜]+?)(?:\s*\([^\)]*\))?\*?\*?\s*[\(（]\s*代號\s*[:：]\s*([0-9]{4,6}[A-Za-z]?)[^\)）]*[\)）]", s)
            if m9:
                name = m9.group(1).replace("*", "").strip()
                vm = re.search(r"觀點\s*[:：]\s*(.+)", s)
                if name and len(name) <= 12 and " " not in name:
                    flush_pending()
                    stocks.append({"name": name, "code": m9.group(2),
                                   "viewpoint": vm.group(1).strip() if vm else ""})
                    block_open = True
                    continue
            m9b = re.match(
                r"^[-*•]?\s*(?:\d+[\.\)、]?\s*)?\*?\*?"
                r"([^\(（\*：｜]+?)(?:\s*\([^\)]*\))?\*?\*?\s*[\(（]\s*代號[^\)）]*[\)）]", s)
            if m9b:
                name = m9b.group(1).replace("*", "").strip()
                vm = re.search(r"觀點\s*[:：]\s*(.+)", s)
                if (name and len(name) <= 12 and " " not in name
                        and re.search(r"[\u4e00-\u9fffA-Za-z]", name)):
                    flush_pending()
                    stocks.append({"name": name, "code": None,
                                   "viewpoint": vm.group(1).strip() if vm else ""})
                    block_open = True
                    continue
            # (f) 後續待辦 G12 第三次觀測發現的第 10 種變體：編號＋
            #   「名稱：X，代號：NNNN，提及時間：[MM:SS]，來源：…，觀點：…」，
            #   如 1. 名稱：神基，代號：3005，提及時間：[10:06]，來源：畫面與口述，觀點：僅提及
            #   （逗號分隔的鍵值對行；m2/m9 認不出「名稱：」前綴，m6 的名稱類排除「：」）。
            m10 = re.match(
                r"^(?:\d+[\.\)、]?\s*)?名稱\s*[:：]\s*([^，,]+?)\s*[，,]\s*代號\s*[:：]\s*([0-9]{4,6}[A-Za-z]?)", s)
            if m10:
                name = m10.group(1).strip()
                vm = re.search(r"觀點\s*[:：]\s*(.+)", s)
                if name and len(name) <= 12 and " " not in name:
                    flush_pending()
                    stocks.append({"name": name, "code": m10.group(2),
                                   "viewpoint": vm.group(1).strip() if vm else ""})
                    block_open = True
                    continue
            m10b = re.match(
                r"^(?:\d+[\.\)、]?\s*)?名稱\s*[:：]\s*([^，,]+?)\s*[，,]\s*代號\s*[:：]\s*(未提及|未明確列出|未提供|無|沒有|存疑|不詳)", s)
            if m10b:
                name = m10b.group(1).strip()
                vm = re.search(r"觀點\s*[:：]\s*(.+)", s)
                if (name and len(name) <= 12 and " " not in name
                        and re.search(r"[\u4e00-\u9fffA-Za-z]", name)):
                    flush_pending()
                    stocks.append({"name": name, "code": None,
                                   "viewpoint": vm.group(1).strip() if vm else ""})
                    block_open = True
                    continue
            # (d) S2 括號說明格式：1. **台積電**（畫面與口述提到，提及時間：[04:30]，觀點：看多／…）
            #   （括號內是說明文字而非代號；m2 已先處理括號內為代號的情形）
            m8 = re.match(
                r"^[-*•]?\s*(?:\d+[\.\)、]?\s*)?\*?\*?([^\(（\*：]+?)\*?\*?\s*[\(（]([^\)）]*提及時間[^\)）]*)[\)）]", s)
            if m8:
                name = m8.group(1).strip()
                desc = m8.group(2)
                if (name and len(name) <= 12 and " " not in name
                        and re.search(r"[\u4e00-\u9fffA-Za-z]", name)):
                    vm = re.search(r"觀點\s*[:：]\s*(.+)", desc)
                    flush_pending()
                    stocks.append({"name": name, "code": None,
                                   "viewpoint": vm.group(1).strip() if vm else ""})
                    block_open = True
                    continue
            # (c) S2 逗號格式：1. 盟立，提及時間：[01:11]，畫面與口述，觀點：僅提及（下跌）
            #   或無編號變體：盟立，提及時間：01:11，口述，僅提及
            #   （無括號代號、無「代號：」行；名稱後直接接「，提及時間」；
            #    觀點可能無「觀點：」標籤、只在行尾）
            m6 = re.match(
                r"^[-*•]?\s*(?:\d+[\.\)、]?\s*)?([^，,（\(\*：]+?)[，,]\s*提及時間", s)
            if m6:
                name = m6.group(1).strip()
                vm = re.search(r"觀點\s*[:：]\s*(.+)", s)
                view = vm.group(1).strip() if vm else ""
                if not view:
                    vt = re.search(
                        r"[，,]\s*((?:僅提及|看多|看空|中立|偏多|偏空|關注|正面|負面)[^，,]*)\s*$",
                        s)
                    view = vt.group(1).strip() if vt else ""
                flush_pending()
                stocks.append({"name": name, "code": None,
                               "viewpoint": view})
                block_open = True
                continue
            # (b) S2 變體格式：編號或項目符號＋名稱獨行，代號在下一行
            #   1. **台積電**／* **台積電**／* **輝達 (NVIDIA)**
            #      - 代號：未提及／未明確列出／2330
            #      - 觀點：僅提及（…）
            #   名稱行須短（<=12 字、無空白）才認，避免誤食說明句。
            m3 = re.match(
                r"^[-*•\d\.\)、]*\s*\*?\*?([^\*：]+?)\*?\*?\s*(?:[\(（][^\)）]*[\)）])?\s*$", s)
            if m3:
                cand = re.sub(r"\s*[\(（][^\)）]*[\)）]\s*$", "",
                              m3.group(1)).strip()
                # S2：名稱須含至少一個中英文字母，避免「---」分隔線被誤認為股票名
                if (cand and len(cand) <= 12 and " " not in cand
                        and re.search(r"[\u4e00-\u9fffA-Za-z]", cand)):
                    # S2：無代號行變體——新名稱出現時，先把上一檔待填股票結案
                    flush_pending()
                    pending = cand
                    pending_view = ""
                    block_open = False
                    continue
            m4 = re.match(
                r"^[-*•]\s*代號\s*[:：]\s*([0-9]{4,6}[A-Za-z]?|未提及|未明確列出|未提供|無|沒有)",
                s)
            if m4 and pending:
                # S2：代號可含字母（如主動式 ETF 00417A），以首字是否為數字判定
                code = (m4.group(1) if m4.group(1)[0].isdigit() else None)
                stocks.append({"name": pending, "code": code,
                               "viewpoint": pending_view})
                pending = None
                pending_view = ""
                block_open = True
                continue
            m5 = re.match(r"^[-*•]\s*觀點\s*[:：]\s*(.+)", s)
            if m5:
                if stocks and block_open:
                    stocks[-1]["viewpoint"] = m5.group(1).strip()
                elif pending:
                    # S2：無代號行變體——觀點先暫存，結案時寫入
                    pending_view = m5.group(1).strip()
                continue
    flush_pending()
    return segments, stocks


# ---------------------------------------------------------------- Gemini 逐字稿後處理強制切段（S7-3）
def resegment_gemini_transcript(segments, start_s, end_s, bucket_s=30,
                                asr_segments=None):
    """後處理強制切段：以固定秒數重切 Gemini 逐字稿。

    背景：提示詞要求「每 30 秒切一段」兩次同措辭觀測一成一敗
    （呼叫 C 成功、S6-2 得 54 段），效果不可靠，故不納入正式提示詞
    （S6-2）。本函式不依賴提示詞、不改模型輸出內容，只依每段的
    時間戳把逐字稿重切為固定長度的段落；時間戳漂移（G10）不在此
    修正，以給定值為準。

    參數：
      segments: [{time_s, text}]（parse_gemini_raw 產出）。
      start_s / end_s: 片段範圍（秒）；段落邊界為
        start_s + k*bucket_s。time_s 恰為 end_s 者歸入最後一段。
      bucket_s: 每段秒數，預設 30。
      asr_segments: 可選，本機 ASR 逐字稿（[{start, end, ...}] 或
        校正版 [{source_start_ms, source_end_ms, ...}]），僅用於
        標註每段的 ASR 覆蓋數與缺口。
    回傳 (buckets, summary)：
      buckets: [{start_s, end_s, text, gemini_segments, asr_segments,
        gap, clamped}]，text 為段內各 Gemini 段文字依時間順序
        以 "" 拼接（原文不改，僅拼接；空段 text 為 ""）。
        gap=True 表示該段無 Gemini 文字但 ASR 有內容（內容存在、
        Gemini 漏錄，非本函式遺失）；clamped 表示該段含超出範圍
        而被箝制進來的 Gemini 段。
      summary: {n_buckets, n_segments, n_assigned, n_clamped,
        n_gap_buckets, chars_in, chars_out}；chars_in == chars_out
        表示文字完整無遺失、無重複。
    """
    if bucket_s <= 0:
        raise ValueError("bucket_s 須為正數")
    if end_s <= start_s:
        raise ValueError("end_s 須大於 start_s")
    import math
    n_buckets = math.ceil((end_s - start_s) / bucket_s)
    buckets = [{
        "start_s": start_s + i * bucket_s,
        "end_s": min(start_s + (i + 1) * bucket_s, end_s),
        "text": "",
        "gemini_segments": 0,
        "asr_segments": 0,
        "gap": False,
        "clamped": False,
    } for i in range(n_buckets)]
    chars_in = 0
    n_clamped = 0
    ordered = sorted(segments, key=lambda s: s.get("time_s", start_s))
    for seg in ordered:
        t = seg.get("time_s", start_s)
        text = seg.get("text", "")
        chars_in += len(text)
        idx = int((t - start_s) // bucket_s)
        clamped = False
        if idx < 0:
            idx, clamped = 0, True
        elif idx >= n_buckets:
            idx, clamped = n_buckets - 1, True
        b = buckets[idx]
        b["text"] += text
        b["gemini_segments"] += 1
        if clamped:
            b["clamped"] = True
            n_clamped += 1
    if asr_segments:
        for aseg in asr_segments:
            if "start" in aseg:
                a0, a1 = aseg["start"], aseg["end"]
            else:
                a0 = aseg.get("source_start_ms", 0) / 1000.0
                a1 = aseg.get("source_end_ms", 0) / 1000.0
            for b in buckets:
                if a0 < b["end_s"] and a1 > b["start_s"]:
                    b["asr_segments"] += 1
    n_gap = 0
    for b in buckets:
        if b["gemini_segments"] == 0 and b["asr_segments"] > 0:
            b["gap"] = True
            n_gap += 1
    chars_out = sum(len(b["text"]) for b in buckets)
    summary = {
        "n_buckets": n_buckets,
        "n_segments": len(segments),
        "n_assigned": sum(b["gemini_segments"] for b in buckets),
        "n_clamped": n_clamped,
        "n_gap_buckets": n_gap,
        "chars_in": chars_in,
        "chars_out": chars_out,
    }
    return buckets, summary


# ---------------------------------------------------------------- YouTube 網址解析（S4 G1）
_YT_ID = r"[A-Za-z0-9_-]{11}"


def video_id_from_url(url):
    """通用 YouTube video_id 解析（S4 G1）。

    支援：標準 watch（v=，含 si／t／list 等額外參數）、youtu.be 短網址、
    /embed/、/shorts/、/live/、/v/、music.youtube.com、youtube-nocookie、
    以及裸 video ID（11 字元）。解析失敗時 raise ValueError——呼叫端須在
    執行開始前就報錯，絕不能等 ASR 跑完才失敗（S3 run 1 教訓）。
    """
    u = (url or "").strip()
    if re.fullmatch(_YT_ID, u):
        return u
    m = re.search(r"[?&]v=(" + _YT_ID + r")", u)
    if m:
        return m.group(1)
    for pat in (
        r"youtu\.be/(" + _YT_ID + r")",
        r"youtube(?:-nocookie)?\.com/(?:embed|shorts|live|v)/(" + _YT_ID + r")",
    ):
        m = re.search(pat, u)
        if m:
            return m.group(1)
    raise ValueError(f"無法從網址解析 video_id：{url}")


# ---------------------------------------------------------------- 證據目錄（S4 G3）
def evidence_path(project_root, video_id, name, create_dir=False):
    """G3：新證據一律寫入 evidence/<video_id>/<name>。
    create_dir=True 時先建立該目錄（寫入用）。"""
    d = Path(project_root) / "evidence" / video_id
    if create_dir:
        d.mkdir(parents=True, exist_ok=True)
    return d / name


def resolve_evidence_file(project_root, video_id, name):
    """G3 相容讀取：先找 evidence/<video_id>/<name>，找不到再找舊路徑
    evidence/<name>（舊檔保持不動，不搬移、不刪除）。皆不存在時回傳
    per-vid 路徑（供錯誤訊息指到新位置）。"""
    per_vid = Path(project_root) / "evidence" / video_id / name
    if per_vid.exists():
        return per_vid
    legacy = Path(project_root) / "evidence" / name
    if legacy.exists():
        return legacy
    return per_vid


# ---------------------------------------------------------------- 片段執行證據持久保存（S10-1）
# 背景：片段執行（run_analysis --segment-only）的執行目錄預設在
# /tmp/videoai/<vid>_seg<start>-<end>/，VM 重啟後消失（S9 發現
# jzq16zXvZVI 片段除報告本身外無任何留存）。全片證據已按 S4 G3 分目錄
# 持久保存，片段比照辦理：執行完成後把執行目錄複製到
# evidence/<video_id>/segments/<label>/，附 SHA-256 清單。
MEDIA_EXTS = frozenset({
    ".mp4", ".webm", ".mkv", ".mov", ".avi",  # 影片（管線本就跑完即刪）
    ".m4a", ".mp3", ".wav", ".opus", ".aac", ".flac",  # 音訊（同上）
})
_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]*$")


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def persist_run_dir(run_dir, project_root, video_id, label):
    """S10-1：把一次執行的工作目錄持久保存到證據目錄。

    目標：evidence/<video_id>/segments/<label>/（label 通用，如
    seg0-300；不寫死片名或片段範圍）。媒體檔（音訊／影片）不複製——
    管線本就跑完即刪，證據只需 JSON／提示詞／影格等檔案。
    每次寫入 SHA256SUMS.txt（相對路徑、排序、附來源與時間註解），
    可用 verify_persisted() 驗證完整性。
    重複歸檔為冪等：相同內容再次寫入，檔案與清單雜湊不變。
    run_dir 不存在 → FileNotFoundError；label 非法（含 /、..、
    空字串等）→ ValueError；排除媒體後無檔案 → ValueError。
    回傳 dict：dest／label／n_files／n_bytes／skipped_media／manifest。
    """
    run_dir = Path(run_dir)
    if not run_dir.is_dir():
        raise FileNotFoundError(f"執行目錄不存在：{run_dir}")
    if not _LABEL_RE.match(label or ""):
        raise ValueError(
            f"歸檔 label 非法：{label!r}（僅允許英數、底線、點、連字號，"
            "不得含路徑分隔符）")
    files, skipped_media = [], []
    for p in sorted(run_dir.rglob("*")):
        if not p.is_file():
            continue
        if p.suffix.lower() in MEDIA_EXTS:
            skipped_media.append(str(p.relative_to(run_dir)))
            continue
        files.append(p)
    if not files:
        raise ValueError(f"執行目錄排除媒體後無檔案可歸檔：{run_dir}")
    dest = evidence_path(project_root, video_id,
                         f"segments/{label}", create_dir=True)
    lines, n_bytes = [], 0
    for src in files:
        rel = src.relative_to(run_dir)
        dst = dest / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
        n_bytes += dst.stat().st_size
        lines.append(f"{_sha256_file(dst)}  {rel.as_posix()}")
    manifest = dest / "SHA256SUMS.txt"
    header = (f"# persist_run_dir：{run_dir} → {dest}\n"
              f"# video_id={video_id} label={label} "
              f"persisted_at_utc={time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\n")
    manifest.write_text(header + "\n".join(lines) + "\n", encoding="utf-8")
    return {"dest": str(dest), "label": label, "n_files": len(files),
            "n_bytes": n_bytes, "skipped_media": sorted(skipped_media),
            "manifest": str(manifest)}


def verify_persisted(dest):
    """S10-1：依 dest/SHA256SUMS.txt 重算雜湊，驗證歸檔完整性。
    回傳 dict：ok／checked／mismatches／missing。清單不存在 →
    ValueError。"""
    dest = Path(dest)
    manifest = dest / "SHA256SUMS.txt"
    if not manifest.is_file():
        raise ValueError(f"歸檔清單不存在：{manifest}")
    mismatches, missing, checked = [], [], 0
    for line in manifest.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#"):
            continue
        h, name = line.split(None, 1)
        p = dest / name.strip()
        if not p.is_file():
            missing.append(name.strip())
            continue
        checked += 1
        if _sha256_file(p) != h:
            mismatches.append(name.strip())
    return {"ok": not mismatches and not missing, "checked": checked,
            "mismatches": mismatches, "missing": missing}


# ---------------------------------------------------------------- 斷點續傳
# 方案 A（2026-12-24 設計文件 checkpoint-resume-design.md §5）：
# 管線每階段完成後把產出寫入 <checkpoint_root>/<video_id>/（manifest.json
# 最後寫入、atomic rename），root 同步程序每 5 分鐘複製到
# /home/hatch/videoai-checkpoints/<video_id>/；VM 換機重建後由 bootstrap
# 還原為種子，下一 run 開頭還原並跳過已完成階段。
# 規則：checkpoint 只含本集暫存（活幾天），成功後刪除；絕不進公開庫
# git／artifacts／data/；--allow-reprocess（--ignore-checkpoint）時全部忽略。
# 寫入順序是安全的關鍵：檔案先寫完、manifest 最後寫——同步程序看到
# manifest，即代表此前寫入的階段檔已完整；雜湊驗證在還原端再做一次。
CHECKPOINT_VERSION = 1
CHECKPOINT_MANIFEST = "manifest.json"
CHECKPOINT_STAGES = ("metadata", "gemini_seg1", "gemini_seg2", "audio",
                     "asr", "video_download", "frames", "ocr", "crosscheck")


def checkpoint_dir_for(checkpoint_root, video_id):
    """checkpoint 目錄：<root>/<video_id>（video_id 非法 → ValueError）。"""
    if not _LABEL_RE.match(video_id or ""):
        raise ValueError(f"checkpoint video_id 非法：{video_id!r}")
    return Path(checkpoint_root) / video_id


def new_checkpoint_manifest(video_id):
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    return {"version": CHECKPOINT_VERSION, "video_id": video_id,
            "created_at_utc": now, "updated_at_utc": now, "stages": {}}


def read_checkpoint_manifest(ckpt_dir):
    """讀 manifest；不存在／損毀／版本或 video_id 不符 → None（視為無 checkpoint）。"""
    ckpt_dir = Path(ckpt_dir)
    p = ckpt_dir / CHECKPOINT_MANIFEST
    if not p.is_file():
        return None
    try:
        m = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError, OSError):
        return None
    if (not isinstance(m, dict) or m.get("version") != CHECKPOINT_VERSION
            or m.get("video_id") != ckpt_dir.name
            or not isinstance(m.get("stages"), dict)):
        return None
    return m


def write_checkpoint_manifest(ckpt_dir, manifest):
    """atomic 寫入 manifest（寫 temp 檔再 rename；manifest 永遠最後寫入）。"""
    ckpt_dir = Path(ckpt_dir)
    ckpt_dir.mkdir(parents=True, exist_ok=True)
    manifest = dict(manifest)
    manifest["updated_at_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                               time.gmtime())
    tmp = ckpt_dir / (CHECKPOINT_MANIFEST + ".tmp")
    tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    os.replace(tmp, ckpt_dir / CHECKPOINT_MANIFEST)
    return ckpt_dir / CHECKPOINT_MANIFEST


def verify_checkpoint(ckpt_dir, manifest=None):
    """驗證 checkpoint：done 階段逐檔重算 SHA-256；partial 階段只驗存在性
    （缺檔列入 missing_partial，不影響 ok——缺失片段由 yt-dlp 重抓）。
    回傳 {"ok", "checked", "mismatches", "missing", "missing_partial",
    "partial", "stages"}；ok 僅代表「無 done 階段損毀或缺檔」。"""
    ckpt_dir = Path(ckpt_dir)
    if manifest is None:
        manifest = read_checkpoint_manifest(ckpt_dir)
    if manifest is None:
        return {"ok": False, "checked": 0, "mismatches": [],
                "missing": [CHECKPOINT_MANIFEST], "missing_partial": [],
                "partial": [], "stages": {}}
    mismatches, missing, missing_partial, partial = [], [], [], []
    stages_out, checked = {}, 0
    for stage, entry in manifest.get("stages", {}).items():
        entry = entry or {}
        status = entry.get("status")
        if status == "done":
            ok = True
            for name, want in _done_stage_files(entry):
                p = ckpt_dir / name
                if not p.is_file():
                    missing.append(f"{stage}:{name}")
                    ok = False
                    continue
                if want:
                    checked += 1
                    if _sha256_file(p) != want:
                        mismatches.append(f"{stage}:{name}")
                        ok = False
            stages_out[stage] = {"status": status, "ok": ok}
        elif status == "partial":
            partial.append(stage)
            ok = True
            for f in entry.get("files") or []:
                if not (ckpt_dir / f["name"]).is_file():
                    missing_partial.append(f"{stage}:{f['name']}")
                    ok = False
            stages_out[stage] = {"status": status, "ok": ok}
        else:  # degraded 或其他：視為未完成，不驗證、不影響 ok
            stages_out[stage] = {"status": status, "ok": False}
    ok = not mismatches and not missing
    return {"ok": ok, "checked": checked, "mismatches": mismatches,
            "missing": missing, "missing_partial": missing_partial,
            "partial": partial, "stages": stages_out}


def _done_stage_files(entry):
    """done 階段的 (檔名, 期望 SHA-256) 清單（單檔 "file" 或多檔 "files"）。"""
    out = []
    if entry.get("file"):
        out.append((entry["file"], entry.get("sha256")))
    for f in entry.get("files") or []:
        out.append((f["name"], f.get("sha256")))
    return out


def record_checkpoint_stage(ckpt_dir, video_id, stage, entries, status="done",
                            extra=None):
    """把一階段產出寫入 checkpoint 並更新 manifest（atomic）。

    entries：[{"src": Path, "name": str}]；src 已在 ckpt_dir 內時不複製
    （只算雜湊）；否則 copyfile 進 ckpt_dir。status="done" 時逐檔算
    SHA-256；status="partial" 時只記檔名與大小（.part 續傳檔無雜湊）。
    單檔 done 階段記 "file"／"sha256"／"bytes"（設計文件 §5.2 格式），
    多檔或 partial 記 "files" 清單。回傳更新後的 manifest。"""
    ckpt_dir = Path(ckpt_dir)
    ckpt_dir.mkdir(parents=True, exist_ok=True)
    manifest = read_checkpoint_manifest(ckpt_dir) or new_checkpoint_manifest(video_id)
    files = []
    for e in entries:
        src = Path(e["src"])
        name = e["name"]
        dst = ckpt_dir / name
        if src.resolve() != dst.resolve():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
        rec = {"name": name, "bytes": dst.stat().st_size}
        if status == "done":
            rec["sha256"] = _sha256_file(dst)
        files.append(rec)
    entry = {"status": status}
    if len(files) == 1 and status == "done":
        entry.update({"file": files[0]["name"],
                      "sha256": files[0]["sha256"],
                      "bytes": files[0]["bytes"]})
    else:
        entry["files"] = files
    if extra:
        entry.update(extra)
    manifest.setdefault("stages", {})[stage] = entry
    write_checkpoint_manifest(ckpt_dir, manifest)
    return manifest


def checkpoint_stage_status(manifest, stage):
    """manifest 中某階段的狀態（"done"／"partial"／"degraded"／None）。"""
    if not manifest:
        return None
    entry = (manifest.get("stages") or {}).get(stage) or {}
    return entry.get("status")


def prune_checkpoint_dir(ckpt_dir):
    """成功後刪除該 video_id 的 checkpoint（整個目錄）。不存在 → False。"""
    ckpt_dir = Path(ckpt_dir)
    if not ckpt_dir.is_dir():
        return False
    shutil.rmtree(ckpt_dir)
    return True


# ---------------------------------------------------------------- 影片下載（S4 G2）
DOWNLOAD_RETRY_DELAYS = (30, 60, 120, 180)  # 4 次等待，共 390 秒 < 10 分鐘
DOWNLOAD_CONCURRENT_FRAGMENTS = 8  # 斷點續傳 A：多線併發下載（2026-12-24 實測快約 1.7 倍）
DOWNLOAD_RETRYABLE_MARKERS = ("403", "429", "503", "Forbidden",
                              "Too Many Requests", "Service Unavailable")
DOWNLOAD_MIN_BYTES = 1_000_000


def choose_video_format_candidates(dump):
    """依偏好排序影片格式候選（G2）：360p 以下 video-only（高畫質優先）
    → 480p 以下 video-only → 任意 video-only → combined → best。
    只用探測到的實際 format_id，絕不假設特定 format 存在（如 format 18）。"""
    formats = dump.get("formats") or []

    def is_video(f):
        return f.get("vcodec") not in (None, "none")

    def is_audio(f):
        return f.get("acodec") not in (None, "none")

    def height(f):
        try:
            return int(f.get("height") or 0)
        except (TypeError, ValueError):
            return 0

    video_only = [f for f in formats if is_video(f) and not is_audio(f)]
    combined = [f for f in formats if is_video(f) and is_audio(f)]
    cands = []
    for pool, max_h in ((video_only, 360), (video_only, 480),
                        (video_only, None)):
        sel = sorted([f for f in pool if max_h is None or height(f) <= max_h],
                     key=height, reverse=True)
        for f in sel:
            fid = str(f["format_id"])
            if fid not in cands:
                cands.append(fid)
    for f in sorted(combined, key=height, reverse=True):
        fid = str(f["format_id"])
        if fid not in cands:
            cands.append(fid)
    return cands


def ytdlp_impersonate_args():
    """--impersonate chrome（curl_cffi 已裝時才回傳，否則回 []，行為不變）。

    2026-12-19 GitHub runner 下載被 YouTube 403 擋，補 impersonation（TLS 指紋
    偽裝成 Chrome）＋ PO Token 供應器＋ Deno。curl_cffi 未安裝時不加此旗標，
    避免 yt-dlp 因無可用 impersonate 目標而直接失敗。
    """
    try:
        import importlib.util
        if importlib.util.find_spec("curl_cffi") is not None:
            return ["--impersonate", "chrome"]
    except Exception:
        pass
    return []


def _dump_json_with_retry(ytdlp, url, timeout=180, log=None):
    """--dump-json 格式探測（本身遇 403/429/503 時退避重試，最多 3 次）。
    回傳 parsed dump；皆失敗時 raise RuntimeError。"""
    last_err = ""
    for n in range(1, 4):
        r = subprocess.run([ytdlp, "--force-ipv4"] + ytdlp_impersonate_args()
                           + ["--dump-json", "--no-playlist", url],
                           capture_output=True, text=True, timeout=timeout)
        if r.returncode == 0:
            try:
                return json.loads(r.stdout)
            except json.JSONDecodeError as e:
                last_err = f"回應非 JSON：{e}"
        else:
            last_err = (r.stderr or "")[-500:]
        retryable = any(m in last_err for m in DOWNLOAD_RETRYABLE_MARKERS)
        if log:
            tail = last_err.strip().splitlines()[-1][:160] if last_err.strip() else ""
            log(f"格式探測第 {n} 次失敗：{tail}")
        if not retryable or n == 3:
            break
        time.sleep((30, 60)[n - 1])
    raise RuntimeError(f"格式探測失敗（3 次嘗試）：{last_err[-500:]}")


def download_video(ytdlp, url, out_path, log=None, max_attempts=5,
                   delays=DOWNLOAD_RETRY_DELAYS,
                   min_bytes=DOWNLOAD_MIN_BYTES, download_timeout=7200,
                   test_slice=None,
                   concurrent_fragments=DOWNLOAD_CONCURRENT_FRAGMENTS,
                   checkpoint_dir=None, checkpoint_stage=None,
                   checkpoint_video_id=None):
    """下載影片（S4 G2）：先探測格式，再依偏好順序嘗試，每次失敗遇可重試
    錯誤（403/429/503）時退避重試（間隔遞增，總等待 < 10 分鐘）。
    test_slice=(start_s, dur_s) 時只下載該切片（供下載探測回歸測試，
    不下載全片）。回傳 {"format", "bytes", "attempts", "candidates"}。
    失敗時 raise RuntimeError，訊息含已嘗試格式與最後錯誤，不靜默跳過。
    斷點續傳 A：--concurrent-fragments 併發下載（2026-12-24 實測快約 1.7 倍）；
    yt-dlp 預設即續傳（.part＋.part-Frag*＋.ytdl 整組保留時，已完成片段
    不重抓）。checkpoint_dir 指定時，下載前記 partial、成功後記 done
    （out_path 須位於 checkpoint 目錄內，續傳檔才會被同步程序帶走）。"""
    out_path = Path(out_path)
    dump = None
    try:
        dump = _dump_json_with_retry(ytdlp, url, log=log)
        candidates = choose_video_format_candidates(dump)
        if log:
            log(f"格式探測：{len(dump.get('formats') or [])} 種格式，"
                f"候選順序 {candidates[:6]}")
    except RuntimeError as e:
        if log:
            log(f"格式探測失敗，改用通用選擇器：{e}")
        candidates = ["bv[height<=360]", "bv[height<=480]", "bv", "best"]
    if not candidates:
        candidates = ["bv[height<=360]", "bv[height<=480]", "bv", "best"]
    if checkpoint_dir and checkpoint_stage and checkpoint_video_id:
        _ckpt = Path(checkpoint_dir)
        total = None
        try:
            for f in (dump or {}).get("formats") or []:
                if str(f.get("format_id")) == str(candidates[0]):
                    total = f.get("filesize") or f.get("filesize_approx")
                    break
        except (TypeError, ValueError, AttributeError):
            total = None
        extra_info = {"format": str(candidates[0])}
        if total:
            extra_info["bytes_total"] = int(total)
        record_checkpoint_stage(_ckpt, checkpoint_video_id,
                                checkpoint_stage, [], status="partial",
                                extra=extra_info)
    attempts = []
    tried = []
    last_err = ""
    extra = []
    if test_slice is not None:
        start_s, dur_s = test_slice
        end_s = start_s + dur_s
        sec = (f"*{start_s // 3600:02d}:{(start_s % 3600) // 60:02d}:"
               f"{start_s % 60:02d}-{end_s // 3600:02d}:{(end_s % 3600) // 60:02d}:"
               f"{end_s % 60:02d}")
        extra = ["--download-sections", sec]
    for n in range(1, max_attempts + 1):
        fmt = candidates[(n - 1) % len(candidates)]
        tried.append(fmt)
        r = subprocess.run([ytdlp, "--force-ipv4"] + ytdlp_impersonate_args()
                           + ["--concurrent-fragments", str(concurrent_fragments),
                            "-f", fmt, "-o",
                            str(out_path), url] + extra,
                           capture_output=True, text=True,
                           timeout=download_timeout)
        ok = (r.returncode == 0 and out_path.exists()
              and out_path.stat().st_size >= min_bytes)
        err = (r.stderr or "") + (r.stdout or "")
        tail = err.strip().splitlines()[-1][:160] if err.strip() else ""
        attempts.append({"n": n, "format": fmt, "rc": r.returncode,
                         "bytes": out_path.stat().st_size if out_path.exists() else 0,
                         "note": tail})
        if log:
            log(f"影片下載第 {n} 次嘗試（格式 {fmt}）："
                f"{'成功' if ok else '失敗 rc=' + str(r.returncode)} {tail}")
        if ok:
            if checkpoint_dir and checkpoint_stage and checkpoint_video_id:
                record_checkpoint_stage(
                    Path(checkpoint_dir), checkpoint_video_id,
                    checkpoint_stage,
                    [{"src": out_path, "name": out_path.name}],
                    status="done", extra={"format": fmt})
            return {"format": fmt, "bytes": out_path.stat().st_size,
                    "attempts": attempts, "candidates": candidates}
        last_err = err
        retryable = any(m in err for m in DOWNLOAD_RETRYABLE_MARKERS)
        if not retryable or n == max_attempts:
            break
        delay = delays[n - 1] if n - 1 < len(delays) else delays[-1]
        if log:
            log(f"可重試錯誤，等待 {delay}s 後重試（{n}/{max_attempts}）…")
        time.sleep(delay)
    raise RuntimeError(
        f"影片下載失敗（{max_attempts} 次嘗試，格式 {tried}）："
        f"{last_err[-500:]}")


if __name__ == "__main__":
    # 斷點續傳小工具（供 bin/sync_checkpoints.sh 驗證用；不影響 import）。
    # 用法：python3 pipeline_lib.py verify-checkpoint <checkpoint_dir>
    # 驗證通過（無 done 階段損毀或缺檔）印出 JSON 並 exit 0，否則 exit 1。
    import sys
    if len(sys.argv) == 3 and sys.argv[1] == "verify-checkpoint":
        _res = verify_checkpoint(sys.argv[2])
        print(json.dumps(_res, ensure_ascii=False, indent=2))
        raise SystemExit(0 if _res["ok"] else 1)
    print("用法：pipeline_lib.py verify-checkpoint <checkpoint_dir>",
          file=sys.stderr)
    raise SystemExit(2)
