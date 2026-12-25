#!/usr/bin/env python3
"""全報告生成器（VIDEO-AI，確定性模板組裝，NT$0、不新增 Gemini 呼叫）。

輸入：當集 evidence/<video_id>/（修正版 ASR、修正版 OCR、
stock_matches、Gemini 兩段摘要 raw JSON、yt-dlp-dump.json）
＋ digest.json（公開摘要）＋ market_data.json（B 類，可選）
＋ shows.yaml（節目設定檔，--show 選擇）。
輸出：單一自包含 HTML（內嵌 CSS、不依賴外部檔案）。

章節（見 docs/full-report-design.md；v1.1.6 節標題改寫為人話；
v1.1.7 僅提及卡片改列名單、引述去重、§3 空邏輯兜底）：
  一 今天大盤怎麼了／二 個股怎麼講／三 選股邏輯是什麼／四 買賣價位在哪裡
  五 技術面怎麼說／六 誰在買、誰在賣／七 公司體質怎麼樣／八 分析師看法一致嗎
  九 哪些族群在輪動／十 接下來有什麼事／十一 這些詞是什麼意思／十二 節目時間軸
  十三 這些數字能信嗎／十四 技術指標算出來怎樣／十五 法人實際買賣多少
  十六 財報數字實際多少（以上 B 類皆標明「報告補算」，非節目說法）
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

VERSION = "1.1.7"

# 節標題單一來源（v1.1.6 人味修正 (e)）：TOC（render_html）與各節 <h2>
# 皆引用此表，改標題只改一處。B 類三節（十四～十六）保留「（報告補算）」
# 標記、十九節保留「（節目投影片數據）」、二十節保留「（節目說法）」，
# 不可拿掉（區分節目說法與報告補算／投影片數據）。
SECTION_NUMERALS = ["一", "二", "三", "四", "五", "六", "七", "八", "九", "十",
                    "十一", "十二", "十三", "十四", "十五", "十六", "十七",
                    "十八", "十九", "二十"]
SECTION_TITLES = [
    "今天大盤怎麼了", "個股怎麼講", "選股邏輯是什麼", "買賣價位在哪裡",
    "技術面怎麼說", "誰在買、誰在賣", "公司體質怎麼樣",
    "分析師看法一致嗎", "哪些族群在輪動", "接下來有什麼事",
    "這些詞是什麼意思", "節目時間軸", "這些數字能信嗎",
    "技術指標算出來怎樣（報告補算）", "法人實際買賣多少（報告補算）",
    "財報數字實際多少（報告補算）", "附表：全檔提及清單",
    "證據與限制", "投影片數據表（節目投影片數據）",
    "選股紀律（節目說法）",
]


def _sec_h2(n):
    """第 n 節（1-based）的 <h2>：中文數字＋SECTION_TITLES 單一來源。"""
    return f"<h2>{SECTION_NUMERALS[n - 1]}、{SECTION_TITLES[n - 1]}</h2>"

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


def _clean_context(ctx):
    """主題脈絡清洗（2026-12-25 自檢 24-16）：截斷的投影片表頭碎片
    （如「收盤價（元」缺右括號）不是主題，改歸「節目內容提及」；
    其他脈絡原樣保留。"""
    if not ctx:
        return "節目內容提及"
    if "收盤價" in ctx and "（" in ctx and "）" not in ctx:
        return "節目內容提及"
    return ctx

PRICE_KWS = ("支撐", "壓力", "買點", "停損", "停利", "低點", "高點",
             "目標價", "月線", "季線", "五日線")
# 卡片「風險／提醒」引述抽取用（2026-12-25 自檢新增）：只抽該檔逐字稿行
# 含下列關鍵詞者，原文引述、不改寫；無則該欄不顯示，不編造。
RISK_KWS = ("小心", "風險", "不要追", "跌破", "停損", "套牢", "追高",
            "避開", "保守", "回檔", "修正", "觀望", "留意")
MARKET_KWS = ("指數", "大盤", "支撐", "壓力", "第二隻腳", "空頭", "多頭",
              "資金", "月線", "季線", "底部", "打底", "外資", "空單")
# 開場引述篩選關鍵詞（_sec_market 與 _focus_html 共用；v1.1.6 導語用）。
OPEN_LINE_KWS = ("跌", "漲", "點", "外資", "晶片", "輝達", "信心", "主流",
                 "月線", "空單", "買超")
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
            else:
                # 即時解析跑過但無結果時留一則診斷警告（非報錯）：區分
                # 「本集無表」與「OCR 無資料／解析未命中」，2026-12-24 集
                # 即因此無法事後判斷未檢出原因。
                data["warnings"].append(
                    "投影片表格即時解析：掃描 "
                    f"{len(ocr_results)} 張影格 OCR，未檢出表格"
                    "（無 slide_tables.json；僅供診斷）")
        except Exception as e:  # noqa: BLE001
            # 模組缺失或解析失敗皆視為未檢出，不中斷報告產生。
            data["warnings"].append(f"投影片表格即時解析失敗：{e}")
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
        # 風險／提醒引述：該檔逐字稿行含 RISK_KWS 者，原文呈現（至多 3 條）；
        # 無則不顯示，不編造。
        risk_lines = [ln for ln in tlines
                      if any(k in ln["text"] for k in RISK_KWS)][:3]
        stocks.append({
            "code": code, "name": name, "market": s.get("market", ""),
            "market_display": (
                (market.get("stocks", {}) or {}).get(code, {}).get("exchange")
                or s.get("market", "")),
            "context": _clean_context(s.get("context", "節目內容提及")),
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
            "risk_lines": risk_lines,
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

    # B 類市場資料缺漏摘要進警告（見十八節）：只列非逐檔原因，
    # 逐檔「股價無資料」只計數，避免警告區被數十條洗版。
    _mfail = (market or {}).get("failures") or []
    _mfail_main = [f for f in _mfail
                   if not re.match(r"^\d{4} 股價無資料$", f)]
    _mfail_stock = len(_mfail) - len(_mfail_main)
    if _mfail_main:
        data["warnings"].append(
            "B 類市場資料缺漏：" + "；".join(_mfail_main)
            + (f"；另有 {_mfail_stock} 檔股價無資料。"
               if _mfail_stock else ""))
    elif _mfail_stock:
        data["warnings"].append(
            f"B 類市場資料：{_mfail_stock} 檔股價無資料。")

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
.toc{position:sticky;top:0;background:#fff;padding:8px 0;z-index:5;border-bottom:1px solid #ddd}
@media (max-width:700px){h1{font-size:22px}h2{font-size:18px}body{padding:16px}table{font-size:13px}th,td{padding:5px 6px}}
.scroll-x{overflow-x:auto;margin:10px 0}
.scroll-x table{margin:0;white-space:nowrap}
.src{font-size:13px;color:#555}
"""

