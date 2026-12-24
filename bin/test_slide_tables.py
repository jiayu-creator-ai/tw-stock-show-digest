#!/usr/bin/env python3
"""Ground-truth + synthetic tests for bin/slide_tables.py (A 線).

Run from the project root:
    python3 bin/test_slide_tables.py
    python3 -m unittest bin.test_slide_tables -v

The ground-truth section transcribes the four slide screenshots
(2026-12-23 理財達人秀, video_id 1EnvOZUtNmM) verbatim.  The parser
runs on the video's own frame OCR
(evidence/1EnvOZUtNmM/1EnvOZUtNmM_full_frames_ocr_corrected.json),
never on the screenshots.  The transcription is NEVER edited to fit
the parser: every difference is collected and must equal
EXPECTED_DIFFS exactly -- an unexpected difference, or a missing
expected difference, fails the test.

Difference kinds:
  gt-missing    GT omits a value the slide has (parser right; the
                value was confirmed on the frame image, e.g.
                3702 YoY 74.3 visible on frame_t0071s.png).
  gt-dash       GT writes "-" for 2027 EPS; the parser uses None.
  mismatch      GT and parser disagree on a value that is present in
                both; for the four CPO EPS cells the OCR agrees
                across all frames and the frame image confirms the
                parser value, so these are suspected GT transcription
                errors (see the note in EXPECTED_DIFFS).
  unparsed      CPO row whose name OCR never read well enough to
                resolve a code; the parser leaves code None rather
                than guessing.
  residual-name the OCR name fragment kept for an unparsed row.
  category-prefix the parser's category is the tail of the GT
                category (OCR only read the second half of the
                label, e.g. "IP供應商" for "矽智財IP供應商").
  logic-missing-word  the OCR missed a leading 嚴 in a discipline.
  logic-punct   ， vs 、 punctuation only.
  logic-truncated  the parser's comment is the OCR-truncated first
                half of the GT comment (the rest was never read).

Synthetic tests use real frames as scaffolds (retimed, values
mutated) so the classifier is exercised end to end, plus unit
tests on the atomiser/tokeniser.  No synthetic case hard-codes a
time, a video id, or a date: the retimed scaffolds prove detection
uses table features, not fixed time_s.
"""
import copy
import importlib.util
import json
import sys
import unittest
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
BIN = PROJECT / "bin"
EVIDENCE = PROJECT / "evidence" / "1EnvOZUtNmM"
STOCK_LIST = PROJECT / "evidence" / "tw_stock_list_all.json"


def _load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


st = _load_module("slide_tables", BIN / "slide_tables.py")

TOL = 0.011

