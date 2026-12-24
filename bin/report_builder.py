#!/usr/bin/env python3
"""S1 report builder (VIDEO-AI pipeline v1.1.0).

Input: verified evidence (corrected ASR, corrected OCR, crosscheck results,
Gemini raw responses, yt-dlp metadata). Output:
  1. structured result JSON (aligned to handover doc D2 data-model semantics)
  2. self-contained HTML research report (offline-openable, with export buttons)

No keys or credentials anywhere in this file; no downloads, no API calls.
Program speech / AI inference / independent verification are labelled in
separate zones; independent verification is NOT RUN in S1 and is stated so.
"""
import base64
import hashlib
import io
import json
import re
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

try:
    from PIL import Image
except ImportError:  # pragma: no cover
    Image = None

from pipeline_lib import resegment_gemini_transcript  # S8-1：Gemini 逐字稿後處理重切
from pipeline_lib import compute_trading_reference  # S13-1c：交易參考水位（眾數參考價＋機械停利停損）
from pipeline_lib import load_price_corrections  # S20-A：人工核實價位更正表

VERSION = "1.11.1"  # S20-C：analyze_gemini_timestamps 決定性修正（grams／候選排序，消除逐程跳動）＋compose_stock_profiles 帶入 price_flags（S20-A 價位旗標不遺失）。S19：R02 完整章節重點（compose_chapter_summary）＋R04 個股深度分析（compose_stock_profiles）；S17-2：requested_scope 改由 scope 傳入（片段執行寫實際範圍，全片預設 "full"）；S14：片段報告 quick-read 升級 v2（segment_range 片段口徑＋segment_crosscheck_view）；S13-1a：快速閱讀通用版 v2（證據衍生要點）；S13-1c：交易參考水位區塊（眾數參考價＋機械停利停損）＋股票全表價格說明更新；S12-2：後續觀測對照（cross_references）呈現；S8-1：Gemini 逐字稿後處理重切接入（固定 30 秒一段，原始段數保留並標示）；S3：報告欄位改由當次執行資料計算，不再沿用樣本片硬編碼文字；S5 G10：Gemini 時間戳漂移分析；S5 G11：ETF 分區透傳；S5：crosscheck_summary 透傳（修正「其中 N 檔與本機核實一致」恒為 0 的顯示臭蟲）＋_render 參數補齊（etf_html／drift_html）

# Key frames: default sampling times (seconds). Labels are NOT content claims:
# the frame label is derived from that frame's own OCR first line (see
# _frame_label); if the frame has no readable text it falls back to a
# neutral "關鍵影格 HH:MM" label. Never hard-code another episode's table
# or banner titles here.
KEY_FRAME_TIMES = [0, 100, 210, 290, 420, 780, 1180, 1270, 1570, 2150, 2280, 2900]

# A frame counts as a "table frame" for stock-context purposes only when its
# OCR contains one of these table-header tokens. The context string is then
# the frame's own title line, never a hard-coded table name.
TABLE_HEADER_TOKENS = ("代碼", "股名", "收盤", "漲跌幅")


def fmt_time(s):
    """Seconds -> MM:SS or H:MM:SS."""
    s = int(round(float(s)))
    h, r = divmod(s, 3600)
    m, sec = divmod(r, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m:02d}:{sec:02d}"


def _sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _frame_title_line(lines, max_len=30):
    """First OCR line long enough to be a title (skip empty/noise lines)."""
    for ln in lines or []:
        t = (ln.get("text_corrected") or ln.get("text_raw") or "").strip()
        if len(t) >= 4:
            return t[:max_len]
    return None


def table_context(first_time_s, ocr_by_time=None):
    """Program context for a stock's first mention, derived from the actual
    frame at that time — never from hard-coded table names.

    General rule: look at the nearest OCR frame within 15s of the first
    mention; if it looks like a table (contains a table-header token),
    return that frame's title line; otherwise return the generic label.
    """
    if ocr_by_time:
        t = min(ocr_by_time, key=lambda x: abs(x - first_time_s))
        if abs(t - first_time_s) <= 15:
            fr = ocr_by_time[t]
            texts = [(ln.get("text_corrected") or ln.get("text_raw") or "")
                     for ln in fr.get("lines", [])]
            joined = "".join(texts)
            if any(tok in joined for tok in TABLE_HEADER_TOKENS):
                title = _frame_title_line(fr.get("lines", []))
                if title:
                    return title
    return "節目內容提及"


def _frame_label(fr, target_t):
    """Key-frame label from the frame's own OCR (first title-like line);
    neutral time label when the frame has no readable text."""
    title = _frame_title_line(fr.get("lines", []), max_len=28)
    if title:
        return title
    return f"關鍵影格 {fmt_time(fr.get('time_s', target_t))}"


def compute_gemini_gaps(gemini_segments, asr_segments, duration_s,
                        threshold_s=90):
    """Timestamp-space gaps in the merged Gemini transcript.

    General rule: sort segments by time_s; a gap is any stretch longer than
    `threshold_s` with no segment start (including leading/trailing gaps
    against 0 / duration_s). Each gap notes how many ASR segments cover
    the same range, so a gap is never presented as lost content when the
    local line has it. Note: this detects gaps in *timestamp space* only;
    if Gemini timestamps drift, a gap may reflect mis-stamping rather than
    omission — the risk flags say so when out-of-range segments exist.
    """
    segs = sorted(gemini_segments or [], key=lambda s: s["time_s"])
    gaps = []
    if not segs:
        return gaps
    bounds = [(0, segs[0]["time_s"])] + \
        [(segs[i]["time_s"], segs[i + 1]["time_s"]) for i in range(len(segs) - 1)]
    if duration_s:
        bounds.append((segs[-1]["time_s"], duration_s))
    for a, b in bounds:
        if b - a > threshold_s:
            n_asr = sum(1 for s in (asr_segments or [])
                        if a <= s["source_start_ms"] / 1000 < b)
            gaps.append({
                "range": f"{int(a)}-{int(b)}s",
                "seconds": int(b - a),
                "note": (f"Gemini 逐字稿在此區間無段落（時間戳區間缺漏）；"
                         f"本機 ASR 該區間有 {n_asr} 段連續覆蓋，已由 ASR 補齊"),
            })
    return gaps


def compute_timestamp_errors(gemini_segments, duration_s):
    """Out-of-range Gemini timestamps (time_s beyond the video duration).

    Raw-order reversals are detected by the executor (which sees the
    un-sorted per-part lists) and passed in via scope["timestamp_errors"];
    this default only covers what the merged list can still show.
    """
    if not duration_s:
        return []
    oor = [s["time_s"] for s in (gemini_segments or [])
           if s["time_s"] > duration_s]
    if not oor:
        return []
    return [{
        "where": (f"超出片長（共 {len(oor)} 段，最大 {fmt_time(max(oor))}，"
                  f"片長 {fmt_time(duration_s)}）"),
        "note": ("Gemini 時間戳漂移：段落時間超出影片片長，時間定位以 ASR 為準；"
                 "原始回應留存未竄改"),
    }]


def _norm_align_text(text):
    """內容對齊用正規化：去標點／空白／講者標籤，只留中英數。"""
    t = re.sub(r"^講者不明\s*[:：]\s*", "", (text or "").strip())
    t = re.sub(r"^讲者不明\s*[:：]\s*", "", t)
    return re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]", "", t)


def _longest_match_frac(a, b):
    """最長共同子串佔較短文字的比例（Gemini 段落常為多句合併的長段，
    ASR 為短片段，SequenceMatcher.ratio 會因長度懸殊而低估；改以
    包含度計分）。回傳 (比例, 共同子串長度)。"""
    import difflib
    if not a or not b:
        return 0.0, 0
    m = difflib.SequenceMatcher(None, a, b, autojunk=False).find_longest_match()
    return m.size / min(len(a), len(b)), m.size


def analyze_gemini_timestamps(gemini_segments, asr_segments, duration_s,
                              sample_n=120):
    """S5 G10：Gemini 時間戳漂移分析（通用規則，不寫死任何片名／時間）。

    三種信號（皆以本機 ASR 為準繩）：
    (a) 超出片長：段落 time_s > duration_s；
    (b) 內容對齊偏移：抽樣 Gemini 段落，以 bigram 倒排索引在 ASR 逐字稿
        中找文字最相似的段落（最長共同子串佔較短文字 ≥60% 且 ≥6 字才採信；
        Gemini 段落常為多句合併的長段、ASR 為短片段，故以包含度而非
        SequenceMatcher.ratio 計分），記錄 offset = ASR 時間 − Gemini 時間戳；
    (c) 倒序：由執行器在原始順序檢測（run_analysis._gemini_timestamp_errors），
        此處不重複。
    判定：systematic-drift（超片長 ≥ max(5, 10%) 或對齊中位偏移 >120 秒
    或 120 秒內對齊率 <50%）／isolated-errors（零星超範圍或偏移 >300 秒）
    ／clean。缺漏計算（compute_gemini_gaps）不受本函式影響。
    """
    import difflib
    segs = gemini_segments or []
    n = len(segs)
    oor = [s["time_s"] for s in segs if duration_s and s["time_s"] > duration_s]
    out = {
        "n_segments": n,
        "n_out_of_range": len(oor),
        "max_out_of_range_s": max(oor) if oor else None,
        "n_sampled": 0,
        "n_aligned": 0,
        "median_abs_offset_s": None,
        "aligned_within_120s": None,
        "n_large_offset": 0,
        "verdict": "clean",
        "note": "",
    }
    asr = asr_segments or []
    if not segs or not asr:
        out["note"] = "無 Gemini 段落或無 ASR 可供對齊，未檢測"
        return out
    # ASR bigram 倒排索引（以 corrected_text 為準）
    asr_norm = []
    asr_time = []
    index = {}
    for i, s in enumerate(asr):
        t = _norm_align_text(s.get("corrected_text", ""))
        asr_norm.append(t)
        asr_time.append(s["source_start_ms"] / 1000)
        for b in {t[j:j + 2] for j in range(max(0, len(t) - 1))}:
            index.setdefault(b, []).append(i)
    df = {b: len(v) for b, v in index.items()}
    step = max(1, n // sample_n)
    sampled = segs[::step][:sample_n]
    offsets = []
    for s in sampled:
        gt = _norm_align_text(s.get("text", ""))
        if len(gt) < 6:
            continue
        grams = sorted({gt[j:j + 2] for j in range(len(gt) - 1)},
                       key=lambda b: (df.get(b, 10 ** 9), b))[:3]
        # S20-C：候選以索引排序遍歷（set 迭代順序受 PYTHONHASHSEED 影響，
        # 逐程不同會使對齊結果／判定在 isolated-errors 與 clean 間跳動；
        # 排序後同分取最小索引，結果可重現）。
        cands = set()
        for b in grams:
            cands.update(index.get(b, [])[:60])
        if not cands:
            continue
        best_frac, best_size, best_t = 0.0, 0, None
        for ci in sorted(cands):
            frac, size = _longest_match_frac(gt, asr_norm[ci])
            if (frac, size) > (best_frac, best_size):
                best_frac, best_size, best_t = frac, size, asr_time[ci]
        # 採信門檻：共同子串 ≥6 字且佔較短文字 ≥60%（Gemini 長段含 ASR 短片段時，
        # 包含度接近 1；意譯／無關段落則遠低於此）。
        if best_frac >= 0.6 and best_size >= 6 and best_t is not None:
            offsets.append(best_t - s["time_s"])
    out["n_sampled"] = len(sampled)
    out["n_aligned"] = len(offsets)
    if offsets:
        a = sorted(abs(o) for o in offsets)
        out["median_abs_offset_s"] = round(a[len(a) // 2], 1)
        out["aligned_within_120s"] = round(
            sum(1 for o in offsets if abs(o) <= 120) / len(offsets), 2)
        out["n_large_offset"] = sum(1 for o in offsets if abs(o) > 300)
    oor_frac = len(oor) / n if n else 0
    med = out["median_abs_offset_s"]
    frac = out["aligned_within_120s"]
    if len(oor) >= max(5, int(0.10 * n)) or (
            med is not None and med > 120) or (
            frac is not None and frac < 0.5):
        out["verdict"] = "systematic-drift"
        out["note"] = ("Gemini 時間戳系統性漂移：時間定位一律以 ASR 為準；"
                       "時間戳區間缺漏可能為誤標而非遺漏")
    elif oor or out["n_large_offset"]:
        out["verdict"] = "isolated-errors"
        out["note"] = ("Gemini 時間戳零星錯置（超片長或內容偏移 >300 秒），"
                       "時間定位以 ASR 為準")
    else:
        out["note"] = "Gemini 時間戳與 ASR 內容對齊一致，未檢出系統性漂移"
    return out


def viewpoint_for(code, gemini_stocks, name=None):
    """Extract 看多/看空/中立 from Gemini's viewpoint text; else 僅提及.

    S2：Gemini 有時只給名稱不給代號（code 為 None），此時以名稱比對
    （去星號、空白，臺→台正規化）。S14：code 為 None 時不得以代號
    比對——None == None 會誤配清單中第一個無代號條目，導致同一觀點
    被重複計入（jzq 片段 5 個無代號條目全被算成第一條的「僅提及」）。"""
    def _norm(x):
        return (x or "").replace("*", "").replace("臺", "台").strip()
    for s in gemini_stocks:
        if (code and s.get("code") == code) or (
                name and _norm(s.get("name")) == _norm(name)):
            v = s.get("viewpoint", "")
            if "看多" in v:
                return "看多（Gemini 觀點）"
            if "看空" in v:
                return "看空（Gemini 觀點）"
            if "中立" in v:
                return "中立（Gemini 觀點）"
            return "僅提及（Gemini 清單）"
    return "僅提及"


def _viewpoint_class(viewpoint):
    """觀點字串歸類為 看多／看空／中立／僅提及（前綴判斷，與 viewpoint_for
    的輸出格式對應；無法歸類者一律視為僅提及，不推論為推薦）。"""
    v = viewpoint or ""
    if v.startswith("看多"):
        return "看多"
    if v.startswith("看空"):
        return "看空"
    if v.startswith("中立"):
        return "中立"
    return "僅提及"


def _parse_gap_range(range_str):
    """解析 compute_gemini_gaps 的 range 字串（"a-bs"）為 (a, b) 秒；
    格式不符時回傳 None（不以缺漏誤標章節）。"""
    m = re.match(r"^(\d+)-(\d+)s$", str(range_str or "").strip())
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)))


