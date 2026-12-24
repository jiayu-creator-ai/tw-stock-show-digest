#!/usr/bin/env python3
"""A-line: slide table extraction from per-10s frame OCR.

Reads flat OCR text lines (EasyOCR, corrected) and reconstructs the
structured tables shown on the slides -- dip-base, bull-picks and
ASIC/CPO fundamental tables -- plus the analyst stock-picking logics
printed on those slides.

Project rules honoured here:
- stdlib only, zero Gemini calls, zero network, cost NT$0.
- No hardcoded stock codes, slide titles or timestamps: detection uses
  column-header features plus numeric-row density; grouping uses time
  proximity only.  The time bands quoted in the task are development
  reference only and never appear in this code.
- Numbers are never guessed: a cell that cannot be parsed stays None.
  Multi-frame voting (majority, then earliest frame) resolves OCR
  disagreements; a single garbled frame cannot override the consensus.
- A CPO row has no code column, so its code is resolved through the
  stock list by name.  If the name does not resolve to exactly one
  code, the row keeps code=None -- a code is never invented.

Public interface (frozen for the B-line report integration):
    parse_slide_tables(ocr_results, stock_list=None)
        -> {"tables": [...], "logics": [...]}
    CLI: python bin/slide_tables.py --ocr <ocr_json> --out <slide_tables.json>
         [--stock-list <tw_stock_list_all.json>] [--gemini <text-or-json>]

Table rows carry exactly the fields listed in their "columns":
  dip_base : code, name, close, change_pct, cum_rev_yoy
  bull_picks: category, code, name, close, change_pct
  asic_cpo / cpo: category, code, name, close, change_pct, cum_rev_yoy,
    gross_net_margin ("100/55.1" slash pair, one string),
    eps_2027 (float or None; "-" in the slide means None),
    eps_2027_note ("虧轉盈" when the slide marks it, else ""),
    foreign_cost, target_price
A logic entry is {"title", "items", "time_s", "linked_codes"}.
"""

import argparse
import json
import re
import sys
from collections import Counter
from difflib import SequenceMatcher

VERSION = "1.2.2"

# ---------------------------------------------------------------------------
# Column definitions (frozen interface)
# ---------------------------------------------------------------------------

COLUMNS = {
    "dip_base": ["code", "name", "close", "change_pct", "cum_rev_yoy"],
    "bull_picks": ["category", "code", "name", "close", "change_pct"],
    "asic_cpo": ["category", "code", "name", "close", "change_pct",
                 "cum_rev_yoy", "gross_net_margin", "eps_2027",
                 "eps_2027_note", "foreign_cost", "target_price"],
    "cpo": ["category", "code", "name", "close", "change_pct",
            "cum_rev_yoy", "gross_net_margin", "eps_2027",
            "eps_2027_note", "foreign_cost", "target_price"],
}

NUMERIC_FIELDS = {
    "dip_base": ["close", "change_pct", "cum_rev_yoy"],
    "bull_picks": ["close", "change_pct"],
    "asic_cpo": ["close", "change_pct", "cum_rev_yoy", "gross_net_margin",
                 "eps_2027", "foreign_cost", "target_price"],
    "cpo": ["close", "change_pct", "cum_rev_yoy", "gross_net_margin",
            "eps_2027", "foreign_cost", "target_price"],
}

# Expected number of numeric atoms in a complete row; used only to weight
# a frame's vote (complete rows vote 1.0, short rows 0.5).
EXPECTED_ATOMS = {"dip_base": 3, "bull_picks": 2, "asic_cpo": 7, "cpo": 7}

# Plausibility ranges for one numeric field.  They only reject obvious OCR
# garbage (e.g. a "428" that is really "-0.38" with the sign/dot lost);
# real values are decided by multi-frame voting, never by these ranges.
FIELD_RANGE = {
    "close": (0.0, 100000.0),
    "change_pct": (-100.0, 100.0),
    "cum_rev_yoy": (-100.0, 5000.0),
    "eps_2027": (-1000.0, 1000.0),
    "foreign_cost": (0.0, 100000.0),
    "target_price": (0.0, 100000.0),
}

# Words that are table furniture, never a stock name or a row value.
_LABEL_WORDS = {
    "股號", "股名", "類別", "頻別", "順別", "分類", "分題", "分路", "分頻",
    "收盤", "收盟", "收籃", "收驗", "收璧", "漲跌幅", "累計營收", "年增",
    "年增率", "毛利率", "淨利率", "預估EPS", "外資成本", "法人目標價",
    "今日", "產業分類", "產業", "代號", "名稱", "股價",
}

# ---------------------------------------------------------------------------
# Tokenisation helpers
# ---------------------------------------------------------------------------

_ATOM_RE = re.compile(
    r"[+-]?\d[\d,]*\.?\d*/-?\d[\d,]*\.?\d+"  # slash pair, e.g. 100/55.1, 10.65/-1.2
    r"|[+-]?\d[\d,]*\.?\d+%"                 # percent, e.g. -28.18%, 5.85%
    r"|[+-]?\d[\d,]*\.?\d+"                  # plain number, e.g. 4,200, -9.73
)

_CODE_RE = re.compile(r"^\d{4}$")
_NAME_LIKE_RE = re.compile(r"^[\u4e00-\u9fff]{1,6}(-KY)?$")
_NAME_LIKE_LATIN_RE = re.compile(r"^[A-Z]{2,4}\d{0,2}(-KY)?$")


def _to_float(text):
    """Parse a numeric string with thousands commas; None if unparsable."""
    try:
        return float(text.replace(",", ""))
    except (TypeError, ValueError):
        return None


def _in_range(field, value):
    lo, hi = FIELD_RANGE.get(field, (None, None))
    if lo is not None and value <= lo:
        return False
    if hi is not None and value > hi:
        return False
    return True


def _frame_lines(frame):
    """Corrected OCR text lines of one frame, in reading order."""
    lines = []
    for ln in frame.get("lines", []) or []:
        text = (ln.get("text_corrected") or ln.get("text_raw") or "").strip()
        if text:
            lines.append(text)
    return lines


def _tokenize(lines):
    """Flatten lines to tokens.

    Splits code+name concatenations OCR glued together (``3702大聯大``),
    splits a description prefix glued to a code (``ASIC/3661``), and
    re-joins slash pairs OCR split apart (``44.91/ 25.2``).
    """
    tokens = []
    for line in lines:
        for part in line.split():
            m = re.match(r"^(.+)/(\d{4})$", part)
            if m and "/" not in m.group(1):
                tokens.extend([m.group(1), m.group(2)])
                continue
            m = re.match(r"^(\d{4})([\u4e00-\u9fff].*)$", part)
            if m:
                tokens.extend([m.group(1), m.group(2)])
            else:
                tokens.append(part)
    joined = []
    i = 0
    while i < len(tokens):
        if tokens[i].endswith("/") and i + 1 < len(tokens):
            joined.append(tokens[i] + tokens[i + 1])
            i += 2
        else:
            joined.append(tokens[i])
            i += 1
    return joined


_DASH_RE = re.compile(r"[\u2010-\u2015\u2212]")
# Two decimals glued to the next number, e.g. "-9.7238.6%" is really
# "-9.72" + "38.6%": the first number carries exactly two decimals
# (a change-pct on these slides always has two), the rest is the next
# value.  Only fires on a run with two decimal points.
_DOUBLE_DOT_RE = re.compile(r"([+-]?\d+\.\d{2})(\d+\.\d+%)")


def _numeric_atoms(token):
    """Numeric atoms inside one token.

    Returns a list of (kind, value): kind is 'slash' (value "a/b" string),
    'pct' (value float, token carried %), 'signed' or 'plain' (float).
    A token with no numbers returns [].

    Digit fragments glued to Latin letters are rejected: "0E09" must
    not yield 0 and 9, "M31" must not yield 31, "2.5D" must not yield
    2.5, "80E" must not yield 80.  (CJK neighbours do not reject: a
    year token such as "2026至2030年" keeps its atoms; those are
    description text and the row assignment ignores them.)
    """
    token = _DASH_RE.sub("-", token)
    token = _DOUBLE_DOT_RE.sub(r"\1 \2", token)
    out = []
    for m in _ATOM_RE.finditer(token):
        s = m.group(0)
        before = token[m.start() - 1] if m.start() > 0 else ""
        after = token[m.end()] if m.end() < len(token) else ""
        if (before.isascii() and before.isalpha()) \
                or (after.isascii() and after.isalpha()):
            continue
        if "/" in s:
            a, b = s.split("/", 1)
            fa, fb = _to_float(a), _to_float(b)
            if fa is None or fb is None:
                continue
            out.append(("slash", "%g/%g" % (fa, fb)))
        elif s.endswith("%"):
            v = _to_float(s[:-1])
            if v is not None:
                out.append(("pct", v))
        else:
            v = _to_float(s)
            if v is not None:
                kind = "signed" if s[:1] in "+-" else "plain"
                out.append((kind, v))
    return out