def _has_viewpoint(s):
    """有獨立論點：digest 的 Gemini 觀點非「僅提及」。
    「僅提及」表示該檔在節目中只被點名、未給方向判斷。判定只認
    viewpoint 欄位，不另設字數／行數門檻——逐字稿行數、風險行、
    價位引述皆不可作論點代理，實證：5287「數字」為常用詞誤配
    （其風險行亦為同一誤配句）、3167「大量」同理；3044 健鼎／
    6213 聯茂雖有「土洋同買」事實句，仍無立場與條件，故亦屬僅提及。
    （v1.1.7：§2 僅提及卡片改列名單、焦點盒與頁首計數的判定口徑。）"""
    return not (s.get("viewpoint") or "").startswith("僅提及")


def _card_html(s, show, with_market=True, seen_quotes=None):
    """單張卡片。seen_quotes（v1.1.7）：§2 全節共用的「已出現引述原文
    → 代號 名稱」對照；僅當某卡片的口述摘錄「全部」皆已在更早的卡片
    出現時，才以指路句取代重貼（同一句原話同時點名多檔，如 6690／
    8272 與 7765 共用 [22:14] 一句）；部分重複者保留——該句亦是本檔
    的證據，卡片保持自足。價位／風險引述若與本卡已顯示的口述摘錄
    逐字重複，亦略去不重貼（價位全數重複時改指「見上方口述摘錄」，
    不可落入「節目未提及具體買賣價位」的錯誤分支）。
    B 類補算「未納入抓取範圍」註：v1.1.7 起逐卡註記取消，改由 §2
    節末一句統一交代（見 _sec_stocks），卡片不再重貼樣板句。"""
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
    shown_texts = set()
    if s["excerpts"]:
        # 窄版去重：全部重複才指路；部分重複保留（見 docstring）。
        if seen_quotes is not None:
            dups = [ln for ln in s["excerpts"]
                    if ln["text"] in seen_quotes]
            if dups and len(dups) == len(s["excerpts"]):
                dup_from = seen_quotes[dups[0]["text"]]
                parts.append(f'<p class="small">口述摘錄與 '
                             f'{esc(dup_from)} 相同（同一句原話同時點名'
                             f'多檔），見該卡片。</p>')
            else:
                parts.append("<p><b>口述摘錄</b>（Gemini 逐字稿原文）：</p>")
                for ln in s["excerpts"]:
                    parts.append(f'<p class="quote">[{fmt_time(ln["time_s"])}] '
                                 f'{esc(ln["text"])}</p>')
                    shown_texts.add(ln["text"])
                    seen_quotes.setdefault(
                        ln["text"], f'{s["code"]} {s["name"]}')
        else:
            parts.append("<p><b>口述摘錄</b>（Gemini 逐字稿原文）：</p>")
            for ln in s["excerpts"]:
                parts.append(f'<p class="quote">[{fmt_time(ln["time_s"])}] '
                             f'{esc(ln["text"])}</p>')
                shown_texts.add(ln["text"])
    elif s["stock_list_entry"]:
        parts.append('<p class="small">口述摘錄：逐字稿未逐字點名，僅 Gemini '
                     '股票清單標示「口述、畫面」。以下為投影片標題／畫面文字。'
                     '</p>')
    # 價位相關引述：略去與本卡已顯示口述摘錄逐字重複者。
    pq_shown = [ln for ln in s["price_quotes"]
                if ln["text"] not in shown_texts]
    if pq_shown:
        parts.append("<p><b>價位相關引述</b>（節目說法原文）：</p>")
        for ln in pq_shown:
            parts.append(f'<p class="quote">[{fmt_time(ln["time_s"])}] '
                         f'{esc(ln["text"])}</p>')
    elif s["price_quotes"]:
        # 全數重複：價位句仍在上方口述摘錄中，不可落入「未提及」分支。
        parts.append("<p><b>價位相關引述</b>：見上方口述摘錄（已列出，"
                     "不重複）。</p>")
    else:
        parts.append("<p><b>價位</b>：節目未提及具體買賣價位。</p>")
    # 風險／提醒：略去與本卡已顯示口述摘錄逐字重複者；全數重複時
    # 整段省略（該句仍在上方口述摘錄中，不遺失資訊）。
    risk_shown = [ln for ln in (s.get("risk_lines") or [])
                  if ln["text"] not in shown_texts]
    if risk_shown:
        parts.append("<p><b>節目提到的風險／提醒</b>（原文引述）：</p>")
        for ln in risk_shown:
            parts.append(f'<p class="quote">[{fmt_time(ln["time_s"])}] '
                         f'{esc(ln["text"])}</p>')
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
    # v1.1.7：無 market_data 時不再逐卡貼 B 類補算樣板註，改由 §2 節末
    # 一句統一交代（見 _sec_stocks）；此處刻意不留任何段落。
    parts.append("</div>")
    return "".join(parts)


def _d(x):
    """指標顯示：None 顯示為 —。"""
    return "—" if x is None else x


def _institutional_figures(inst):
    """T1：法人數據單一格式化入口——§2 卡片與十五節共用同一份數據、
    同一套文字，避免兩處各自格式化再度分歧（12/24 集曾出現卡片寫
    「T86 無此代號資料」、十五節卻列出同 16 檔數據的矛盾）。
    無 source 時回傳 None。回傳：foreign_streak／foreign_total／
    trust_streak／trust_total（十五節表格四格）與 card_line（卡片段落
    原文，格式與舊版一致）。"""
    if not (inst or {}).get("source"):
        return None
    f, t = inst["foreign"], inst["trust"]
    return {
        "foreign_streak": (f'{f["streak_days"]} 日{f["streak_direction"]}'
                           f'（{f["streak_shares"]} 股）'),
        "foreign_total": f'{f["total_shares"]} 股',
        "trust_streak": (f'{t["streak_days"]} 日{t["streak_direction"]}'
                         f'（{t["streak_shares"]} 股）'),
        "trust_total": f'{t["total_shares"]} 股',
        "card_line": (f'外資連續 {f["streak_days"]} 日{f["streak_direction"]}'
                      f'（{f["streak_shares"]} 股；10 日合計 '
                      f'{f["total_shares"]} 股）｜投信連續 '
                      f'{t["streak_days"]} 日{t["streak_direction"]}（'
                      f'{t["streak_shares"]} 股；10 日合計 '
                      f'{t["total_shares"]} 股）'),
    }