# --- ground truth, transcribed verbatim from the four screenshots ---
# dip_base: (code, name, close, change_pct, cum_rev_yoy)
GT_DIP = [
    ("2492", "華新科", 205.5, -7.64, 30.99),
    ("2301", "光寶科", 201.0, -4.74, 29.40),
    ("2382", "廣達", 289.5, 1.05, 99.05),
    ("5483", "中美晶", 143.5, -2.71, 6.07),
    ("6488", "環球晶", 516.0, -6.18, -2.22),
    ("6834", "天二科技", 96.7, -5.20, 79.57),
    ("8112", "至上", 78.1, -0.38, None),
    ("3702", "大聯大", 87.5, None, None),
]
# bull_picks: (category, code, name, close, change_pct)
GT_BULL = [
    ("多頭拉回等上漲", "4576", "大銀微系統", 286.0, -9.92),
    ("多頭拉回等上漲", "3661", "世芯-KY", 4200.0, -9.97),
    ("ABC突破鎖回後買", "3491", "昇達科", 1525.0, -5.86),
    ("ABC突破鎖回後買", "2464", "盟立", 176.0, -7.85),
    ("ABC突破鎖回後買", "4540", "全球傳動", 66.0, -1.93),
    ("ABC突破鎖回後買", "2645", "長榮航太", 178.0, 0.28),
    ("多頭等拉回買", "2451", "創見", 291.5, 1.39),
    ("多頭等拉回買", "2485", "兆赫", 38.00, 4.40),
    ("多頭等拉回買", "8069", "元太", None, None),
    ("多頭等拉回買", "2316", "楠梓電", 143.0, None),
]
# asic_cpo: (category, code, name, close, pct, yoy, margins, eps, note,
#            foreign_cost, target_price); eps "-" means GT shows a dash.
GT_ASIC = [
    ("矽智財IP供應商", "3529", "力旺", 3785.0, -5.96, 19.6,
     "100/55.1", 44.8, "", 2719.0, 4226.0),
    ("矽智財IP供應商", "6423", "億而得", 120.0, 7.14, 29.1,
     "98.8/29.1", "-", "", 90.2, None),
    ("矽智財IP供應商", "6533", "晶心科", 237.0, -4.63, 32.6,
     "100/-6.9", 5.1, "虧轉盈", 232.0, 202.0),
    ("矽智財IP供應商", "6643", "M31", 317.0, -8.38, 5.85,
     "100/2.98", 7.5, "", 391.0, 397.0),
    ("ASIC/SoC設計服務商", "3443", "創意", 6030.0, -10.0, 107.98,
     "20.6/12.1", 154.8, "", 6342.0, 7705.0),
    ("ASIC/SoC設計服務商", "3661", "世芯-KY", 4200.0, -9.97, 97.82,
     "18.04/12.5", 209.7, "", 3986.0, 5140.0),
    ("ASIC/SoC設計服務商", "3035", "智原", 186.0, -6.77, -28.18,
     "42.5/5.85", 6.1, "", 186.0, 209.0),
    ("ASIC/SoC設計服務商", "8227", "巨有科技", 162.5, -9.72, 38.6,
     "19.31/5.23", 7.8, "", 193.0, 207.0),
]
# cpo: same columns as asic_cpo; CPO has no code column on the slide.
GT_CPO = [
    ("上游", "3081", "聯亞", 1345.0, -9.73, 148.2,
     "58.56/39.78", 49.8, "", 1708.0, 1714.0),
    ("上游", "2455", "全新", 266.5, -9.97, 37.4,
     "44.91/25.2", 10.3, "", 352.0, 340.0),
    ("上游", "4971", "IET-KY", 258.0, -9.63, 18.87,
     "38.72/18.16", 8.0, "", 336.0, 328.0),
    ("上游", "3105", "穩懋", 518.0, -9.91, 32.24,
     "37.39/24.16", 15.8, "", 536.0, 610.0),
    ("上游", "4991", "環宇-KY", 208.5, -9.94, 54.39,
     "47.03/18.35", 12.1, "", 308.0, 266.0),
    ("中游", "3008", "大立光", 3845.0, -7.46, 0.32,
     "42.21/33.63", 118.7, "", 4790.0, 4778.0),
    ("中游", "3406", "玉晶光", 655.0, -7.75, 6.8,
     "33.03/14.04", 33.4, "", 801.0, 817.0),
    ("中游", "3363", "上詮", 215.5, -9.83, 5.28,
     "10.65/-1.2", 11.5, "虧轉盈", 360.0, 410.0),
    ("中游", "3163", "波若威", 337.5, -9.88, 21.05,
     "20.44/2.13", 11.2, "", 380.0, 430.0),
    ("中游", "4979", "華星光", 278.5, -9.87, 32.26,
     "27.22/19.97", 15.8, "", 310.0, 355.0),
]

GT_DIP_LOGIC = [
    "績優股出現打底、上月線，上有季線壓力",
    "鎖股有機會2027年第一季反轉",
    "要完成多頭趨勢、站上季線找機會進場",
]
GT_BULL_LOGIC = [
    "多頭趨勢：頭頭高、底底高",
    "均線四線多排 或已突破季線",
    "嚴守進場紀律：回後買上漲、突破盤整",
    "嚴守停損5%",
    "短線守停利紀律，跌破5均出場",
]
GT_ASIC_COMMENT = (
    "ASIC 焦點主要在矽智財（提供已驗證的有效模組），"
    "大多數廠商擁有超高毛利率，設計服務部分表現不一。"
)
GT_CPO_COMMENT = (
    "CPO 現階段上游供應商有較佳毛利率表現，"
    "中游則在 2026 年主攻測試為主。"
)