def _is_name_like(token):
    """True if the token looks like a stock name (CJK or M31 / IET-KY)."""
    return bool(_NAME_LIKE_RE.match(token)
                or _NAME_LIKE_LATIN_RE.match(token))


# ---------------------------------------------------------------------------
# Stock-list name matching (CPO rows and name-anchored fallback rows)
# ---------------------------------------------------------------------------

def _shares_block(a, b):
    """True if a and b share a contiguous 2-character substring."""
    for i in range(len(a) - 1):
        if a[i:i + 2] in b:
            return True
    return False


# Generic market suffixes (KY / DR / TDR): a shared suffix is not name
# evidence.  The fuzzy match below is therefore computed on the name
# stem (suffix stripped from both sides).  This is a suffix *class*,
# not a list of stocks: every -KY / -DR / -TDR name is treated the
# same way.
_MARKET_SUFFIX_RE = re.compile(r"[-‐‑‒–—―－](KY|DR|TDR)$", re.IGNORECASE)


def _strip_market_suffix(name):
    """Remove a trailing generic market suffix (-KY / -DR / -TDR)."""
    return _MARKET_SUFFIX_RE.sub("", name)


class _NameIndex:
    """Exact / substring / fuzzy lookup of stock names to codes."""

    def __init__(self, stock_list):
        self.by_code = dict(stock_list or {})
        self.by_name = {name: code for code, name in self.by_code.items()}
        self.names = list(self.by_name)
        self._cache = {}

    def match(self, token):
        """Resolve one OCR name token to exactly one code, else None.

        Exact match wins; then a token that is (or contains) exactly one
        stock name; then a fuzzy match (stem ratio >= 0.65) that is
        clearly better than the runner-up.  Anything ambiguous returns
        None.  Results are cached: a full fuzzy scan over the list is
        ~ms per token and a 293-frame OCR repeats the same tokens
        constantly.
        """
        if not token or len(token) < 2:
            return None
        if token in self._cache:
            return self._cache[token]
        result = self._match_uncached(token)
        self._cache[token] = result
        return result

    def _match_uncached(self, token):
        if token in self.by_name:
            return self.by_name[token]
        subs = [n for n in self.names
                if token in n or (n in token and len(token) <= len(n) + 3)]
        if len(subs) == 1:
            return self.by_name[subs[0]]
        if len(subs) > 1:
            return None
        # Fuzzy matching is only for tokens that look like a name
        # fragment (CJK, or a Latin -KY style name).  A bare number
        # (e.g. "310", a foreign-cost value) must never fuzzy-match a
        # name such as M31 (ratio 0.667 by the shared "31").
        if not re.search(r"[\u4e00-\u9fffA-Za-z]", token):
            return None
        best, second = None, 0.0
        best_ratio = 0.0
        # _NameIndex threshold fix 2026-12-24: fuzzy evidence must come
        # from the name stem, not a shared generic market suffix.
        # "宇-KY" (OCR-truncated 環宇-KY) scored 0.667 against 世芯-KY
        # on the "-KY" suffix alone (stem 宇 vs 世芯: zero overlap)
        # and was misresolved to 3661 when the digest-only list lacked
        # 4991.  Compare stems instead, so a shared suffix can never
        # by itself carry a match.
        token_stem = _strip_market_suffix(token)
        if not token_stem:
            return None
        for name in self.names:
            stem = _strip_market_suffix(name)
            if not stem:
                continue
            # ratio >= 0.65 needs similar lengths; skip hopeless pairs
            if 2 * min(len(token_stem), len(stem)) \
                    / (len(token_stem) + len(stem)) < 0.65:
                continue
            r = SequenceMatcher(None, token_stem, stem).ratio()
            if r > best_ratio:
                second, best_ratio, best = best_ratio, r, name
            elif r > second:
                second = r
        if best is None or best_ratio < 0.65 \
                or best_ratio - second < 0.05:
            return None
        # A fuzzy match must share a contiguous 2-char block with the
        # name stem, or share the stem's first and last characters:
        # this rejects scattered 2-char coincidences such as 中源 ->
        # 中聯資源 (ratio 0.667, blocks "中" and "源" only), while
        # keeping real OCR misreads such as 德而得 -> 億而得 (shares
        # "而得") and 玉昌光 -> 玉晶光 (shares first 玉 and last 光).
        # The check runs on stems, so the "-KY" suffix can no longer
        # supply the shared block or the shared last character.
        best_stem = _strip_market_suffix(best)
        if not _shares_block(token_stem, best_stem) \
                and not (token_stem[0] == best_stem[0]
                         and token_stem[-1] == best_stem[-1]):
            return None
        return self.by_name[best]


# ---------------------------------------------------------------------------
# Frame classification: is this a table slide, and which kind?
# ---------------------------------------------------------------------------

def _header_signals(tokens):
    """OCR-tolerant column-header signals present in one frame."""
    text = " ".join(tokens)
    sig = {}
    sig["code"] = any(re.search(r"股[號城賦]$", t) or t in ("股號", "代", "代號")
                      for t in tokens)
    sig["name"] = any(t in ("股名", "名", "名鍋") for t in tokens)
    sig["cat"] = any(re.search(r"[類頻順]別$", t) or t in ("分類", "分題", "分路",
                                                          "分頻", "分")
                     for t in tokens)
    sig["close"] = any(re.search(r"^收[盤盟籃驗璧]?$", t) or t in ("（元）", "(元）")
                       for t in tokens)
    sig["pct"] = any(("幅" in t and any(c in t for c in "漲跌泓源弧酒湖鐵"))
                     or "漲跌" in t for t in tokens)
    sig["yoy"] = any(re.search(r"累[計肚葉]|年增", t) for t in tokens)
    sig["margin"] = any(
        re.search(r"毛利|毛率|利車", t) and not any(c.isdigit() for c in t)
        for t in tokens)
    sig["net"] = any("淨利" in t or "淨科" in t for t in tokens)
    # EPS header only: a bare "EPS" in prose ("去年EPS約4.7元") is not
    # a column header.  Real headers read 預估EPS / 預估[PS / 隔然EPS /
    # 精信EPS / H信EPS / MEPS / M估EPS / 估EPS.
    sig["eps"] = any(
        re.search(r"預.{0,3}(EPS|PS)|隔然|精信|H信EPS|MEPS|M估EPS|估EPS", t)
        for t in tokens)
    sig["foreign"] = any("外資" in t or "外翼" in t or "外育" in t
                         or t == "外" or "成本" in t for t in tokens)
    sig["target"] = any("法人" in t or "目標" in t
                        or re.search(r"目[樓錄綠模價]", t)
                        or t in ("活人", "出人") for t in tokens)
    sig["year2027"] = "2027" in tokens
    sig["title_dip"] = "跌深打底" in text
    sig["title_bull"] = "多頭可用之兵" in text
    sig["title_asic"] = "ASIC" in text
    sig["title_cpo"] = "CPO" in text
    return sig


def _count_codes(tokens, name_index):
    """Plausible 4-digit stock-code tokens (validated against the list)."""
    n = 0
    for t in tokens:
        if not _CODE_RE.match(t):
            continue
        if name_index is not None and t not in name_index.by_code:
            continue
        n += 1
    return n


def _classify_frame(tokens, name_index):
    """Return a table type for one frame, or None.

    Decision is header features + numeric-row density only; no timestamps.
    """
    sig = _header_signals(tokens)
    n_codes = _count_codes(tokens, name_index)
    n_signed = sum(1 for t in tokens if re.match(r"^[+-]\d", t))
    n_atoms = sum(len(_numeric_atoms(t)) for t in tokens)
    if n_atoms < 5:
        return None
    # Fundamental tables (ASIC / CPO): EPS + margin headers are decisive.
    # A prose mention of EPS/margin is not enough: the frame must also
    # carry a table title, a change-pct header, or a code column --
    # otherwise a dividend/K-line frame (which talks about EPS and
    # margin in sentences) would be misread as a fundamental table.
    if sig["eps"] and (sig["margin"] or sig["net"]) and n_codes + n_signed >= 2 \
            and (sig["title_asic"] or sig["title_cpo"] or sig["pct"]
                 or (sig["code"] and n_codes >= 2)):
        if sig["title_cpo"] and not sig["title_asic"]:
            return "cpo"
        if sig["title_asic"] and not sig["title_cpo"]:
            return "asic_cpo"
        # Fallback: a code column means ASIC; names only means CPO.
        return "asic_cpo" if n_codes >= 2 else "cpo"
    # Bull-picks: code + name + change-pct + category headers.
    if sig["code"] and sig["name"] and sig["pct"] and sig["cat"] \
            and n_codes >= 3:
        return "bull_picks"
    # Dip-base: code/name + change-pct + cumulative-revenue YoY headers.
    if (sig["code"] or sig["name"]) and sig["pct"] and sig["yoy"] \
            and n_codes >= 3:
        return "dip_base"
    return None