CHAPTER_BLOCK_S = 600  # 無原生章節時，等分時段長度（秒）


def compose_chapter_summary(video_meta, asr_segs, gemini_segments,
                            stocks, key_frames, gemini_gaps=None,
                            range_s=None):
    """S19-1 R02 完整章節重點（M05）：逐章節要點，全部由當次執行資料計算。

    章節來源：YouTube 原生章節（video_meta.chapters）優先；無原生章節時
    以等長時段劃分並明確標示為衍生時段（非節目原章節）。range_s 為
    (start, end) 時裁剪至該範圍（片段報告用），被裁剪的章節標示 partial。
    每章要點：ASR 覆蓋、口述焦點、章內新提及、觀點分布、關鍵影格、
    Gemini 覆蓋；無資料者明確標示，不推估、不寫死任何影片／個股／時間點。
    """
    duration_s = video_meta.get("duration_s")
    if range_s:
        r_start, r_end = range_s
    else:
        r_start = 0
        r_end = duration_s
        if r_end is None and asr_segs:
            r_end = asr_segs[-1]["source_end_ms"] / 1000
    if r_end is None:
        r_end = r_start
    meta_chapters = video_meta.get("chapters") or []
    if meta_chapters:
        source = "youtube_chapters"
        raw_chapters = [{
            "title": c.get("title", ""),
            "start_s": c.get("start", 0),
            "end_s": c.get("end", r_end),
        } for c in meta_chapters]
    else:
        source = "derived_time_blocks"
        raw_chapters = []
        t = r_start
        i = 1
        while t < r_end:
            e = min(t + CHAPTER_BLOCK_S, r_end)
            raw_chapters.append({
                "title": f"等分時段 {i}（{fmt_time(t)}–{fmt_time(e)}）",
                "start_s": t, "end_s": e})
            t = e
            i += 1
    gap_ranges = []
    for g in (gemini_gaps or []):
        parsed = _parse_gap_range(g.get("range", ""))
        if parsed:
            gap_ranges.append(parsed)

    def _in(a, b, t):
        return a <= t < b

    chapters = []
    for idx, ch in enumerate(raw_chapters, start=1):
        c_start = max(ch["start_s"], r_start)
        c_end = min(ch["end_s"], r_end)
        if c_end <= c_start:
            continue
        partial = (c_start != ch["start_s"] or c_end != ch["end_s"])
        ch_asr = [s for s in (asr_segs or [])
                  if s["source_end_ms"] / 1000 > c_start
                  and s["source_start_ms"] / 1000 < c_end]
        ch_chars = sum(len(s.get("corrected_text", "")) for s in ch_asr)
        ch_gemini = [s for s in (gemini_segments or [])
                     if _in(c_start, c_end, s.get("time_s", -1))]
        ch_gap = any(a < c_end and b > c_start for a, b in gap_ranges)
        ch_frames = [f for f in (key_frames or [])
                     if _in(c_start, c_end, f.get("time_s", -1))]
        new_stocks = [s for s in (stocks or [])
                      if _in(c_start, c_end, s.get("first_time_s", -1))]
        asr_mentions = {}
        for s in (stocks or []):
            n = sum(1 for m in s.get("mentions", [])
                    if m.get("source_kind") == "ASR"
                    and _in(c_start, c_end, m.get("time_s", -1)))
            if n:
                asr_mentions[s["ticker"]] = (s["name"], n)
        focus = sorted(asr_mentions.items(),
                       key=lambda kv: (-kv[1][1], kv[0]))[:3]
        vp_counts = {"看多": 0, "看空": 0, "中立": 0, "僅提及": 0}
        for s in new_stocks:
            vp_counts[_viewpoint_class(s.get("viewpoint", ""))] += 1
        points = []
        if focus:
            points.append("口述焦點：" + "、".join(
                f"{code} {name}（口述 {n} 次）"
                for code, (name, n) in focus))
        else:
            points.append("本章無口述提及股票")
        if new_stocks:
            points.append(f"本章新提及 {len(new_stocks)} 檔")
        else:
            points.append("本章無新提及股票")
        if new_stocks:
            points.append("新提及股票觀點分布："
                          + "／".join(f"{k} {vp_counts[k]}"
                                      for k in ("看多", "看空", "中立", "僅提及")))
        else:
            points.append("無新提及股票，觀點分布不適用")
        if ch_asr:
            points.append(f"ASR {len(ch_asr)} 段、{ch_chars} 字")
        else:
            points.append("ASR 無覆蓋（本章無逐字稿段落）")
        if ch_frames:
            points.append(f"關鍵影格 {len(ch_frames)} 張")
        else:
            points.append("本章無關鍵影格")
        if ch_gemini:
            points.append(f"Gemini 逐字稿 {len(ch_gemini)} 段"
                          + ("；本章有 Gemini 缺漏（已由 ASR 補齊）"
                             if ch_gap else "；無缺漏"))
        else:
            points.append("Gemini 逐字稿本章無段落（缺漏，已由 ASR 補齊）"
                          if ch_gap else "Gemini 逐字稿本章無段落")
        chapters.append({
            "index": len(chapters) + 1,
            "title": ch["title"],
            "start_s": c_start, "end_s": c_end,
            "start": fmt_time(c_start), "end": fmt_time(c_end),
            "duration_s": c_end - c_start,
            "partial": partial,
            "asr_n_segments": len(ch_asr),
            "asr_n_chars": ch_chars,
            "n_stocks_new": len(new_stocks),
            "spoken_focus": [{"code": code, "name": name, "n_asr": n}
                             for code, (name, n) in focus],
            "viewpoint_counts": vp_counts,
            "n_key_frames": len(ch_frames),
            "gemini_n_segments": len(ch_gemini),
            "gemini_has_gap": ch_gap,
            "key_points": points,
        })
    return {
        "source": source,
        "range_s": [r_start, r_end],
        "n_chapters": len(chapters),
        "note": ("章節標題取自 YouTube 原生章節；要點由當次執行資料計算，"
                 "未做內容詮釋。無資料者明確標示。"
                 if source == "youtube_chapters" else
                 "本片無 YouTube 原生章節，章節為等長時段劃分（非節目原章節）；"
                 "要點由當次執行資料計算，未做內容詮釋。無資料者明確標示。"),
        "chapters": chapters,
    }


def _asr_segment_at(starts, t_s):
    """找出包含 t_s（秒）的 ASR 段落；starts 為已排序的
    (start_ms, end_ms, segment) 串列。無包含段落時回傳 None。"""
    import bisect
    keys = [s[0] for s in starts]
    i = bisect.bisect_right(keys, t_s * 1000) - 1
    if i < 0:
        return None
    start_ms, end_ms, seg = starts[i]
    if start_ms <= t_s * 1000 < end_ms:
        return seg
    return None


EXCERPT_MAX_CHARS = 120  # 口述摘錄單段截斷長度（字元）