def _check_institutional_consistency(model, html):
    """T1：組裝後自檢——每張有法人數據的卡片，其外資 10 日合計數字
    必須同時出現在 §2 卡片區與十五節表格區；任一處缺失即回傳該代號。
    只供 main() 記 log，不中斷產製。數字比對為啟發式（以外資 10 日
    合計字串為錨），大數重複時可能誤判為通過，不以此為唯一校驗。
    v1.1.7：僅檢視實際列為卡片者（有獨立論點）；僅口頭提及者
    （無卡片）的法人數據仍在十五節全表，不列入本檢查。"""
    # v1.1.6：節標題已人話化，改以錨點定位（舊版以「十五、法人籌碼實數」定位）。
    sec15 = html.find('id="s15"')
    before, after = (html[:sec15], html[sec15:]) if sec15 >= 0 else (html, "")
    bad = []
    for s in model["cards"]:
        if not _has_viewpoint(s):
            continue
        md = s.get("market_data") or {}
        fig = _institutional_figures(md.get("institutional") or {})
        if not fig:
            continue
        total = fig["foreign_total"]
        if total not in before or total not in after:
            bad.append(s["code"])
    return bad


def _check_crossref_consistency(model, html):
    """v1.1.6 (d)：組裝後自檢——指路句收斂的錨點校驗（只記 log、不中斷產製）。
    檢查三項，皆以節錨點 id="sN" 切區、字串出現與否判定：
    - Gemini-only 名單須在十三節、不得全文重列於十八節；
    - 說話人標籤覆蓋率數字須在八節（warn 內）、十八節只寫「見八節」；
    - 有基本面數字主張的卡片，其 claims 原文不得重現於十六節右欄
      （十六節右欄已改為「見七節」指路）。
    比對皆為啟發式，不以此為唯一校驗。"""
    def _region(a, b):
        i = html.find(f'id="{a}"')
        j = html.find(f'id="{b}"', i + 1) if i >= 0 else -1
        return html[i:j] if i >= 0 and j > i else ""

    bad = []
    gonly = (model["matches"].get("gemini_only") or [])
    s13, s18 = _region("s13", "s14"), _region("s18", "s19")
    if gonly:
        joined = ", ".join(gonly)
        if joined not in s13:
            bad.append("Gemini-only 名單未出現在十三節")
        if joined in s18:
            bad.append("Gemini-only 名單仍全文重列於十八節")
    cov = model["attr"].label_coverage
    cov_txt = f"{cov['n_labeled']} 行有具名說話人標籤"
    s8 = _region("s8", "s9")
    if cov_txt not in s8:
        bad.append("說話人標籤覆蓋率未出現在八節")
    if "見八節" not in s18:
        bad.append("十八節未指路八節")
    if cov_txt in s18:
        bad.append("說話人標籤覆蓋率仍重列於十八節")
    s16 = _region("s16", "s17")
    for s in model["cards"]:
        if not s["claims"]:
            continue
        claims_txt = "；".join(f'{c["metric"]} {c["value"]}'
                               for c in s["claims"])
        if claims_txt in s16:
            bad.append(f"{s['code']} 基本面數字仍重列於十六節")
            break
    return bad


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
    fig = _institutional_figures(inst)  # T1：與十五節共用同一格式化入口
    if fig:
        out.append(f'<p><b>法人籌碼實數</b>（{esc(inst["source"])}，'
                   f'{inst["n_days"]} 個交易日）：{fig["card_line"]}</p>')
    else:
        out.append(f'<p><b>法人籌碼實數</b>：無資料（'
                   f'{esc(inst.get("reason", ""))}）。</p>')
    bw = md.get("bwibbu")
    if bw:
        # None 顯示為「無資料」，不外洩原始 None（2026-12-25 自檢 24-7）。
        pe = bw["pe"] if bw["pe"] is not None else "無資料"
        yld = (f"{bw['yield_pct']}%" if bw["yield_pct"] is not None
               else "無資料")
        pb = bw["pb"] if bw["pb"] is not None else "無資料"
        out.append(f'<p><b>財報數字實查</b>：本益比 {pe}｜殖利率 '
                   f'{yld}｜股價淨值比 {pb}（TWSE '
                   'BWIBBU；營收年增／EPS／毛利率實查無資料，見十六節）'
                   '</p>')
    else:
        out.append('<p><b>財報數字實查</b>：無資料。</p>')
    out.append("</div>")
    return "".join(out)