EXPECTED_DIFFS = frozenset({
    # dip_base: GT omits three values the slide has (frame-verified).
    ("dip_base", "8112", "cum_rev_yoy", "gt-missing", 168.56),
    ("dip_base", "3702", "change_pct", "gt-missing", 2.1),
    ("dip_base", "3702", "cum_rev_yoy", "gt-missing", 74.3),
    ("logic", "跌深打底三條件", 2, "logic-punct",
     "要完成多頭趨勢，站上季線找機會進場"),
    # bull_picks: GT omits three values the slide has (frame-verified).
    ("bull_picks", "8069", "close", "gt-missing", 143.0),
    ("bull_picks", "8069", "change_pct", "gt-missing", -3.38),
    ("bull_picks", "2316", "change_pct", "gt-missing", -2.05),
    ("logic", "多頭可用之兵五大紀律", 2, "logic-missing-word",
     "守進場紀律：回後買上漲、突破盤整"),
    ("logic", "多頭可用之兵五大紀律", 3, "logic-missing-word",
     "守停損5%"),
    # asic_cpo: GT omits 6423 target 129; GT "-" is parser None;
    # categories are OCR tails of the GT labels.
    ("asic_cpo", "6423", "eps_2027", "gt-dash", None),
    ("asic_cpo", "6423", "target_price", "gt-missing", 129.0),
    ("asic_cpo", "category", "category-prefix",
     "矽智財IP供應商->IP供應商"),
    ("asic_cpo", "category", "category-prefix",
     "ASIC/SoC設計服務商->設計服務商"),
    ("logic", "ASIC評語", 0, "logic-truncated",
     "ASIC焦點主要在矽智財（提供已驗證的有效模組）的部分、"
     "大多數廠商擁有超高的毛利率表現、而在設計服務商"),
    # cpo: three names never resolve to a code (parser leaves None);
    # four EPS cells disagree with GT while OCR is unanimous across
    # frames and the frame image confirms the parser value, so these
    # are suspected GT transcription errors, not parser errors.
    ("cpo", "3081", "code", "unparsed", None),
    ("cpo", "3081", "name", "residual-name", "名"),
    ("cpo", "3105", "code", "unparsed", None),
    ("cpo", "3105", "name", "residual-name", "前"),
    ("cpo", "3363", "code", "unparsed", None),
    ("cpo", "3363", "name", "residual-name", "上"),
    ("cpo", "3008", "eps_2027", "mismatch", 188.7),
    ("cpo", "3406", "eps_2027", "mismatch", 38.4),
    ("cpo", "3363", "eps_2027", "mismatch", 12.5),
    ("cpo", "3163", "eps_2027", "mismatch", 10.2),
    ("logic", "CPO評語", 0, "logic-truncated",
     "CPO現階段上游供應商有較佳毛利率"),
})


def _norm_ws(s):
    return "".join(str(s).split())


def _strip_punct(s):
    return "".join(c for c in str(s)
                   if c not in " \t\n，、。：；（）()「」『』")


def _common_prefix_len(a, b):
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n


def _num_diff(gt_val, parser_val):
    """(kind, parser_value) or None when the values agree."""
    if gt_val is None and parser_val is None:
        return None
    if gt_val is None:
        return ("gt-missing", parser_val)
    if parser_val is None:
        return ("missing", None)
    if abs(gt_val - parser_val) <= TOL:
        return None
    return ("mismatch", parser_val)


class GroundTruthTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        ocr = json.loads(
            (EVIDENCE / "1EnvOZUtNmM_full_frames_ocr_corrected.json")
            .read_text(encoding="utf-8"))
        cls.result = st.parse_slide_tables(ocr, stock_list=str(STOCK_LIST))
        cls.tables = {t["table_type"]: t for t in cls.result["tables"]}
        cls.logics = {l["title"]: l for l in cls.result["logics"]}

    # -- table-level shape -------------------------------------------
    def test_table_set_times_and_counts(self):
        self.assertEqual(
            [t["table_type"] for t in self.result["tables"]],
            ["dip_base", "bull_picks", "asic_cpo", "cpo"])
        self.assertEqual(
            [(t["time_s"], t["time_end_s"]) for t in
             self.result["tables"]],
            [(600, 700), (790, 880), (1340, 1370), (1610, 1700)])
        self.assertEqual(
            {k: len(v["rows"]) for k, v in self.tables.items()},
            {"dip_base": 8, "bull_picks": 10, "asic_cpo": 8, "cpo": 10})
        self.assertIn("跌深打底", self.tables["dip_base"]["title"])
        self.assertIn("多頭可用之兵", self.tables["bull_picks"]["title"])
        self.assertIn("ASIC", self.tables["asic_cpo"]["title"])
        self.assertIn("CPO", self.tables["cpo"]["title"])
        self.assertEqual(len(self.result["logics"]), 4)

    def test_no_dividend_false_positive(self):
        """The 2450-2560s dividend slide must not become a table."""
        for t in self.result["tables"]:
            self.assertFalse(t["time_s"] <= 2560
                             and t["time_end_s"] >= 2450,
                             f"false positive table at {t['time_s']}")

    # -- per-table diff collection ------------------------------------
    def _diffs_simple(self, table_type, gt_rows, fields):
        """Diffs for tables matched by code (dip/bull/asic)."""
        table = self.tables[table_type]
        rows = table["rows"]
        self.assertEqual([r["code"] for r in rows],
                         [g[1] if table_type in ("bull_picks", "asic_cpo")
                          else g[0] for g in gt_rows],
                         f"{table_type} row order/codes")
        by_code = {r["code"]: r for r in rows}
        diffs = set()
        for g in gt_rows:
            if table_type == "bull_picks":
                _cat, code, _name, _close, _pct = g
                gt = {"category": _cat, "code": code, "name": _name,
                      "close": _close, "change_pct": _pct}
            elif table_type == "dip_base":
                code, _name, _close, _pct, _yoy = g
                gt = {"code": code, "name": _name, "close": _close,
                      "change_pct": _pct, "cum_rev_yoy": _yoy}
            else:
                (_cat, code, _name, _close, _pct, _yoy, _marg, _eps,
                 _note, _foreign, _target) = g
                gt = {"category": _cat, "code": code, "name": _name,
                      "close": _close, "change_pct": _pct,
                      "cum_rev_yoy": _yoy, "gross_net_margin": _marg,
                      "eps_2027": _eps, "eps_2027_note": _note,
                      "foreign_cost": _foreign,
                      "target_price": _target}
            row = by_code[code]
            for f in fields:
                gv, pv = gt[f], row.get(f)
                if f == "eps_2027" and gv == "-":
                    if pv is None:
                        diffs.add((table_type, code, f, "gt-dash", None))
                    elif isinstance(pv, (int, float)):
                        diffs.add((table_type, code, f, "mismatch", pv))
                    continue
                if f == "category":
                    if gv == pv:
                        continue
                    if pv and gv.endswith(pv):
                        diffs.add((table_type, "category",
                                   "category-prefix", f"{gv}->{pv}"))
                    else:
                        diffs.add((table_type, code, f, "mismatch", pv))
                    continue
                if isinstance(gv, (int, float)) or gv is None:
                    d = _num_diff(gv, pv)
                    if d:
                        diffs.add((table_type, code, f, d[0], d[1]))
                else:
                    if gv != pv:
                        diffs.add((table_type, code, f, "mismatch", pv))
        return diffs

    def _diffs_cpo(self):
        """CPO rows are matched by slide order (three have no code)."""
        table = self.tables["cpo"]
        rows = table["rows"]
        self.assertEqual(len(rows), len(GT_CPO))
        diffs = set()
        fields = ("close", "change_pct", "cum_rev_yoy",
                  "gross_net_margin", "eps_2027", "eps_2027_note",
                  "foreign_cost", "target_price")
        for g, row in zip(GT_CPO, rows):
            (_cat, code, _name, _close, _pct, _yoy, _marg, _eps, _note,
             _foreign, _target) = g
            gt = {"category": _cat, "code": code, "name": _name,
                  "close": _close, "change_pct": _pct,
                  "cum_rev_yoy": _yoy, "gross_net_margin": _marg,
                  "eps_2027": _eps, "eps_2027_note": _note,
                  "foreign_cost": _foreign, "target_price": _target}
            if row.get("code") != code:
                if row.get("code") is None:
                    diffs.add(("cpo", code, "code", "unparsed", None))
                else:
                    diffs.add(("cpo", code, "code", "mismatch",
                               row.get("code")))
            if row.get("name") != _name:
                diffs.add(("cpo", code, "name", "residual-name",
                           row.get("name")))
            if row.get("category") != _cat:
                diffs.add(("cpo", code, "category", "mismatch",
                           row.get("category")))
            for f in fields:
                gv, pv = gt[f], row.get(f)
                if isinstance(gv, (int, float)) or gv is None:
                    d = _num_diff(gv, pv)
                    if d:
                        diffs.add(("cpo", code, f, d[0], d[1]))
                elif gv != pv:
                    diffs.add(("cpo", code, f, "mismatch", pv))
        return diffs

    def _diffs_logics(self):
        diffs = set()
        for title, gt_items in (("跌深打底三條件", GT_DIP_LOGIC),
                                ("多頭可用之兵五大紀律", GT_BULL_LOGIC)):
            items = self.logics[title]["items"]
            self.assertEqual(len(items), len(gt_items), title)
            for i, (p, g) in enumerate(zip(items, gt_items)):
                pn, gn = _norm_ws(p), _norm_ws(g)
                if pn == gn:
                    continue
                if gn.startswith("嚴") and pn == gn[1:]:
                    diffs.add(("logic", title, i, "logic-missing-word", p))
                elif pn.replace("，", "、") == gn:
                    diffs.add(("logic", title, i, "logic-punct", p))
                else:
                    diffs.add(("logic", title, i, "mismatch", p))
        for title, gt in (("ASIC評語", GT_ASIC_COMMENT),
                          ("CPO評語", GT_CPO_COMMENT)):
            items = self.logics[title]["items"]
            self.assertEqual(len(items), 1, title)
            p = items[0]
            ps, gs = _strip_punct(p), _strip_punct(gt)
            if ps == gs:
                continue
            if _common_prefix_len(ps, gs) >= 15:
                diffs.add(("logic", title, 0, "logic-truncated", p))
            else:
                diffs.add(("logic", title, 0, "mismatch", p))
        return diffs

    def _all_diffs(self):
        diffs = set()
        diffs |= self._diffs_simple(
            "dip_base", GT_DIP,
            ("close", "change_pct", "cum_rev_yoy"))
        diffs |= self._diffs_simple(
            "bull_picks", GT_BULL,
            ("category", "close", "change_pct"))
        diffs |= self._diffs_simple(
            "asic_cpo", GT_ASIC,
            ("category", "close", "change_pct", "cum_rev_yoy",
             "gross_net_margin", "eps_2027", "eps_2027_note",
             "foreign_cost", "target_price"))
        diffs |= self._diffs_cpo()
        diffs |= self._diffs_logics()
        return diffs

    # -- the authoritative check ---------------------------------------
    def test_diffs_match_expected_exactly(self):
        actual = self._all_diffs()
        self.assertEqual(
            actual, set(EXPECTED_DIFFS),
            "unexpected diffs: %s\nmissing expected diffs: %s"
            % (sorted(actual - set(EXPECTED_DIFFS)),
               sorted(set(EXPECTED_DIFFS) - actual)))

    def test_logic_links(self):
        self.assertEqual(
            self.logics["跌深打底三條件"]["linked_codes"],
            [g[0] for g in GT_DIP])
        self.assertEqual(
            self.logics["多頭可用之兵五大紀律"]["linked_codes"],
            [g[1] for g in GT_BULL])
        self.assertEqual(
            self.logics["ASIC評語"]["linked_codes"],
            [g[1] for g in GT_ASIC])
        self.assertEqual(
            self.logics["CPO評語"]["linked_codes"],
            ["2455", "4971", "4991", "3008", "3406", "3163", "4979"])
        self.assertEqual(self.logics["跌深打底三條件"]["time_s"], 600)
        self.assertEqual(
            self.logics["多頭可用之兵五大紀律"]["time_s"], 790)