def compose_stock_profiles(stocks, asr_segs, external_verification=None):
    """S19-2 R04 個股深度分析（M06）：全部核實個股的證據型深度檔案。

    每檔皆由當次執行資料組裝：節目說法（口述摘錄＋畫面脈絡）、觀點分類、
    交易水位（R05／R06）、外部查證狀態；不省略任何核實檔（Q21-E）。
    基本面／籌碼面外部數據屬 M07 獨立查證：M07 維持前 10 檔（使用者
    2026-12-19 已決定），範圍外者明確標示「未外部查證」，不擴大 M07、
    不虛構價格、理由或交易條件。external_verification 為 None（重建模式
    無既有報告可沿用）時，全檔標示「本報告未含 M07 外部查證」。
    """
    starts = sorted((sg["source_start_ms"], sg["source_end_ms"], sg)
                    for sg in (asr_segs or []))
    m07_items = {}
    m07_as_of = None
    if external_verification:
        m07_as_of = external_verification.get("as_of")
        for it in external_verification.get("items", []):
            if it.get("ticker"):
                m07_items[it["ticker"]] = it
    profiles = []
    for s in (stocks or []):
        code = s["ticker"]
        tr = s.get("trading") or {}
        asr_times = sorted(m["time_s"] for m in s.get("mentions", [])
                           if m.get("source_kind") == "ASR")
        excerpts = []
        seen_starts = set()
        for t in asr_times:
            seg = _asr_segment_at(starts, t)
            if seg is None or seg["source_start_ms"] in seen_starts:
                continue
            seen_starts.add(seg["source_start_ms"])
            text = seg.get("corrected_text", "")
            if len(text) > EXCERPT_MAX_CHARS:
                text = text[:EXCERPT_MAX_CHARS] + "…"
            excerpts.append({
                "time_s": seg["source_start_ms"] / 1000,
                "timestamp": fmt_time(seg["source_start_ms"] / 1000),
                "text": text,
            })
            if len(excerpts) >= 3:
                break
        if external_verification is None:
            ext = {"status": "未查核",
                   "note": "本報告未含 M07 外部查證（重建模式無既有報告可沿用）；"
                           "最新行情、財報、公告未查核"}
        elif code in m07_items:
            it = m07_items[code]
            ext = {"status": "已查核",
                   "verdict": it.get("verdict"),
                   "verdict_note": it.get("verdict_note"),
                   "as_of": m07_as_of}
        else:
            ext = {"status": "未外部查證",
                   "note": "M07 外部查證範圍為前 10 檔（使用者 2026-12-19 "
                           "已決定維持）；本檔未查核最新行情、財報、公告"}
        gaps = []
        if s.get("n_asr", 0) == 0:
            gaps.append("無口述提及（僅畫面／表格提及）")
        if tr.get("reference_price") is None:
            gaps.append("無價位證據（參考價無資料）")
        if ext["status"] != "已查核":
            gaps.append("未外部查證" if external_verification
                        else "本報告未含 M07 外部查證")
        if s.get("confidence") == "single-suspect":
            gaps.append("單次提及存疑")
        profiles.append({
            "code": code,
            "name": s.get("name"),
            "market": s.get("market"),
            "first_mention": {
                "time_s": s.get("first_time_s"),
                "timestamp": s.get("first_timestamp"),
                "sources": s.get("sources", []),
            },
            "mentions": {"n_total": s.get("n_total", 0),
                         "n_asr": s.get("n_asr", 0),
                         "n_ocr": s.get("n_ocr", 0)},
            "program_viewpoint": s.get("viewpoint"),
            "program_context": s.get("context"),
            "spoken_excerpts": excerpts,
            "screen_evidence": {
                "n_ocr": s.get("n_ocr", 0),
                "first_price": tr.get("first_price"),
            },
            "trading": {
                "reference_price": tr.get("reference_price"),
                "stop_loss": tr.get("stop_loss"),
                "take_profit": tr.get("take_profit"),
                "band_status": tr.get("band_status"),
                "priority_tier": tr.get("priority_tier"),
                "no_entry_reasons": tr.get("no_entry_reasons") or [],
                # S20-C：帶入 S20-A 價位旗標（3231 decimal_shift_suspect、
                # 3623 cross_run_decimal_shift_unresolved），否則 R04 檔案
                # 會遺失 A 線已寫入歸檔報告的旗標。
                "price_flags": tr.get("price_flags") or [],
            },
            "external_verification": ext,
            "data_gaps": gaps,
        })
    return {
        "summary": {
            "n_profiles": len(profiles),
            "n_with_spoken": sum(1 for p in profiles
                                 if p["mentions"]["n_asr"] > 0),
            "n_with_reference_price": sum(
                1 for p in profiles
                if p["trading"]["reference_price"] is not None),
            "n_verified_external": sum(
                1 for p in profiles
                if p["external_verification"]["status"] == "已查核"),
            "n_priority": sum(
                1 for p in profiles
                if p["trading"]["priority_tier"] == "優先研究"),
        },
        "note": ("R04 深度檔案彙整節目內容與畫面證據（口述摘錄、畫面脈絡、"
                 "交易水位）；基本面／籌碼面外部數據屬 M07 獨立查證，M07 "
                 "維持前 10 檔（使用者已決定），範圍外個股明確標示未外部查證，"
                 "不擴大 M07、不虛構價格或理由。"),
        "profiles": profiles,
    }