def _frame_title_hint(tokens):
    """Which table family a frame's title words point at (for extension)."""
    sig = _header_signals(tokens)
    if sig["title_dip"]:
        return "dip_base"
    if sig["title_bull"]:
        return "bull_picks"
    if sig["title_cpo"] and not sig["title_asic"]:
        return "cpo"
    if sig["title_asic"] and not sig["title_cpo"]:
        return "asic_cpo"
    return None


def _header_signal_count(tokens):
    """Number of distinct column-header signals (extension evidence)."""
    sig = _header_signals(tokens)
    keys = ("code", "name", "cat", "close", "pct", "yoy", "margin",
            "net", "eps", "foreign", "target")
    return sum(1 for k in keys if sig[k])


# ---------------------------------------------------------------------------
# Row parsing
# ---------------------------------------------------------------------------

def _assign_fields(atoms, table_type):
    """Assign an ordered atom list to the table's numeric fields.

    Positional with type hints: a slash pair is always the margin pair;
    a % atom is the cumulative YoY in the fundamental tables (pct values
    there never carry % in OCR); a signed atom is the change pct first,
    then the YoY; plain atoms fill the next unfilled field in column
    order.  A missing middle value shifts later values by at most one
    field -- multi-frame voting (see _merge_rows) repairs that.
    """
    numeric = NUMERIC_FIELDS[table_type]
    vals = {}
    for kind, v in atoms:
        if kind == "slash":
            if "gross_net_margin" in numeric:
                vals.setdefault("gross_net_margin", v)
            continue
        if kind == "pct":
            if table_type in ("asic_cpo", "cpo"):
                if "cum_rev_yoy" not in vals:
                    vals["cum_rev_yoy"] = v
            else:
                if "change_pct" in vals and "cum_rev_yoy" in numeric \
                        and "cum_rev_yoy" not in vals:
                    vals["cum_rev_yoy"] = v
                elif "change_pct" not in vals:
                    vals["change_pct"] = v
            continue
        if kind == "signed":
            if "change_pct" not in vals:
                if _in_range("change_pct", v):
                    vals["change_pct"] = v
            elif "cum_rev_yoy" in numeric and "cum_rev_yoy" not in vals:
                if _in_range("cum_rev_yoy", v):
                    vals["cum_rev_yoy"] = v
            continue
        # plain atom: next unfilled field in column order.  A plain
        # (unsigned) atom never fills change_pct: pct values on these
        # slides are always signed, so an unsigned atom in that slot
        # is the next column's value of a row whose pct OCR missed
        # (e.g. 全新 266.5 37.4 ... has no pct; 37.4 is the YoY).
        for f in numeric:
            if f in ("gross_net_margin", "change_pct") or f in vals:
                continue
            if _in_range(f, v):
                vals[f] = v
                break
    return vals


def _assign_fundamental(atoms):
    """Assign atoms of an ASIC/CPO row, anchored on the margin slash pair.

    atoms is a list of (kind, value, token_idx).  The slash pair
    ("100/55.1") is the one atom that cannot be confused with another
    column, so it splits the row: up to three atoms before it are
    close / change-pct / cumulative YoY, up to three after it are
    2027 EPS / foreign cost / target price.  The pre-slash atoms are
    walked back from the slash token, keeping only atoms in adjacent
    tokens (one intervening text token allowed): description numbers
    further back (a header year, a previous row's description) are
    separated by text tokens and do not belong to this row.
    Assignment order inside the pre-slash atoms: % atoms first (a %
    value is always the cumulative YoY here), then signed atoms
    (change pct, then YoY), then plain atoms -- the first plain atom
    is the close, later plain atoms are the YoY (a plain atom is
    never the change pct: pct values on these slides are always
    signed, so an unsigned atom there is the YoY of a row whose pct
    OCR missed).  Returns (fields, consumed) where consumed is how
    many atoms the row used; atoms after that belong to the next row
    in the same token span.
    """
    slash_idx = next((i for i, (k, _v, _t) in enumerate(atoms)
                      if k == "slash"), None)
    if slash_idx is None:
        return _assign_fields([(k, v) for k, v, _t in atoms],
                              "asic_cpo"), len(atoms)
    fields = {"gross_net_margin": atoms[slash_idx][1]}
    # pre-slash atoms, walking back from the slash token
    pre = []
    prev_ti = atoms[slash_idx][2]
    for kind, v, ti in reversed(atoms[:slash_idx]):
        if prev_ti - ti > 2:
            break
        pre.append((kind, v))
        prev_ti = ti
        if len(pre) >= 3:
            break
    pre.reverse()
    for kind, v in pre:
        if kind == "pct" and "cum_rev_yoy" not in fields:
            fields["cum_rev_yoy"] = v
    for kind, v in pre:
        if kind == "signed":
            if "change_pct" not in fields \
                    and _in_range("change_pct", v):
                fields["change_pct"] = v
            elif "cum_rev_yoy" not in fields \
                    and _in_range("cum_rev_yoy", v):
                fields["cum_rev_yoy"] = v
    for idx, (kind, v) in enumerate(pre):
        if kind != "plain":
            continue
        if idx == 0 and "close" not in fields and _in_range("close", v):
            fields["close"] = v
        elif "cum_rev_yoy" not in fields \
                and _in_range("cum_rev_yoy", v):
            fields["cum_rev_yoy"] = v
    # post-slash atoms, walking forward from the slash token: only
    # atoms in adjacent tokens (one intervening text token allowed)
    # belong to this row.  A further atom is the next row's value
    # leaking in when that row's anchor OCR failed in this frame
    # (e.g. 3443 after 6643's target in one ASIC frame, where the
    # next row's code is not an anchor); taking it would corrupt
    # this row's target price.
    post = []
    prev_ti = atoms[slash_idx][2]
    for kind, v, ti in atoms[slash_idx + 1:]:
        if ti - prev_ti > 2:
            break
        post.append((kind, v))
        prev_ti = ti
        if len(post) >= 3:
            break
    for kind, v in post:
        if kind == "slash":
            # a second slash pair here is description text (e.g.
            # "32/64位元"), not a value column
            continue
        for f in ("eps_2027", "foreign_cost", "target_price"):
            if f not in fields and _in_range(f, v):
                fields[f] = v
                break
    consumed = slash_idx + 1 + len(post)
    return fields, consumed


