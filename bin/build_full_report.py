#!/usr/bin/env python3
"""全報告生成器（VIDEO-AI，確定性模板組裝，NT$0、不新增 Gemini 呼叫）。

輸入：當集 evidence/<video_id>/（修正版 ASR、修正版 OCR、
stock_matches、Gemini 兩段摘要 raw JSON、yt-dlp-dump.json）
＋ digest.json（公開摘要）＋ market_data.json（B 類，可選）
＋ shows.yaml（節目設定檔，--show 選擇）。
輸出：單一自包含 HTML（內嵌 CSS、不依賴外部檔案）。

章節（見 docs/full-report-design.md）：
  一 盤勢分析／二 個股分析／三 選股分析／四 買賣支撐（原四部分）
  五 技術面總覽／六 籌碼面分析／七 基本面速覽／八 分析師觀點對照
  九 族群輪動表／十 催化劑日曆／十一 術語解釋／十二 節目時間軸
  十三 可信度說明／十四 技術指標實算／十五 法人籌碼實數
  十六 財報數字實查（以上 B 類皆標明「報告補算」，非節目說法）
  附表：全檔提及清單／證據與限制。
  十九 投影片數據表／二十 選股紀律（見 docs/full-report-design.md §9）：
  讀 evidence/slide_tables.json（A 線 bin/slide_tables.py 產出），
  無檔時嘗試以該模組即時解析 OCR；皆無時兩節顯示未檢出，不報錯。
  投影片數值一律標註為「節目投影片數據」，非報告自算；B10–B12
  補算欄位與投影片數據明確區分。缺值標「—」，未解析出代號標「未解析」。
  二十節另可併入選填的 evidence/oral_supplements.json 口述補充
  （見 CPO_ORAL_SUPPLEMENT）：逐條標「節目口述」與時間，與投影片
  萃取的條文明確區分；無檔時二十節僅呈現投影片內容。
B13 事後驗證不在本報告內（見 bin/verify_next_day.py，隔日介面）。

鐵律：
- 不虛構行情、價格、報酬或消息；價位只取節目提及（逐字稿／OCR）
  或明確標示為 digest 畫面參考價；沒提到的寫「節目未提及」。
- 分析師歸屬：說話人標籤 → 交棒時段 → 投影片標題對應開場主題；
  無法歸屬者標「未歸屬」，不猜。歸屬依據寫在每張卡片上。
- 口頭內容薄的股票只列名單、不硬編論點；僅投影片列出者不寫卡片。
- 節目設定由 shows.yaml 驅動；無分析師名單時退回通用版。
"""
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

VERSION = "1.1.2"

# CPO_ORAL_SUPPLEMENT（S22 item 3）：二十節口述補充併入機制（通用，
# 非單集寫死）。選填來源檔 <evidence-dir>/oral_supplements.json：
#   {"supplements": [{"logic_title": "CPO評語", "time_s": 1657,
#                     "time_end_s": 1688, "text": "…"}]}
# 併入二十節對應標題的邏輯條目，逐條以 source="oral" 標示，渲染時標
# 「節目口述」與時間，與投影片萃取的條文區分；無檔、格式錯誤或標題
# 對不上既有邏輯條目時不併入、不報錯（標題對不上者記一則警告）。
ORAL_SUPPLEMENTS_FILE = "oral_supplements.json"
ORAL_SUPPLEMENT_MARKER = "CPO_ORAL_SUPPLEMENT"

# 已知名稱易與常用詞混淆的股票（S6／S7 實證：成交量用語「大量」誤判為
# 3167 大量；此表為專案知識，非單集寫死，見 A9 說明）。
AMBIGUOUS_NAMES = {"大量": "3167"}

PRICE_KWS = ("支撐", "壓力", "買點", "停損", "停利", "低點", "高點",
             "目標價", "月線", "季線", "五日線")
MARKET_KWS = ("指數", "大盤", "支撐", "壓力", "第二隻腳", "空頭", "多頭",
              "資金", "月線", "季線", "底部", "打底", "外資", "空單")
EVENT_KWS = ("法說", "法案", "PCE", "升息", "降息", "決議", "財報",
             "除權", "除息", "股東會", "非農", "CPI", "FOMC", "關稅",
             "晶片法", "營收公布", "升息", "降評")
DATE_PAT = re.compile(
    r"(\d{1,2})\s*月\s*(\d{1,2})\s*[日號]|(\d{1,2})/(\d{1,2})"
    r"|明年\s*1\s*月|今年\s*1\s*月|年底|第一季|第二季|Q[1-4]|明年|下週")
TERM_PAT = re.compile(r"[A-Z]{2,}(?:-[A-Z0-9]+)?")


def log(msg):
    print(f"[build_full_report] {msg}", flush=True)


def fmt_time(s):
    s = int(round(float(s)))
    h, r = divmod(s, 3600)
    m, sec = divmod(r, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m:02d}:{sec:02d}"


def ts_to_s(ts):
    m, n = ts.split(":")
    return int(m) * 60 + int(n)


def esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def _load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _pick(paths):
    """回傳第一個存在的路徑（Path 或 None）。"""
    for p in paths:
        if p and Path(p).exists():
            return Path(p)
    return None


# ------------------------------------------------------------ shows.yaml 解析
def _mini_yaml(text):
    """shows.yaml 子集解析（stdlib only；不依賴 PyYAML）。

    支援：key: value、key:（巢狀 dict）、- item（list）、- key: value
    （list of dict）、flow list [a, b]、"..."／'...' 引號、>- 摺疊純量、
    # 註解。回傳巢狀 dict／list。"""
    lines = []
    for raw in text.splitlines():
        if raw.strip().startswith("#") or not raw.strip():
            continue
        lines.append(raw)
    root = {}
    stack = [(-1, root)]  # (indent, container)

    def _scalar(v):
        v = v.strip()
        if v.startswith('"') and v.endswith('"'):
            return v[1:-1]
        if v.startswith("'") and v.endswith("'"):
            return v[1:-1]
        if v.startswith("[") and v.endswith("]"):
            inner = v[1:-1].strip()
            if not inner:
                return []
            return [_scalar(x) for x in re.split(r",\s*", inner)]
        if v in ("{}",):
            return {}
        if v in ("", "~", "null"):
            return ""
        return v

    i = 0
    while i < len(lines):
        raw = lines[i]
        indent = len(raw) - len(raw.lstrip(" "))
        content = raw.strip()
        while stack and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]
        if content.startswith("- "):
            item_text = content[2:]
            if not isinstance(parent, list):
                raise ValueError("list 項目不在 list 容器內")
            if ":" in item_text and not item_text.startswith(("[", '"', "'")):
                k, _, v = item_text.partition(":")
                d = {k.strip(): _scalar(v)}
                parent.append(d)
                # 容器縮排記為 dash 的縮排：同層 key（indent+2）不應 pop 它，
                # 下一個同層 "- "（indent）才 pop。
                stack.append((indent, d))
            else:
                parent.append(_scalar(item_text))
            i += 1
            continue
        if ":" not in content:
            i += 1
            continue
        k, _, v = content.partition(":")
        k, v = k.strip(), v.strip()
        if v in (">-", ">", "|-", "|"):
            buf = []
            i += 1
            while i < len(lines):
                nxt = lines[i]
                nindent = len(nxt) - len(nxt.lstrip(" "))
                if nindent <= indent:
                    break
                buf.append(nxt.strip())
                i += 1
            parent[k] = " ".join(buf)
            continue
        if v == "":
            # 往下看是 list 還是 dict
            nxt = lines[i + 1] if i + 1 < len(lines) else ""
            nindent = len(nxt) - len(nxt.lstrip(" "))
            child = [] if nxt.strip().startswith("- ") else {}
            parent[k] = child
            stack.append((indent, child))
            i += 1
            continue
        parent[k] = _scalar(v)
        i += 1
    return root


def load_shows(config_path):
    """回傳 (shows dict key->show, default_key)。失敗時回傳通用版。"""
    generic = {"key": "generic", "display_name": "通用節目",
               "channel_id": "", "channel_name": "", "host": "",
               "analyst_mode": "none", "analysts": [], "detect": {},
               "notes": "設定檔讀取失敗，退回通用版。"}
    if not config_path or not Path(config_path).exists():
        log(f"設定檔不存在：{config_path}，退回通用版")
        return {"generic": generic}, "generic"
    try:
        data = _mini_yaml(Path(config_path).read_text(encoding="utf-8"))
        shows = {}
        for s in data.get("shows", []):
            shows[s.get("key", "")] = {
                "key": s.get("key", ""),
                "display_name": s.get("display_name", s.get("key", "")),
                "channel_id": s.get("channel_id", ""),
                "channel_name": s.get("channel_name", ""),
                "host": s.get("host", ""),
                "airtime": s.get("airtime", ""),
                "analyst_mode": s.get("analyst_mode", "none"),
                "analysts": [
                    {"name": a.get("name", ""),
                     "aliases": a.get("aliases", [a.get("name", "")])}
                    for a in (s.get("analysts") or [])],
                "detect": s.get("detect", {}) or {},
                "notes": s.get("notes", ""),
            }
        default = data.get("default_show", "generic")
        if not shows:
            return {"generic": generic}, "generic"
        return shows, default
    except Exception as e:  # noqa: BLE001 - 設定檔壞掉不拖垮報告
        log(f"設定檔解析失敗（{e}），退回通用版")
        return {"generic": generic}, "generic"


# ------------------------------------------------------------ Gemini 解析
LINE_RE = re.compile(r"\[(\d+:\d+)\]\s*([^：:\n]{1,40})[：:]\s*(.*)")
SECTION_RE = re.compile(r"^#{0,4}\s*[一二三]、\s*(逐字稿|畫面文字|股票清單)",
                        re.M)


def gemini_text(raw):
    cands = raw.get("candidates") or []
    content = (cands[0].get("content") if cands else None) or {}
    parts = content.get("parts") or []
    return "".join(p.get("text", "") if isinstance(p, dict) else str(p)
                    for p in parts)


def split_gemini_sections(text):
    """切出 逐字稿／畫面文字／股票清單 三段（無標題時全視為逐字稿）。"""
    sections = {"transcript": text, "slides": "", "stock_list": ""}
    marks = [(m.start(), m.group(1)) for m in SECTION_RE.finditer(text)]
    if not marks:
        return sections
    marks.sort()
    name_of = {"逐字稿": "transcript", "畫面文字": "slides",
               "股票清單": "stock_list"}
    for j, (pos, title) in enumerate(marks):
        end = marks[j + 1][0] if j + 1 < len(marks) else len(text)
        sections[name_of[title]] = text[pos:end]
    # 標題前的殘段併入逐字稿
    if marks[0][0] > 0:
        sections["transcript"] = (text[:marks[0][0]]
                                  + sections["transcript"])
    return sections


def parse_transcript_lines(text):
    out = []
    for m in LINE_RE.finditer(text):
        out.append({"time_s": ts_to_s(m.group(1)),
                    "speaker": m.group(2).strip(),
                    "text": m.group(3).strip()})
    return out


STOCK_LIST_A = re.compile(
    r"(\d+)\.\s*\*\*(.+?)\*\*\s*[（(]([^）)]*)[）)]\s*[：:]\s*"
    r"提及時間\s*\[(\d+:\d+)\]\s*[，,]\s*(.+?)\s*[，,]\s*觀點[：:]\s*(.+)$")
STOCK_LIST_B = re.compile(
    r"\[(\d+:\d+)\]\s*(.+?)[，,]\s*(\d{4}|存疑)[，,]\s*"
    r"(口述、畫面|畫面、口述|口述|畫面)[，,]\s*(.+)$")