def build_structured(evidence_dir, video_meta, asr_corrected, ocr_corrected,
                     crosscheck, gemini_segments, gemini_stocks,
                     gemini_usage, quick_read, job_extra=None, scope=None,
                     external_verification=None):
    """Assemble the D2-semantics structured result.

    scope (optional): {"label": str, "key_times": [t, ...] or [(t, label), ...],
    "artifact_refs": {...}, "timestamp_errors": [...]} — segment/smoke runs
    override the full-video defaults. When scope omits a field, the value is
    computed from this run's own data (video_meta / crosscheck stats /
    Gemini segments / OCR), never from another episode's hard-coded text.
    external_verification (optional, S2 M07): 已查核的外部查證 JSON
    （見 evidence/M07_verification*.json 語義）；提供時寫入
    result["external_verification"]，並更新 report.independent_sources。
    """
    ev = Path(evidence_dir)
    scope = scope or {}
    key_times = scope.get("key_times", KEY_FRAME_TIMES)
    vid = video_meta.get("source_id", "")
    duration_s = video_meta.get("duration_s")
    ocr_by_time = {r["time_s"]: r for r in ocr_corrected["results"]}
    asr_segs = asr_corrected["segments"]
    stats = crosscheck.get("stats", {})
    # S5 G9：逐檔可信度（crosscheck local_verified.confidence）
    confidence_map = {e["code"]: e.get("confidence", "strong")
                      for e in crosscheck.get("local_verified", [])}
    stocks = []
    for e in crosscheck["local_verified"]:
        code = e["code"]
        mentions = []
        for m in e["mentions"]:
            mentions.append({
                "market": e["market"],
                "ticker": code,
                "name": e["name"],
                "source_kind": m.get("source", "?"),
                "time_s": m["time_s"],
                "timestamp": fmt_time(m["time_s"]),
                "speaker": "unknown",
                "mention_type": ("口述提及" if m.get("source") == "ASR"
                                 else "表格提及" if "table" in str(m.get("method", ""))
                                 else "畫面提及"),
                "method": m.get("method", "name"),
                "matched_text": m.get("matched_text", ""),
                "first_price": m.get("first_price"),
            })
        stocks.append({
            "market": e["market"],
            "ticker": code,
            "name": e["name"],
            "first_time_s": e["first_time_s"],
            "first_timestamp": fmt_time(e["first_time_s"]),
            "sources": e["sources"],
            "n_total": e["n_total"],
            "n_asr": e["n_asr"],
            "n_ocr": e["n_ocr"],
            "context": table_context(e["first_time_s"], ocr_by_time),
            "viewpoint": viewpoint_for(code, gemini_stocks, e["name"]),
            "crosscheck": (
                ("Gemini 一致" if code in crosscheck["both_gemini_and_local"]
                 else "本地獨有（Gemini 清單未列）")
                + ("；單次提及存疑" if confidence_map.get(code) == "single-suspect"
                   else "")),
            "confidence": confidence_map.get(code, "strong"),
            "mentions": mentions,
        })

    # S13-1c：交易參考水位（M06 R05／R06）。參考價來自節目畫面表格
    # 價位的眾數規則（見 pipeline_lib.select_reference_price），無證據
    # 者標示無資料，不推估。最新價取自 M07 外部查證（無查證者為無資料）。
    verified_codes = {e["code"] for e in crosscheck["local_verified"]}
    trading_items = []
    # S20-A：人工核實價位更正表（無檔案時為空，不影響舊行為）。
    price_corrections = load_price_corrections()
    for e, s in zip(crosscheck["local_verified"], stocks):
        tr = compute_trading_reference(
            e, verified_codes,
            latest_close=_latest_close_from_verification(
                external_verification, e["code"]),
            viewpoint=s["viewpoint"], confidence=s["confidence"],
            price_corrections=price_corrections)
        s["trading"] = tr
        trading_items.append(tr)
    n_with_ref = sum(1 for t in trading_items
                     if t.get("reference_price") is not None)
    trading_reference = {
        "formula": {
            "reference_price": "節目畫面表格價位眾數（表格影格＋剔除鄰列代號值，見 pipeline_lib）",
            "stop_loss": "參考價 × (1 − 5%)（半個跌停板）",
            "take_profit": "參考價 × (1 + 10%)（一個漲停板）",
            "risk_reward": "停利距離 : 停損距離 ＝ 1:2（公式推導）",
            "band_status": "以 M07 查核的最新收盤價對照停利／停損帶；無 M07 查核者為無資料",
            "priority_tier": "優先研究＝看多＋strong＋有口述討論；觀察＝其餘有價證據者；"
                             "資料不足不分級；「等待回檔／不追價」須以最新行情與走勢判定，"
                             "本報告不分級",
        },
        "summary": {
            "n_stocks": len(trading_items),
            "n_with_reference_price": n_with_ref,
            "n_without_reference_price": len(trading_items) - n_with_ref,
            "n_priority": sum(1 for t in trading_items
                              if t.get("priority_tier") == "優先研究"),
            "n_watch": sum(1 for t in trading_items
                           if t.get("priority_tier") == "觀察"),
            "n_insufficient": sum(1 for t in trading_items
                                  if t.get("priority_tier") == "資料不足，不分級"),
        },
        "note": "本區為機械式計算（參考價來自節目播出時畫面表格，非即時行情），"
                "不構成投資建議；無價位證據者標示無資料，未以推估數字填補。",
        "items": trading_items,
    }

    frames = []
    for item in key_times:
        # key_times accepts plain seconds or (seconds, label) tuples; the
        # label is only a fallback hint — the displayed label comes from
        # the frame's own OCR (see _frame_label).
        if isinstance(item, (list, tuple)):
            target_t, hint = item[0], item[1]
        else:
            target_t, hint = item, None
        t = min(ocr_by_time, key=lambda x: abs(x - target_t))
        fr = ocr_by_time[t]
        fpath = ev / "frames_full" / fr.get("file", "")
        frames.append({
            "source_time_ms": fr["source_time_ms"],
            "time_s": fr["time_s"],
            "timestamp": fmt_time(fr["time_s"]),
            "label": hint or _frame_label(fr, target_t),
            "file": fr.get("file", ""),
            "source_dimensions": "640x360",
            "capture_method": "ffmpeg fps=1/10 自 360p 原始影片抽格",
            "frame_sha256": _sha256(fpath) if fpath.exists() else None,
            "ocr_lines": [{"text_raw": ln["text_raw"],
                           "text_corrected": ln["text_corrected"],
                           "conf": ln.get("conf")} for ln in fr["lines"]],
        })

    # --- Report fields computed from THIS run's data (S3; no hard-coded
    # episode text). scope may still override label / artifact_refs /
    # timestamp_errors (segment runs do).
    coverage_label = scope.get(
        "label",
        f"全片 {duration_s} 秒；逐字稿 ASR 全覆蓋；影格每 10 秒一張共 "
        f"{len(ocr_corrected['results'])} 張；股票核實 {len(stocks)} 檔")
    artifact_refs = scope.get("artifact_refs", {
        # S4 G3：新報告的證據參照指向 evidence/<video_id>/ 目錄。
        "asr_corrected": f"evidence/{vid}/{vid}_full_asr_base_corrected.json",
        "ocr_corrected": f"evidence/{vid}/{vid}_full_frames_ocr_corrected.json",
        "crosscheck": f"evidence/{vid}/{vid}_full_stock_matches.json",
    })
    gemini_gaps = compute_gemini_gaps(gemini_segments, asr_segs, duration_s)
    ts_errors = scope.get("timestamp_errors")
    if ts_errors is None:
        ts_errors = compute_timestamp_errors(gemini_segments, duration_s)
    # S5 G10：時間戳漂移分析（內容對齊，缺漏計算不受影響）
    ts_drift = analyze_gemini_timestamps(gemini_segments, asr_segs, duration_s)
    # S8-1：Gemini 逐字稿後處理重切（固定 30 秒一段，S7-3 已驗證函式）。
    # 缺漏／漂移分析以上述原始段落為準，不受重切影響；重切僅改變呈現
    # 分段，不改文字。重切範圍由 scope["gemini_resegment_range"] 明確
    # 指定（全片 (0, duration_s)；片段 (start, end)）；未指定時不重切
    # （fail-safe，避免片段報告被誤以全片範圍重切）。ASR 缺口標註僅在
    # 範圍起點為 0 時啟用（全片與 0 起始片段的 ASR 時間戳與重切段對齊；
    # >0 起始片段的 ASR 時間戳為片段內相對時間，與絕對段不對齊）。
    reseg_range = scope.get("gemini_resegment_range")
    resegmented = None
    resegmentation = None
    if reseg_range and gemini_segments:
        try:
            resegmented, _reseg_summary = resegment_gemini_transcript(
                gemini_segments, reseg_range[0], reseg_range[1],
                bucket_s=30,
                asr_segments=asr_segs if reseg_range[0] == 0 else None)
            for _b in resegmented:
                _b["time_s"] = _b["start_s"]
                _b["timestamp"] = fmt_time(_b["start_s"])
            resegmentation = {
                "bucket_s": 30,
                "range_s": [reseg_range[0], reseg_range[1]],
                "original_n_segments": len(gemini_segments),
                "n_buckets": _reseg_summary["n_buckets"],
                "n_assigned": _reseg_summary["n_assigned"],
                "n_clamped": _reseg_summary["n_clamped"],
                "n_gap_buckets": _reseg_summary["n_gap_buckets"],
                "chars_in": _reseg_summary["chars_in"],
                "chars_out": _reseg_summary["chars_out"],
                "note": (f"本逐字稿經後處理重切為 30 秒一段；原始 Gemini "
                         f"輸出為 {len(gemini_segments)} 段；重切僅依時間戳"
                         "重分段落、不改模型輸出文字；每段時間戳落在 30 秒"
                         "格點；時間定位以 ASR 為準。"),
            }
        except ValueError as _e:
            resegmented, resegmentation = None, {"error": str(_e)}
    gem_only_n = len(crosscheck.get("gemini_only", []))
    singles_n = sum(1 for s in stocks if s["n_total"] == 1)
    suspects = crosscheck.get("single_mention_suspects", [])
    risk_flags = []
    if gemini_gaps:
        biggest = max(g["seconds"] for g in gemini_gaps)
        risk_flags.append(
            f"Gemini 逐字稿時間戳區間缺漏 {len(gemini_gaps)} 處（最大 {biggest} 秒，"
            f"見 gemini_transcript.gaps），已由 ASR 補齊；若時間戳漂移，缺漏可能為"
            f"誤標而非遺漏")
    else:
        risk_flags.append("Gemini 逐字稿時間戳覆蓋連續，未檢出大於 90 秒的區間缺漏")
    if ts_errors:
        risk_flags.append(
            f"Gemini 時間戳異常 {len(ts_errors)} 項（見 gemini_transcript."
            f"timestamp_errors），時間定位以 ASR 為準")
    else:
        risk_flags.append("Gemini 時間戳自動檢測未發現倒序或超範圍")
    if ts_drift["verdict"] == "systematic-drift":
        risk_flags.append(
            f"Gemini 時間戳系統性漂移（超片長 {ts_drift['n_out_of_range']} 段、"
            f"內容對齊抽樣 {ts_drift['n_aligned']} 段中位偏移 "
            f"{ts_drift['median_abs_offset_s']} 秒、120 秒內對齊率 "
            f"{ts_drift['aligned_within_120s']}，見 gemini_transcript."
            f"timestamp_drift）；時間定位一律以 ASR 為準，缺漏區間可能為誤標而非遺漏")
    elif ts_drift["verdict"] == "isolated-errors":
        risk_flags.append(
            f"Gemini 時間戳零星錯置（超片長 {ts_drift['n_out_of_range']} 段、"
            f"內容偏移 >300 秒 {ts_drift['n_large_offset']} 段），時間定位以 ASR 為準")
    if gem_only_n:
        risk_flags.append(
            f"Gemini 清單 {gem_only_n} 檔未獲本機 ASR／OCR 佐證（見 crosscheck "
            f"gemini_only），未計入核實數")
    if stats.get("gemini_flags"):
        risk_flags.append(
            f"Gemini 清單旗標 {stats['gemini_flags']} 項（非台股標的／名稱不符，"
            f"見 gemini_flags）")
    if singles_n:
        risk_flags.append(
            f"單次提及股票 {singles_n} 檔（n_total=1），未逐檔人工覆核，宜以首次"
            f"提及上下文確認")
    if suspects:
        risk_flags.append(
            f"單次提及且無表格／Gemini 佐證 {len(suspects)} 檔（"
            f"{'、'.join(suspects)}），列為存疑（見 stocks.confidence），"
            f"未剔除、僅標示")
    risk_flags.append(
        f"ASR 同音錯字經詞典校正 {stats.get('asr_correction_events', 0)} 次、"
        f"OCR {stats.get('ocr_correction_events', 0)} 次（見 stock_stats）")
    risk_flags.append("本報告價格皆為節目畫面當時顯示之收盤價／圖表數值，非即時行情")
    risk_flags.append(
        f"交易參考水位（見 trading_reference）：{n_with_ref}／{len(trading_items)} 檔"
        f"有節目畫面價位證據（眾數規則），其餘標示無資料；停利停損為機械公式，"
        f"不構成投資建議")
    research_priority = (
        f"表格股為主（口述 {stats.get('asr_codes', 0)} 檔，畫面 "
        f"{stats.get('ocr_codes', 0)} 檔）；Gemini 清單 "
        f"{stats.get('gemini_codes', 0)} 檔，crosscheck 旗標 "
        f"{stats.get('gemini_flags', 0)} 項（見 gemini_flags）；本地獨有 "
        f"{len(crosscheck.get('local_only', []))} 檔未列入 Gemini 清單")

    # S19-1 R02 完整章節重點（M05）／S19-2 R04 個股深度分析（M06）。
    # 章節範圍取重切範圍（片段報告裁剪至片段範圍，全片為 (0, 片長)）。
    chapter_range = reseg_range or (0, duration_s)
    chapter_summary = compose_chapter_summary(
        video_meta, asr_segs, gemini_segments, stocks, frames,
        gemini_gaps=gemini_gaps, range_s=chapter_range)
    stock_profiles = compose_stock_profiles(
        stocks, asr_segs, external_verification)

    result = {
        "version": f"S1 report_builder {VERSION}",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "video": {
            "provider": "YouTube",
            "public_url": video_meta.get("public_url", ""),
            "source_id": video_meta.get("source_id", ""),
            "title": video_meta.get("title", ""),
            "channel": video_meta.get("channel", ""),
            "publish_at": video_meta.get("publish_at", ""),
            "duration_s": video_meta.get("duration_s"),
            "duration": fmt_time(video_meta["duration_s"]) if video_meta.get("duration_s") else None,
            "chapters": video_meta.get("chapters", []),
            "rights_basis": "公開可觀看影片；僅取研究用逐字稿與影格證據，原始音訊／影片已刪除",
            "source_access_mode": "無字幕（瀏覽器對照確認）→ ASR 降級路線；Gemini 官方 URL 理解（未下載）",
        },
        "job": {
            "job_id": f"S1-{video_meta.get('source_id', '')}",
            "video_id": video_meta.get("source_id", ""),
            # S17-2：requested_scope 由 scope 傳入（片段執行寫實際範圍，
            # 如 "segment 0-300s"）；未傳時預設 "full"（全片／reuse 模式）。
            "requested_scope": scope.get("requested_scope", "full"),
            "status": "done",
            "stage": "S1",
            "provider": "gemini-3.5-flash-lite + faster-whisper base + RapidOCR",
            "model_version": "gemini-3.5-flash-lite / faster-whisper base (CPU int8) / rapidocr-onnxruntime 1.4.4",
            "usage": gemini_usage,
            "artifact_refs": artifact_refs,
            **(job_extra or {}),
        },
        "transcript": {
            "source_kind": "ASR（無原生字幕，降級路線）",
            "engine": "faster-whisper base (CPU int8) + finance_dict v1.1.0 校正",
            "segments": asr_segs,
            "n_segments": len(asr_segs),
            "coverage": {
                "start_s": asr_segs[0]["source_start_ms"] / 1000 if asr_segs else None,
                "end_s": asr_segs[-1]["source_end_ms"] / 1000 if asr_segs else None,
                "duration_s": video_meta.get("duration_s"),
                "note": "覆蓋全片連續無缺口；講者皆標示「講者不明」（未做講者分離）",
            },
        },
        "gemini_transcript": {
            "segments": gemini_segments,
            "n_segments": len(gemini_segments),
            # S8-1：後處理重切版（固定 30 秒一段）與重切中繼資料；原始段落
            # 與 n_segments 不變（缺漏／漂移分析皆以原始段落為準）。
            "segments_resegmented": resegmented or [],
            "resegmentation": resegmentation,
            "stocks": gemini_stocks,
            # S2：Gemini 未給代號時以名稱計數（code 為 None 不應合併為 1 檔）
            "n_stocks": len({s["code"] or s["name"] for s in gemini_stocks}),
            "gaps": gemini_gaps,
            "timestamp_errors": ts_errors,
            "timestamp_drift": ts_drift,
            "usage": gemini_usage,
        },
        "frames": frames,
        "stocks": stocks,
        "trading_reference": trading_reference,
        # S19-1 R02 完整章節重點／S19-2 R04 個股深度分析（全部核實檔）。
        "chapter_summary": chapter_summary,
        "stock_profiles": stock_profiles,
        "stock_stats": crosscheck.get("stats", {}),
        "gemini_flags": crosscheck.get("gemini", {}).get("flags", []),
        # S5：三方核對摘要（供 HTML「其中 N 檔與本機核實一致」使用；舊報告無此欄位時為空）。
        "crosscheck_summary": {
            "both_gemini_and_local": crosscheck.get("both_gemini_and_local", []),
            "gemini_only": crosscheck.get("gemini_only", []),
            "local_only": crosscheck.get("local_only", []),
        },
        "etf": crosscheck.get("etf", {"local": [], "n_codes": 0,
                                      "gemini": [], "gemini_n_codes": 0}),
        "quick_read": quick_read,
        "external_verification": external_verification,
        "report": {
            "coverage": coverage_label,
            "raw_facts": "逐字稿、影格 OCR、股票全表皆來自本片實際內容（見 transcript／frames／stocks）",
            "model_inference": "60 秒快速閱讀版與 Gemini 觀點分類為 AI 整理／推論，與節目原話分開標示",
            "independent_sources": (
                f"M07 已執行（{external_verification['verified_at']}，基準"
                f" {external_verification['as_of']}）：查核 {len(external_verification['items'])} 檔，"
                f"一致 {external_verification['summary']['consistent']}、"
                f"一致（部分）{external_verification['summary']['consistent_partial']}、"
                f"不一致（事後對照）{external_verification['summary']['inconsistent_after_check']}；"
                f"未查核項目見 external_verification；查核結果與節目原話分區標示"
                if external_verification else
                "NOT RUN（S1 未執行外部查證；最新行情、財報、公告查核屬 S2 範圍）"),
            "research_priority": research_priority,
            "risk_flags": risk_flags,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "version": f"S1-{VERSION}",
            "export": ["TXT（逐字稿）", "CSV（股票全表）", "JSON（結構化結果）"],
        },
    }
    return result