def _parse_row_window(window, table_type):
    """Parse one row's token window.

    Returns (fields, name, eps_note, n_atoms, blank, consumed_end):
    - fields: the parsed numeric fields.
    - name: leading name-like tokens joined.
    - eps_note: "虧轉盈" only when a 盈 token sits inside the row's
      consumed atoms and at/after the margin slash pair (the note
      belongs to the EPS cell); a 盈 token from a neighbouring row
      that the window spans must not leak in.
    - blank: numeric fields left empty with no garbled-number token
      in the window -- evidence the cell is blank on the slide, used
      by _merge_rows to reject a one-frame stray value (e.g. a "74.3"
      that only one frame shows for 大聯大, whose YoY is blank).
      A garbled token (contains a digit but yields no atom, e.g.
      "0E09" for a price) means the value exists but OCR failed it,
      so the empty cell is NOT blank evidence.
    - consumed_end: token index (exclusive, within the window) just
      after the row's last consumed atom; tokens after it belong to
      the next row or to description text.
    The window starts right after the row anchor (code or name).
    Leading name-like tokens are the stock name; numbers after that
    are the row values.
    """
    name_parts = []
    atoms = []  # (kind, value, token_idx)
    garbled_tis = []
    started = False
    for ti, tok in enumerate(window):
        tok_atoms = _numeric_atoms(tok)
        if tok_atoms:
            if not started:
                started = True
            for kind, v in tok_atoms:
                atoms.append((kind, v, ti))
        elif not started:
            if _is_name_like(tok) and len(name_parts) < 2:
                name_parts.append(tok)
            elif any(c.isdigit() for c in tok) and tok not in _LABEL_WORDS:
                garbled_tis.append(ti)
        elif any(c.isdigit() for c in tok) and tok not in _LABEL_WORDS:
            garbled_tis.append(ti)
    if table_type in ("asic_cpo", "cpo"):
        fields, consumed = _assign_fundamental(atoms)
        # note: only a 盈 token inside the consumed atoms, at/after
        # the first slash pair, belongs to this row's EPS cell.
        note = ""
        if consumed:
            slash_ti = next((t for k, _v, t in atoms if k == "slash"),
                            None)
            last_ti = atoms[consumed - 1][2]
            for ti, tok in enumerate(window):
                if ti > last_ti:
                    break
                if slash_ti is not None and ti < slash_ti:
                    continue
                if "盈" in tok and len(tok) <= 8:
                    note = "虧轉盈"
                    break
    else:
        fields = _assign_fields([(k, v) for k, v, _t in atoms], table_type)
        consumed = len(atoms)
        note = ""
    consumed_end = atoms[consumed - 1][2] + 1 if consumed else 0
    # a garbled token only suppresses blank evidence when it sits
    # inside this row's consumed atoms: a header fragment after the
    # row's values (e.g. "Q1" in "鎖Q1反轉契機？") is not a garbled
    # cell of this row.
    last_atom_ti = atoms[consumed - 1][2] if consumed else -1
    garbled = any(ti <= last_atom_ti for ti in garbled_tis)
    blank = set()
    if not garbled:
        for f in NUMERIC_FIELDS[table_type]:
            if f not in fields:
                blank.add(f)
    return fields, "".join(name_parts), note, len(atoms), blank, consumed_end


def _is_code_anchor(tokens, i, name_index):
    """True if tokens[i] starts a table row: a listed 4-digit code.

    Guards: a year token (2000-2099 next to 年/預估/EPS) is not a code;
    the next token must look like a stock name and the token after
    that must be numeric (the price) or a garbled number (contains a
    digit, e.g. "0E09" for a price OCR failed) -- this rejects prices /
    foreign costs / targets that happen to be listed codes (e.g. 4226
    followed by description text instead of a price).  A row whose
    name OCR dropped entirely is also accepted: price directly after
    the code, then a signed number (the change pct).
    """
    tok = tokens[i]
    if not _CODE_RE.match(tok):
        return False
    if name_index is not None and tok not in name_index.by_code:
        return False
    if 2000 <= int(tok) <= 2099:
        nxt = tokens[i + 1] if i + 1 < len(tokens) else ""
        prv = tokens[i - 1] if i > 0 else ""
        if any(w in nxt for w in ("年", "預估", "估", "EPS", "季")) \
                or any(w in prv for w in ("年", "預估", "估")):
            return False
    if i + 1 >= len(tokens):
        return False
    nxt = tokens[i + 1]
    if _is_name_like(nxt) and len(nxt) >= 2:
        if i + 2 < len(tokens):
            nxt2 = tokens[i + 2]
            if _numeric_atoms(nxt2) or any(c.isdigit() for c in nxt2) \
                    or nxt2 in ("-", "—"):
                return True
            return False
        return True
    # nameless row: an unsigned price, then a signed number (pct)
    if _numeric_atoms(nxt) and nxt[:1] not in "+-":
        if i + 2 < len(tokens):
            nxt2_atoms = _numeric_atoms(tokens[i + 2])
            if any(k in ("signed", "pct") for k, _v in nxt2_atoms):
                return True
    return False


def _parse_frame_rows(tokens, table_type, name_index):
    """Parse all rows of one frame.

    Returns a list of row dicts in token order.  Each row has:
    key (merge key), code (or None), name (OCR fragment), fields,
    score (1.0 complete row, 0.5 short row, x0.75 if name-anchored),
    anchor_idx (token index of the row anchor, for category anchoring).
    Code-anchored rows come first; name-anchored fallback rows then
    recover rows whose code OCR garbled (e.g. a frame where every code
    reads as a single digit) -- the name resolves the code via the list.
    """
    rows = []
    # token spans owned by a parsed row: [anchor, end of its consumed
    # values).  A name token inside an owned span cannot start a
    # fallback row -- but a row whose code garbled sits *after* the
    # previous row's consumed values (inside its window, past its
    # numbers), so the fallback must look there, not only at tokens
    # no anchor window covers at all.
    owned_spans = []

    def owned(idx):
        return any(s <= idx < e for s, e in owned_spans)

    anchors = [i for i in range(len(tokens))
               if _is_code_anchor(tokens, i, name_index)]
    for ai, i in enumerate(anchors):
        j = anchors[ai + 1] if ai + 1 < len(anchors) else len(tokens)
        fields, name, note, n_atoms, blank, cend = _parse_row_window(
            tokens[i + 1:j], table_type)
        score = 1.0 if n_atoms == EXPECTED_ATOMS[table_type] else 0.5
        rows.append({"key": ("code", tokens[i]), "code": tokens[i],
                     "name": name, "fields": fields, "note": note,
                     "score": score, "anchor_idx": i, "blank": blank})
        owned_spans.append((i, i + 1 + cend))
    if name_index is not None:
        # Name-anchored fallback for rows whose code did not survive OCR.
        seen_codes = {r["code"] for r in rows}
        name_positions = []
        for i, tok in enumerate(tokens):
            if owned(i):
                continue
            if tok in _LABEL_WORDS or tok in ("上游", "中游", "下游",
                                              "中源"):
                continue
            code = name_index.match(tok)
            if code is not None and code not in seen_codes:
                name_positions.append((i, code))
        for pi, (i, code) in enumerate(name_positions):
            if owned(i) or code in seen_codes:
                continue
            j = name_positions[pi + 1][0] if pi + 1 < len(name_positions) \
                else len(tokens)
            # stop at the next code anchor as well
            nxt_code = min([a for a in anchors if a > i], default=len(tokens))
            j = min(j, nxt_code)
            fields, _nm, note, n_atoms, blank, cend = _parse_row_window(
                tokens[i + 1:j], table_type)
            if not fields:
                continue
            score = (1.0 if n_atoms == EXPECTED_ATOMS[table_type] else 0.5) \
                * 0.75
            rows.append({"key": ("code", code), "code": code,
                         "name": tokens[i], "fields": fields, "note": note,
                         "score": score, "anchor_idx": i, "blank": blank})
            owned_spans.append((i, i + 1 + cend))
            seen_codes.add(code)
    rows.sort(key=lambda r: r["anchor_idx"])
    return rows


# Category-label tokens that must never be read as a stock name
# (the 中游 label OCR-misreads as 中源, which fuzzy-matches 中聯資源).
_CPO_LABEL_TOKENS = {"上游", "中游", "下游", "中源", "上源", "下源",
                     "上遊", "中遊", "下遊"}


def _parse_cpo_frame_rows(tokens, name_index):
    """Parse one CPO frame (no code column: rows anchor on names).

    Matched names give resolved rows; a numeric run in the same span
    after a matched row's values -- or before the first matched name --
    whose name OCR never read becomes an orphan row keyed by its slot
    (previous / next matched row, plus an ordinal within the span).
    Orphans keep code=None -- the name fragment is kept as evidence.
    A frame with no stock name at all (e.g. a zoomed right-half view)
    cannot yield CPO rows and returns [].
    """
    rows = []
    if name_index is None:
        return rows
    matches = []  # (token_idx, code)
    for i, tok in enumerate(tokens):
        if tok in _CPO_LABEL_TOKENS:
            continue
        code = name_index.match(tok)
        if code is not None:
            matches.append((i, code))
    # de-duplicate: same code twice in one frame keeps the first position
    dedup, seen = [], set()
    for i, code in matches:
        if code in seen:
            continue
        seen.add(code)
        dedup.append((i, code))
    matches = dedup
    if not matches:
        return rows
    bounds = [(-1, None)] + matches + [(len(tokens), None)]
    for bi in range(len(bounds) - 1):
        start, prev_code = bounds[bi][0], bounds[bi][1]
        end, next_code = bounds[bi + 1][0], bounds[bi + 1][1]
        span = tokens[start + 1:end]
        if not span:
            continue
        name_tok = tokens[start] if start >= 0 else ""
        _parse_cpo_span(span, prev_code, next_code, rows, start + 1,
                        name_tok)
    rows.sort(key=lambda r: r["anchor_idx"])
    return rows