def parse_stock_list(text):
    """回傳 [{code, name, time_s, spoken(bool), mention, viewpoint}]。"""
    entries = []
    for line in text.splitlines():
        line = line.strip()
        m = STOCK_LIST_A.match(line)
        if m:
            code = m.group(3).strip()
            entries.append({
                "code": code if re.fullmatch(r"\d{4}", code) else "",
                "name": m.group(2).strip(),
                "time_s": ts_to_s(m.group(4)),
                "spoken": "口述" in m.group(5),
                "mention": m.group(5).strip(),
                "viewpoint": m.group(6).strip(),
            })
            continue
        m = STOCK_LIST_B.match(line)
        if m:
            code = m.group(3).strip()
            entries.append({
                "code": code if re.fullmatch(r"\d{4}", code) else "",
                "name": m.group(2).strip(),
                "time_s": ts_to_s(m.group(1)),
                "spoken": "口述" in m.group(4),
                "mention": m.group(4).strip(),
                "viewpoint": m.group(5).strip(),
            })
    return entries


SLIDE_RE = re.compile(r"\[(\d+:\d+)\]\s*(.+)$", re.M)


def parse_slide_titles(text):
    """投影片文字行格式為 [MM:SS] 標題（無說話人標籤）。"""
    out = []
    for m in SLIDE_RE.finditer(text):
        t = m.group(2).strip()
        if t:
            out.append({"time_s": ts_to_s(m.group(1)), "text": t})
    return out


# ------------------------------------------------------------ 證據載入
def load_evidence(ev_dir, digest_path):
    ev = Path(ev_dir)
    vid = ev.name
    data = {"video_id": vid, "files_used": {}, "warnings": []}

    digest = _load_json(digest_path)
    data["digest"] = digest
    vid = digest.get("video_id") or vid
    data["video_id"] = vid

    def _try(names, label):
        p = _pick([ev / n for n in names])
        if p is None:
            data["warnings"].append(f"{label} 缺失（{names[0]} 不存在）")
            return None
        data["files_used"][label] = p.name
        return _load_json(p)

    data["matches"] = _try(
        [f"{vid}_full_stock_matches_corrected.json",
         f"{vid}_full_stock_matches.json"], "stock_matches")
    data["asr"] = _try(
        [f"{vid}_full_asr_base_corrected.json",
         f"{vid}_full_asr_base.json"], "asr_corrected")
    data["ocr"] = _try(
        [f"{vid}_full_frames_ocr_corrected.json",
         f"{vid}_full_frames_ocr_fixed.json",
         f"{vid}_full_frames_ocr.json"], "ocr_corrected")
    data["dump"] = _try(["yt-dlp-dump.json"], "yt-dlp-dump")

    # Gemini 兩段摘要（段數不寫死；無檔案時該段為空）
    gemini_raws = []
    for p in sorted(ev.glob("gemini_full_seg*_raw.json")):
        try:
            gemini_raws.append(_load_json(p))
            data["files_used"][f"gemini_{p.stem}"] = p.name
        except Exception as e:  # noqa: BLE001
            data["warnings"].append(f"{p.name} 解析失敗：{e}")
    data["gemini_raws"] = gemini_raws
    if not gemini_raws:
        data["warnings"].append("Gemini 摘要缺失（gemini_full_seg*_raw.json）")

    # 投影片表格（十九／二十節）：優先讀 A 線產出的 slide_tables.json；
    # 無檔時嘗試以 bin/slide_tables.py 即時解析 OCR；皆無時兩節顯示
    # 未檢出，不報錯、不影響其餘章節。
    data["slide_tables"] = {"tables": [], "logics": []}
    data["slide_tables_source"] = "none"
    st_path = ev / "slide_tables.json"
    if st_path.exists():
        try:
            st = _load_json(st_path)
            data["slide_tables"] = {
                "tables": st.get("tables") or [],
                "logics": st.get("logics") or []}
            data["slide_tables_source"] = "file"
            data["files_used"]["slide_tables"] = st_path.name
        except Exception as e:  # noqa: BLE001
            data["warnings"].append(f"slide_tables.json 解析失敗：{e}")
    if data["slide_tables_source"] == "none":
        try:
            import sys as _sys
            _script_dir = str(Path(__file__).resolve().parent)
            if _script_dir not in _sys.path:
                _sys.path.insert(0, _script_dir)
            import slide_tables as _st_mod
            ocr_results = (data.get("ocr") or {}).get("results") or []
            # 備援解析的名錄：優先用與 A 線檔案路徑相同的完整名錄
            # <evidence-dir>/../tw_stock_list_all.json（主程式與 A-stage
            # 皆有）；缺檔時才退回 digest 的當集名錄。digest 名錄缺
            # 4991／3363 時，模糊比對曾把 CPO「環宇-KY」誤判為 3661
            # 世芯-KY（S21 實測）；S22 item 5 已根治 _NameIndex 模糊
            # 比對（主幹證據制，見 slide_tables.py v1.2.2），該誤判
            # 不再發生，完整名錄優先順序仍保留為縱深防禦。
            list_path = ev.parent / "tw_stock_list_all.json"
            if list_path.exists():
                stock_list = str(list_path)
            else:
                digest_stocks = digest.get("stocks") or []
                stock_list = {s.get("code"): s.get("name")
                              for s in digest_stocks
                              if isinstance(s, dict) and s.get("code")}
            live = _st_mod.parse_slide_tables(ocr_results,
                                              stock_list=stock_list)
            data["slide_tables"] = {
                "tables": (live or {}).get("tables") or [],
                "logics": (live or {}).get("logics") or []}
            if data["slide_tables"]["tables"] or data["slide_tables"]["logics"]:
                data["slide_tables_source"] = "live"
        except Exception:  # noqa: BLE001
            # 模組缺失或解析失敗皆視為未檢出，不中斷報告產生。
            pass

    # 口述補充（二十節，見 CPO_ORAL_SUPPLEMENT）：選填的
    # oral_supplements.json；無檔／解析失敗時不併入、不報錯。
    data["oral_supplements"] = []
    osp = ev / ORAL_SUPPLEMENTS_FILE
    if osp.exists():
        try:
            osj = _load_json(osp)
            data["oral_supplements"] = osj.get("supplements") or []
            data["files_used"]["oral_supplements"] = osp.name
        except Exception as e:  # noqa: BLE001
            data["warnings"].append(f"{osp.name} 解析失敗：{e}")
    return data


def build_transcript_model(data):
    """合併各段 Gemini 逐字稿／投影片文字／股票清單。"""
    lines, slides, stock_entries = [], [], []
    for raw in data["gemini_raws"]:
        secs = split_gemini_sections(gemini_text(raw))
        lines.extend(parse_transcript_lines(secs["transcript"]))
        slides.extend(parse_slide_titles(secs["slides"]))
        stock_entries.extend(parse_stock_list(secs["stock_list"]))
    lines.sort(key=lambda x: x["time_s"])
    slides.sort(key=lambda x: x["time_s"])
    return {"lines": lines, "slides": slides,
            "stock_entries": stock_entries}


# ------------------------------------------------------------ 逐字稿比對
def match_keys(name, all_names):
    """股票名稱的逐字稿比對鍵：全名 → 去 -KY → 逐字縮短（避開歧義前綴）。

    例：大銀微系統 → 大銀微系統／大銀微／大銀；華新科 → 僅華新科
    （「華新」為他檔名稱前綴，歧義故不用）。"""
    keys = [name]
    base = re.sub(r"[-－]KY\s*$", "", name).strip()
    if base and base != name:
        keys.append(base)
    for ln in range(len(base) - 1, 1, -1):
        cand = base[:ln]
        if cand in keys:
            continue
        # 縮短後若為其他股票名稱的前綴，歧義，跳過該長度
        if any(o != name and o.startswith(cand) for o in all_names):
            continue
        keys.append(cand)
    return keys


def stock_transcript_lines(name, all_names, lines):
    """回傳提及該股票的逐字稿行。

    排除子字串誤判：某名稱在本行內的出現，若整個落在另一檔更長
    名稱的出現範圍內（如「特力」落在「雅特力-KY」內、「華新」落在
    「華新科」內），不算提及。同一行內若短名有獨立於長名的出現，
    仍算提及（如「特力跟雅特力-KY」）。"""
    keys = match_keys(name, all_names)
    others = [o for o in all_names if o != name]
    out = []
    for ln in lines:
        text = ln["text"]
        hit = False
        for k in keys:
            start = 0
            while True:
                i = text.find(k, start)
                if i < 0:
                    break
                span = (i, i + len(k))
                covered = False
                for o in others:
                    j = text.find(o)
                    while j >= 0:
                        if j <= span[0] and span[1] <= j + len(o):
                            covered = True
                            break
                        j = text.find(o, j + 1)
                    if covered:
                        break
                if not covered:
                    hit = True
                    break
                start = i + 1
            if hit:
                break
        if hit:
            out.append(ln)
    return out


def ngrams(s, n):
    s = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]", "", s or "")
    return {s[i:i + n] for i in range(len(s) - n + 1)}


# ------------------------------------------------------------ 分析師歸屬
class AnalystAttribution:
    """歸屬規則（依序）：S 說話人標籤 → H 交棒時段 → C 投影片標題對應。

    交棒詞：逐字稿中「有請Ｘ」「廣告回來Ｘ要上場」等 host 串場句；
    區塊＝連續兩次交棒之間的時段（節目為依序輪流的來賓段落）。
    rotation_pool 模式：只列實際出演者（交棒／標籤／開場出現者）。"""

    def __init__(self, show, lines):
        self.show = show
        self.lines = lines
        self.analysts = show.get("analysts") or []
        self.by_name = {a["name"]: a for a in self.analysts}
        self.alias_to_name = {}
        for a in self.analysts:
            for al in a.get("aliases") or [a["name"]]:
                self.alias_to_name[al] = a["name"]
        self.blocks = self._detect_blocks()
        self.intro_spans = self._intro_spans()
        self.appeared = self._appeared()
        self.label_coverage = self._label_coverage()

    def _intro_spans(self):
        """開場介紹段：首位來賓首次被提到起，依序切到下一位。"""
        spans = {}
        if not self.analysts or not self.lines:
            return spans
        first = {}
        for a in self.analysts:
            for ln in self.lines:
                if ln["time_s"] > 300:
                    break
                if any(al in ln["text"] for al in
                       a.get("aliases") or [a["name"]]):
                    first[a["name"]] = ln["time_s"]
                    break
        order = sorted(first, key=first.get)
        for i, name in enumerate(order):
            start = first[name]
            end = first[order[i + 1]] if i + 1 < len(order) else 210
            spans[name] = "".join(
                ln["text"] for ln in self.lines
                if start <= ln["time_s"] < end)
        return spans

    def _detect_blocks(self):
        """交棒偵測：回傳 [(start_s, end_s, analyst_name)]。"""
        blocks = []
        if not self.analysts:
            return blocks
        cues = []
        for ln in self.lines:
            tx = ln["text"]
            if ("有請" in tx) or ("要上場" in tx) or ("廣告回來" in tx):
                hit = None
                for al, name in self.alias_to_name.items():
                    if al in tx:
                        hit = name
                        break
                if hit:
                    cues.append((ln["time_s"], hit))
        cues.sort()
        dedup = []
        for t, name in cues:
            if dedup and dedup[-1][1] == name:
                continue
            dedup.append((t, name))
        duration = self.lines[-1]["time_s"] + 60 if self.lines else 0
        for i, (t, name) in enumerate(dedup):
            end = dedup[i + 1][0] if i + 1 < len(dedup) else duration
            blocks.append((t, end, name))
        return blocks

    def _appeared(self):
        """實際出演者：交棒、說話人標籤或開場介紹出現過的分析師。"""
        appeared = set()
        for _, _, name in self.blocks:
            appeared.add(name)
        for ln in self.lines:
            for al, name in self.alias_to_name.items():
                if al in ln["speaker"]:
                    appeared.add(name)
        appeared.update(self.intro_spans.keys())
        return appeared

    def _label_coverage(self):
        if not self.lines:
            return {"n_lines": 0, "n_labeled": 0, "pct": 0.0}
        n_lab = sum(1 for ln in self.lines
                    if ln["speaker"] not in ("講者不明", "讲者不明", ""))
        return {"n_lines": len(self.lines), "n_labeled": n_lab,
                "pct": round(n_lab / len(self.lines) * 100, 1)}

    def block_at(self, t):
        for s, e, name in self.blocks:
            if s <= t < e:
                return name
        return None

    def attribute(self, stock_lines, spoken_time, context):
        """回傳 (analyst_name 或 None, basis, detail)。"""
        # S：說話人標籤（≥2 行且一致；每行每位分析師只計一票）
        votes = Counter()
        for ln in stock_lines:
            for a in self.analysts:
                name = a["name"]
                if any(al in ln["speaker"]
                       for al in a.get("aliases") or [name]):
                    votes[name] += 1
        if votes:
            top, cnt = votes.most_common(1)[0]
            if cnt >= 2 and sum(votes.values()) == cnt:
                return top, "說話人標籤", f"Gemini 逐字稿 {cnt} 行標示為{top}"
        # H：交棒時段（首次口述提及時間落在哪個來賓區塊）
        if spoken_time is not None:
            name = self.block_at(spoken_time)
            if name:
                return name, "交棒時段推定", (
                    f"首次口述提及 {fmt_time(spoken_time)} 落在{ name }段落"
                    f"（交棒詞切分，見證據與限制）")
        # C：投影片標題對應開場主題（標題 2-gram 僅出現在一位分析師開場段）
        if context and context != "節目內容提及" and self.intro_spans:
            cbg = ngrams(context, 2)
            spans_bg = {n: ngrams(t, 2)
                        for n, t in self.intro_spans.items()}
            hits = {}
            for n, bg in spans_bg.items():
                others = set().union(*[b for m, b in spans_bg.items()
                                       if m != n]) if len(spans_bg) > 1 else set()
                hits[n] = sorted(cbg & (bg - others))
            matched = [n for n in hits if hits[n]]
            if len(matched) == 1:
                return matched[0], "投影片標題對應開場主題", (
                    f"標題含「{'、'.join(hits[matched[0]])}」僅出現在"
                    f"{matched[0]} 的開場介紹段")
        return None, "未歸屬", "無說話人標籤、交棒時段或標題對應可佐證"