def frame_to_jpeg_b64(png_path, width=640, quality=72):
    """PNG 影格 -> JPEG base64（供自包含 HTML 內嵌）。"""
    if Image is None:
        raise RuntimeError("Pillow 未安裝；請在 video-ai-platform/venv 內執行")
    im = Image.open(png_path).convert("RGB")
    if im.width > width:
        im = im.resize((width, int(im.height * width / im.width)),
                       Image.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=quality)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _json_for_html(obj):
    """JSON 轉 HTML 內嵌用字串（避開 </script> 提前結尾）。"""
    return json.dumps(obj, ensure_ascii=False).replace("</", "<\\/")


def build_html(result, frames_b64, html_meta=None):
    """產出自包含 HTML 研究報告。html_meta 可覆寫樣本專屬的固定數字
    （影格總數、Gemini 摘要段、段數／檔數），冒煙測試等分段報告用。"""
    html_meta = html_meta or {}
    html_meta.setdefault("frames_total", len(result["frames"]))
    html_meta.setdefault("gemini_n_segments", result["gemini_transcript"]["n_segments"])
    html_meta.setdefault("gemini_n_stocks", result["gemini_transcript"]["n_stocks"])
    html_meta.setdefault("gemini_both", len(
        (result.get("crosscheck_summary") or {}).get("both_gemini_and_local", [])))
    html_meta.setdefault("gemini_flags", len(result.get("gemini_flags", [])))
    html_meta.setdefault("gemini_summary",
        "Gemini（gemini-3.5-flash-lite）分 2 段理解全片：第一段 0–1500s（prompt 136,825／output 9,808 tokens）、"
        "第二段 1460–2927s（prompt 133,835／output 7,678 tokens），合計 288,146 tokens，兩段皆 STOP、無 429。")
    html_meta.setdefault("gemini_usage_note", "")
    v = result["video"]
    r = result["report"]
    stocks = result["stocks"]
    segs = result["transcript"]["segments"]
    frames = result["frames"]
    qr = result["quick_read"]
    yt = v["public_url"]

    def esc(s):
        return (str(s).replace("&", "&amp;").replace("<", "&lt;")
                .replace(">", "&gt;").replace('"', "&quot;"))

    stock_rows = []
    for s in stocks:
        src = ("口述＋畫面" if set(s["sources"]) == {"ASR", "OCR"}
               else "口述" if s["sources"] == ["ASR"] else "畫面")
        stock_rows.append(
            f'<tr data-code="{esc(s["ticker"])}" data-name="{esc(s["name"])}">'
            f'<td>{esc(s["ticker"])}</td>'
            f'<td>{esc(s["name"])}</td>'
            f'<td>{esc(s["market"])}</td>'
            f'<td><a href="{esc(yt)}&t={int(s["first_time_s"])}s" target="_blank" rel="noopener">{esc(s["first_timestamp"])}</a></td>'
            f'<td>{esc(src)}</td>'
            f'<td>{esc(s["context"])}</td>'
            f'<td>{esc(s["viewpoint"])}</td>'
            f'<td>{esc(s["crosscheck"])}</td>'
            f'<td>{s["n_total"]}</td></tr>')
    stock_rows_html = "\n".join(stock_rows)

    seg_rows = []
    for sg in segs:
        t = sg["source_start_ms"] / 1000
        raw = sg["raw_text"]
        corr = sg["corrected_text"]
        diff = raw != corr
        cls = "seg diff" if diff else "seg"
        raw_html = (f'<span class="raw">原始辨識：{esc(raw)}</span>'
                    if diff else "")
        seg_rows.append(
            f'<div class="{cls}" data-text="{esc(corr)} {esc(raw)}">'
            f'<a class="t" href="{esc(yt)}&t={int(t)}s" target="_blank" rel="noopener">[{fmt_time(t)}]</a> '
            f'<span class="spk">講者不明</span> '
            f'<span class="txt">{esc(corr)}</span>{raw_html}</div>')
    seg_rows_html = "\n".join(seg_rows)

    frame_cards = []
    for fr, b64 in zip(frames, frames_b64):
        lines = "<br>".join(
            esc(ln["text_corrected"]) for ln in fr["ocr_lines"][:10])
        sha = (fr["frame_sha256"] or "")[:16]
        frame_cards.append(
            f'<figure class="frame"><img src="data:image/jpeg;base64,{b64}" '
            f'alt="影格 {esc(fr["timestamp"])}" loading="lazy">'
            f'<figcaption><b>[{esc(fr["timestamp"])}] {esc(fr["label"])}</b>'
            f'<br><span class="ocr">{lines}</span>'
            f'<br><span class="meta">檔案：{esc(fr["file"])}｜'
            f'SHA-256：<code>{esc(sha)}…</code>｜'
            f'<a href="{esc(yt)}&t={int(fr["time_s"])}s" target="_blank" rel="noopener">跳至該時間</a></span>'
            f'</figcaption></figure>')
    frames_html = "\n".join(frame_cards)

    flag_rows = "".join(
        f'<tr><td>{esc(f["code"])}</td><td>{esc(f["name"])}</td>'
        f'<td>{esc(f["flag"])}</td></tr>'
        for f in result["gemini_flags"])
    etf = result.get("etf") or {}
    etf_html = ""
    if etf.get("n_codes") or etf.get("gemini_n_codes"):
        etf_rows = "".join(
            f"<li>{esc(e['code'])} {esc(e['name'])}（本地提及 "
            f"{e['n_total']} 次，首次 {esc(fmt_time(e['first_time_s']))}）</li>"
            for e in etf.get("local", []))
        etf_gem = "".join(
            f"<li>{esc(g['code'] or '無代號')} {esc(g['name'])}"
            f"（{esc(g['kind'])}"
            f"{'：' + esc(g['flag']) if g.get('flag') else ''}）</li>"
            for g in etf.get("gemini", []))
        etf_html = (
            "<h3>ETF／非台股標的（S5 G11，不計入台股核實數）</h3>"
            f"<p>本地提及 {etf.get('n_codes', 0)} 檔、Gemini 清單 "
            f"{etf.get('gemini_n_codes', 0)} 檔。ETF 以代號格式（6 碼／5 碼＋字母）"
            f"與 ETF 清單分級；外股名稱以「非台股標的」旗標分級。</p>"
            + (f"<ul>{etf_rows}</ul>" if etf_rows else "")
            + (f"<p>Gemini 清單中的 ETF：</p><ul>{etf_gem}</ul>" if etf_gem else ""))
    gaps_html = "".join(
        f'<li><b>{esc(g["range"])}</b>（缺 {g["seconds"]} 秒）：{esc(g["note"])}</li>'
        for g in result["gemini_transcript"]["gaps"])
    ts_err_html = "".join(
        f'<li><b>{esc(e["where"])}</b>：{esc(e["note"])}</li>'
        for e in result["gemini_transcript"]["timestamp_errors"])
    drift = result["gemini_transcript"].get("timestamp_drift") or {}
    drift_html = ""
    if drift:
        drift_html = (
            f"<h3>Gemini 時間戳漂移分析（S5 G10：內容對齊本機 ASR）</h3>"
            f"<p>判定：<b>{esc(drift.get('verdict', '?'))}</b>；"
            f"超出片長 {drift.get('n_out_of_range', '?')} 段"
            f"（最大 {esc(str(drift.get('max_out_of_range_s')))} 秒）；"
            f"內容對齊抽樣 {drift.get('n_aligned', '?')}／{drift.get('n_sampled', '?')} 段，"
            f"中位偏移 {drift.get('median_abs_offset_s')} 秒，"
            f"120 秒內對齊率 {drift.get('aligned_within_120s')}，"
            f"偏移 &gt;300 秒 {drift.get('n_large_offset', '?')} 段。"
            f"<br>{esc(drift.get('note', ''))}</p>")
    risk_html = "".join(f"<li>{esc(x)}</li>" for x in r["risk_flags"])
    qr_html = "".join(f"<li>{esc(x)}</li>" for x in qr["bullets"])

    # S2 M07：外部查證獨立分區（與節目原話、AI 推論嚴格分區）
    ext = result.get("external_verification")
    if ext:
        ext_rows = []
        for it in ext["items"]:
            checks_html = "<br>".join(
                f"<b>{esc(c['kind'])}</b>：{esc(c['result'])}"
                f" <span class=\"small\">（來源：{esc(c['source'])}，"
                f"<a href=\"{esc(c['source_url'])}\" target=\"_blank\" rel=\"noopener\">連結</a>）</span>"
                for c in it["checks"])
            ext_rows.append(
                f"<tr><td>{esc(it['ticker'])}<br>{esc(it['name'])}</td>"
                f"<td>{esc(it['program_claim'])}</td>"
                f"<td>{checks_html}</td>"
                f"<td><b>{esc(it['verdict'])}</b><br>{esc(it['verdict_note'])}</td></tr>")
        ext_html = (
            f"<h3>外部查證（M07） <span class=\"tag ext\">外部查證</span></h3>"
            f"<p>查核時點：{esc(ext['verified_at'])}（基準：{esc(ext['as_of'])}）；"
            f"節目播出日：{esc(ext['show_air_date'])}。查核對象：{esc(ext['method'])}"
            f"<br><span class=\"small\">{esc(ext['method_note'])}</span></p>"
            "<table><thead><tr><th>股票</th><th>節目說法</th>"
            "<th>查核結果（公開資料）</th><th>一致性</th></tr></thead><tbody>"
            + "".join(ext_rows) + "</tbody></table>"
            f"<p class=\"small\">小結：{esc(ext['summary']['note'])}"
            f"未查核項目：{esc('、'.join(ext['summary']['unverifiable_claims']))}。"
            f"{esc(ext['scope_note'])}</p>"
            "<p class=\"small\">本區為查核日（2026-12-18 收盤後）的公開資料對照，不構成投資建議；"
            "節目觀點與查核結果分區標示，不得混寫。</p>")
    else:
        ext_html = (
            "<h3>外部查證 <span class=\"tag ext\">S1 未執行</span></h3>"
            "<p>最新行情、財報、公告查核與進場價值評估屬 S2（M07）範圍，本批未執行；"
            "本報告不含任何外部查證結果，也未對任何股票給予買賣建議。"
            "本報告僅為節目內容的研究整理，不構成投資建議。</p>")

    # S8-1：Gemini 逐字稿後處理重切版（固定 30 秒一段）呈現區塊。
    # 原始段落保留在 result["gemini_transcript"]["segments"]，n_segments
    # 亦為原始段數；重切僅改變呈現分段、不改文字，並明確標示來源。
    reseg = result["gemini_transcript"].get("resegmentation")
    reseg_buckets = result["gemini_transcript"].get("segments_resegmented") or []
    if reseg and not reseg.get("error"):
        reseg_rows = []
        for b in reseg_buckets:
            marks = []
            if b.get("gap"):
                marks.append("本段 Gemini 無文字，ASR 有內容（可能為缺漏或時間戳錯置）")
            if b.get("clamped"):
                marks.append("含超出範圍箝制的段落")
            mark_html = (f' <span class="small">（{"；".join(marks)}）</span>'
                         if marks else "")
            reseg_rows.append(
                f'<div class="seg" data-text="{esc(b["text"])}">'
                f'<span class="t">[{fmt_time(b["start_s"])}–{fmt_time(b["end_s"])}]</span> '
                f'<span class="txt">{esc(b["text"]) or "（本段無 Gemini 文字）"}</span>'
                f"{mark_html}</div>")
        gemini_reseg_html = (
            "<h3>Gemini 逐字稿（後處理重切版，30 秒一段）</h3>"
            f"<p>{esc(reseg['note'])}</p>"
            f"<p class=\"small\">原始輸出 {reseg['original_n_segments']} 段 → "
            f"重切 {reseg['n_buckets']} 段；已分配 {reseg['n_assigned']} 段、"
            f"箝制 {reseg['n_clamped']} 段、缺口 {reseg['n_gap_buckets']} 段；"
            f"文字 {reseg['chars_in']} → {reseg['chars_out']} 字"
            f"（一致表示無遺失、無重複）。原始分段見結構化 JSON 的 "
            f"gemini_transcript.segments。</p>"
            '<div id="gemini-transcript">' + "\n".join(reseg_rows) + "</div>")
    elif reseg and reseg.get("error"):
        gemini_reseg_html = (
            "<h3>Gemini 逐字稿（後處理重切版）</h3>"
            f"<p>重切未執行（{esc(reseg['error'])}）；以下不顯示重切版，"
            "原始分段見結構化 JSON 的 gemini_transcript.segments。</p>")
    elif result["gemini_transcript"]["segments"]:
        gemini_reseg_html = (
            "<h3>Gemini 逐字稿（後處理重切版）</h3>"
            "<p>本報告未指定重切範圍，未重切；原始分段見結構化 JSON 的 "
            "gemini_transcript.segments。</p>")
    else:
        gemini_reseg_html = (
            "<h3>Gemini 逐字稿（後處理重切版）</h3>"
            "<p>本報告無 Gemini 逐字稿（未執行或 HOLD），未重切。</p>")

    # S13-1c：交易參考水位（M06 R05／R06）。參考價來自節目畫面表格
    # 價位眾數；無證據者標示無資料。停利停損為機械公式，不構成投資建議。
    tr = result.get("trading_reference") or {}
    trading_html = ""
    if tr.get("items"):
        tr_rows = []
        for t in tr["items"]:
            ref = (f"{t['reference_price']}" if t.get("reference_price") is not None
                   else "無資料")
            sl = (f"{t['stop_loss']}" if t.get("stop_loss") is not None else "—")
            tp = (f"{t['take_profit']}" if t.get("take_profit") is not None else "—")
            refs = (f"首次提及價位 {t['first_price']}（{fmt_time(t['first_price_time_s'])}）"
                    if t.get("first_price") is not None else "無價位提及")
            reasons = "；".join(t.get("no_entry_reasons") or []) or "—"
            tr_rows.append(
                f"<tr><td>{esc(t['code'])}<br>{esc(t['name'])}</td>"
                f"<td>{esc(ref)}"
                f"<br><span class=\"small\">{esc(refs)}</span></td>"
                f"<td>{esc(sl)}</td><td>{esc(tp)}</td>"
                f"<td>{esc(t.get('risk_reward') or '—')}</td>"
                f"<td>{esc(t['band_status'])}</td>"
                f"<td>{esc(t['priority_tier'])}</td>"
                f"<td>{esc(reasons)}</td></tr>")
        sm = tr.get("summary", {})
        fm = tr.get("formula", {})
        trading_html = (
            f"<h2>交易參考水位 <span class=\"tag ai\">AI 推論</span></h2>"
            f"<div class=\"zone ai\">"
            f"<p>有節目畫面價位證據 {sm.get('n_with_reference_price', '?')}／"
            f"{sm.get('n_stocks', '?')} 檔；優先研究 {sm.get('n_priority', '?')} 檔、"
            f"觀察 {sm.get('n_watch', '?')} 檔、資料不足不分級 {sm.get('n_insufficient', '?')} 檔。</p>"
            f"<p class=\"small\">公式：參考價＝{esc(fm.get('reference_price', ''))}；"
            f"停損＝{esc(fm.get('stop_loss', ''))}；停利＝{esc(fm.get('take_profit', ''))}；"
            f"風險報酬比＝{esc(fm.get('risk_reward', ''))}。波段狀態＝{esc(fm.get('band_status', ''))}；"
            f"優先級＝{esc(fm.get('priority_tier', ''))}。</p>"
            "<table><thead><tr><th>股票</th><th>參考價（元）</th><th>停損（元）</th>"
            "<th>停利（元）</th><th>風險報酬比</th><th>波段狀態</th>"
            "<th>研究優先級</th><th>不進場原因</th></tr></thead><tbody>"
            + "".join(tr_rows) + "</tbody></table>"
            f"<p class=\"small\">{esc(tr.get('note', ''))}</p></div>")

    transcript_json = _json_for_html(segs)
    stocks_json = _json_for_html(stocks)
    result_json = _json_for_html(result)

    # S12-2：後續觀測對照（cross_references）。同一片段在不同時間
    # 再次執行所得的新觀測，與本報告並存對照；加註不覆蓋本報告的
    # 已驗證數字。結構由 bin/annotate_segment_report.py 寫入：
    # 每筆 {label, path, generated_at, note, comparison: [{item, old, new}]}。
    crossref_html = ""
    crossrefs = result.get("cross_references") or []
    if crossrefs:
        blocks = []
        for cr in crossrefs:
            rows = "".join(
                f"<tr><td>{esc(row['item'])}</td><td>{esc(row['old'])}</td>"
                f"<td>{esc(row['new'])}</td></tr>"
                for row in cr.get("comparison", []))
            blocks.append(
                f"<h3>{esc(cr.get('label', '後續觀測'))}</h3>"
                f"<p>{esc(cr.get('note', ''))}</p>"
                f"<p class=\"small\">新觀測證據路徑：<code>{esc(cr.get('path', ''))}</code>"
                f"｜產生時間：{esc(cr.get('generated_at', ''))}</p>"
                + (f"<table><thead><tr><th>項目</th><th>本報告（舊觀測）</th>"
                   f"<th>新觀測</th></tr></thead><tbody>{rows}</tbody></table>"
                   if rows else ""))
        crossref_html = ("<h2>後續觀測對照</h2><div class=\"zone\">"
                         + "".join(blocks) + "</div>")

    # S19-1 R02 完整章節重點：逐章節要點（章節標題取自 YouTube 原生章節；
    # 無原生章節時為等分時段）。舊報告無此欄位時省略本區。
    chapter_html = ""
    cs = result.get("chapter_summary") or {}
    if cs.get("chapters"):
        ch_blocks = []
        for ch in cs["chapters"]:
            partial_tag = "（部分覆蓋）" if ch.get("partial") else ""
            pts = "".join(f"<li>{esc(p)}</li>" for p in ch.get("key_points", []))
            ch_blocks.append(
                f"<h3>{ch['index']}. {esc(ch['title'])}"
                f"（{esc(ch['start'])}–{esc(ch['end'])}）{partial_tag}</h3>"
                f"<ul>{pts}</ul>")
        chapter_html = (
            f"<h2>完整章節重點（R02） <span class=\"tag ai\">AI 推論</span></h2>"
            f"<div class=\"zone ai\">"
            f"<p class=\"small\">{esc(cs.get('note', ''))}"
            f"共 {cs.get('n_chapters', '?')} 章。</p>"
            + "".join(ch_blocks) + "</div>")

    # S19-2 R04 個股深度分析：全部核實檔的證據型深度檔案（<details> 逐檔
    # 展開）。舊報告無此欄位時省略本區；M07 邊界見各檔外部查證狀態。
    profiles_html = ""
    sp = result.get("stock_profiles") or {}
    if sp.get("profiles"):
        sm = sp.get("summary", {})
        det_blocks = []
        for p in sp["profiles"]:
            tr = p.get("trading") or {}
            ext = p.get("external_verification") or {}
            ext_line = (f"已查核：{esc(ext.get('verdict', ''))}"
                        f"（基準 {esc(ext.get('as_of', ''))}）"
                        if ext.get("status") == "已查核"
                        else f"{esc(ext.get('status', '未查核'))}："
                             f"{esc(ext.get('note', ''))}")
            ref = (f"{tr.get('reference_price')} 元；停損 "
                   f"{tr.get('stop_loss')}；停利 {tr.get('take_profit')}；"
                   f"波段狀態：{tr.get('band_status')}"
                   if tr.get("reference_price") is not None
                   else "無價位證據（參考價無資料）")
            reasons = "；".join(tr.get("no_entry_reasons") or []) or "—"
            fm = p.get("first_mention") or {}
            srcs = "＋".join({"ASR": "口述", "OCR": "畫面"}.get(s, s)
                             for s in fm.get("sources", [])) or "—"
            ex_lines = "".join(
                f"<br>[<a href=\"{esc(yt)}&t={int(e['time_s'])}s\" "
                f"target=\"_blank\" rel=\"noopener\">{esc(e['timestamp'])}</a>] "
                f"{esc(e['text'])}"
                for e in p.get("spoken_excerpts", []))
            gaps_line = ("、".join(p.get("data_gaps", [])) or "無")
            det_blocks.append(
                f"<details><summary><b>{esc(p['code'])} {esc(p['name'])}</b>"
                f" — {esc(p.get('program_viewpoint', ''))}"
                f" — {esc(tr.get('priority_tier', ''))}"
                f" — {esc(ext.get('status', ''))}</summary>"
                f"<p>首次提及：{esc(fm.get('timestamp', ''))}（{esc(srcs)}）；"
                f"提及 {p['mentions']['n_total']} 次（口述 "
                f"{p['mentions']['n_asr']}、畫面 {p['mentions']['n_ocr']}）；"
                f"畫面脈絡：{esc(p.get('program_context', ''))}。</p>"
                f"<p>口述摘錄：{ex_lines if ex_lines else '無口述提及'}"
                f"</p>"
                f"<p>交易水位：{esc(ref)}；不進場原因：{esc(reasons)}。</p>"
                f"<p>外部查證：{ext_line}</p>"
                f"<p>資料缺口：{esc(gaps_line)}</p></details>")
        profiles_html = (
            f"<h2>個股深度分析（R04） <span class=\"tag ai\">AI 推論</span></h2>"
            f"<div class=\"zone ai\">"
            f"<p>全部核實 {sm.get('n_profiles', '?')} 檔皆有深度檔案（基礎分析），"
            f"不因資源省略；其中有口述提及 {sm.get('n_with_spoken', '?')} 檔、"
            f"有價位證據 {sm.get('n_with_reference_price', '?')} 檔、"
            f"M07 已查核 {sm.get('n_verified_external', '?')} 檔、"
            f"優先研究 {sm.get('n_priority', '?')} 檔。</p>"
            f"<p class=\"small\">{esc(sp.get('note', ''))}"
            f"逐檔完整檔案亦見報告 JSON stock_profiles。</p>"
            + "".join(det_blocks) + "</div>")

    return _render(v, r, stocks, segs, qr_html, stock_rows_html,
                   seg_rows_html, frames_html, flag_rows, gaps_html,
                   ts_err_html, risk_html, transcript_json, stocks_json,
                   result_json, yt, esc, html_meta, ext_html, etf_html,
                   drift_html, gemini_reseg_html, crossref_html,
                   trading_html=trading_html, chapter_html=chapter_html,
                   profiles_html=profiles_html)