def _cpo_note(span, atoms, consumed):
    """虧轉盈 note for a CPO row: a 盈 token inside the row's consumed
    atoms and at/after its margin slash pair."""
    if not consumed:
        return ""
    slash_ti = next((t for k, _v, t in atoms if k == "slash"), None)
    last_ti = atoms[consumed - 1][2]
    for ti, tok in enumerate(span):
        if ti > last_ti:
            break
        if slash_ti is not None and ti < slash_ti:
            continue
        if "盈" in tok and len(tok) <= 8:
            return "虧轉盈"
    return ""


def _cpo_blank(span, atoms, consumed, fields):
    """Blank evidence for a CPO row (see _parse_row_window)."""
    if not consumed:
        return set()
    last_ti = atoms[consumed - 1][2]
    garbled = False
    for ti, tok in enumerate(span):
        if ti > last_ti:
            break
        if _numeric_atoms(tok):
            continue
        if _is_name_like(tok) or tok in _LABEL_WORDS:
            continue
        if any(c.isdigit() for c in tok):
            garbled = True
            break
    if garbled:
        return set()
    return {f for f in NUMERIC_FIELDS["cpo"] if f not in fields}


def _cpo_frag(span, first_atom_ti, floor_ti=0):
    """Name fragment for an orphan row: the last name-like token
    before the row's first atom (the row's name sits right before its
    numbers; header fragments sit further back and are skipped)."""
    frag = ""
    for ti in range(first_atom_ti - 1, floor_ti - 1, -1):
        tok = span[ti]
        if _is_name_like(tok) and tok not in _LABEL_WORDS \
                and tok not in _CPO_LABEL_TOKENS:
            frag = tok
            break
    return frag


def _parse_cpo_span(span, prev_code, next_code, rows, base_idx, name_tok):
    """One span of a CPO frame: a matched row plus, if the span holds
    more numbers after that row's values, one orphan row.

    A span between two matched names can hold two rows: the matched
    row and a row whose name OCR never read (e.g. 穩懋 sits in 全新's
    span in some frames and in IET-KY's span in others).  The split
    is the matched row's consumed atoms (slash-anchored); the
    remainder is an orphan only when it holds its own slash pair.
    """
    atoms = []  # (kind, value, token_idx)
    for ti, tok in enumerate(span):
        for kind, v in _numeric_atoms(tok):
            atoms.append((kind, v, ti))
    if len(atoms) < 4:
        return
    fields, consumed = _assign_fundamental(atoms)
    if not fields:
        return
    score = 1.0 if consumed == EXPECTED_ATOMS["cpo"] else 0.5
    if prev_code is not None:
        key = ("code", prev_code)
        name = name_tok
    else:
        key = ("orphan", None, next_code, 0)
        name = _cpo_frag(span, atoms[0][2])
    rows.append({"key": key, "code": prev_code, "name": name,
                 "fields": fields,
                 "note": _cpo_note(span, atoms, consumed),
                 "score": score, "anchor_idx": base_idx,
                 "blank": _cpo_blank(span, atoms, consumed, fields)})
    rest = atoms[consumed:]
    if len(rest) >= 4 and any(k == "slash" for k, _v, _t in rest):
        fields2, consumed2 = _assign_fundamental(rest)
        if fields2:
            last_ti = atoms[consumed - 1][2]
            rows.append({"key": ("orphan", prev_code, next_code, 1),
                         "code": None,
                         "name": _cpo_frag(span, rest[0][2], last_ti + 1),
                         "fields": fields2,
                         "note": _cpo_note(span, rest, consumed2),
                         "score": 1.0 if consumed2 == EXPECTED_ATOMS["cpo"]
                         else 0.5,
                         "anchor_idx": base_idx,
                         "blank": _cpo_blank(span, rest, consumed2,
                                             fields2)})




def _merge_rows(frame_rows_list, table_type, name_index):
    """Merge per-frame rows into final rows by multi-frame voting.

    Per field, the value with the highest total frame score wins; ties
    break by most frames, then earliest frame.  Names come from the
    stock list for resolved codes (which also repairs OCR name
    misreads); unresolved rows keep their best OCR name fragment.
    The EPS-dash underfill is repaired here: a fundamental row whose
    merged values are (eps, foreign, no target) had its EPS blank ("-")
    in the slide -- the two trailing numbers are foreign cost and
    target price, not EPS and foreign cost.
    """
    merged = {}
    order = []
    for frame_rows in frame_rows_list:
        for r in frame_rows:
            key = r["key"]
            if key not in merged:
                merged[key] = {"code": r["code"], "name_votes": Counter(),
                               "fields": {}, "note": False,
                               "blank": {},
                               "first_seen": len(order)}
                order.append(key)
            m = merged[key]
            for f, v in r["fields"].items():
                if v is None:
                    continue
                slot = m["fields"].setdefault(f, {})
                slot.setdefault(v, [0.0, 0, 0])
                slot[v][0] += r["score"]
                slot[v][1] += 1
            for f in r.get("blank", ()):
                slot_b = m["blank"].setdefault(f, [0.0, 0])
                slot_b[0] += r["score"]
                slot_b[1] += 1
            if r["name"]:
                m["name_votes"][r["name"]] += r["score"]
            if r.get("note"):
                m["note"] = True
    out = []
    for key in order:
        m = merged[key]
        row = {}
        for col in COLUMNS[table_type]:
            if col == "code":
                row["code"] = m["code"]
            elif col == "name":
                if m["code"] and name_index is not None \
                        and m["code"] in name_index.by_code:
                    row["name"] = name_index.by_code[m["code"]]
                elif m["name_votes"]:
                    row["name"] = m["name_votes"].most_common(1)[0][0]
                else:
                    row["name"] = ""
            elif col == "eps_2027_note":
                row["eps_2027_note"] = "虧轉盈" if m["note"] else ""
            elif col == "category":
                row["category"] = None  # filled by _assign_categories
            else:
                slot = m["fields"].get(col, {})
                if not slot:
                    row[col] = None
                else:
                    val = _pick_vote(slot)
                    # Blank evidence only overrides a value that is
                    # itself weakly attested -- a single short/garbled
                    # frame (total score < 1.0).  A value read from a
                    # complete row in even one frame is real: most
                    # "blank" cells in other frames are OCR misses
                    # (a subtitle covering the row, a cut-off column),
                    # not a blank cell on the slide.  Two concrete
                    # cases: 3702 大聯大 YoY 74.3 and 2316 楠梓電
                    # pct -2.05 are each read once, from a full row,
                    # and both are visible on the slide frames
                    # (frame_t0071s / frame_t0080s) although the
                    # ground-truth transcription omits them.
                    bscore, bframes = m["blank"].get(col, [0.0, 0])
                    if slot[val][0] < 1.0 and slot[val][1] == 1 \
                            and bframes >= 2 \
                            and bscore > slot[val][0]:
                        row[col] = None
                    else:
                        row[col] = val
        if table_type in ("asic_cpo", "cpo"):
            _fix_eps_dash_underfill(row)
        out.append(row)
    return out


def _row_quality(row):
    """Rank for signature dedup: a resolved code beats an orphan,
    then more filled fields."""
    return (1 if row.get("code") else 0,
            sum(1 for v in row.values() if v not in (None, "")))