# ------------------------------------------------------------ 數字抽取
def extract_program_claims(text):
    """從引述文字抽取節目提到的基本面數字（原文片段，非推論）。"""
    claims = []
    pats = [
        ("EPS", re.compile(r"EPS[^0-9]{0,8}([0-9]+(?:\.[0-9]+)?)\s*元?")),
        ("營收年增", re.compile(
            r"(?:累計)?營收[^0-9%]{0,8}([0-9]+(?:\.[0-9]+)?)\s*%")),
        ("毛利率", re.compile(r"毛利(?:率)?[^0-9%]{0,8}([0-9]+(?:\.[0-9]+)?)\s*%")),
        ("在手訂單", re.compile(r"在手訂單[^0-9]{0,8}([0-9]+(?:\.[0-9]+)?)\s*億")),
        ("財報評分", re.compile(r"財報評分[^0-9]{0,6}([0-9]+)\s*分")),
    ]
    for label, pat in pats:
        for m in pat.finditer(text or ""):
            s = max(0, m.start() - 12)
            claims.append({"metric": label, "value": m.group(1),
                           "quote": text[s:m.end() + 6].strip()})
    # 去重（同 metric 同值只留一筆）
    seen, out = set(), []
    for c in claims:
        if (c["metric"], c["value"]) not in seen:
            seen.add((c["metric"], c["value"]))
            out.append(c)
    return out


def extract_price_quotes(stock_lines, lines, window_s=20):
    """價位相關引述：以前兩次提及為錨點，前後 ±20 秒內含數字且含
    支撐／壓力等關鍵詞的行（逐字引述；討論常跨數行不斷重複股名）。
    只用前兩次提及，避免後段順帶提及處的價位被誤歸屬。
    注意：本函式逐檔獨立認領，同一行可能被多檔認領；全域歸屬
    （_resolve_price_quotes）在 build_model 內統一裁決。"""
    picked, seen = [], set()
    for ln in sorted(stock_lines, key=lambda x: x["time_s"])[:2]:
        for cand in lines:
            if abs(cand["time_s"] - ln["time_s"]) > window_s:
                continue
            if cand["time_s"] in seen:
                continue
            if re.search(r"\d", cand["text"]) and any(
                    k in cand["text"] for k in PRICE_KWS):
                seen.add(cand["time_s"])
                picked.append(cand)
    picked.sort(key=lambda x: x["time_s"])
    return picked[:3]


def _resolve_price_quotes(stocks, lines):
    """價位引述全域歸屬（修正逐檔獨立認領造成的多重誤歸屬）。

    1) 同一行被多檔認領時只歸屬一檔：優先錨點在該行之前（含行內）
       者，其次取錨點最近者；行內同名且名字在數字之前者優先；
       其餘認領者移除該行。
    2) 未被認領的行：前後最近的可靠提及為同一檔、且皆在 120 秒內、
       行內含裸數字（非 %／年月日）且無萬位以上數字（非指數價位）
       時，補歸屬該檔（如台光電 2560 支撐：前後提及皆台光電）。
    歧義名稱（AMBIGUOUS_NAMES，如「大量」為常用詞）不參與價位錨定。
    """
    all_names = [s["name"] for s in stocks]
    claims = {}  # time_s -> [(stock, dist, before_ok, before_digit, idx)]
    for idx, s in enumerate(stocks):
        if s["name"] in AMBIGUOUS_NAMES:
            continue
        anchors = sorted(s["excerpt_lines"],
                         key=lambda x: x["time_s"])[:2]
        if not anchors:
            continue
        keys = match_keys(s["name"], all_names)
        for ln in s["price_quotes"]:
            t = ln["time_s"]
            dist = min(abs(t - a["time_s"]) for a in anchors)
            before_ok = any(a["time_s"] <= t for a in anchors) or \
                any(k in ln["text"] for k in keys)
            m_digit = re.search(r"\d", ln["text"])
            name_pos = None
            for k in keys:
                p = ln["text"].find(k)
                if p >= 0 and (name_pos is None or p < name_pos):
                    name_pos = p
            before_digit = (name_pos is not None and m_digit is not None
                            and name_pos < m_digit.start())
            claims.setdefault(t, []).append(
                (s, dist, before_ok, before_digit, idx))
    for t, cands in claims.items():
        if len(cands) <= 1:
            continue
        winner = min(
            cands,
            key=lambda c: (0 if c[2] else 1, c[1],
                           0 if c[3] else 1, c[4]))[0]
        for s, _, _, _, _ in cands:
            if s is not winner:
                s["price_quotes"] = [ln for ln in s["price_quotes"]
                                     if ln["time_s"] != t]
    # 2) 未認領行的夾住補歸屬
    claimed = {ln["time_s"] for s in stocks for ln in s["price_quotes"]}
    mentions = {}  # time_s -> set(codes)
    for s in stocks:
        if s["name"] in AMBIGUOUS_NAMES:
            continue
        for ln in s["excerpt_lines"]:
            mentions.setdefault(ln["time_s"], set()).add(s["code"])
    times = sorted(mentions)
    by_code = {s["code"]: s for s in stocks}
    for ln in lines:
        t = ln["time_s"]
        if t in claimed:
            continue
        if not re.search(r"\d", ln["text"]):
            continue
        if not any(k in ln["text"] for k in PRICE_KWS):
            continue
        nums = [float(n) for n in
                re.findall(r"\d+(?:\.\d+)?", ln["text"])]
        if not nums or max(nums) >= 10000:
            continue
        # 裸數字：至少一個數字後面不接 %／月／年／日（排除 5%、11月）
        if not re.search(r"\d+(?:\.\d+)?(?![%月年月日0-9.])",
                         ln["text"]):
            continue
        prev_t = max([x for x in times if x < t], default=None)
        next_t = min([x for x in times if x > t], default=None)
        if prev_t is None or next_t is None:
            continue
        if t - prev_t > 120 or next_t - t > 120:
            continue
        pc, nc = mentions[prev_t], mentions[next_t]
        if len(pc) == 1 and pc == nc:
            target = by_code[next(iter(pc))]
            target["price_quotes"].append(ln)
            target["price_quotes"].sort(key=lambda x: x["time_s"])
            target["price_quotes"] = target["price_quotes"][:3]
            claimed.add(t)


def count_keywords(asr_text, words):
    return {w: asr_text.count(w) for w in words}


# ------------------------------------------------------------ 模型組裝
def _merge_oral_supplements(logics, supplements, warnings):
    """把口述補充併入二十節邏輯條目（CPO_ORAL_SUPPLEMENT）。

    每條 supplement 以 logic_title 對應既有邏輯條目，附加為
    {"text", "time_s", "source": "oral"} 的條目（置於該條投影片條文
    之後）；標題對不上、無文字或 time_s 非數字者略過並記警告。
    回傳 (合併後 logics, 併入條數)。不修改傳入的 logics。
    """
    merged = []
    for lg in logics or []:
        cp = dict(lg)
        cp["items"] = list(lg.get("items") or [])
        merged.append(cp)
    by_title = {lg.get("title"): lg for lg in merged}
    n = 0
    for sp in supplements or []:
        if not isinstance(sp, dict):
            continue
        title = sp.get("logic_title")
        text = (sp.get("text") or "").strip()
        t = sp.get("time_s")
        target = by_title.get(title)
        if target is None:
            warnings.append(
                f"[{ORAL_SUPPLEMENT_MARKER}] 口述補充標題無對應邏輯"
                f"條目，已略過：{title}")
            continue
        if not text or not isinstance(t, (int, float)):
            warnings.append(
                f"[{ORAL_SUPPLEMENT_MARKER}] 口述補充缺文字或時間，"
                f"已略過：{title}")
            continue
        target["items"].append({"text": text, "time_s": int(t),
                                "source": "oral"})
        n += 1
    return merged, n