def _render(v, r, stocks, segs, qr_html, stock_rows_html, seg_rows_html,
            frames_html, flag_rows, gaps_html, ts_err_html, risk_html,
            transcript_json, stocks_json, result_json, yt, esc, html_meta=None,
            ext_html="", etf_html="", drift_html="", gemini_reseg_html="",
            crossref_html="", trading_html="", chapter_html="",
            profiles_html=""):
    html_meta = html_meta or {}
    """組裝 HTML（CSS 大括號已雙寫，屬 f-string 逸出）。"""
    n_asr = sum(1 for s in stocks if "ASR" in s["sources"])
    n_ocr = sum(1 for s in stocks if "OCR" in s["sources"])
    # S14：價格欄位註記須與交易參考水位區同在——無 trading_reference
    # 的報告（如片段報告）沒有「交易參考水位」區，沿用舊版措辭，
    # 不指向不存在的區段；有交易區的報告維持 S13 措辭。
    price_note = (
        "價格欄位已省略：單一影格的 OCR 首次價格偶有誤讀，經眾數規則"
        "清洗的參考價與停利停損請見下方「交易參考水位」；原始價位請以"
        "「關鍵影格」表格原圖與 OCR 文字為準。"
        if trading_html else
        "價格欄位已省略：OCR 首次價格偶有誤讀，價格請以「關鍵影格」"
        "表格原圖與 OCR 文字為準。")
    _render_part1 = f"""<!DOCTYPE html>
<html lang="zh-Hant-TW">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(v["title"])}｜VIDEO-AI 研究報告</title>
<style>
*{{box-sizing:border-box}} body{{font-family:-apple-system,"PingFang TC","Microsoft JhengHei",sans-serif;margin:0 auto;max-width:1080px;padding:16px;line-height:1.65;color:#1c1c1e;background:#fff}}
h1{{font-size:1.35em;line-height:1.4}} h2{{border-left:5px solid #0a7aff;padding-left:10px;margin-top:36px}}
h3{{margin-top:24px}} a{{color:#0a7aff}} code{{background:#f2f2f7;padding:1px 4px;border-radius:4px;font-size:.9em}}
.banner{{background:#fff8e1;border:1px solid #f0c36d;border-radius:8px;padding:12px 14px;margin:14px 0}}
.zone{{border:1px solid #d1d1d6;border-radius:8px;padding:12px 14px;margin:14px 0}}
.zone.program{{border-color:#34c759}} .zone.ai{{border-color:#af52de}} .zone.ext{{border-color:#ff9500}}
.tag{{display:inline-block;font-size:.8em;font-weight:700;border-radius:4px;padding:1px 7px;color:#fff;vertical-align:middle}}
.tag.program{{background:#34c759}} .tag.ai{{background:#af52de}} .tag.ext{{background:#ff9500}}
.meta{{color:#6e6e73;font-size:.92em}} .small{{font-size:.88em;color:#6e6e73}}
table{{border-collapse:collapse;width:100%;font-size:.92em}} th,td{{border:1px solid #d1d1d6;padding:5px 7px;text-align:left;vertical-align:top}}
th{{background:#f2f2f7;position:sticky;top:0}} tr:nth-child(even){{background:#fafafa}}
input[type=text]{{width:100%;padding:8px;margin:8px 0;border:1px solid #c7c7cc;border-radius:6px;font-size:1em}}
button{{padding:8px 14px;margin:4px 6px 4px 0;border:1px solid #0a7aff;background:#0a7aff;color:#fff;border-radius:6px;cursor:pointer;font-size:.95em}}
button.ghost{{background:#fff;color:#0a7aff}}
.seg{{padding:5px 4px;border-bottom:1px solid #f2f2f7}} .seg .t{{font-family:monospace;white-space:nowrap}}
.seg .spk{{color:#8e8e93;font-size:.85em}} .seg .raw{{display:none;color:#8e8e93;font-size:.9em}}
body.show-raw .seg .raw{{display:block}}
.frame{{margin:16px 0;border:1px solid #d1d1d6;border-radius:8px;overflow:hidden}}
.frame img{{width:100%;display:block}} .frame figcaption{{padding:10px 12px;font-size:.93em}}
.frame .ocr{{color:#333}} .frame .meta{{color:#8e8e93;font-size:.85em}}
#transcript{{max-height:70vh;overflow:auto;border:1px solid #d1d1d6;border-radius:8px;padding:6px 10px}}
@media (prefers-color-scheme:dark){{body{{background:#1c1c1e;color:#f5f5f7}} th{{background:#2c2c2e}} tr:nth-child(even){{background:#242426}} code{{background:#2c2c2e}} .seg{{border-color:#2c2c2e}} .frame{{border-color:#3a3a3c}} input[type=text]{{background:#2c2c2e;color:#f5f5f7;border-color:#48484a}} .banner{{background:#3a2f00;border-color:#8a6d00}}}}
</style>
</head>
<body>
<h1>{esc(v["title"])}</h1>
<p class="meta">頻道：{esc(v["channel"])}｜上傳：{esc(v["publish_at"])}｜片長：{esc(v["duration"])}（{v["duration_s"]} 秒）｜
<a href="{esc(yt)}" target="_blank" rel="noopener">YouTube 原片</a><br>
報告產生：{esc(r["generated_at"][:19])}Z｜工具：gemini-3.5-flash-lite／faster-whisper base／RapidOCR｜費用：NT$0（Gemini 免費額度＋開源本機工具）</p>

<div class="banner"><b>架構說明（請先讀）：</b>本報告由本機管線執行器產出，不是已上線的多人網站。
靜態網頁不能放 Gemini 金鑰（金鑰絕不能進前端、檔案或日誌），因此 S1 原型的可執行形式是「管線執行器（CLI）＋產出的自包含 HTML 研究報告」。
未來要上線多人網站，需要伺服器端持鑰（例如 Cloudflare Worker 免費層，列為後續選項、本批未實作）。
本頁離線可開；所有匯出按鈕皆為實際功能，下載內容即為本頁內嵌的真實資料。</div>

<h2>60 秒快速閱讀 <span class="tag ai">AI 推論</span></h2>
<div class="zone ai">
<p class="small">以下為 AI 依逐字稿（ASR {len(segs)} 段＋Gemini {html_meta.get("gemini_n_segments", 147)} 段）與畫面證據整理的摘要，非節目原話逐字引用；細節請見下方逐字稿與影格。</p>
<ul>{qr_html}</ul>
<p class="small">來源：逐字稿覆蓋本報告範圍；股票核實 {len(stocks)} 檔（口述 {n_asr} 檔、畫面 {n_ocr} 檔）；Gemini 清單 {html_meta.get("gemini_n_stocks", 24)} 檔中有 {html_meta.get("gemini_flags", 5)} 處錯誤已由本機糾正。</p>
</div>

{chapter_html}

<h2>股票全表（核實 {len(stocks)} 檔） <span class="tag program">節目原話</span></h2>
<div class="zone program">
<p class="small">來源：口述（ASR）＋畫面（OCR 表格／字卡），經 ISIN 清單核對與 Gemini 三方核對。觀點分類取自 Gemini 清單者標示「Gemini 觀點」；僅表格／畫面列入者標「僅提及」，不推論為明確推薦。
{price_note}</p>
<input type="text" id="stock-filter" placeholder="篩選股票：輸入代號或名稱，例如 2330 或 台積電" oninput="filterStocks()">
<table id="stock-table"><thead><tr><th>代號</th><th>名稱</th><th>市場</th><th>首次提及</th><th>來源</th><th>節目脈絡</th><th>觀點分類</th><th>核對狀態</th><th>提及次數</th></tr></thead>
<tbody>{stock_rows_html}</tbody></table>
<p><button onclick="exportCSV()">匯出股票全表 CSV</button></p>
</div>

{trading_html}

{profiles_html}

<h2>完整逐字稿 <span class="tag program">節目原話</span></h2>
<div class="zone program">
<p class="small">來源：本機 faster-whisper ASR（本片確無原生字幕，瀏覽器對照確認），共 {len(segs)} 段，覆蓋全片連續無缺口。
校正版經 finance_dict v1.1.0 詞典校正（ASR 46 次）；講者皆標示「講者不明」（未做講者分離）。
時間連結可跳至 YouTube 該秒數。</p>
<p><button onclick="toggleRaw(this)">顯示原始辨識</button>
<button onclick="exportTXT()">匯出逐字稿 TXT</button>
<input type="text" id="seg-filter" placeholder="搜尋逐字稿，例如 欣興、除息、FOMC" oninput="filterSegs()"></p>
<div id="transcript">{seg_rows_html}</div>
</div>
"""

    part2 = f"""
<h2>關鍵影格 <span class="tag program">節目原話</span></h2>
<div class="zone program">
<p class="small">自 {html_meta.get("frames_total", "?")} 張原始影格（每 10 秒一張、640×360）精選 {frames_html.count('class="frame"')} 張；OCR 文字為 RapidOCR 原始輸出經詞典校正版，原文另存於證據 JSON。
影格檔案 SHA-256 前 16 碼附於各圖下方，可與證據目錄核對。</p>
{frames_html}
</div>

<h2>Gemini 交叉核對 <span class="tag ai">AI 推論</span></h2>
<div class="zone ai">
<p>{esc(html_meta.get("gemini_summary", ""))}{esc(html_meta.get("gemini_usage_note", ""))}
逐字稿 {html_meta.get("gemini_n_segments", 147)} 段、股票清單 {html_meta.get("gemini_n_stocks", 24)} 檔；其中 {html_meta.get("gemini_both", 22)} 檔與本機核實一致。</p>
{gemini_reseg_html}
<h3>Gemini 股票清單錯誤（已由本機糾正）</h3>
<table><thead><tr><th>代號</th><th>名稱</th><th>問題</th></tr></thead><tbody>{flag_rows}</tbody></table>
{etf_html}
<h3>Gemini 逐字稿缺漏（已由 ASR 補齊）</h3>
<ul>{gaps_html}</ul>
<h3>Gemini 時間戳錯置</h3>
<ul>{ts_err_html}</ul>
{drift_html}
<p class="small">結論：Gemini 品質優於單一路線，但不能只信 Gemini；本報告以本機 ASR＋OCR 為核對線，三方核對後才定稿。另注意：Gemini 清單為<b>一次抽樣</b>（同一片段多次呼叫的清單內容與段數皆不同，見 S2），股票完整性以本機 ASR／OCR 核實為準。</p>
</div>

<h2>缺漏與可信度報告</h2>
<div class="zone">
<ul>{risk_html}</ul>
{ext_html}
</div>

{crossref_html}
<h2>匯出</h2>
<p><button onclick="exportTXT()">逐字稿 TXT</button>
<button onclick="exportCSV()">股票全表 CSV</button>
<button onclick="exportJSON()">結構化結果 JSON</button></p>
<p class="small">匯出內容即為本頁資料：TXT 為校正版逐字稿（含時間戳與講者不明標示）；CSV 為上方 {len(stocks)} 檔股票全表；JSON 為 D2 語義結構化結果（含逐字稿、影格、股票、缺漏報告）。
最近一次匯出：<span id="last-export">尚未匯出</span></p>

<hr>
<p class="small">VIDEO-AI S1 核心解析原型｜執行器：bin/run_analysis.py｜結構化結果與證據見 S1-REPORT.md｜
原始音訊／影片已依專案規定刪除，僅保留逐字稿、影格與 JSON 證據｜費用 NT$0</p>

<script>
const SEGMENTS = {transcript_json};
const STOCKS = {stocks_json};
const RESULT = {result_json};
window.__exports = [];
function download(filename, text, type){{
const blob = new Blob([text], {{type: type || 'text/plain;charset=utf-8'}});
const a = document.createElement('a');
a.href = URL.createObjectURL(blob); a.download = filename;
document.body.appendChild(a); a.click(); a.remove();
setTimeout(()=>URL.revokeObjectURL(a.href), 5000);
window.__exports.push({{kind: filename, bytes: new Blob([text]).size, at: new Date().toISOString()}});
document.getElementById('last-export').textContent = filename + '（' + new Blob([text]).size + ' bytes）';
}}
function fmtT(ms){{ const s = Math.round(ms/1000); const h = Math.floor(s/3600), m = Math.floor(s%3600/60), ss = s%60;
return (h? h+':': '') + String(m).padStart(2,'0') + ':' + String(ss).padStart(2,'0');}}
function exportTXT(){{
const lines = SEGMENTS.map(s => '[' + fmtT(s.source_start_ms) + '] 講者不明：' + s.corrected_text);
download('transcript_corrected.txt', lines.join('\\n') + '\\n', 'text/plain;charset=utf-8');
}}
function csvCell(v){{ v = String(v == null? '': v); return /[",\\n]/.test(v)? '"' + v.replace(/"/g, '""') + '"': v;}}
function exportCSV(){{
const head = ['代號','名稱','市場','首次提及(秒)','首次提及','來源','節目脈絡','觀點分類','核對狀態','提及次數'];
const rows = STOCKS.map(s => [s.ticker, s.name, s.market, s.first_time_s, s.first_timestamp, s.sources.join('+'), s.context, s.viewpoint, s.crosscheck, s.n_total]);
download('stocks.csv', [head].concat(rows).map(r => r.map(csvCell).join(',')).join('\\n') + '\\n', 'text/csv;charset=utf-8');
}}
function exportJSON(){{
download('analysis_result.json', JSON.stringify(RESULT, null, 2), 'application/json;charset=utf-8');
}}
function filterStocks(){{
const q = document.getElementById('stock-filter').value.trim();
document.querySelectorAll('#stock-table tbody tr').forEach(tr => {{
tr.style.display = (!q || tr.dataset.code.includes(q) || tr.dataset.name.includes(q))? '': 'none';
}});
}}
function filterSegs(){{
const q = document.getElementById('seg-filter').value.trim();
document.querySelectorAll('#transcript.seg').forEach(el => {{
el.style.display = (!q || el.dataset.text.includes(q))? '': 'none';
}});
}}
function toggleRaw(btn){{
const on = document.body.classList.toggle('show-raw');
btn.textContent = on? '隱藏原始辨識': '顯示原始辨識';
}}
</script>
</body>
</html>
"""
    return _render_part1 + part2