# --- synthetic tests ---------------------------------------------------

def _load_ocr():
    return json.loads(
        (EVIDENCE / "1EnvOZUtNmM_full_frames_ocr_corrected.json")
        .read_text(encoding="utf-8"))


def _frame_at(ocr, t):
    return next(r for r in ocr["results"] if r["time_s"] == t)


def _retime(frame, new_t):
    f = copy.deepcopy(frame)
    f["time_s"] = new_t
    f["frame_idx"] = new_t // 10
    return f


def _line_text(ln):
    return ln.get("text_corrected") or ln.get("text_raw")


def _replace_line(frame, old, new, count=1):
    n = 0
    for ln in frame["lines"]:
        if _line_text(ln) == old:
            ln["text_corrected"] = new
            ln["text_raw"] = new
            n += 1
            if n >= count:
                break
    assert n == count, f"expected {count} line(s) {old!r}, replaced {n}"
    return frame


def _delete_line(frame, old, count=1):
    before = len(frame["lines"])
    frame["lines"] = [ln for ln in frame["lines"]
                      if _line_text(ln) != old]
    assert before - len(frame["lines"]) == count, \
        f"expected to delete {count} line(s) {old!r}"
    return frame


def _synthetic_ocr(frames):
    return {"video_id": "synthetic", "source": "test",
            "results": frames}