def build_model(data, show, market):
    tm = build_transcript_model(data)
    lines = tm["lines"]
    digest = data["digest"]
    matches = data.get("matches") or {}
    lv = {e["code"]: e for e in matches.get("local_verified", [])}
    stats = matches.get("stats", {})
    all_names = [s["name"] for s in digest.get("stocks", [])]

    # 股票清單（以代號為準；無代號者以名稱對照）
    list_by_code, list_by_name = {}, {}
    for e in tm["stock_entries"]:
        if e["code"]:
            list_by_code.setdefault(e["code"], e)
        list_by_name.setdefault(e["name"], e)

    attr = AnalystAttribution(show, lines)
    asr_segs = (data.get("asr") or {}).get("segments", [])
    asr_text = "".join(s.get("corrected_text", "") for s in asr_segs)
    asr_chars = len(asr_text)

    stocks = []
    for s in digest.get("stocks", []):
        code, name = s["code"], s["name"]
        m = lv.get(code, {})
        tlines = stock_transcript_lines(name, all_names, lines)
        entry = list_by_code.get(code) or list_by_name.get(name)
        # 口述判定：Gemini 清單標口述，或逐字稿行提及，或 ASR 配對有口述
        spoken = bool(entry and entry["spoken"]) or bool(tlines) \
            or (m.get("n_asr", 0) > 0)
        spoken_time = None
        if entry:
            spoken_time = entry["time_s"]
        elif tlines:
            spoken_time = tlines[0]["time_s"]
        elif m.get("n_asr", 0) > 0:
            times = sorted(x["time_s"] for x in m.get("mentions", [])
                           if x.get("source") == "ASR")
            spoken_time = times[0] if times else None
        analyst, basis, detail = (None, "僅投影片列出", "")
        if spoken:
            analyst, basis, detail = attr.attribute(
                tlines, spoken_time, s.get("context", ""))
        excerpts = tlines[:3]
        excerpt_text = " ".join(ln["text"] for ln in tlines)
        slide_text = " ".join(sl["text"] for sl in tm["slides"]
                              if name in sl["text"])
        claims = extract_program_claims(excerpt_text + " " + slide_text)
        # 歧義名稱（如「大量」為常用詞）不參與價位錨定，避免把一般
        # 用語附近的價位誤歸屬該檔；全域歸屬見 _resolve_price_quotes。
        price_quotes = (extract_price_quotes(tlines, lines)
                        if tlines and name not in AMBIGUOUS_NAMES else [])
        stocks.append({
            "code": code, "name": name, "market": s.get("market", ""),
            "market_display": (
                (market.get("stocks", {}) or {}).get(code, {}).get("exchange")
                or s.get("market", "")),
            "context": s.get("context", "節目內容提及"),
            "viewpoint": s.get("viewpoint", "僅提及"),
            "verification": s.get("verification_status", ""),
            "n_mentions": s.get("n_mentions", 0),
            "reference_price": s.get("reference_price"),
            "first_mentioned_s": s.get("first_mentioned_s"),
            "first_mentioned": s.get("first_mentioned", ""),
            "sources": s.get("sources", []),
            "n_asr": m.get("n_asr", 0), "n_ocr": m.get("n_ocr", 0),
            "confidence": m.get("confidence", ""),
            "spoken": spoken, "spoken_time": spoken_time,
            "analyst": analyst, "basis": basis, "basis_detail": detail,
            "excerpts": excerpts, "excerpt_lines": tlines,
            "claims": claims, "price_quotes": price_quotes,
            "stock_list_entry": entry,
            "market_data": (market.get("stocks", {}) or {}).get(code),
        })

    # 價位引述全域歸屬：同一行多檔認領時只留一檔；未認領行夾住補歸屬。
    _resolve_price_quotes(stocks, lines)

    cards = sorted([s for s in stocks if s["spoken"]],
                   key=lambda x: (x["spoken_time"] is None,
                                  x["spoken_time"] or 0))
    slide_only = [s for s in stocks if not s["spoken"]]

    # 實際出演者（rotation_pool：只列證據出現者；fixed：列設定名單）
    if show.get("analyst_mode") == "rotation_pool":
        cast = [a["name"] for a in show["analysts"]
                if a["name"] in attr.appeared]
    elif show.get("analyst_mode") == "fixed":
        cast = [a["name"] for a in show["analysts"]]
    else:
        cast = []

    # 二十節口述補充：併入對應標題的邏輯條目（無檔時 n 為 0，不變）。
    slide_logics, n_oral = _merge_oral_supplements(
        (data.get("slide_tables") or {}).get("logics") or [],
        data.get("oral_supplements") or [], data["warnings"])

    model = {
        "show": show, "digest": digest, "matches": matches,
        "stats": stats, "lines": lines, "slides": tm["slides"],
        "stock_entries": tm["stock_entries"],
        "stocks": stocks, "cards": cards, "slide_only": slide_only,
        "attr": attr, "cast": cast,
        "asr_text": asr_text, "asr_chars": asr_chars,
        "n_asr_segments": len(asr_segs),
        "n_ocr_frames": len((data.get("ocr") or {}).get("results", [])),
        "ocr": data.get("ocr") or {},
        "warnings": data["warnings"], "files_used": data["files_used"],
        "market": market or {},
        "video_id": data["video_id"],
        "slide_tables": (data.get("slide_tables") or {}).get("tables") or [],
        "slide_logics": slide_logics,
        "n_oral_supplements": n_oral,
        "slide_tables_source": data.get("slide_tables_source") or "none",
        "stock_name_by_code": {s["code"]: s["name"] for s in stocks},
        "stock_codes": {s["code"] for s in stocks},
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
    }
    return model


# ------------------------------------------------------------ HTML 零件
CSS = """
body{font-family:'PingFang TC','Microsoft JhengHei',sans-serif;max-width:960px;
margin:0 auto;padding:24px;color:#222;line-height:1.7}
h1{font-size:26px;border-bottom:3px solid #b00;padding-bottom:8px}
h2{font-size:20px;margin-top:36px;border-left:5px solid #b00;padding-left:10px}
h3{font-size:16px;margin-top:22px}
table{border-collapse:collapse;width:100%;font-size:14px;margin:10px 0}
th,td{border:1px solid #ccc;padding:6px 8px;text-align:left;vertical-align:top}
th{background:#f2f2f2}
.card{border:1px solid #ddd;border-radius:8px;padding:14px;margin:12px 0;background:#fafafa}
.card h3{margin-top:0}
.badge{display:inline-block;background:#b00;color:#fff;border-radius:4px;
padding:1px 7px;font-size:12px;margin-right:6px}
.badge.grey{background:#777}
.quote{color:#333;border-left:3px solid #999;padding-left:10px;margin:6px 0}
.small{font-size:13px;color:#555}
.warn{background:#fff8e1;border:1px solid #e6c200;border-radius:6px;padding:10px}
.note{background:#eef6ff;border:1px solid #9cc3e5;border-radius:6px;padding:10px}
.toc a{display:inline-block;margin:2px 8px 2px 0}
.scroll-x{overflow-x:auto;margin:10px 0}
.scroll-x table{margin:0;white-space:nowrap}
.src{font-size:13px;color:#555}
"""

def _card_html(s, show, with_market=True):
    parts = []
    badges = []
    if s["analyst"]:
        badges.append(f'<span class="badge">{esc(s["analyst"])}</span>')
    else:
        badges.append('<span class="badge grey">未歸屬</span>')
    vp = s["viewpoint"]
    badges.append(f'<span class="badge grey">{esc(vp)}</span>')
    parts.append(f'<div class="card"><h3>{" ".join(badges)}'
                 f'{esc(s["code"])} {esc(s["name"])}</h3>')
    parts.append(f'<p class="small">市場：{esc(s["market_display"])}｜首次提及：'
                 f'{esc(s["first_mentioned"] or "")}｜主題脈絡：'
                 f'{esc(s["context"])}｜歸屬依據：{esc(s["basis"])}'
                 f'（{esc(s["basis_detail"])}）</p>')
    if s["excerpts"]:
        parts.append("<p><b>口述摘錄</b>（Gemini 逐字稿原文）：</p>")
        for ln in s["excerpts"]:
            parts.append(f'<p class="quote">[{fmt_time(ln["time_s"])}] '
                         f'{esc(ln["text"])}</p>')
    elif s["stock_list_entry"]:
        parts.append('<p class="small">口述摘錄：逐字稿未逐字點名，僅 Gemini '
                     '股票清單標示「口述、畫面」。以下為投影片標題／畫面文字。'
                     '</p>')
    if s["price_quotes"]:
        parts.append("<p><b>價位相關引述</b>（節目說法原文）：</p>")
        for ln in s["price_quotes"]:
            parts.append(f'<p class="quote">[{fmt_time(ln["time_s"])}] '
                         f'{esc(ln["text"])}</p>')
    else:
        parts.append("<p><b>價位</b>：節目未提及具體買賣價位。</p>")
    if s["reference_price"] is not None:
        parts.append(f'<p>畫面參考價（digest）：<b>{s["reference_price"]}'
                     f'</b>（節目播出時畫面表格價位，非即時行情）</p>')
    else:
        parts.append("<p>畫面參考價：無（digest 無價位證據）。</p>")
    if s["claims"]:
        parts.append("<p><b>節目提到的基本面數字</b>：</p><ul>")
        for c in s["claims"]:
            parts.append(f'<li>{esc(c["metric"])} {esc(c["value"])}'
                         f'（引述：「{esc(c["quote"])}」）</li>')
        parts.append("</ul>")
    md = s.get("market_data")
    if with_market and md:
        parts.append(_market_html(s, md))
    elif with_market:
        # 有傳 market-data，但本檔不在抓取範圍內（範圍規則見十四節）：
        # 明確標示，而非靜默缺漏。
        parts.append('<div class="note"><p><b>B 類補算</b>：本檔未納入'
                     '本次公開資料抓取範圍（範圍規則見十四節），故無'
                     '技術指標／法人／財報補算。</p></div>')
    parts.append("</div>")
    return "".join(parts)


def _d(x):
    """指標顯示：None 顯示為 —。"""
    return "—" if x is None else x


def _market_html(s, md):
    out = ['<div class="note"><p><b>B 類補算</b>'
           '（公開市場資料，非節目說法；方法見各節）</p>']
    ind = md.get("indicators")
    if ind:
        out.append("<p><b>技術指標實算</b>（基準日 "
                   f'{esc(ind["last_date"])}，來源：'
                   f'{esc((md.get("prices") or {}).get("source", ""))}）：'
                   f'收盤 {ind["close"]}（{_d(ind["change_pct"])}%）｜'
                   f'5MA {_d(ind["ma5"])}／10MA {_d(ind["ma10"])}／20MA '
                   f'{_d(ind["ma20"])}／60MA {_d(ind["ma60"])}｜MACD DIF '
                   f'{_d(ind["macd_dif"])}／DEA {_d(ind["macd_dea"])}／柱 '
                   f'{_d(ind["macd_hist"])}｜KD K {ind["k9"]}／D {ind["d9"]}｜'
                   f'RSI14 {_d(ind["rsi14"])}｜量比 {_d(ind["vol_ratio_20"])}｜'
                   f'60日高 {ind["high_60d"]}／低 {ind["low_60d"]}｜支撐參考 '
                   f'{ind["support_refs"]}｜壓力參考 '
                   f'{ind["resistance_refs"]}</p>')
    else:
        out.append("<p><b>技術指標實算</b>：無資料（股價抓不到）。</p>")
    inst = md.get("institutional") or {}
    if inst.get("source"):
        f, t = inst["foreign"], inst["trust"]
        out.append(f'<p><b>法人籌碼實數</b>（{esc(inst["source"])}，'
                   f'{inst["n_days"]} 個交易日）：外資連續 '
                   f'{f["streak_days"]} 日{f["streak_direction"]}（'
                   f'{f["streak_shares"]} 股；10 日合計 '
                   f'{f["total_shares"]} 股）｜投信連續 '
                   f'{t["streak_days"]} 日{t["streak_direction"]}（'
                   f'{t["streak_shares"]} 股；10 日合計 '
                   f'{t["total_shares"]} 股）</p>')
    else:
        out.append(f'<p><b>法人籌碼實數</b>：無資料（'
                   f'{esc(inst.get("reason", ""))}）。</p>')
    bw = md.get("bwibbu")
    if bw:
        out.append(f'<p><b>財報數字實查</b>：本益比 {bw["pe"]}｜殖利率 '
                   f'{bw["yield_pct"]}%｜股價淨值比 {bw["pb"]}（TWSE '
                   'BWIBBU；營收年增／EPS／毛利率實查無資料，見十六節）'
                   '</p>')
    else:
        out.append('<p><b>財報數字實查</b>：無資料。</p>')
    out.append("</div>")
    return "".join(out)


def _stock_table_rows(stocks, link_base):
    rows = []
    for s in stocks:
        ref = s["reference_price"] if s["reference_price"] is not None else "—"
        t = int(s["first_mentioned_s"]) if s["first_mentioned_s"] else 0
        rows.append(
            f'<tr id="stock-{esc(s["code"])}"><td>{esc(s["code"])}</td>'
            f'<td>{esc(s["name"])}</td>'
            f'<td>{esc(s["market_display"])}</td>'
            f'<td><a href="{esc(link_base)}&t={t}s" target="_blank" '
            f'rel="noopener">{esc(s["first_mentioned"] or "")}</a></td>'
            f'<td>{esc(", ".join(s["sources"]))}</td>'
            f'<td>{esc(s["context"])}</td><td>{esc(s["viewpoint"])}</td>'
            f'<td>{ref}</td><td>{s["n_mentions"]}</td></tr>')
    return "".join(rows)