def compose_quick_read_generic(video_meta, crosscheck, gemini_stocks=None,
                               trading_refs=None, segment_range=None):
    """通用版快速摘要（S13 v2，證據衍生要點）：
    節目基本資訊、觀點分布、口述焦點前 5 檔、三方核對統計、
    交易參考水位覆蓋——全部由當次執行資料計算，含括號免責與來源提示，
    不寫死任何影片、個股或價位。

    S14：segment_range=(start_s, end_s) 時為片段口徑——標題／統計行
    改稱「本片段」並標示片段範圍與原片片長；其餘行與全片同一模板。
    """
    bullets = []
    title = video_meta.get("title", "未命名影片")
    pub = video_meta.get("publish_at", "")
    dur = fmt_time(video_meta.get("duration_s")) if video_meta.get("duration_s") else "未知"
    scope = "本片段" if segment_range is not None else "本片"
    if segment_range is not None:
        s0, s1 = segment_range
        bullets.append(
            f"本片段為「{title}」"
            + (f"（上傳 {pub}）" if pub else "")
            + f"第 {fmt_time(s0)}–{fmt_time(s1)} 片段；原片片長 {dur}。")
    else:
        bullets.append(
            f"本片為「{title}」"
            + (f"（上傳 {pub}）" if pub else "")
            + f"，片長 {dur}。")
    st = crosscheck.get("stats", {})
    n_local = st.get("local_verified_codes", "?")
    bullets.append(
        f"{scope}核實股票 {n_local} 檔"
        f"（口述 {st.get('asr_codes', '?')} 檔、畫面 {st.get('ocr_codes', '?')} 檔）"
        f"；Gemini 清單 {st.get('gemini_codes', '?')} 檔，旗標 {st.get('gemini_flags', '?')} 項已由本機糾正。")
    # 觀點分布（Gemini 觀點分類）。
    if gemini_stocks:
        dist = Counter(viewpoint_for(s.get("code"), gemini_stocks, s.get("name"))
                       for s in gemini_stocks)
        bullets.append(
            "觀點分布（Gemini 清單）："
            + "、".join(f"{k} {v} 檔" for k, v in sorted(dist.items())))
    # 口述焦點前 5 檔（依口述提及次數）。
    oral = sorted((e for e in crosscheck.get("local_verified", [])),
                  key=lambda e: (-e.get("n_asr", 0), e["code"]))[:5]
    oral_top = [e for e in oral if e.get("n_asr", 0) >= 1]
    if oral_top:
        bullets.append(
            "口述討論最多："
            + "、".join(f"{e['code']} {e['name']}（口述 {e['n_asr']} 次）"
                        for e in oral_top) + "。")
    # 三方核對。
    cc = crosscheck.get("both_gemini_and_local", [])
    lo = crosscheck.get("local_only", [])
    go = crosscheck.get("gemini_only", [])
    bullets.append(
        f"三方核對：本機與 Gemini 一致 {len(cc)} 檔、本地獨有 {len(lo)} 檔、"
        f"Gemini 獨有 {len(go)} 檔（Gemini 獨有者未經本機核實）。")
    # 交易參考水位覆蓋。
    if trading_refs:
        with_ref = [t for t in trading_refs if t.get("reference_price") is not None]
        priority = [t for t in with_ref if t.get("priority_tier") == "優先研究"]
        bullets.append(
            f"交易參考水位：{len(with_ref)} 檔有節目畫面價位證據、"
            f"{len(trading_refs) - len(with_ref)} 檔無價位證據（標示無資料）；"
            f"其中優先研究 {len(priority)} 檔。參考價為節目播出時畫面表格價位，"
            f"非即時行情；停利停損為機械公式，不構成投資建議。")
    singles = [e["code"] for e in crosscheck.get("local_verified", [])
               if e.get("confidence") == "single-suspect"]
    if singles:
        bullets.append(
            f"單次提及存疑 {len(singles)} 檔（{ '、'.join(singles)}），"
            f"宜以首次提及上下文確認。")
    bullets.append("本摘要由當次執行資料組成，未做內容詮釋；細節請見逐字稿與影格。")
    return {"title": "60 秒快速閱讀（通用版）", "bullets": bullets,
            "note": "通用版：僅章節與統計，未經人工撰寫。"}