def _rows_by_code(result, table_type):
    table = next(t for t in result["tables"]
                 if t["table_type"] == table_type)
    return {r["code"]: r for r in table["rows"] if r.get("code")}


class SyntheticTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ocr = _load_ocr()

    def test_thousands_separator_and_no_fixed_time(self):
        """Retimed bull frames (5000s, far from the real 790s) with
        new thousands-separated prices still parse: detection uses
        table features, not time, and 4,200-style values parse."""
        frames = []
        for t, new_t in ((790, 5000), (800, 5010), (810, 5020)):
            f = _retime(_frame_at(self.ocr, t), new_t)
            _replace_line(f, "4,200", "5,300")
            _replace_line(f, "1,525", "2,525")
            frames.append(f)
        result = st.parse_slide_tables(_synthetic_ocr(frames),
                                       stock_list=str(STOCK_LIST))
        self.assertEqual(len(result["tables"]), 1)
        table = result["tables"][0]
        self.assertEqual(table["table_type"], "bull_picks")
        self.assertEqual(table["time_s"], 5000)
        rows = _rows_by_code(result, "bull_picks")
        self.assertEqual(rows["3661"]["close"], 5300.0)
        self.assertEqual(rows["3491"]["close"], 2525.0)

    def test_glued_number_row(self):
        """A fully glued row '186-6.77-28.18%42.5/5.85' splits into
        close / pct / YoY / margin pair."""
        f = _retime(_frame_at(self.ocr, 1350), 6000)
        _replace_line(f, "186", "186-6.77-28.18%42.5/5.85")
        _delete_line(f, "-6.77-28.18%42.5/5.85")
        result = st.parse_slide_tables(_synthetic_ocr([f]),
                                       stock_list=str(STOCK_LIST))
        rows = _rows_by_code(result, "asic_cpo")
        row = rows["3035"]
        self.assertEqual(row["close"], 186.0)
        self.assertEqual(row["change_pct"], -6.77)
        self.assertEqual(row["cum_rev_yoy"], -28.18)
        self.assertEqual(row["gross_net_margin"], "42.5/5.85")

    def test_eps_dash_underfill(self):
        """A row with only two trailing numbers (EPS blank, '-') is
        read as foreign cost + target price, not EPS + foreign."""
        f = _retime(_frame_at(self.ocr, 1360), 7000)
        _delete_line(f, "7.5")  # 6643 M31's 2027 EPS
        result = st.parse_slide_tables(_synthetic_ocr([f]),
                                       stock_list=str(STOCK_LIST))
        rows = _rows_by_code(result, "asic_cpo")
        row = rows["6643"]
        self.assertIsNone(row["eps_2027"])
        self.assertEqual(row["foreign_cost"], 391.0)
        self.assertEqual(row["target_price"], 397.0)

    def test_multi_frame_voting(self):
        """One deviating frame does not override the majority."""
        frames = []
        for t in range(600, 710, 10):
            f = _retime(_frame_at(self.ocr, t), t + 7400)
            if t == 630:
                # 2492 close 205.5 is attested by (nearly) every frame;
                # a single deviating frame must not win the vote.
                _replace_line(f, "205.5", "999.9")
            frames.append(f)
        result = st.parse_slide_tables(_synthetic_ocr(frames),
                                       stock_list=str(STOCK_LIST))
        rows = _rows_by_code(result, "dip_base")
        self.assertEqual(rows["2492"]["close"], 205.5)
        # 6834 YoY keeps its real majority (79.57 in two frames)
        # over the truncated 79.0 (one frame) and the stray 520.0.
        self.assertEqual(rows["6834"]["cum_rev_yoy"], 79.57)
        self.assertEqual(len(result["tables"][0]["rows"]), 8)

    def test_cpo_unparsed_name_is_none_not_guessed(self):
        """A CPO name with no stock-list match yields code None and
        keeps its values; a matched name resolves normally."""
        ni = st._load_stock_list(str(STOCK_LIST))
        toks = ["上游", "全金", "266.5", "-9.97", "37.4",
                "44.91/25.2", "10.3", "352", "340",
                "中游", "大立光", "3845", "-7.46", "0.32",
                "42.21/33.63", "118.7", "4790", "4778"]
        rows = st._parse_cpo_frame_rows(toks, ni)
        by_code = {r["code"]: r for r in rows}
        self.assertIn(None, by_code)
        orphan = by_code[None]
        self.assertEqual(orphan["name"], "全金")
        self.assertEqual(orphan["fields"]["close"], 266.5)
        self.assertEqual(orphan["fields"]["change_pct"], -9.97)
        self.assertEqual(orphan["fields"]["cum_rev_yoy"], 37.4)
        self.assertEqual(orphan["fields"]["gross_net_margin"],
                         "44.91/25.2")
        self.assertEqual(by_code["3008"]["fields"]["close"], 3845.0)
        self.assertIsNone(ni.match("全金"))
        self.assertIsNone(ni.match("2027"))  # a year is not a name

    def test_numeric_atoms(self):
        self.assertEqual(st._numeric_atoms("4,200"),
                         [("plain", 4200.0)])
        self.assertEqual(st._numeric_atoms("1,525"),
                         [("plain", 1525.0)])
        self.assertEqual(st._numeric_atoms("100/55.1"),
                         [("slash", "100/55.1")])
        self.assertEqual(st._numeric_atoms("10.65/-1.2"),
                         [("slash", "10.65/-1.2")])
        self.assertEqual(st._numeric_atoms("-9.73"),
                         [("signed", -9.73)])
        self.assertEqual(st._numeric_atoms("5.85%"),
                         [("pct", 5.85)])
        self.assertEqual(st._numeric_atoms("186 -6.77-28.18%42.5/5.85"),
                         [("plain", 186.0), ("signed", -6.77),
                          ("pct", -28.18), ("slash", "42.5/5.85")])
        # letter-adjacent digits are OCR garbage, not values
        self.assertEqual(st._numeric_atoms("0E09"), [])
        self.assertEqual(st._numeric_atoms("M31"), [])

    def test_tokenize_glue(self):
        self.assertEqual(st._tokenize(["3702大聯大", "87.5"]),
                         ["3702", "大聯大", "87.5"])
        self.assertEqual(st._tokenize(["ASIC/3661", "4200"]),
                         ["ASIC", "3661", "4200"])

    def test_empty_ocr(self):
        self.assertEqual(st.parse_slide_tables({"results": []}),
                         {"tables": [], "logics": []})