# ------------------------------------------------------------ 章節
def _quotes_html(lines, limit=8):
    out = []
    for ln in lines[:limit]:
        out.append(f'<p class="quote">[{fmt_time(ln["time_s"])}] '
                   f'{esc(ln["text"])}</p>')
    return "".join(out)


def _sec_market(m):
    lines, attr = m["lines"], m["attr"]
    intro_end = attr.blocks[0][0] if attr.blocks else 200
    open_lines = [ln for ln in lines if ln["time_s"] < intro_end and any(
        k in ln["text"] for k in
        ("跌", "漲", "點", "外資", "晶片", "輝達", "信心", "主流", "月線",
         "空單", "買超"))]
    h = ["<h2>一、盤勢分析</h2>",
         "<p class=\"small\">以下皆為節目說法引述（Gemini 逐字稿／修正版 "
         "ASR 原文），非本報告的獨立判斷。</p>",
         "<h3>節目怎麼看這一天（主持人開場）</h3>",
         _quotes_html(open_lines, 8) or "<p>開場無市場關鍵詞引述。</p>"]
    for name in m["cast"]:
        block_lines = [ln for ln in lines
                       if attr.block_at(ln["time_s"]) == name
                       and any(k in ln["text"] for k in MARKET_KWS)]
        aliases = [al for al, n in attr.alias_to_name.items()
                   if n == name]
        labeled = [ln for ln in block_lines
                   if any(al in ln["speaker"] for al in aliases)]
        use = labeled if len(labeled) >= 2 else block_lines
        h.append(f"<h3>{esc(name)}的盤勢定調</h3>")
        h.append(_quotes_html(use, 5) or
                 "<p>該段落無市場關鍵詞引述。</p>")
    close_lines = [ln for ln in lines[-40:]
                   if any(k in ln["text"] for k in ("底部", "耐心", "外資"))]
    if close_lines:
        h.append("<h3>主持人收尾</h3>")
        h.append(_quotes_html(close_lines, 3))
    disc_lines = [ln for ln in lines
                  if any(k in ln["text"] for k in
                         ("資金", "停損", "不要亂接", "靜待", "短線為宜"))]
    if disc_lines:
        h.append("<h3>操作紀律引述</h3>")
        h.append(_quotes_html(disc_lines, 5))
    return "".join(h)


def _sec_stocks(m):
    h = ["<h2>二、個股分析</h2>",
         "<p class=\"small\">只寫節目口頭詳解的股票（Gemini 清單標示口述，"
         "或逐字稿行提及）；立場標籤依 digest 的 Gemini 觀點分類；"
         "畫面價為播出時投影片價位，非即時行情。</p>"]
    by_analyst = defaultdict(list)
    for s in m["cards"]:
        by_analyst[s["analyst"] or "未歸屬"].append(s)
    order = [n for n in m["cast"] if n in by_analyst]
    order += [n for n in by_analyst if n not in order]
    for name in order:
        h.append(f"<h3>{esc(name)}</h3>")
        for s in by_analyst[name]:
            h.append(_card_html(s, m["show"]))
    # 僅投影片列出：依主題脈絡分組，只列名單
    h.append("<h3>僅投影片列出、未口頭詳解（只列名單，不編論點）</h3>")
    groups = defaultdict(list)
    for s in m["slide_only"]:
        groups[s["context"]].append(s)
    for ctx in sorted(groups, key=lambda c: -len(groups[c])):
        items = []
        for s in sorted(groups[ctx], key=lambda x: x["code"]):
            ref = (f"（畫面價{s['reference_price']}）"
                   if s["reference_price"] is not None else "")
            items.append(f"{esc(s['code'])} {esc(s['name'])}{ref}")
        h.append(f"<p><b>{esc(ctx)}</b>：{'、'.join(items)}</p>")
    return "".join(h)


def _sec_themes(m):
    h = ["<h2>三、選股分析</h2>",
         "<p class=\"small\">選股邏輯依各分析師的開場主題引述與其歸屬"
         "股票整理；主題標題取自開場介紹原文與投影片標題，不另編名目。"
         "</p>"]
    show = m["show"]
    for name in m["cast"]:
        span = m["attr"].intro_spans.get(name, "")
        h.append(f"<h3>{esc(name)}</h3>")
        if span:
            h.append(f'<p class="quote">開場主題引述：「{esc(span[:220])}'
                     f'{"…" if len(span) > 220 else ""}」</p>')
        mine = [s for s in m["cards"] if s["analyst"] == name]
        if not mine:
            h.append("<p>本集無歸屬至此分析師的口頭詳解股票。</p>")
            continue
        by_ctx = defaultdict(list)
        for s in mine:
            by_ctx[s["context"]].append(s)
        for ctx, ss in sorted(by_ctx.items(), key=lambda kv: -len(kv[1])):
            names = "、".join(f"{s['code']} {s['name']}" for s in ss)
            vps = Counter(s["viewpoint"].split("（")[0] for s in ss)
            h.append(f"<p><b>{esc(ctx)}</b>（{len(ss)} 檔；"
                     f"{'、'.join(f'{k}{v}' for k, v in vps.items())}）："
                     f"{esc(names)}</p>")
    unatt = [s for s in m["cards"] if not s["analyst"]]
    if unatt:
        h.append("<h3>未歸屬</h3><p>" + "、".join(
            f"{s['code']} {s['name']}" for s in unatt) + "</p>")
    vp_all = Counter(s["viewpoint"].split("（")[0] for s in m["stocks"])
    h.append("<p><b>觀點分布（全 " + str(len(m["stocks"])) + " 檔）</b>："
             + "、".join(f"{k} {v} 檔" for k, v in vp_all.items())
             + "。節目真正給方向的股票不到兩成，其餘是表格列名——"
             "讀報告時不要把「被列出來」當成「被推薦」。</p>")
    return "".join(h)


def _sec_support(m):
    h = ["<h2>四、買賣支撐</h2>",
         "<p class=\"small\">下表只列節目口頭或畫面實際出現的價位與位置。"
         "digest 的停損／停利是機械公式（參考價×0.95／×1.10），不是"
         "分析師說的支撐壓力，本報告不採用、不自行計算任何價位。</p>"]
    # 指數／大盤價位引述：含支撐／壓力＋數字的行（不限個股）。
    # 台股加權指數為五位數（約 2–4 萬點），個股價位極少超過 1 萬元，
    # 故只取含萬位以上數字的行，避免把個股價位誤列為指數（如 2560）。
    idx_rows = []
    seen = set()
    for ln in m["lines"]:
        nums = [float(n) for n in
                re.findall(r"\d+(?:\.\d+)?", ln["text"])]
        if nums and max(nums) >= 10000 and any(
                k in ln["text"] for k in ("支撐", "壓力")):
            key = ln["text"][:40]
            if key in seen:
                continue
            seen.add(key)
            idx_rows.append(ln)
        if len(idx_rows) >= 5:
            break
    rows = ['<table><tr><th>股票／指數</th><th>節目提到的價位或位置</th>'
            '<th>來源</th></tr>']
    for ln in idx_rows:
        rows.append(f'<tr><td>加權指數</td><td>{esc(ln["text"])}'
                    f'</td><td>口述 [{fmt_time(ln["time_s"])}]</td></tr>')
    for s in m["cards"]:
        if s["price_quotes"]:
            q = "；".join(f"[{fmt_time(ln['time_s'])}] {ln['text']}"
                          for ln in s["price_quotes"])
            rows.append(f'<tr><td>{esc(s["code"])} {esc(s["name"])}</td>'
                        f'<td>{esc(q)}</td><td>口述</td></tr>')
        elif s["reference_price"] is not None:
            rows.append(f'<tr><td>{esc(s["code"])} {esc(s["name"])}</td>'
                        f'<td>畫面參考價 {s["reference_price"]}；節目未提及'
                        f'具體買賣價位</td><td>畫面</td></tr>')
        else:
            rows.append(f'<tr><td>{esc(s["code"])} {esc(s["name"])}</td>'
                        f'<td>節目未提及具體價位</td><td>—</td></tr>')
    n_noprice = sum(1 for s in m["slide_only"]
                    if s["reference_price"] is None)
    rows.append(f'<tr><td>其餘 {len(m["slide_only"])} 檔'
                f'（僅投影片列出）</td><td>有畫面參考價者見附表；其餘'
                f'{n_noprice} 檔節目未提及具體價位</td><td>—</td></tr>')
    rows.append("</table>")
    h.append("".join(rows))
    return "".join(h)


def _sec_technical(m):
    kws = ["月線", "季線", "支撐", "壓力", "破底", "創高", "量價", "均線"]
    counts = count_keywords(m["asr_text"], kws)
    h = ["<h2>五、技術面總覽</h2>",
         "<p class=\"small\">分析師的技術判讀集中整理；以下皆為「節目說法」，"
         "非本報告的獨立判斷。</p>",
         "<p><b>逐字稿關鍵詞次數</b>（修正版 ASR，"
         f'{m["asr_chars"]} 字）：' + "、".join(
             f"{k} {v} 次" for k, v in counts.items()) + "</p>"]
    tech_kws = ("月線", "季線", "支撐", "壓力", "破底", "創高", "均線", "底底高")
    rows = []
    for s in m["cards"]:
        hits = [ln for ln in s["excerpt_lines"]
                if any(k in ln["text"] for k in tech_kws)]
        if hits:
            rows.append(f'<tr><td>{esc(s["code"])} {esc(s["name"])}</td>'
                        f'<td>{esc(s["analyst"] or "未歸屬")}</td><td>'
                        + "<br>".join(
                            f'[{fmt_time(ln["time_s"])}] {esc(ln["text"])}'
                            for ln in hits[:2]) + "</td></tr>")
    if rows:
        h.append('<table><tr><th>股票</th><th>分析師</th>'
                 '<th>技術面說法引述</th></tr>' + "".join(rows) + "</table>")
    else:
        h.append("<p>無技術面關鍵詞引述。</p>")
    return "".join(h)


def _sec_chips(m):
    kws = ["外資", "投信", "自營商", "籌碼", "大戶"]
    counts = count_keywords(m["asr_text"], kws)
    h = ["<h2>六、籌碼面分析</h2>",
         "<p><b>逐字稿關鍵詞次數</b>（修正版 ASR）：" + "、".join(
             f"{k} {v} 次" for k, v in counts.items()) + "</p>",
         "<h3>節目說法引述</h3>"]
    hits = [ln for ln in m["lines"]
            if any(k in ln["text"] for k in ("外資", "投信", "自營商", "籌碼"))
            and re.search(r"買超|賣超|買進|賣出|減|增|空單", ln["text"])]
    h.append(_quotes_html(hits, 8) or "<p>無籌碼買賣方向引述。</p>")
    # 節目畫面上的三大法人數字（投影片文字／OCR 原文）
    h.append("<h3>節目畫面的三大法人數字</h3>")
    cands = []
    for sl in m["slides"]:
        if any(k in sl["text"] for k in ("三大法人", "外資買超", "投信")):
            cands.append(sl["text"])
    ocr = m["ocr"]
    for r in (ocr.get("results") or []):
        txt = "".join(ln.get("text_corrected", "")
                      for ln in r.get("lines", []))
        if "三大法人" in txt and len(txt) > 10:
            cands.append(txt[:200])
    seen, uniq = set(), []
    for c in cands:
        if c not in seen:
            seen.add(c)
            uniq.append(c)
    if uniq:
        for c in uniq[:4]:
            h.append(f'<p class="quote">{esc(c)}</p>')
        h.append('<p class="small">以上為畫面文字原文轉錄；數字以畫面為準，'
                 '法人實數對照見十五節（報告補算）。</p>')
    else:
        h.append("<p>節目畫面的三大法人數字未能自投影片文字／OCR 穩定解析；"
                 "法人實數見十五節（報告補算）。</p>")
    return "".join(h)