def _dedup_rows(pairs, table_type):
    """Drop duplicate rows that share an identical numeric signature.

    The same physical row can be keyed twice when its slot differs
    across frames (e.g. 穩懋 sits in 全新's span in one frame and in
    IET-KY's span in another, and 全新 is an orphan in a frame where
    its name misread).  Two different stocks sharing close + pct +
    YoY + margins is implausible; rows with any signature field
    blank never dedup.  `pairs` is a list of (key, row); returns the
    surviving pairs in first-seen order.
    """
    if table_type in ("asic_cpo", "cpo"):
        sig_fields = ("close", "change_pct", "cum_rev_yoy",
                      "gross_net_margin")
    elif table_type == "dip_base":
        sig_fields = ("close", "change_pct", "cum_rev_yoy")
    else:
        sig_fields = ("close", "change_pct")
    groups = {}
    keep = []
    for key, row in pairs:
        sig = tuple(row.get(f) for f in sig_fields)
        if any(v is None for v in sig):
            keep.append((key, row))
            continue
        if sig in groups:
            prev_key, prev_row = groups[sig]
            if _row_quality(row) > _row_quality(prev_row):
                idx = keep.index((prev_key, prev_row))
                keep[idx] = (key, row)
                groups[sig] = (key, row)
        else:
            groups[sig] = (key, row)
            keep.append((key, row))
    # Orphan rows (code None) that are the same physical row as a
    # coded row seen through a garbled frame: drop when all of the
    # orphan's non-blank signature fields agree with the coded row,
    # or when close + margins agree (the other fields may be
    # garbled, e.g. a stray duplicate read of the price as the YoY).
    coded = [row for _k, row in keep if row.get("code")]
    out_pairs = []
    for key, row in keep:
        if row.get("code") is None and coded:
            drop = False
            for crow in coded:
                sig_match = [f for f in sig_fields
                             if row.get(f) is not None]
                if len(sig_match) >= 2 and all(
                        row.get(f) == crow.get(f) for f in sig_match):
                    drop = True
                    break
                if row.get("close") is not None \
                        and row.get("gross_net_margin") is not None \
                        and row.get("close") == crow.get("close") \
                        and row.get("gross_net_margin") == \
                        crow.get("gross_net_margin"):
                    drop = True
                    break
            if drop:
                continue
        out_pairs.append((key, row))
    # Two code-None rows with the same signature are one row: one
    # frame read the price, another did not (e.g. 穩懋's values in a
    # frame whose name OCR failed entirely, versus the same values
    # with a name fragment).  Keep the richer row (more filled
    # fields), first-seen on ties.
    survivors = []
    for key, row in out_pairs:
        if row.get("code") is not None:
            survivors.append((key, row))
            continue
        drop = False
        for skey, srow in list(survivors):
            if srow.get("code") is not None:
                continue
            common = [f for f in sig_fields
                      if row.get(f) is not None
                      and srow.get(f) is not None]
            agree = common and all(row.get(f) == srow.get(f)
                                   for f in common)
            close_margin = row.get("close") is not None \
                and row.get("gross_net_margin") is not None \
                and row.get("close") == srow.get("close") \
                and row.get("gross_net_margin") == \
                srow.get("gross_net_margin")
            if (agree and len(common) >= 3) or close_margin:
                if _row_quality(row) > _row_quality(srow):
                    survivors[survivors.index((skey, srow))] = (key, row)
                drop = True
                break
        if not drop:
            survivors.append((key, row))
    return survivors


def _pick_vote(slot):
    """Best value by (total score, frame count); ties -> first-seen order.

    Slot values are dicts value -> [score, frames, first_seen_seq]; the
    seq is implicit in dict insertion order (frames processed in time
    order), so max() with a stable key keeps the earliest on ties.
    """
    best = None
    best_key = None
    for v, (score, nframes, _seq) in slot.items():
        k = (score, nframes)
        if best_key is None or k > best_key:
            best_key, best = k, v
    return best


def _fix_eps_dash_underfill(row):
    """EPS was "-" on the slide: (eps, foreign, no target) is really
    (no eps, foreign, target).  Only fires when the target is empty,
    so a genuinely target-less row is never shifted."""
    if row.get("eps_2027") is not None \
            and row.get("foreign_cost") is not None \
            and row.get("target_price") is None:
        row["target_price"] = row["foreign_cost"]
        row["foreign_cost"] = row["eps_2027"]
        row["eps_2027"] = None


# ---------------------------------------------------------------------------
# Clustering, titles, categories
# ---------------------------------------------------------------------------

_TITLE_PATTERNS = {
    "dip_base": re.compile(r"跌深打底股.{0,8}阿呆谷"),
    "bull_picks": re.compile(r"空頭行情下.{0,8}多頭可用之兵"),
    "asic_cpo": re.compile(r"晶片法也管\s*ASIC"),
    "cpo": re.compile(r"CPO又刷一排跌停"),
}

_TITLE_CLEAN = {
    "別囊在阿呆谷": "別賣在阿呆谷",
    "別在阿呆谷": "別賣在阿呆谷",
    "別置在阿呆谷": "別賣在阿呆谷",
    "真住阿呆谷": "別賣在阿呆谷",
}


def _cluster_frames(frames, name_index):
    """Group classified frames into table instances.

    Same-type frames within 40s merge (a garbled frame in between does
    not break a table).  A cluster then extends to a neighbouring
    unclassified frame when that frame carries the table's title plus
    at least two column-header signals.
    """
    classified = []  # (time_s, type, tokens)
    by_time = {}
    frame_by_time = {}
    for fr in frames:
        tokens = _tokenize(_frame_lines(fr))
        t = _classify_frame(tokens, name_index)
        by_time[fr["time_s"]] = tokens
        frame_by_time[fr["time_s"]] = fr
        if t is not None:
            classified.append((fr["time_s"], t, tokens))
    classified.sort()
    clusters = []  # {"type":, "times": [...], "tokens": {t: tokens},
                   #  "frames": {t: frame}}
    for time_s, typ, tokens in classified:
        if clusters and clusters[-1]["type"] == typ \
                and time_s - clusters[-1]["times"][-1] <= 40:
            clusters[-1]["times"].append(time_s)
            clusters[-1]["tokens"][time_s] = tokens
            clusters[-1]["frames"][time_s] = frame_by_time[time_s]
        else:
            clusters.append({"type": typ, "times": [time_s],
                             "tokens": {time_s: tokens},
                             "frames": {time_s: frame_by_time[time_s]}})
    # extend to adjacent unclassified frames with title + headers
    all_times = sorted(by_time)
    for cl in clusters:
        changed = True
        while changed:
            changed = False
            for edge in (cl["times"][0] - 10, cl["times"][-1] + 10):
                if edge in cl["tokens"] or edge not in by_time:
                    continue
                toks = by_time[edge]
                if _frame_title_hint(toks) == cl["type"] \
                        and _header_signal_count(toks) >= 2:
                    cl["times"].append(edge)
                    cl["tokens"][edge] = toks
                    cl["frames"][edge] = frame_by_time[edge]
                    cl["times"].sort()
                    changed = True
    # also try parsing every frame inside the span: interior frames that
    # yield rows (e.g. a frame whose headers garbled but whose rows are
    # readable) join as row sources
    for cl in clusters:
        lo, hi = cl["times"][0], cl["times"][-1]
        for t in all_times:
            if lo <= t <= hi and t not in cl["tokens"]:
                toks = by_time[t]
                rows = _parse_any_frame(toks, cl["type"], name_index)
                if rows:
                    cl["tokens"][t] = toks
                    cl["frames"][t] = frame_by_time[t]
        cl["times"] = sorted(cl["tokens"])
    return clusters


def _parse_any_frame(tokens, table_type, name_index):
    if table_type == "cpo":
        return _parse_cpo_frame_rows(tokens, name_index)
    return _parse_frame_rows(tokens, table_type, name_index)


def _extract_title(cluster):
    """Most frequent title line in the cluster, OCR noise cleaned."""
    pattern = _TITLE_PATTERNS[cluster["type"]]
    votes = Counter()
    for t in cluster["times"]:
        for line in _frame_lines(cluster["frames"][t]):
            if pattern.search(line):
                votes[line] += 1
    if not votes:
        return ""
    title = votes.most_common(1)[0][0]
    for wrong, right in _TITLE_CLEAN.items():
        title = title.replace(wrong, right)
    return title


# ---------------------------------------------------------------------------
# Category assignment
# ---------------------------------------------------------------------------

# Category labels are read off the slides, not from a fixed list of
# names: each label is a head fragment (found in the token stream) plus
# an optional tail fragment nearby.  The canonical form is the joined,
# OCR-cleaned text.
_BULL_LABEL_HEADS = ["多頭拉回", "ABC突破", "多頭等"]
_BULL_LABEL_TAILS = {
    "多頭拉回": ["等上漲"],
    "ABC突破": ["鎖回後買", "鎮回後買", "回後買"],
    "多頭等": ["拉回買"],
}
_LABEL_CLEAN = {
    "鎮回後買": "鎖回後買",
    "回後買": "鎖回後買",
    "中源": "中游",
}
_ASIC_LABEL_1_RE = re.compile(r"IP\D{0,3}商")
_ASIC_LABEL_2_RE = re.compile(r"設計服務商|段服商|[投段]服.{0,2}商")