class RegressionSmokeTest(unittest.TestCase):
    """The two regression videos must parse without crashing and
    produce well-formed output (no ground truth asserted here)."""

    def _check(self, video_id):
        path = (PROJECT / "evidence" / video_id /
                f"{video_id}_full_frames_ocr_corrected.json")
        if not path.exists():
            self.skipTest(f"missing {path}")
        ocr = json.loads(path.read_text(encoding="utf-8"))
        result = st.parse_slide_tables(ocr, stock_list=str(STOCK_LIST))
        self.assertIsInstance(result, dict)
        self.assertIn("tables", result)
        self.assertIn("logics", result)
        for t in result["tables"]:
            for k in ("title", "table_type", "time_s", "time_end_s",
                      "columns", "rows", "source_frames"):
                self.assertIn(k, t)
            self.assertIsInstance(t["time_s"], int)
            self.assertLessEqual(t["time_s"], t["time_end_s"])
            for r in t["rows"]:
                self.assertIn("code", r)
                self.assertIn("name", r)
        for l in result["logics"]:
            for k in ("title", "items", "time_s", "linked_codes"):
                self.assertIn(k, l)

    def test_koyv4(self):
        self._check("KoyV4LuUEn4")

    def test_nfd4(self):
        self._check("nfd4CrpRGjw")


if __name__ == "__main__":
    unittest.main(verbosity=2)