def _sec_fundamentals(m):
    kws = ["營收", "EPS", "毛利", "訂單", "法說", "在手訂單"]
    counts = count_keywords(m["asr_text"], kws)
    h = ["<h2>七、基本面速覽</h2>",
         "<p><b>逐字稿關鍵詞次數</b>（修正版 ASR）：" + "、".join(
             f"{k} {v} 次" for k, v in counts.items()) + "</p>"]
    rows = []
    for s in m["cards"]:
        if s["claims"]:
            rows.append(f'<tr><td>{esc(s["code"])} {esc(s["name"])}</td>'
                        f'<td>{esc(s["analyst"] or "未歸屬")}</td><td>'
                        + "<br>".join(
                            f'{esc(c["metric"])} {esc(c["value"])}：'
                            f'「{esc(c["quote"])}」' for c in s["claims"])
                        + "</td></tr>")
    if rows:
        h.append('<table><tr><th>股票</th><th>分析師</th>'
                 '<th>節目提到的基本面數字（原文）</th></tr>'
                 + "".join(rows) + "</table>")
    else:
        h.append("<p>本集無節目提到的個股基本面數字。</p>")
    h.append('<p class="small">以上數字為節目說法（多為預估或畫面值），'
             '實查對照見十六節。</p>')
    return "".join(h)


def _sec_compare(m):
    h = ["<h2>八、分析師觀點對照</h2>"]
    show = m["show"]
    if show.get("analyst_mode") == "none" or not m["cast"]:
        if show.get("analyst_mode") == "rotation_pool":
            pool = "、".join(a["name"] for a in show.get("analysts") or [])
            h.append("<p>本集未檢出輪換池分析師出演（輪換池："
                     f"{esc(pool)}；皆未在開場介紹／逐字稿說話人標籤／"
                     "交棒詞出現），不做分析師對照；個股歸屬以「未歸屬」"
                     "呈現，詳見二節。</p>")
        else:
            h.append("<p>本節目設定無固定分析師（通用版），不做分析師對照；"
                     "個股歸屬以「未歸屬」呈現，詳見二節。</p>")
    else:
        rows = []
        for name in m["cast"]:
            mine = [s for s in m["cards"] if s["analyst"] == name]
            vps = Counter(s["viewpoint"].split("（")[0] for s in mine)
            span = m["attr"].intro_spans.get(name, "")
            stance = [ln for ln in m["lines"]
                      if m["attr"].block_at(ln["time_s"]) == name
                      and any(k in ln["text"] for k in
                              ("不要", "可以", "建議", "看好", "小心", "等"))]
            stance_txt = ("；".join(
                f"[{fmt_time(ln['time_s'])}] {ln['text'][:60]}"
                for ln in stance[:2]) or "—")
            rows.append(f"<tr><td>{esc(name)}</td>"
                        f"<td>{esc(span[:120])}</td>"
                        f"<td>{len(mine)} 檔</td>"
                        f"<td>{'、'.join(f'{k}{v}' for k, v in vps.items()) or '—'}</td>"
                        f"<td>{esc(stance_txt)}</td></tr>")
        h.append('<table><tr><th>分析師</th><th>開場主題（引述）</th>'
                 '<th>歸屬股票</th><th>觀點分布</th><th>立場摘錄</th></tr>'
                 + "".join(rows) + "</table>")
        unatt = [s for s in m["cards"] if not s["analyst"]]
        h.append(f"<p>未歸屬：{len(unatt)} 檔（"
                 + "、".join(f"{s['code']} {s['name']}" for s in unatt)
                 + "）。</p>" if unatt else "<p>無未歸屬卡片。</p>")
    cov = m["attr"].label_coverage
    basis = Counter(s["basis"] for s in m["cards"])
    h.append('<div class="warn"><b>可信度提醒</b>：逐字稿說話人全是 '
             f'unknown 標示的比例高——Gemini 逐字稿 {cov["n_lines"]} 行中僅 '
             f'{cov["n_labeled"]} 行有具名說話人標籤（{cov["pct"]}%）；'
             '本報告的分析師歸屬主要靠交棒時段切分與開場主題對照，'
             '歸屬依據分布：' + "、".join(
                 f"{k} {v} 檔" for k, v in basis.items())
             + '。歸屬僅供對照，不宜視為逐字稿原生的說話人認定。</div>')
    return "".join(h)


def _sec_sectors(m):
    h = ["<h2>九、族群輪動表</h2>",
         "<p class=\"small\">族群取自投影片標題（digest 主題脈絡）與逐字稿"
         "「主流」相關引述；狀態皆為節目說法原文。</p>"]
    by_ctx = defaultdict(list)
    for s in m["stocks"]:
        if s["context"] != "節目內容提及":
            by_ctx[s["context"]].append(s)
    rows = []
    for ctx, ss in sorted(by_ctx.items(), key=lambda kv: -len(kv[1])):
        vps = Counter(x["viewpoint"].split("（")[0] for x in ss)
        rows.append(f"<tr><td>{esc(ctx)}</td><td>{len(ss)} 檔</td>"
                    f"<td>{'、'.join(f'{k}{v}' for k, v in vps.items())}</td>"
                    f"<td>{esc('、'.join(f'{x['code']} {x['name']}' for x in ss[:12]))}"
                    f"{'…' if len(ss) > 12 else ''}</td></tr>")
    if rows:
        h.append('<table><tr><th>族群／投影片主題</th><th>檔數</th>'
                 '<th>觀點分布</th><th>代表股</th></tr>'
                 + "".join(rows) + "</table>")
    main_lines = [ln for ln in m["lines"]
                  if "主流" in ln["text"] and len(ln["text"]) > 8]
    if main_lines:
        h.append("<h3>主流相關引述</h3>")
        h.append(_quotes_html(main_lines, 6))
    return "".join(h)


def _sec_catalysts(m):
    h = ["<h2>十、催化劑日曆</h2>",
         "<p class=\"small\">節目提到的事件整理成時間表；時間點為節目說法，"
         "非行事曆查核。</p>"]
    seen, rows = set(), []
    for i, ln in enumerate(m["lines"]):
        evs = [k for k in EVENT_KWS if k in ln["text"]]
        if not evs:
            continue
        window = ln["text"]
        if i + 1 < len(m["lines"]):
            window += " " + m["lines"][i + 1]["text"]
        dm = DATE_PAT.search(window)
        date_txt = dm.group(0) if dm else "節目未提時間點"
        key = (evs[0], date_txt)
        if key in seen:
            continue
        seen.add(key)
        rows.append((ln["time_s"], evs[0], date_txt, ln["text"]))
        if len(rows) >= 12:
            break
    if rows:
        h.append('<table><tr><th>影片時間</th><th>事件</th><th>時間點'
                 '（節目說法）</th><th>引述</th></tr>')
        for t, ev, dt, tx in sorted(rows):
            h.append(f"<tr><td>{fmt_time(t)}</td><td>{esc(ev)}</td>"
                     f"<td>{esc(dt)}</td><td>{esc(tx[:120])}</td></tr>")
        h.append("</table>")
    else:
        h.append("<p>本集未檢出催化劑事件引述。</p>")
    return "".join(h)


def _sec_terms(m):
    h = ["<h2>十一、術語解釋</h2>",
         "<p class=\"small\">節目常講的名詞，一句話講清楚；解釋取自節目"
         "本身的說法，節目沒解釋的就寫未解釋、不另編定義。</p>"]
    text = " ".join(ln["text"] for ln in m["lines"])
    terms = Counter(TERM_PAT.findall(text))
    rows = []
    for term, cnt in terms.most_common(20):
        if cnt < 2:
            continue
        expl = None
        for ln in m["lines"]:
            if term in ln["text"] and any(
                    k in ln["text"] for k in
                    ("是", "就是", "指的是", "意思是", "來說", "代表", "叫做")):
                if len(ln["text"]) > 12:
                    expl = ln["text"]
                    break
        rows.append(f"<tr><td>{esc(term)}</td><td>{cnt} 次</td>"
                    f"<td>{esc(expl) if expl else '節目僅提及、未解釋'}"
                    f"</td></tr>")
    if rows:
        h.append('<table><tr><th>術語</th><th>提及次數</th><th>節目說法'
                 '</th></tr>' + "".join(rows) + "</table>")
    else:
        h.append("<p>本集無重複出現的英文術語。</p>")
    return "".join(h)


def _sec_timeline(m):
    h = ["<h2>十二、節目時間軸</h2>",
         "<p class=\"small\">每個重點討論在影片的幾分幾秒，點時間可跳回原片。"
         "</p>"]
    yt = m["digest"].get("source_url", "")
    items = []
    for s, e, name in m["attr"].blocks:
        items.append((s, f"【{name}段落開始】", ""))
    for sl in m["slides"]:
        items.append((sl["time_s"], "投影片", sl["text"][:60]))
    for s in m["cards"]:
        if s["spoken_time"] is not None:
            items.append((s["spoken_time"],
                          f"{s['code']} {s['name']}",
                          f"{s['analyst'] or '未歸屬'}｜{s['viewpoint']}"))
    items.sort()
    rows = []
    for t, label, desc in items[:80]:
        rows.append(f'<tr><td><a href="{esc(yt)}&t={int(t)}s" '
                    f'target="_blank" rel="noopener">{fmt_time(t)}</a></td>'
                    f'<td>{esc(label)}</td><td>{esc(desc)}</td></tr>')
    h.append('<table><tr><th>時間</th><th>重點</th><th>說明</th></tr>'
             + "".join(rows) + "</table>")
    return "".join(h)


def _sec_credibility(m):
    matches, stats = m["matches"], m["stats"]
    h = ["<h2>十三、可信度說明</h2>"]
    both = len(matches.get("both_gemini_and_local", []))
    gonly = matches.get("gemini_only", [])
    lonly = len(matches.get("local_only", []))
    singles = matches.get("single_mention_suspects", [])
    conf = Counter(s.get("confidence", "") for s in m["stocks"])
    rows = [
        ("核實股票（digest）", f"{len(m['stocks'])} 檔"),
        ("Gemini 與本機皆核實", f"{both} 檔"),
        ("Gemini 清單有、本機未核實（未計入核實數）",
         f"{len(gonly)} 檔：{', '.join(gonly) if gonly else '—'}"),
        ("本地獨有（Gemini 清單未列）", f"{lonly} 檔"),
        ("單次提及存疑", f"{len(singles)} 檔：{', '.join(singles)}"),
        ("可信度分布", "、".join(f"{k or '未標'} {v}" for k, v in conf.items())),
        ("ASR 校正事件", f"{stats.get('asr_correction_events', 0)} 次"),
        ("OCR 校正事件", f"{stats.get('ocr_correction_events', 0)} 次"),
        ("口頭詳解卡片", f"{len(m['cards'])} 檔"),
        ("僅投影片列出", f"{len(m['slide_only'])} 檔"),
    ]
    h.append('<table><tr><th>項目</th><th>數字</th></tr>' + "".join(
        f"<tr><td>{esc(k)}</td><td>{esc(v)}</td></tr>" for k, v in rows)
        + "</table>")
    amb = [s for s in m["stocks"] if s["name"] in AMBIGUOUS_NAMES]
    if amb:
        h.append('<div class="warn"><b>已知誤判註記</b>：'
                 + "；".join(
                     f'{s["code"]} {s["name"]}（名稱為常用詞彙，'
                     f'ASR／OCR 極易把一般用語誤判為股票提及；'
                     f'本集提及 {s["n_mentions"]} 次，解讀時宜以首次提及'
                     '上下文確認）' for s in amb)
                 + '。此為 S6／S7 實證過的 recurring 誤判類型，見證據與限制。'
                 '</div>')
    h.append('<p class="small">哪些數字能信：digest 的 80 檔為本地 ASR／OCR '
             '雙線核實；Gemini 觀點分類僅供對照；畫面參考價為播出時表格價位，'
             '非即時行情；單次提及與 Gemini-only 檔宜以首次提及上下文確認；'
             '節目未提及的價位與目標價，本報告一律不編。</p>')
    return "".join(h)