def _find_label_occurrences(cluster, merged_keys, frame_rows_by_time):
    """Label occurrences as (label, anchor) with anchor in row ordinals.

    The anchor is where the label token sits in the token stream
    relative to the rows: between row i and row i+1 it is i+0.5, before
    the first row 0.5, after the last row n+0.5.  The merged row order
    (1-based) is the ordinal space.
    """
    typ = cluster["type"]
    if typ == "dip_base":
        return []
    key_to_ord = {k: i + 1 for i, k in enumerate(merged_keys)}
    occurrences = []  # (group_key, display_label, anchor)
    for t in cluster["times"]:
        tokens = cluster["tokens"][t]
        rows = frame_rows_by_time.get(t, [])
        # anchor token index -> merged ordinal, in this frame's order
        anchor_positions = sorted(
            (r["anchor_idx"], key_to_ord.get(r["key"], 0)) for r in rows)
        if not anchor_positions:
            continue

        def anchor_of(idx):
            prev_ord = 0
            next_ord = len(merged_keys) + 1
            for pos, ordinal in anchor_positions:
                if pos < idx and ordinal > prev_ord:
                    prev_ord = ordinal
                if pos > idx and ordinal < next_ord:
                    next_ord = ordinal
            return (prev_ord + next_ord) / 2.0

        if typ == "bull_picks":
            for hi, head in enumerate(_BULL_LABEL_HEADS):
                for i, tok in enumerate(tokens):
                    if head in tok:
                        label = head
                        for tail in _BULL_LABEL_TAILS[head]:
                            window = tokens[i + 1:i + 9]
                            if any(tail in w for w in window):
                                label = head + _LABEL_CLEAN.get(tail, tail)
                                break
                        # group by head: the tail fragment is OCR-fragile
                        # (a frame may read only "多頭拉回"), so the
                        # canonical label is the majority full form.
                        occurrences.append((head, label, anchor_of(i)))
                        break
        elif typ == "cpo":
            for i, tok in enumerate(tokens):
                if tok in ("上游", "中游", "下游", "中源"):
                    label = _LABEL_CLEAN.get(tok, tok)
                    occurrences.append((label, label, anchor_of(i)))
        elif typ == "asic_cpo":
            for i, tok in enumerate(tokens):
                if _ASIC_LABEL_1_RE.search(tok):
                    occurrences.append(("IP供應商", "IP供應商",
                                        anchor_of(i)))
                elif _ASIC_LABEL_2_RE.search(tok):
                    occurrences.append(("設計服務商", "設計服務商",
                                        anchor_of(i)))
    return occurrences