def _stock_table_rows(stocks, link_base, show_split=False):
    """附表列。T2：show_split 時加口述提及（n_asr）／畫面提及（n_ocr）
    兩欄（取自 stock_matches 分來源計次）；該檔無分來源計次時標「—」，
    不寫 0 次。"""
    rows = []
    for s in stocks:
        ref = s["reference_price"] if s["reference_price"] is not None else "—"
        t = int(s["first_mentioned_s"]) if s["first_mentioned_s"] else 0
        # 存疑標記：單次提及（confidence single-suspect）或名稱為常用詞彙
        # （AMBIGUOUS_NAMES，如 3167 大量）；圖例見附表下方。
        flag = (" ⚠存疑" if s.get("confidence") == "single-suspect"
                or s.get("name") in AMBIGUOUS_NAMES else "")
        if show_split:
            if (s.get("n_asr", 0) + s.get("n_ocr", 0)) > 0:
                split_cells = f"<td>{s['n_asr']}</td><td>{s['n_ocr']}</td>"
            else:
                split_cells = "<td>—</td><td>—</td>"
        else:
            split_cells = ""
        rows.append(
            f'<tr id="stock-{esc(s["code"])}"><td>{esc(s["code"])}</td>'
            f'<td>{esc(s["name"])}{flag}</td>'
            f'<td>{esc(s["market_display"])}</td>'
            f'<td><a href="{esc(link_base)}&t={t}s" target="_blank" '
            f'rel="noopener">{esc(s["first_mentioned"] or "")}</a></td>'
            f'<td>{esc(", ".join(s["sources"]))}</td>'
            f'<td>{esc(s["context"])}</td><td>{esc(s["viewpoint"])}</td>'
            f'<td>{ref}</td><td>{s["n_mentions"]}</td>{split_cells}</tr>')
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
        k in ln["text"] for k in OPEN_LINE_KWS)]
    h = [_sec_h2(1),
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
    # v1.1.7：只為有獨立論點的股票列卡片（_has_viewpoint：Gemini 觀點
    # 非「僅提及」）；僅口頭提及、無獨立論點者只列名單（見本節末），
    # 不編論點、不佔卡片版面——落實檔頭鐵律「口頭內容薄的股票只列名單」。
    h = [_sec_h2(2),
         "<p class=\"small\">本節只為有獨立論點的股票列卡片（Gemini 觀點"
         "非「僅提及」者）；僅口頭提及、無獨立論點者只列名單，不編論點；"
         "無口述摘錄者僅列投影片／畫面提及。立場標籤依 digest 的 Gemini "
         "觀點分類；畫面價為播出時投影片價位，非即時行情。</p>"]
    view_cards = [s for s in m["cards"] if _has_viewpoint(s)]
    noview = [s for s in m["cards"] if not _has_viewpoint(s)]
    by_analyst = defaultdict(list)
    for s in view_cards:
        by_analyst[s["analyst"] or "未歸屬"].append(s)
    order = [n for n in m["cast"] if n in by_analyst]
    order += [n for n in by_analyst if n not in order]
    seen_quotes = {}
    for name in order:
        h.append(f"<h3>{esc(name)}</h3>")
        for s in by_analyst[name]:
            h.append(_card_html(s, m["show"], seen_quotes=seen_quotes))
    if not view_cards:
        h.append("<p>本集無有獨立論點的口頭詳解股票。</p>")
    # 僅口頭提及、無獨立論點：只列名單（與僅投影片列出同格式，不編論點）。
    if noview:
        h.append("<h3>僅口頭提及、無獨立論點（只列名單，不編論點）</h3>")
        groups = defaultdict(list)
        for s in noview:
            groups[s["context"]].append(s)
        for ctx in sorted(groups, key=lambda c: -len(groups[c])):
            items = []
            for s in sorted(groups[ctx], key=lambda x: x["code"]):
                ref = (f"（畫面價{s['reference_price']}）"
                       if s["reference_price"] is not None else "")
                items.append(f"{esc(s['code'])} {esc(s['name'])}{ref}")
            h.append(f"<p><b>{esc(ctx)}</b>：{'、'.join(items)}</p>")
    # 僅投影片列出：依主題脈絡分組，只列名單；無則一句話帶過（v1.1.6 (c)，
    # 舊版 slide_only 為空時 h3 仍出現、名單空白）。
    if m["slide_only"]:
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
    else:
        h.append("<p>本集無僅投影片列出者。</p>")
    # v1.1.7：B 類補算「未納入抓取範圍」註改由節末一句統一交代，
    # 不再逐卡重貼（見 _card_html）。
    n_no_md = sum(1 for s in view_cards if not s.get("market_data"))
    if n_no_md:
        if m.get("market"):
            h.append("<p><b>B 類補算</b>：本節有卡片未附技術指標／法人／"
                     "財報補算，皆為未納入本次公開資料抓取範圍者（範圍規則"
                     "見十四節），不逐卡重述。</p>")
        else:
            h.append("<p><b>B 類補算</b>：本次未附 B 類市場資料，本節卡片"
                     "皆無技術指標／法人／財報補算。</p>")
    return "".join(h)


def _sec_themes(m):
    h = [_sec_h2(3),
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
    # v1.1.7 空邏輯節兜底：本節目前不產出操作邏輯條目（須語意歸納，
    # 模板做不到，見 template-distill.md）；未檢出結構化選股邏輯時
    # 明說，避免名單被誤讀為邏輯。
    if not m.get("slide_logics"):
        h.append("<p>本節僅按分析師歸屬與主題列出名單；本集投影片／口述"
                 "未檢出結構化選股邏輯（二十節為空），故本節不另編操作邏輯"
                 "——各檔的條件與提醒見二節卡片，操作紀律引述見一節。</p>")
    return "".join(h)


def _sec_support(m):
    h = [_sec_h2(4),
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
        # 引述截斷 60 字：完整引述見卡片；本節只列價位或位置。
        _tx = ln["text"][:60] + ("…" if len(ln["text"]) > 60 else "")
        rows.append(f'<tr><td>加權指數</td><td>{esc(_tx)}'
                    f'</td><td>口述 [{fmt_time(ln["time_s"])}]</td></tr>')
    for s in m["cards"]:
        if s["price_quotes"]:
            q = "；".join(
                f"[{fmt_time(ln['time_s'])}] {ln['text'][:60]}"
                + ("…" if len(ln['text']) > 60 else "")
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
    # T3：同節引述取自 Gemini 逐字稿，與修正版 ASR 為不同轉錄來源；
    # 兩邊各計一次並列對照，ASR 計得 0 次但 Gemini 引述有出現時不再
    # 自相矛盾（12/24 集實證：ASR 把「月線」誤為「異業線」／「軍線」、
    # 「季線」誤為「紀憲」，ASR 計次為 0，但 Gemini 引述明明有月線／
    # 季線；舊版只列 ASR 計次，讀者看到「月線 0 次」與引述打架）。
    gem_text = " ".join(ln["text"] for ln in m["lines"])
    counts_gem = count_keywords(gem_text, kws)
    h = [_sec_h2(5),
         "<p class=\"small\">分析師的技術判讀集中整理；以下皆為「節目說法」，"
         "非本報告的獨立判斷。關鍵詞次數分兩欄對照：修正版 ASR（"
         f"{m['asr_chars']} 字）／Gemini 逐字稿（{len(gem_text)} 字），"
         "兩者為不同轉錄來源、口徑不同；ASR 計次可能因同音誤認而偏低，"
         "同節引述取自 Gemini 逐字稿，以 Gemini 次數為準。</p>",
         "<p><b>逐字稿關鍵詞次數</b>（ASR 次數／Gemini 次數）：" + "、".join(
             f"{k} {v}／{counts_gem[k]} 次" for k, v in counts.items()) + "</p>"]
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
    h = [_sec_h2(6),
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
    h = [_sec_h2(7),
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
        h.append('<p class="small">以上數字為節目說法（多為預估或畫面值），'
                 '實查對照見十六節。</p>')
    else:
        h.append("<p>本集無節目提到的個股基本面數字。</p>")
    return "".join(h)


def _sec_compare(m):
    h = [_sec_h2(8)]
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
    h = [_sec_h2(9),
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
    # v1.1.6 (c)：無族群行且無主流引述時舊版只剩 h2＋小字說明，補兜底句。
    if not rows and not main_lines:
        h.append("<p>本集無可歸類的族群／主流引述。</p>")
    return "".join(h)


def _sec_catalysts(m):
    h = [_sec_h2(10),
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
    h = [_sec_h2(11),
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
    h = [_sec_h2(12),
         "<p class=\"small\">每個重點討論在影片的幾分幾秒，點時間可跳回原片。"
         "時間軸列的是引述／段落開始時間，非首次提及時間；僅列重點引述。"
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
    # v1.1.6 (c)：極端空集時舊版只剩表頭＋0 行，補兜底句。
    if rows:
        h.append('<table><tr><th>時間</th><th>重點</th><th>說明</th></tr>'
                 + "".join(rows) + "</table>")
    else:
        h.append("<p>本集無可列入時間軸的重點引述。</p>")
    return "".join(h)


def _sec_credibility(m):
    matches, stats = m["matches"], m["stats"]
    h = [_sec_h2(13)]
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
        ("口頭詳解卡片",
         f"{sum(1 for s in m['cards'] if _has_viewpoint(s))} 檔"),
        ("僅口頭提及、無獨立論點",
         f"{sum(1 for s in m['cards'] if not _has_viewpoint(s))} 檔"),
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
    h.append(f'<p class="small">哪些數字能信：digest 的 {len(m["stocks"])} 檔'
             '為本地 ASR／OCR 雙線核實；Gemini 觀點分類僅供對照；畫面參考價為'
             '播出時表格價位，非即時行情；單次提及與 Gemini-only 檔宜以首次提及'
             '上下文確認；節目未提及的價位與目標價，本報告一律不編。</p>')
    return "".join(h)


def _sec_b10(m):
    h = [_sec_h2(14),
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
        if not m["market"]:
            h.append("<p>本集無技術指標實算資料（未提供 market_data.json）。"
                     "</p>")
        else:
            cov = (m["market"].get("coverage") or {})
            h.append("<p>本集無技術指標實算資料（市場資料檔抓取範圍 "
                     f"{cov.get('n_requested', 0)} 檔，其中 "
                     f"{cov.get('n_with_prices', 0)} 檔有股價；"
                     "本集卡片皆無股價資料，原因見十八節警告）。"
                     "</p>")
    return "".join(h)


def _sec_b11(m):
    h = [_sec_h2(15),
         '<p class="small">資料來源：TWSE 三大法人買賣超日報 T86（上市），'
         '最近 10 個交易日；上櫃 TPEx 法人端點實測無法穩定抓取，標無資料。'
         '張數＝股數；連買／連賣為自最新日往回連續同方向天數。</p>']
    rows, n_ok = [], 0
    for s in m["cards"]:
        md = s.get("market_data")
        inst = (md or {}).get("institutional") or {}
        fig = _institutional_figures(inst)  # T1：與卡片共用同一格式化入口
        if not fig:
            continue
        n_ok += 1
        rows.append(
            f'<tr><td>{esc(s["code"])} {esc(s["name"])}</td>'
            f'<td>{fig["foreign_streak"]}</td>'
            f'<td>{fig["foreign_total"]}</td>'
            f'<td>{fig["trust_streak"]}</td>'
            f'<td>{fig["trust_total"]}</td></tr>')
    if rows:
        h.append('<table><tr><th>股票</th><th>外資連續</th><th>外資 10 日合計'
                 '</th><th>投信連續</th><th>投信 10 日合計</th></tr>'
                 + "".join(rows) + "</table>")
        h.append(f"<p class=\"small\">覆蓋 {n_ok}／{len(m['cards'])} 張卡片；"
                 "其餘為上櫃（TPEx 法人端點無法穩定抓取）或未納入 B 類抓取範圍。"
                 "</p>")
    else:
        if not m["market"]:
            h.append("<p>本集無法人籌碼實數（未提供 market_data.json）。"
                     "</p>")
        else:
            fails = (m["market"].get("failures") or [])
            inst_fail = next((f for f in fails
                              if f.startswith("institutional_listed")), "")
            if inst_fail:
                h.append("<p>本集無法人籌碼實數（"
                         + esc(inst_fail) + "）。</p>")
            else:
                h.append("<p>本集無法人籌碼實數（卡片皆為上櫃，TPEx 法人"
                         "端點無法穩定抓取，或未納入 B 類抓取範圍）。"
                         "</p>")
    return "".join(h)


def _sec_b12(m):
    h = [_sec_h2(16),
         '<p class="small">實查來源：TWSE 個股日本益比／殖利率／股價淨值比'
         '（BWIBBU_ALL，上市）。營收年增／EPS／毛利率實查：MOPS ajax 實測'
         '被安全頁面擋、Yahoo quoteSummary 需 crumb，本版無資料（待辦，見'
         '證據與限制）；節目說法的數字見七節，僅供對照，不判定一致'
         '（節目數字多為預估或畫面值，口徑未必相同）。</p>']
    rows = []
    for s in m["cards"]:
        md = s.get("market_data") or {}
        bw = md.get("bwibbu")
        # v1.1.6 (d)：右欄改指路七節（主呈現處為七節基本面表），不再重貼
        # claims 原文；無 claims 者仍寫「節目未提基本面數字」。
        claims = "見七節" if s["claims"] else "節目未提基本面數字"
        if bw:
            # None 顯示為「無資料」，不外洩原始 None（2026-12-25 自檢 24-7）。
            pe = bw["pe"] if bw["pe"] is not None else "無資料"
            yld = (f"{bw['yield_pct']}%" if bw["yield_pct"] is not None
                   else "無資料")
            pb = bw["pb"] if bw["pb"] is not None else "無資料"
            rows.append(
                f'<tr><td>{esc(s["code"])} {esc(s["name"])}</td>'
                f'<td>{pe}</td><td>{yld}</td>'
                f'<td>{pb}</td><td>{esc(claims)}</td></tr>')
        else:
            # 原因依市場別區分：上市股無資料是未納入抓取範圍，不是非上市
            # （2026-12-25 自檢 24-17）。
            if s.get("market") == "上市":
                reason = "無資料（未納入本次公開資料抓取範圍）"
            elif s.get("market") == "上櫃":
                reason = "無資料（上櫃：BWIBBU 僅含上市）"
            else:
                reason = "無資料（BWIBBU 抓不到）"
            rows.append(
                f'<tr><td>{esc(s["code"])} {esc(s["name"])}</td>'
                f'<td colspan="3">{reason}</td>'
                f'<td>{esc(claims)}</td></tr>')
    h.append('<table><tr><th>股票</th><th>本益比</th><th>殖利率</th>'
             '<th>股價淨值比</th><th>節目說法數字（見七節）</th></tr>'
             + "".join(rows) + "</table>")
    return "".join(h)


def _slide_cell(v):
    """投影片儲存格：缺值（None／空字串／單獨 "-"）顯示 —，其餘原樣。"""
    if v is None:
        return "—"
    s = str(v).strip()
    return "—" if s in ("", "-") else esc(s)


def _sec_slide_tables(m):
    tables = m.get("slide_tables") or []
    if not tables:
        # T6：投影片結構化表格為空時不留空白節——改列十二節時間軸已有
        # 的含數字投影片文字（非表格形式），並標明與表格轉錄的區別；
        # 十二節也無含數字投影片文字時才維持「未檢出」。
        numbered, seen = [], set()
        for sl in m.get("slides") or []:
            tx = (sl.get("text") or "").strip()
            if not tx or not any(ch.isdigit() for ch in tx) or tx in seen:
                continue
            seen.add(tx)
            numbered.append(sl)
        if not numbered:
            # 空節時引言不承諾內容（2026-12-25 自檢 24-12）。
            return (_sec_h2(19)
                    + "<p>本集未檢出投影片表格，故本節無內容。</p>")
        yt = m["digest"].get("source_url", "")
        h = [_sec_h2(19),
             '<p class="small">本集未檢出<b>結構化投影片表格</b>，故無表格'
             '轉錄；以下為十二節時間軸已列的<b>含數字投影片文字</b>（非表格'
             '形式，投影片原文轉錄，非報告自算），供對照投影片數字。</p>',
             "<ul>"]
        for sl in numbered[:20]:
            t = sl.get("time_s")
            if t is not None and yt:
                when = (f'<a href="{esc(yt)}&t={int(t)}s" target="_blank" '
                        f'rel="noopener">{fmt_time(t)}</a>')
            elif t is not None:
                when = fmt_time(t)
            else:
                when = ""
            h.append(f"<li>[{when}] {esc(sl['text'][:200])}</li>")
        h.append("</ul>")
        if len(numbered) > 20:
            h.append(f'<p class="small">另有 {len(numbered) - 20} 則含數字'
                     '投影片文字未列出，見十二節時間軸。</p>')
        return "".join(h)
    h = [_sec_h2(19),
         '<p class="small">以下數值皆為<b>節目投影片數據</b>（投影片原文轉錄，'
         '非報告自算）；十四～十六節的 B 類補算（技術指標／法人／財報）'
         '為本報告另行抓取的公開資料，與投影片數據口徑不同，兩者不可'
         '混用。缺值標「—」；投影片未列代號者標「未解析」，不臆測補代號。'
         '</p>']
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
    logics = m.get("slide_logics") or []
    if not logics:
        # T6：空節時指路十九節（該節可能已列含數字投影片文字），不留
        # 空白節；十九節亦無內容時，該節會如實寫未檢出。
        return (_sec_h2(20)
                + "<p>本集未檢出投影片表格，故本節無選股紀律內容；"
                "投影片數字見十九節。</p>")
    h = [_sec_h2(20),
         '<p class="small">以下為節目投影片／口述提出的選股規則原文整理，'
         '非報告自訂建議。連結股票指向附表全檔提及清單；附表無該檔時'
         '不設連結、不硬連。</p>']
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
def _focus_html(m):
    """3 分鐘結論（v1.1.6 人味修正 (a)，前身「本集焦點」）：報告頂部的
    結論句盒，每句皆拼現有模型欄位，不寫新論點、不編價位。
    句源對照：
    - 主軸句：stocks 的 context 計數＋viewpoint（看多檔數）
    - 開場定調：_sec_market 同款開場引述（OPEN_LINE_KWS 篩選的第一則）
    - 談最多：stocks 的 n_asr／n_ocr／n_mentions（T2 口徑）
    - 方向句：stocks 的 viewpoint 分布（與三節末段同一句話）
    - 價位句：stocks 的 reference_price 有無＋有獨立論點的 cards 張數
      （v1.1.7；僅提及者另計，與二節一致）
    - 分級句：digest.summary 的 n_priority／n_watch
    - 存疑句：matches.single_mention_suspects（見十三節）"""
    stocks = m["stocks"]
    items = []
    ctx_count = Counter(s["context"] for s in stocks
                        if s["context"] != "節目內容提及")
    if ctx_count:
        top_ctx, top_n = ctx_count.most_common(1)[0]
        n_bull = sum(1 for s in stocks
                     if s["context"] == top_ctx
                     and s["viewpoint"].startswith("看多"))
        items.append(f"本集主軸是「{top_ctx}」，相關 {top_n} 檔"
                     + (f"，其中看多 {n_bull} 檔" if n_bull else "")
                     + "。")
    # 開場定調：主持人開場第一則市場關鍵詞引述（節目原話，截斷 90 字）。
    attr = m["attr"]
    intro_end = attr.blocks[0][0] if attr.blocks else 200
    open_lines = [ln for ln in m["lines"]
                  if ln["time_s"] < intro_end
                  and any(k in ln["text"] for k in OPEN_LINE_KWS)]
    if open_lines:
        first = open_lines[0]
        txt = first["text"]
        items.append(f"開場定調 [{fmt_time(first['time_s'])}]：「"
                     f"{txt[:90]}{'…' if len(txt) > 90 else ''}」")
    # T2：提及次數拆口述／畫面兩數。stock_matches 本來就有分來源計次
    # （n_asr 口述／n_ocr 畫面）；有分來源數據時，焦點盒「提及最多」
    # 改以口述次數排序並同時標示兩數，避免投影片表格逐格重複計次
    # （如南電 92 次多為表格重複）被讀成節目討論熱度。無分來源數據
    # 時（stock_matches 缺失）退回總次數排序，不顯示 0 次誤導。
    has_split = any((s.get("n_asr", 0) + s.get("n_ocr", 0)) > 0
                    for s in stocks)
    if has_split:
        ranked = sorted(stocks,
                        key=lambda s: (-s["n_asr"], -s["n_mentions"]))
        top_mentioned = [s for s in ranked
                         if s["n_asr"] + s["n_ocr"] > 0][:3]
        if top_mentioned:
            items.append("談最多的是 " + "、".join(
                f"{s['code']} {s['name']}（口述 {s['n_asr']} 次／畫面 "
                f"{s['n_ocr']} 次，共 {s['n_asr'] + s['n_ocr']} 次）"
                for s in top_mentioned) + "。")
    else:
        top_mentioned = sorted(stocks, key=lambda s: -s["n_mentions"])[:3]
        if top_mentioned:
            items.append("談最多的是 " + "、".join(
                f"{s['code']} {s['name']}（{s['n_mentions']} 次）"
                for s in top_mentioned) + "。")
    vp_all = Counter(s["viewpoint"].split("（")[0] for s in stocks)
    n_dir = vp_all.get("看多", 0) + vp_all.get("看空", 0)
    items.append(f"全 {len(stocks)} 檔裡，節目真正給出方向（看多／看空）"
                 f"的只有 {n_dir} 檔——不要把「被列出來」當成「被推薦」。")
    n_priced = sum(1 for s in stocks if s["reference_price"] is not None)
    # v1.1.7：卡片數改計有獨立論點者，與二節一致；僅提及者另計。
    n_view = sum(1 for s in m["cards"] if _has_viewpoint(s))
    n_noview = len(m["cards"]) - n_view
    price_line = (f"全 {len(stocks)} 檔裡只有 {n_priced} 檔有畫面參考價，"
                  f"口頭詳解卡片 {n_view} 張。")
    if n_noview:
        price_line = (f"全 {len(stocks)} 檔裡只有 {n_priced} 檔有畫面參考價，"
                      f"口頭詳解卡片 {n_view} 張；另有 {n_noview} 檔僅口頭提及、"
                      f"無獨立論點，只列名單（見二節）。")
    items.append(price_line)
    summ = (m["digest"].get("summary") or {})
    if summ:
        items.append(f"摘要把 {summ.get('n_priority', 0)} 檔列為優先研究、"
                     f"{summ.get('n_watch', 0)} 檔列為觀察。")
    singles = (m["matches"].get("single_mention_suspects") or [])
    if singles:
        items.append(f"其中 {len(singles)} 檔只被提及一次，解讀時要小心"
                     "（見十三節）。")
    if not items:
        return ""
    return ('<div class="note"><p><b>3 分鐘結論</b></p><ul>'
            + "".join(f"<li>{esc(it)}</li>" for it in items)
            + "</ul></div>")


def render_html(m):
    d = m["digest"]
    show = m["show"]
    yt = d.get("source_url", "")
    title = d.get("video_title", "")
    prog = d.get("program_date", "")
    dur = d.get("duration_s")
    n_cards = len(m["cards"])
    # v1.1.7：頁首卡片數改計有獨立論點者，與二節一致。
    n_view = sum(1 for s in m["cards"] if _has_viewpoint(s))
    n_noview = n_cards - n_view
    n_priced = sum(1 for s in m["stocks"]
                   if s["reference_price"] is not None)
    cast_txt = "、".join(m["cast"]) if m["cast"] else (
        "本集未檢出輪換分析師出演" if show.get("analyst_mode") == "rotation_pool"
        else "（本設定無分析師名單）")
    host_txt = show.get("host") or "—"

    toc = ("<p class=\"toc\">" + "｜".join(
        f'<a href="#s{i}">{t}</a>' for i, t in enumerate(
            SECTION_TITLES, start=1)) + "</p>")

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
         f"{len(m['stocks'])} 檔股票配對與摘要整理，分今天大盤怎麼了、個股怎麼講、"
         "選股邏輯是什麼、買賣價位在哪裡四部分，另附技術面怎麼說、誰在買、誰在賣、"
         "公司體質怎麼樣、分析師看法一致嗎、哪些族群在輪動、接下來有什麼事、這些詞"
         "是什麼意思、節目時間軸、這些數字能信嗎，以及報告補算的技術指標、法人買賣、"
         "財報數字，另附投影片數據表與選股紀律。所有價位只寫節目"
         "實際提到的，沒提到的就寫沒提及。"
         "</p>",
         (f"<p>節目提及股票 <b>{len(m['stocks'])}</b> 檔｜"
          f"{n_priced} 檔有畫面參考價｜口頭詳解卡片 <b>{n_view}</b> 檔"
          + (f"｜僅口頭提及 {n_noview} 檔" if n_noview else "")
          + f"｜僅投影片列出 {len(m['slide_only'])} 檔｜投影片數據表 "
          f"{len(m['slide_tables'])} 張（"
          f"{sum(len(t.get('rows') or []) for t in m['slide_tables'])} 列）"
          f"｜選股紀律 {len(m['slide_logics'])} 條"
          + (f"（含口述補充 {m.get('n_oral_supplements', 0)} 條）"
             if m.get("n_oral_supplements") else "")
          + "</p>"),
         _focus_html(m),
         toc]
    sections = [
        _sec_market(m), _sec_stocks(m), _sec_themes(m), _sec_support(m),
        _sec_technical(m), _sec_chips(m), _sec_fundamentals(m),
        _sec_compare(m), _sec_sectors(m), _sec_catalysts(m),
        _sec_terms(m), _sec_timeline(m), _sec_credibility(m),
        _sec_b10(m), _sec_b11(m), _sec_b12(m),
    ]
    for i, sec in enumerate(sections, start=1):
        # 表格一律包 scroll-x：手機橫向捲動，不擠壓欄位。
        sec = re.sub(r"<table>", '<div class="scroll-x"><table>', sec)
        sec = sec.replace("</table>", "</table></div>")
        h.append(f'<div id="s{i}">{sec}</div>')

    # 附表
    _n_sus = sum(1 for s in m["stocks"]
                 if s.get("confidence") == "single-suspect"
                 or s.get("name") in AMBIGUOUS_NAMES)
    # T2：有分來源計次時附表加口述／畫面兩欄（與焦點盒同一口徑）。
    _has_split = any((s.get("n_asr", 0) + s.get("n_ocr", 0)) > 0
                     for s in m["stocks"])
    _split_th = ("<th>口述提及</th><th>畫面提及</th>" if _has_split else "")
    _s17_h2 = (f"<h2>{SECTION_NUMERALS[16]}、附表：全 {len(m['stocks'])} "
               "檔提及清單</h2>")
    # v1.1.6 (c)：stocks 為空時舊版只剩表頭＋0 行，補兜底句。
    if m["stocks"]:
        h.append('<div id="s17">' + _s17_h2
                 + '<div class="scroll-x"><table><tr><th>代號</th><th>名稱</th><th>市場</th>'
                 '<th>首次提及</th><th>來源</th><th>主題脈絡</th><th>觀點</th>'
                 '<th>畫面參考價</th><th>提及次數</th>' + _split_th + '</tr>'
                 + _stock_table_rows(m["stocks"], yt, _has_split) + "</table></div>"
                 + ('<p class="small">口述／畫面提及取自 stock_matches 分來源計次'
                    '（ASR／OCR）；與 digest 提及次數偶有 1–2 次差異（產製時點'
                    '不同），不另調和；「—」為該檔無分來源計次。</p>'
                    if _has_split else "")
                 + (f'<p class="small">⚠存疑共 {_n_sus} 檔：單次提及或名稱為'
                    '常用詞彙，見十三節；解讀時宜以首次提及上下文確認。</p>'
                    if _n_sus else "")
                 + "</div>")
    else:
        h.append('<div id="s17">' + _s17_h2
                 + "<p>本集無配對股票。</p></div>")

    # 證據與限制
    matches = m["matches"]
    gonly = matches.get("gemini_only", [])
    h.append('<div id="s18">' + _sec_h2(18))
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
    # 市場分布（T2）：digest market 不再預設全標上櫃，依實際分布寫法。
    _mk = Counter(s.get("market", "") for s in d.get("stocks", []))
    _mk_listed = _mk.get("上市", 0)
    _mk_otc = _mk.get("上櫃", 0)
    if _mk_listed == 0 and _mk_otc > 0:
        _market_note = ("digest 的 market 欄位本集全標「上櫃」（摘要產製時"
                        "市場別未正確判定）；本報告的市場別以 TWSE BWIBBU "
                        "名錄校正（有 B 類資料者），未校正者沿用 digest 原值。")
    else:
        _market_note = (f"市場別：digest 市場分布為上市 {_mk_listed} 檔／"
                        f"上櫃 {_mk_otc} 檔；本報告的市場別以 TWSE BWIBBU "
                        "名錄校正（有 B 類資料者），未校正者沿用 digest 原值。")
    # 交棒區塊為空時不留「區塊為 ；」（2026-12-25 自檢 24-10）。
    _blocks_txt = ("、".join(f"{esc(n)} {fmt_time(s)}–{fmt_time(e)}"
                             for s, e, n in m["attr"].blocks)
                   or "（無交棒區塊）")
    h.append("<p><b>方法與限制</b>：</p><ul>"
             "<li>本報告為確定性模板組裝，不新增 Gemini 呼叫、不推論節目"
             "沒說的內容；引述皆為逐字稿／投影片／OCR 原文。</li>"
             "<li>分析師歸屬：說話人標籤 → 交棒時段 → 投影片標題對應開場"
             "主題；說話人標籤覆蓋率與歸屬依據分布見八節；"
             "交棒切分依據逐字稿「有請／廣告回來…要上場」串場句，區塊為 "
             + _blocks_txt
             + "；無法歸屬者標「未歸屬」。</li>"
             f"<li>Gemini 清單有、本機未核實（未計入核實數）：{len(gonly)} 檔，"
             "名單見十三節"
             + ("，其中含上詮（3363）等口頭詳解但本地未配對成功者"
                if "3363" in gonly else "")
             + "；僅列於此，不寫卡片、不編論點。"
             "</li>"
             "<li>單次提及存疑檔見十三節；名稱為常用詞彙者（如 3167 大量）"
             "可能為用語誤判，見十三節註記。</li>"
             f"<li>{esc(_market_note)}</li>"
             "<li>B 類補算（十四～十六節）為本報告用公開資料另行計算，"
             "非節目說法；方法與來源見各節與 market_data.json。營收年增／"
             "EPS／毛利率實查因 MOPS／Yahoo 端點無法穩定抓取，本版無資料"
             "（待辦）。</li>"
             "<li>B13 事後驗證（節目看好股隔日漲跌）需隔日數據，不在本報告"
             "內；驗證腳本見 bin/verify_next_day.py（介面已留，待辦）。"
             "</li>"
             "<li>時效：節目觀點僅反映播出當日分析師看法，股價與籌碼每日"
             "變動，本報告不另行更新；價位為播出時價位，非即時行情。</li>"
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
    # T1 組裝後自檢：卡片法人欄與十五節必須吃到同一份數據（只記 log，
    # 不中斷產製；報告仍照常寫出）。
    _t1_bad = _check_institutional_consistency(model, html)
    # v1.1.7：計數口徑與檢查一致，只計實際列為卡片者。
    _t1_n = sum(1 for s in model["cards"]
                if _has_viewpoint(s)
                and _institutional_figures(
                    (s.get("market_data") or {}).get("institutional")
                    or {}))
    if _t1_bad:
        log(f"[T1-check] 警告：法人數據未同時出現在卡片與十五節："
            f"{', '.join(_t1_bad)}")
    else:
        log(f"[T1-check] 法人一致性：{_t1_n} 張有法人數據的卡片皆與"
            "十五節一致")
    # v1.1.6 (d) 組裝後自檢：指路句收斂錨點（只記 log，不中斷產製）。
    _xref_bad = _check_crossref_consistency(model, html)
    if _xref_bad:
        log(f"[XREF-check] 警告：交叉引用收斂異常：{'; '.join(_xref_bad)}")
    else:
        log("[XREF-check] 交叉引用一致性：Gemini-only／覆蓋率／基本面數字"
            "指路皆如設計")
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")
    log(f"寫出 {out}（{out.stat().st_size} 位元組）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