def _sec_b10(m):
    h = ["<h2>十四、技術指標實算（報告補算）</h2>",
         '<p class="small">以下為本報告用公開股價補算，非節目說法。'
         '方法：均線＝收盤價簡單平均；MACD＝EMA12−EMA26、DEA 為 DIF 的 '
         '9 日 EMA；KD＝9 日 RSV 平滑（K/D 初值 50）；RSI＝14 日 Wilder '
         '平滑；量比＝最新量／前 20 日均量；支撐／壓力參考＝60／20 日高低點'
         '與 20／60 日均線中最接近收盤價者，僅供對照，非預測、不構成建議。'
         '範圍：僅口頭詳解的滿卡股票（見 market_data.json 範圍規則）。'
         '</p>']
    rows, n_ok = [], 0
    for s in m["cards"]:
        md = s.get("market_data")
        if not md or not md.get("indicators"):
            continue
        n_ok += 1
        ind = md["indicators"]
        rows.append(
            f'<tr><td>{esc(s["code"])} {esc(s["name"])}</td>'
            f'<td>{esc(ind["last_date"])}</td><td>{ind["close"]}</td>'
            f'<td>{_d(ind["ma5"])}／{_d(ind["ma10"])}／{_d(ind["ma20"])}／'
            f'{_d(ind["ma60"])}</td>'
            f'<td>{_d(ind["macd_dif"])}／{_d(ind["macd_dea"])}／'
            f'{_d(ind["macd_hist"])}</td>'
            f'<td>{ind["k9"]}／{ind["d9"]}</td><td>{_d(ind["rsi14"])}</td>'
            f'<td>{_d(ind["vol_ratio_20"])}</td>'
            f'<td>{ind["low_60d"]}～{ind["high_60d"]}</td>'
            f'<td>{ind["support_refs"]}</td><td>{ind["resistance_refs"]}</td></tr>')
    if rows:
        h.append('<table><tr><th>股票</th><th>基準日</th><th>收盤</th>'
                 '<th>5／10／20／60MA</th><th>MACD DIF／DEA／柱</th>'
                 '<th>KD K／D</th><th>RSI14</th><th>量比</th>'
                 '<th>60日低～高</th><th>支撐參考</th><th>壓力參考</th></tr>'
                 + "".join(rows) + "</table>")
        h.append(f"<p class=\"small\">覆蓋 {n_ok}／{len(m['cards'])} 張卡片；"
                 "其餘卡片股價抓不到，標無資料（見 market_data.json failures）。"
                 "</p>")
    else:
        h.append("<p>本集無技術指標實算資料（market_data.json 缺失或股價皆"
                 "抓不到）。</p>")
    return "".join(h)


def _sec_b11(m):
    h = ["<h2>十五、法人籌碼實數（報告補算）</h2>",
         '<p class="small">資料來源：TWSE 三大法人買賣超日報 T86（上市），'
         '最近 10 個交易日；上櫃 TPEx 法人端點實測無法穩定抓取，標無資料。'
         '張數＝股數；連買／連賣為自最新日往回連續同方向天數。</p>']
    rows, n_ok = [], 0
    for s in m["cards"]:
        md = s.get("market_data")
        inst = (md or {}).get("institutional") or {}
        if not inst.get("source"):
            continue
        n_ok += 1
        f, t = inst["foreign"], inst["trust"]
        rows.append(
            f'<tr><td>{esc(s["code"])} {esc(s["name"])}</td>'
            f'<td>{f["streak_days"]} 日{f["streak_direction"]}'
            f'（{f["streak_shares"]} 股）</td>'
            f'<td>{f["total_shares"]} 股</td>'
            f'<td>{t["streak_days"]} 日{t["streak_direction"]}'
            f'（{t["streak_shares"]} 股）</td>'
            f'<td>{t["total_shares"]} 股</td></tr>')
    if rows:
        h.append('<table><tr><th>股票</th><th>外資連續</th><th>外資 10 日合計'
                 '</th><th>投信連續</th><th>投信 10 日合計</th></tr>'
                 + "".join(rows) + "</table>")
        h.append(f"<p class=\"small\">覆蓋 {n_ok}／{len(m['cards'])} 張卡片"
                 "（上市）；上櫃卡片因 TPEx 端點問題無法人實數。</p>")
    else:
        h.append("<p>本集無法人籌碼實數（market_data.json 缺失或 T86 抓不到）。"
                 "</p>")
    return "".join(h)


def _sec_b12(m):
    h = ["<h2>十六、財報數字實查（報告補算）</h2>",
         '<p class="small">實查來源：TWSE 個股日本益比／殖利率／股價淨值比'
         '（BWIBBU_ALL，上市）。營收年增／EPS／毛利率實查：MOPS ajax 實測'
         '被安全頁面擋、Yahoo quoteSummary 需 crumb，本版無資料（待辦，見'
         '證據與限制）；節目說法的數字並列於右欄，僅供對照，不判定一致'
         '（節目數字多為預估或畫面值，口徑未必相同）。</p>']
    rows = []
    for s in m["cards"]:
        md = s.get("market_data") or {}
        bw = md.get("bwibbu")
        claims = ("；".join(f'{c["metric"]} {c["value"]}'
                            for c in s["claims"]) or "節目未提基本面數字")
        if bw:
            rows.append(
                f'<tr><td>{esc(s["code"])} {esc(s["name"])}</td>'
                f'<td>{bw["pe"]}</td><td>{bw["yield_pct"]}%</td>'
                f'<td>{bw["pb"]}</td><td>{esc(claims)}</td></tr>')
        else:
            rows.append(
                f'<tr><td>{esc(s["code"])} {esc(s["name"])}</td>'
                f'<td colspan="3">無資料（非上市或 BWIBBU 抓不到）</td>'
                f'<td>{esc(claims)}</td></tr>')
    h.append('<table><tr><th>股票</th><th>本益比</th><th>殖利率</th>'
             '<th>股價淨值比</th><th>節目說法數字（並列對照）</th></tr>'
             + "".join(rows) + "</table>")
    return "".join(h)


def _slide_cell(v):
    """投影片儲存格：缺值（None／空字串／單獨 "-"）顯示 —，其餘原樣。"""
    if v is None:
        return "—"
    s = str(v).strip()
    return "—" if s in ("", "-") else esc(s)


def _sec_slide_tables(m):
    h = ["<h2>十九、投影片數據表（節目投影片數據）</h2>",
         '<p class="small">以下數值皆為<b>節目投影片數據</b>（投影片原文轉錄，'
         '非報告自算）；十四～十六節的 B 類補算（技術指標／法人／財報）'
         '為本報告另行抓取的公開資料，與投影片數據口徑不同，兩者不可'
         '混用。缺值標「—」；投影片未列代號者標「未解析」，不臆測補代號。'
         '</p>']
    tables = m.get("slide_tables") or []
    if not tables:
        h.append("<p>本集未檢出投影片表格。</p>")
        return "".join(h)
    h.append(f"<p>本集檢出投影片表格 <b>{len(tables)}</b> 張，共 "
             f"{sum(len(t.get('rows') or []) for t in tables)} 列。</p>")
    for t in tables:
        title = t.get("title") or "（無標題）"
        cols = list(t.get("columns") or [])
        rows = t.get("rows") or []
        # 投影片本身無代號欄（如 CPO 表僅列名稱）時，補一代號欄，
        # 未解析出代號的列標示「未解析」，不臆測補代號。
        if not any(c in ("股號", "代號") for c in cols):
            cols = ["代號"] + cols
        t0 = t.get("time_s")
        t1 = t.get("time_end_s")
        when = ""
        if t0 is not None:
            when = f"影格時間：{fmt_time(t0)}"
            if t1 is not None and t1 != t0:
                when += f"–{fmt_time(t1)}"
        frames = t.get("source_frames") or []
        h.append(f"<h3>{esc(title)}</h3>")
        h.append(f'<p class="src">{esc(when)}'
                 + (f"｜來源影格 {len(frames)} 張" if frames else "")
                 + "｜節目投影片數據</p>")
        th = "".join(f"<th>{esc(c)}</th>" for c in cols)
        trs = []
        for r in rows:
            cells = []
            for c in cols:
                if c in ("股號", "代號"):
                    code = r.get("code")
                    cells.append("<td>未解析</td>" if not code
                                 else f"<td>{esc(code)}</td>")
                elif c in ("股名", "名稱"):
                    nm = r.get("name") or ""
                    note = r.get("note") or ""
                    cells.append(f"<td>{esc(nm)}"
                                 + (f"（{esc(note)}）" if note else "")
                                 + "</td>")
                else:
                    cells.append(f"<td>{_slide_cell(r.get(c))}</td>")
            trs.append("<tr>" + "".join(cells) + "</tr>")
        h.append('<div class="scroll-x"><table><tr>' + th + "</tr>"
                 + "".join(trs) + "</table></div>")
        h.append(f"<p class=\"small\">共 {len(rows)} 列；"
                 "數值為節目投影片數據。</p>")
    return "".join(h)


def _sec_disciplines(m):
    h = ["<h2>二十、選股紀律（節目說法）</h2>",
         '<p class="small">以下為節目投影片／口述提出的選股規則原文整理，'
         '非報告自訂建議。連結股票指向附表全檔提及清單；附表無該檔時'
         '不設連結、不硬連。</p>']
    logics = m.get("slide_logics") or []
    if not logics:
        h.append("<p>本集未檢出投影片表格。</p>")
        return "".join(h)
    names = m.get("stock_name_by_code") or {}
    codes = m.get("stock_codes") or set()
    for lg in logics:
        title = lg.get("title") or "（無標題）"
        t0 = lg.get("time_s")
        h.append(f"<h3>{esc(title)}</h3>")
        if t0 is not None:
            h.append(f'<p class="src">來源影格時間：{fmt_time(t0)}｜'
                     "節目投影片／口述</p>")
        items = lg.get("items") or []
        if items:
            h.append("<ol>")
            for it in items:
                if isinstance(it, dict):
                    tx = it.get("text") or ""
                    it_t = it.get("time_s")
                    if it.get("source") == "oral":
                        # 口述補充：與投影片萃取區分，標「節目口述」與時間。
                        tag = ("節目口述 " + fmt_time(it_t)
                               if it_t is not None else "節目口述")
                        h.append(f"<li>{esc(tx)}"
                                 f" <span class=\"small\">[{tag}]</span>"
                                 "</li>")
                    else:
                        h.append(f"<li>{esc(tx)}"
                                 + (f" <span class=\"small\">"
                                    f"[{fmt_time(it_t)}]</span>" if it_t is not None
                                    else "")
                                 + "</li>")
                else:
                    h.append(f"<li>{esc(it)}</li>")
            h.append("</ol>")
            if any(isinstance(it, dict) and it.get("source") == "oral"
                   for it in items):
                h.append('<p class="small">標「節目口述」者為節目口頭補充'
                         '（ASR 逐字稿，見 oral_supplements.json），'
                         '非投影片文字。</p>')
        note = lg.get("note") or ""
        if note:
            h.append(f'<p class="small">{esc(note)}</p>')
        linked = lg.get("linked_codes") or []
        if linked:
            parts = []
            for c in linked:
                nm = names.get(c)
                label = f"{c} {nm}" if nm else str(c)
                if c in codes:
                    parts.append(f'<a href="#stock-{esc(c)}">'
                                 f"{esc(label)}</a>")
                else:
                    parts.append(esc(label))
            h.append("<p class=\"small\">連結股票：" + "、".join(parts)
                     + "</p>")
        else:
            h.append("<p class=\"small\">連結股票：無（本條未連結特定股票）"
                     "</p>")
    return "".join(h)