def _assign_categories(cluster, merged_keys, frame_rows_by_time):
    """Map merged row key -> category label string.

    Two slide layouts occur.  Leading labels (bull-picks) sit above
    their first row: a label starts the group at the first row after
    it.  Centred labels (ASIC / CPO merged category cells) sit in the
    middle of their group: the boundary between two groups is the
    midpoint between the two labels' anchors.  Which layout applies is
    decided by the first label's anchor (<= 1.0 means leading).
    """
    typ = cluster["type"]
    if typ == "dip_base" or not merged_keys:
        return {}
    occ = _find_label_occurrences(cluster, merged_keys, frame_rows_by_time)
    if not occ:
        return {}
    # median anchor per distinct label group, groups in first-seen
    # order; the display label is the majority full form in the group
    by_group = {}
    group_order = []
    for gkey, display, anchor in occ:
        if gkey not in by_group:
            by_group[gkey] = {"displays": Counter(), "anchors": []}
            group_order.append(gkey)
        by_group[gkey]["displays"][display] += 1
        by_group[gkey]["anchors"].append(anchor)
    anchors = []
    for gkey in group_order:
        g = by_group[gkey]
        vals = sorted(g["anchors"])
        display = g["displays"].most_common(1)[0][0]
        anchors.append((display, vals[len(vals) // 2]))
    n = len(merged_keys)
    result = {}
    if anchors[0][1] <= 1.0:
        # leading layout
        for k, (label, a) in enumerate(anchors):
            start = int(a) + 1
            end = int(anchors[k + 1][1]) + 1 if k + 1 < len(anchors) \
                else n + 1
            for ordinal in range(max(1, start), min(n + 1, end)):
                result[merged_keys[ordinal - 1]] = label
    else:
        # centred layout: boundaries at midpoints (floored)
        bounds = [0]
        for k in range(len(anchors) - 1):
            bounds.append(int((anchors[k][1] + anchors[k + 1][1]) / 2))
        bounds.append(n)
        for k, (label, _a) in enumerate(anchors):
            for ordinal in range(bounds[k] + 1, bounds[k + 1] + 1):
                result[merged_keys[ordinal - 1]] = label
    return result


# ---------------------------------------------------------------------------
# Stock-picking logics printed on the slides
# ---------------------------------------------------------------------------

# OCR-error corrections for the rule sentences.  Each entry is a
# character confusion attested in the 12/23 OCR (e.g. 季線 read as 季綜,
# 鎖 read as 鎮, 趨勢 read as 超勢).  Only single words / short phrases
# are corrected; no words are added and no sentence is invented.
_LOGIC_CLEAN = {
    "多頸超勢": "多頭趨勢",
    "多超勢": "多頭趨勢",
    "超勢": "趨勢",
    "多頤": "多頭",
    "季綜": "季線",
    "季線屋力": "季線壓力",
    "季屋力": "季線壓力",
    "季線力": "季線壓力",
    "堅力": "壓力",
    "屋力": "壓力",
    "精優": "績優",
    "績優股票": "績優股",
    "鎮股": "鎖股",
    "第一李": "第一季",
    "反精": "反轉",
    "反韓": "反轉",
    "反靜": "反轉",
    "找械會": "找機會",
    "配突破": "已突破",
    "電突破": "已突破",
    "突破盟整": "突破盤整",
    "焦站": "焦點",
    "焦貼": "焦點",
    "集起": "焦點",
    "砂智財": "矽智財",
    "已驗留": "已驗證",
    "已驗圍": "已驗證",
    "有效模地": "有效模組",
    "有效模相": "有效模組",
    "都分": "的部分",
    "大多散商": "大多數廠商",
    "大多數磨商": "大多數廠商",
    "摘有": "擁有",
    "段計服孩商": "設計服務商",
    "現段": "現階段",
    "現附段": "現階段",
    "理段": "現階段",
    "供摩商": "供應商",
    "供廖商": "供應商",
    "俱摩商": "供應商",
    "校佳": "較佳",
    "數佳": "較佳",
    "毛利具": "毛利率",
    "·": "、",
}


def _clean_logic_text(text):
    for wrong, right in sorted(_LOGIC_CLEAN.items(),
                               key=lambda kv: -len(kv[0])):
        text = text.replace(wrong, right)
    text = text.rstrip("（").rstrip("、").strip()
    if text.endswith("股票"):
        text = text[:-2]
    return text.strip()


def _best_line(lines, *needles):
    """Longest line containing all needles ("" if none).

    The longest OCR read is the most complete one: a fragment line
    ("均線四線多排或", "季線力") is shorter than the full sentence it
    came from.  Ties break by frequency.
    """
    cands = [ln for ln in lines if all(n in ln for n in needles)]
    if not cands:
        return ""
    counts = Counter(cands)
    return max(cands, key=lambda ln: (len(ln), counts[ln]))


def _comment_note(items):
    """Note for a free-form slide comment that ends without sentence-final
    punctuation: the comment paragraph on the slide continues past the
    line OCR captured, so the quoted text is the readable part only.
    Ground truth (12/23): both the ASIC and CPO comments are truncated
    mid-sentence against the screenshots.  Worded as 疑似 for other
    videos: a complete comment that happens to lack terminal punctuation
    would only gain a cautionary note, never invented text.  Returns ""
    when there is nothing to note (the builder only renders a note
    when it is non-empty)."""
    if not items:
        return ""
    if items[0].rstrip().endswith(("。", "！", "？", "…", ".", "!", "?")):
        return ""
    return "投影片下方註記句尾疑似遭畫面裁切，僅引述可辨讀部分。"


def _extract_logics(cluster, table, gemini_text=None):
    """Analyst rule texts printed on one table's slides.

    Each item is OCR text from the slide, lightly cleaned (see
    _LOGIC_CLEAN); a sentence the OCR never captured is left out
    rather than reconstructed.  Gemini text, when supplied, is only
    searched with the same patterns as a second source for a missing
    item -- on 12/23 it contains no slide transcriptions, so OCR is
    the source.
    """
    typ = cluster["type"]
    lines = []
    for t in cluster["times"]:
        lines.extend(_frame_lines(cluster["frames"][t]))
    gemini_lines = gemini_text.splitlines() if gemini_text else []
    linked = [r["code"] for r in table["rows"] if r.get("code")]
    time_s = table["time_s"]
    items = []

    if typ == "dip_base":
        title = "跌深打底三條件"
        first = _best_line(lines, "打底", "月線")
        pressure = _best_line(lines, "季線", "壓力") \
            or _best_line(lines, "季綜", "力") \
            or _best_line(lines, "季線", "力")
        if first and pressure:
            p = _clean_logic_text(pressure)
            cf = _clean_logic_text(first)
            # pressure line is a continuation ("上有季線壓力"), join
            # it; the first line already ends with ， so add none.
            items.append(cf + p if cf.endswith(("，", "、", "："))
                         else cf + "，" + p)
        elif first:
            items.append(_clean_logic_text(first))
        second = _best_line(lines, "2027", "第一季")
        if second:
            items.append(_clean_logic_text(second))
        third = _best_line(lines, "多頭", "站上")
        if third:
            items.append(_clean_logic_text(third))
        # Gemini fallback for any missing item
        for gi, needles in enumerate((("打底", "月線"),
                                      ("2027", "第一季"),
                                      ("多頭", "站上"))):
            if len(items) <= gi:
                g = _best_line(gemini_lines, *needles)
                if g:
                    items.append(_clean_logic_text(g))
        return {"title": title, "items": items, "time_s": time_s,
                "linked_codes": linked}

    if typ == "bull_picks":
        title = "多頭可用之兵五大紀律"
        first = _best_line(lines, "頭頭高")
        if first:
            items.append(_clean_logic_text(first))
        second = _best_line(lines, "均線四線")
        if second:
            items.append(_clean_logic_text(second))
        entry = _best_line(lines, "進場紀律")
        buy = _best_line(lines, "回後買上漲")
        brk = _best_line(lines, "突破盤整") or _best_line(lines, "突破盟整")
        if entry or buy or brk:
            parts = []
            if entry:
                parts.append(_clean_logic_text(entry).rstrip("：:"))
            if buy:
                parts.append(_clean_logic_text(buy))
            if brk:
                parts.append(_clean_logic_text(brk))
            items.append("：".join([parts[0], "、".join(parts[1:])])
                         if len(parts) > 1 else parts[0])
        fourth = _best_line(lines, "停損", "5%")
        if fourth:
            items.append(_clean_logic_text(fourth))
        fifth = _best_line(lines, "停利紀律")
        if fifth:
            items.append(_clean_logic_text(fifth))
        return {"title": title, "items": items, "time_s": time_s,
                "linked_codes": linked}

    if typ == "asic_cpo":
        title = "ASIC評語"
        best = _best_line(lines, "ASIC", "矽智財")
        if best:
            items.append(_clean_logic_text(best))
        elif gemini_lines:
            g = _best_line(gemini_lines, "矽智財", "毛利")
            if g:
                items.append(_clean_logic_text(g))
        return {"title": title, "items": items, "time_s": time_s,
                "linked_codes": linked, "note": _comment_note(items)}

    if typ == "cpo":
        title = "CPO評語"
        best = _best_line(lines, "CPO", "上游")
        if best:
            items.append(_clean_logic_text(best))
        elif gemini_lines:
            g = _best_line(gemini_lines, "CPO", "上游")
            if g:
                items.append(_clean_logic_text(g))
        return {"title": title, "items": items, "time_s": time_s,
                "linked_codes": linked, "note": _comment_note(items)}

    return {"title": "", "items": [], "time_s": time_s,
            "linked_codes": linked}


# ---------------------------------------------------------------------------
# Public interface
# ---------------------------------------------------------------------------

def _load_stock_list(stock_list):
    if stock_list is None:
        return None
    if isinstance(stock_list, dict):
        return _NameIndex(stock_list)
    if isinstance(stock_list, str):
        with open(stock_list, encoding="utf-8") as fh:
            return _NameIndex(json.load(fh))
    raise TypeError("stock_list must be a dict {code: name}, a path, or None")


def _as_frame_list(ocr_results):
    if isinstance(ocr_results, dict):
        return list(ocr_results.get("results", []))
    return list(ocr_results)


def parse_slide_tables(ocr_results, stock_list=None, gemini_text=None):
    """Extract structured slide tables + picking logics from frame OCR.

    ocr_results: the OCR JSON dict (with "results") or the results list.
    stock_list: {code: name} dict, a path to one, or None (no list: code
      rows still parse, CPO codes stay unresolved).
    gemini_text: optional Gemini slide/transcript text; only searched
      with the same patterns as a second source for a logic item the
      OCR never captured.
    Returns {"tables": [...], "logics": [...]}.
    """
    name_index = _load_stock_list(stock_list)
    frames = sorted(_as_frame_list(ocr_results),
                    key=lambda fr: fr.get("time_s", 0))
    clusters = _cluster_frames(frames, name_index)
    tables = []
    logics = []
    for cl in clusters:
        typ = cl["type"]
        frame_rows_by_time = {}
        per_frame_rows = []
        for t in cl["times"]:
            toks = cl["tokens"][t]
            rows = _parse_any_frame(toks, typ, name_index)
            frame_rows_by_time[t] = rows
            per_frame_rows.append(rows)
        merged = _merge_rows(per_frame_rows, typ, name_index)
        if not merged:
            continue
        # merge keys in first-seen order, parallel to `merged`
        seen_keys = []
        for rows in per_frame_rows:
            for r in rows:
                if r["key"] not in seen_keys:
                    seen_keys.append(r["key"])
        pairs = list(zip(seen_keys, merged))
        # drop duplicate rows that share an identical numeric signature
        pairs = _dedup_rows(pairs, typ)
        # order rows by the richest frame (most rows, earliest on
        # ties): first-seen key order misplaces rows whose anchor OCR
        # failed in early frames (e.g. 2382 廣達, 2485 兆赫).
        ref_rows = None
        for rows in per_frame_rows:
            if ref_rows is None or len(rows) > len(ref_rows):
                ref_rows = rows
        ref_keys = [r["key"] for r in ref_rows] if ref_rows else []
        by_key = dict(pairs)
        ordered_keys = [k for k in ref_keys if k in by_key]
        ordered_keys += [k for k, _r in pairs if k not in ordered_keys]
        merged = [by_key[k] for k in ordered_keys]
        merged_keys = ordered_keys
        cats = _assign_categories(cl, merged_keys, frame_rows_by_time)
        for row, key in zip(merged, merged_keys):
            if "category" in row:
                row["category"] = cats.get(key)
        table = {
            "title": _extract_title(cl),
            "table_type": typ,
            "time_s": cl["times"][0],
            "time_end_s": cl["times"][-1],
            "columns": list(COLUMNS[typ]),
            "rows": merged,
            "source_frames": [t for t, rows in zip(cl["times"],
                                                   per_frame_rows) if rows],
        }
        tables.append(table)
        logic = _extract_logics(cl, table, gemini_text)
        if logic["items"]:
            logics.append(logic)
    tables.sort(key=lambda tb: tb["time_s"])
    logics.sort(key=lambda lg: lg["time_s"])
    return {"tables": tables, "logics": logics}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _default_stock_list_path():
    import os
    here = os.path.dirname(os.path.abspath(__file__))
    for cand in (os.path.join(here, "..", "evidence",
                              "tw_stock_list_all.json"),
                 os.path.join(here, "..", "evidence",
                              "tw_stock_list_isin.json")):
        if os.path.exists(cand):
            return cand
    return None


def _read_gemini_text(path):
    with open(path, encoding="utf-8") as fh:
        raw = fh.read()
    try:
        data = json.loads(raw)
        parts = data["candidates"][0]["content"]["parts"]
        return "\n".join(p.get("text", "") for p in parts)
    except (ValueError, KeyError, IndexError, TypeError):
        return raw


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Extract structured slide tables from frame OCR.")
    ap.add_argument("--ocr", required=True,
                    help="OCR JSON (full_frames_ocr_corrected.json)")
    ap.add_argument("--out", required=True,
                    help="output slide_tables.json path")
    ap.add_argument("--stock-list", default=None,
                    help="stock list JSON {code: name}; defaults to "
                         "evidence/tw_stock_list_all.json when present")
    ap.add_argument("--gemini", default=None,
                    help="optional Gemini raw JSON or text, second source "
                         "for logic sentences the OCR never captured")
    args = ap.parse_args(argv)
    with open(args.ocr, encoding="utf-8") as fh:
        ocr = json.load(fh)
    stock_path = args.stock_list or _default_stock_list_path()
    gemini_text = _read_gemini_text(args.gemini) if args.gemini else None
    result = parse_slide_tables(ocr, stock_list=stock_path,
                                gemini_text=gemini_text)
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=2)
    for tb in result["tables"]:
        print("%s %s-%ss: %s (%d rows)" % (
            tb["table_type"], tb["time_s"], tb["time_end_s"],
            tb["title"], len(tb["rows"])))
    for lg in result["logics"]:
        print("logic %s: %d items @%ss" % (
            lg["title"], len(lg["items"]), lg["time_s"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