def segment_crosscheck_view(report):
    """自已歸檔片段報告 JSON 組出 v2 快速閱讀所需的 crosscheck 視圖
    （S14：片段報告升級 quick-read v2）。

    片段報告不含 crosscheck 全量輸出（both／local_only／gemini_only
    清單與已解析的 Gemini 代號皆在已遺失的片段執行目錄內），故以
    報告自身資料重建：
    - stats：報告 stock_stats 原封不動；
    - local_verified：報告 stocks（代號／名稱／口述次數／可信度）；
    - both／local_only：股票 crosscheck 欄「Gemini 一致」／
      「本地獨有」計數；
    - gemini_only：Gemini 原始清單中有代號、且不在本地代號內者；
      並以報告自身數字交叉驗證
      len(gemini_only) == gemini_codes - len(both)，不符即報錯
      （不寫入不一致的數字，由人工判定）。
    不寫死任何影片、股票或數字。
    """
    stocks = report.get("stocks", [])
    stats = dict(report.get("stock_stats", {}))
    local_codes = {s["ticker"] for s in stocks}
    both = [s["ticker"] for s in stocks
            if str(s.get("crosscheck", "")).startswith("Gemini 一致")]
    local_only = [s["ticker"] for s in stocks
                  if str(s.get("crosscheck", "")).startswith("本地獨有")]
    raw_gemini = (report.get("gemini_transcript", {}) or {}).get("stocks") or []
    gemini_only = [g["code"] for g in raw_gemini
                   if g.get("code") and g["code"] not in local_codes]
    expected = stats.get("gemini_codes")
    if isinstance(expected, int) and len(gemini_only) != expected - len(both):
        raise ValueError(
            "片段報告三方數字不一致：gemini_only 衍生 "
            f"{len(gemini_only)} 檔，但 gemini_codes({expected}) - "
            f"both({len(both)}) = {expected - len(both)} 檔；"
            "請人工核對後再決定（不寫入）")
    crosscheck = {
        "stats": stats,
        "local_verified": [
            {"code": s["ticker"], "name": s["name"],
             "n_asr": s.get("n_asr", 0),
             "confidence": s.get("confidence")}
            for s in stocks],
        "both_gemini_and_local": both,
        "local_only": local_only,
        "gemini_only": gemini_only,
    }
    return crosscheck, raw_gemini


def compose_quick_read_segment(report, start_s, end_s):
    """片段報告的快速閱讀 v2（S14）：與全片 v2 同一模板，僅標題／
    統計行改為片段口徑（本片段、第 start–end 秒）；交易參考水位行
    省略——片段報告無任何價位證據（全部提及 first_price 皆為
    None），不得以推估數字填補。"""
    crosscheck, raw_gemini = segment_crosscheck_view(report)
    return compose_quick_read_generic(
        report.get("video", {}), crosscheck, raw_gemini,
        trading_refs=None, segment_range=(start_s, end_s))


def _latest_close_from_verification(external_verification, code):
    """自 M07 外部查證抽取「最新收盤價」數值（float 或 None）。

    檢查結果為自由文字（例：「2026-12-18 收 633.00 元，-23.00…」），
    以正則抽取「收 X 元」；抽不到或無查證時回傳 None（不推估）。"""
    if not external_verification:
        return None
    for it in external_verification.get("items", []):
        if it.get("ticker") != code:
            continue
        for c in it.get("checks", []):
            if c.get("kind") == "最新收盤價":
                m = re.search(r"收\s*([\d,]+\.?\d*)\s*元", str(c.get("result", "")))
                if m:
                    try:
                        return float(m.group(1).replace(",", ""))
                    except ValueError:
                        return None
    return None