# ------------------------------------------------------------ 全文組裝
def render_html(m):
    d = m["digest"]
    show = m["show"]
    yt = d.get("source_url", "")
    title = d.get("video_title", "")
    prog = d.get("program_date", "")
    dur = d.get("duration_s")
    n_cards = len(m["cards"])
    n_priced = sum(1 for s in m["stocks"]
                   if s["reference_price"] is not None)
    cast_txt = "、".join(m["cast"]) if m["cast"] else (
        "本集未檢出輪換分析師出演" if show.get("analyst_mode") == "rotation_pool"
        else "（本設定無分析師名單）")
    host_txt = show.get("host") or "—"

    toc = ("<p class=\"toc\">" + "｜".join(
        f'<a href="#s{i}">{t}</a>' for i, t in enumerate([
            "盤勢分析", "個股分析", "選股分析", "買賣支撐", "技術面總覽",
            "籌碼面分析", "基本面速覽", "分析師觀點對照", "族群輪動表",
            "催化劑日曆", "術語解釋", "節目時間軸", "可信度說明",
            "技術指標實算", "法人籌碼實數", "財報數字實查",
            "附表", "證據與限制", "投影片數據表", "選股紀律"], start=1)) + "</p>")

    h = [f"""<!DOCTYPE html><html lang="zh-Hant"><head><meta charset="utf-8">
<title>{esc(prog)} {esc(show['display_name'])}完整報告</title>
<style>{CSS}</style></head><body>""",
         f"<h1>{esc(prog)} {esc(show['display_name'])}完整報告</h1>",
         f"<p>{esc(show.get('channel_name') or show['display_name'])}"
         f"・{esc(prog)} 節目"
         f"{'（' + fmt_time(dur) + '）' if dur else ''}<br>"
         f"主持 {esc(host_txt)}／來賓 {esc(cast_txt)}<br>"
         f"節目標題：「{esc(title)}」</p>",
         f"<p>本報告依修正版逐字稿（{m['n_asr_segments']} 段、"
         f"{m['asr_chars']} 字）、畫面 OCR（{m['n_ocr_frames']} 張影格）、"
         f"{len(m['stocks'])} 檔股票配對與摘要整理，分盤勢、個股、選股、"
         "買賣支撐四部分，另附技術面、籌碼面、基本面、觀點對照、族群輪動、"
         "催化劑日曆、術語解釋、時間軸、可信度說明，以及報告補算的技術指標、"
         "法人籌碼、財報數字，另附投影片數據表與選股紀律。所有價位只寫節目"
         "實際提到的，沒提到的就寫沒提及。"
         "</p>",
         f"<p>節目提及股票 <b>{len(m['stocks'])}</b> 檔｜"
         f"{n_priced} 檔有畫面參考價｜口頭詳解卡片 <b>{n_cards}</b> 檔｜"
         f"僅投影片列出 {len(m['slide_only'])} 檔｜投影片數據表 "
         f"{len(m['slide_tables'])} 張（"
         f"{sum(len(t.get('rows') or []) for t in m['slide_tables'])} 列）"
         f"｜選股紀律 {len(m['slide_logics'])} 條"
         + (f"（含口述補充 {m.get('n_oral_supplements', 0)} 條）"
            if m.get("n_oral_supplements") else "")
         + "</p>",
         toc]
    sections = [
        _sec_market(m), _sec_stocks(m), _sec_themes(m), _sec_support(m),
        _sec_technical(m), _sec_chips(m), _sec_fundamentals(m),
        _sec_compare(m), _sec_sectors(m), _sec_catalysts(m),
        _sec_terms(m), _sec_timeline(m), _sec_credibility(m),
        _sec_b10(m), _sec_b11(m), _sec_b12(m),
    ]
    for i, sec in enumerate(sections, start=1):
        h.append(f'<div id="s{i}">{sec}</div>')

    # 附表
    h.append('<div id="s17"><h2>附表：全 '
             f'{len(m["stocks"])} 檔提及清單</h2>'
             '<table><tr><th>代號</th><th>名稱</th><th>市場</th>'
             '<th>首次提及</th><th>來源</th><th>主題脈絡</th><th>觀點</th>'
             '<th>畫面參考價</th><th>提及次數</th></tr>'
             + _stock_table_rows(m["stocks"], yt) + "</table></div>")

    # 證據與限制
    matches = m["matches"]
    gonly = matches.get("gemini_only", [])
    h.append('<div id="s18"><h2>證據與限制</h2>')
    h.append("<p><b>證據</b>：修正版逐字稿 "
             f"{m['n_asr_segments']} 段、畫面 OCR {m['n_ocr_frames']} 張影格、"
             f"{len(m['stocks'])} 檔配對結果、digest 摘要、Gemini "
             f"{len(m['lines'])} 行逐字稿（含 {len(m['slides'])} 則投影片文字、"
             f"{len(m['stock_entries'])} 則股票清單）、影片資訊（"
             f'<a href="{esc(yt)}" target="_blank" rel="noopener">原片連結'
             "</a>）。使用檔案：" + "、".join(
                 f"{k}＝{v}" for k, v in m["files_used"].items()) + "。</p>")
    if m["warnings"]:
        h.append('<div class="warn"><b>警告</b>：<br>' + "<br>".join(
            esc(w) for w in m["warnings"]) + "</div>")
    cov = m["attr"].label_coverage
    h.append("<p><b>方法與限制</b>：</p><ul>"
             "<li>本報告為確定性模板組裝，不新增 Gemini 呼叫、不推論節目"
             "沒說的內容；引述皆為逐字稿／投影片／OCR 原文。</li>"
             f"<li>分析師歸屬：說話人標籤 → 交棒時段 → 投影片標題對應開場"
             f"主題；Gemini 逐字稿 {cov['n_lines']} 行中僅 {cov['n_labeled']} "
             f"行有具名說話人標籤（{cov['pct']}%），其餘為「講者不明」；"
             "交棒切分依據逐字稿「有請／廣告回來…要上場」串場句，區塊為 "
             + "、".join(f"{esc(n)} {fmt_time(s)}–{fmt_time(e)}"
                         for s, e, n in m["attr"].blocks)
             + "；無法歸屬者標「未歸屬」。</li>"
             f"<li>Gemini 清單有、本機未核實（未計入核實數）：{len(gonly)} 檔"
             f"（{', '.join(gonly) if gonly else '無'}），其中含上詮（3363）"
             "等口頭詳解但本地未配對成功者，僅列於此，不寫卡片、不編論點。"
             "</li>"
             "<li>單次提及存疑檔見十三節；名稱為常用詞彙者（如 3167 大量）"
             "可能為用語誤判，見十三節註記。</li>"
             "<li>digest 的 market 欄位本集全標「上櫃」（管線既有問題，"
             "例如 2330 台積電亦被標為上櫃）；本報告的市場別以 TWSE "
             "BWIBBU 名錄校正（有 B 類資料者），未校正者沿用 digest 原值。"
             "</li>"
             "<li>B 類補算（十四～十六節）為本報告用公開資料另行計算，"
             "非節目說法；方法與來源見各節與 market_data.json。營收年增／"
             "EPS／毛利率實查因 MOPS／Yahoo 端點無法穩定抓取，本版無資料"
             "（待辦）。</li>"
             "<li>B13 事後驗證（節目看好股隔日漲跌）需隔日數據，不在本報告"
             "內；驗證腳本見 bin/verify_next_day.py（介面已留，待辦）。"
             "</li>"
             f"<li>十九／二十節投影片數據表與選股紀律：來源為 "
             f"{'evidence/slide_tables.json（A 線萃取）' if m['slide_tables_source'] == 'file' else '以 slide_tables 模組即時解析 OCR' if m['slide_tables_source'] == 'live' else '本集未檢出投影片表格（無 slide_tables.json 且即時解析無結果）'}；"
             "數值皆為節目投影片數據，非報告自算；缺值標「—」，投影片未列"
             "代號者標「未解析」；選股紀律的連結股票僅指向附表已有錨點者。"
             "</li>"
             + (f"<li>二十節口述補充：共 {m.get('n_oral_supplements', 0)} 條，"
                "來源為 evidence/oral_supplements.json（ASR 逐字稿），"
                "逐條標「節目口述」與時間，與投影片萃取區分；無該檔時"
                "二十節僅呈現投影片內容。</li>"
                if m.get("n_oral_supplements") else "")
             + f"<li>節目設定：{esc(show['display_name'])}（{esc(show['key'])}，"
             f"分析師模式 {esc(show.get('analyst_mode', ''))}）；"
             "設定檔見 shows.yaml。</li>"
             "</ul>")
    h.append("<p><b>本報告為獨立研究整理，非投資建議。</b></p>")
    h.append(f"<p class=\"small\">產生時間（UTC）：{m['generated_at_utc']}｜"
             f"build_full_report.py {VERSION}｜節目日期 {esc(prog)}｜"
             f"影片 {esc(m['video_id'])}</p>")
    h.append("</div>")

    # 十九／二十節：投影片數據表／選股紀律
    h.append('<div id="s19">' + _sec_slide_tables(m) + "</div>")
    h.append('<div id="s20">' + _sec_disciplines(m) + "</div>")
    h.append("</body></html>")
    return "".join(h)


# ------------------------------------------------------------ 主程式
def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description="產出單一自包含 HTML 完整報告")
    ap.add_argument("--evidence-dir", required=True,
                    help="evidence/<video_id>/ 目錄")
    ap.add_argument("--digest", required=True, help="digest.json 路徑")
    ap.add_argument("--market-data", default="",
                    help="market_data.json 路徑（B 類，可選）")
    ap.add_argument("--out", required=True, help="輸出 HTML 路徑")
    ap.add_argument("--show", default="",
                    help="節目鍵值（shows.yaml 的 key；預設取 default_show）")
    ap.add_argument("--show-config", default="",
                    help="shows.yaml 路徑（預設：腳本上層目錄／工作目錄）")
    args = ap.parse_args(argv)

    script_dir = Path(__file__).resolve().parent
    cfg_path = args.show_config or _pick([
        script_dir.parent / "shows.yaml",
        Path.cwd() / "shows.yaml",
        script_dir / "shows.yaml",
    ])
    shows, default_show = load_shows(cfg_path)
    show_key = args.show or default_show
    show = shows.get(show_key)
    if show is None:
        log(f"節目 {show_key} 不在設定檔，退回通用版")
        show = shows.get("generic") or {
            "key": "generic", "display_name": "通用節目", "host": "",
            "analyst_mode": "none", "analysts": [], "detect": {}}
    log(f"節目：{show['display_name']}（{show['key']}，"
        f"分析師模式 {show.get('analyst_mode')}）")

    data = load_evidence(args.evidence_dir, args.digest)
    market = {}
    if args.market_data:
        mp = Path(args.market_data)
        if mp.exists():
            market = _load_json(mp)
            log(f"B 類資料：{mp}（"
                f"{market.get('coverage', {})}）")
        else:
            log(f"B 類資料缺失：{mp}，B10–B12 將標無資料")
    else:
        log("未傳 --market-data，B10–B12 將標無資料")

    model = build_model(data, show, market)
    log(f"卡片 {len(model['cards'])} 檔／僅投影片列出 "
        f"{len(model['slide_only'])} 檔／合計 {len(model['stocks'])} 檔；"
        f"投影片數據表 {len(model['slide_tables'])} 張／選股紀律 "
        f"{len(model['slide_logics'])} 條（來源："
        f"{model['slide_tables_source']}）；"
        f"實際出演：{','.join(model['cast']) or '無'}；"
        f"交棒區塊：{[(s, e, n) for s, e, n in model['attr'].blocks]}")
    html = render_html(model)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")
    log(f"寫出 {out}（{out.stat().st_size} 位元組）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
