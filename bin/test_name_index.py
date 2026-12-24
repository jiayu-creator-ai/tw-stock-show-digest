#!/usr/bin/env python3
"""Synthetic tests for _NameIndex fuzzy matching (bin/slide_tables.py).

Covers the 2026-12-24 threshold fix: a fuzzy match must be earned by
the name stem, never by a shared generic market suffix (-KY / -DR /
-TDR).  The regression case is the CPO row "環宇-KY" (OCR reads the
truncated token "宇-KY"): with a digest-only list that contains 3661
世芯-KY but not 4991 環宇-KY, the old code scored 0.667 on the "-KY"
suffix alone and misresolved the row to 3661.

Run from the project root:
    python3 bin/test_name_index.py
    python3 -m unittest bin.test_name_index -v
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__)))
import slide_tables as st  # noqa: E402


# The digest-only -KY names from evidence/1EnvOZUtNmM/digest.json
# (80 stocks; 3661 世芯-KY present, 4991 環宇-KY and 3363 上詮 absent).
DIGEST_KY_ONLY = {
    "3661": "世芯-KY",
    "4971": "IET-KY",
    "6907": "雅特力-KY",
    "7717": "萊德光電-KY",
}

DIGEST_LIKE = dict(DIGEST_KY_ONLY)
DIGEST_LIKE.update({
    "2454": "聯發科",
    "2330": "台積電",
    "3707": "億而得",
    "3406": "玉晶光",
    "9938": "中聯資源",
    "2455": "全訊",
})


class TestSuffixMustNotCarryMatch(unittest.TestCase):
    """反例：共享後綴本身不得構成模糊比對證據。"""

    def test_truncated_ky_token_not_misresolved(self):
        # The reported bug: OCR token "宇-KY" -> 3661 世芯-KY.
        idx = st._NameIndex(DIGEST_LIKE)
        self.assertIsNone(idx.match("宇-KY"))

    def test_full_name_absent_from_list_not_misresolved(self):
        # Even the intact name must not fuzzy-match another -KY stock
        # when its own code is absent from the list.
        idx = st._NameIndex(DIGEST_LIKE)
        self.assertIsNone(idx.match("環宇-KY"))

    def test_other_ky_names_not_misresolved(self):
        # Tokens whose stem shares nothing with any -KY stem in the
        # list must stay unresolved (the suffix alone is not evidence).
        idx = st._NameIndex(DIGEST_LIKE)
        for token in ("宇-KY", "環宇-KY", "鴻海-KY", "聯電-KY"):
            self.assertIsNone(idx.match(token), token)

    def test_bare_suffix_token(self):
        idx = st._NameIndex(DIGEST_LIKE)
        self.assertIsNone(idx.match("-KY"))
        self.assertIsNone(idx.match("KY"))

    def test_one_char_stem_wrong(self):
        # A 2-char stem with one char misread ("世心-KY" for 世芯-KY)
        # leaves a single stem character of evidence: genuinely
        # ambiguous, must stay unresolved rather than guess.
        idx = st._NameIndex(DIGEST_LIKE)
        self.assertIsNone(idx.match("世心-KY"))

    def test_dr_suffix_same_rule(self):
        # Same rule for -DR: a stem with no overlap must not match,
        # while a real stem fragment does.
        idx = st._NameIndex({"9105": "泰金寶-DR", "9106": "美德-DR"})
        self.assertIsNone(idx.match("金光-DR"))
        self.assertEqual(idx.match("金寶-DR"), "9105")


class TestStemEvidenceStillMatches(unittest.TestCase):
    """正例：主幹證據足夠的真實 OCR 誤讀仍須解析。"""

    def test_exact_match_unaffected(self):
        idx = st._NameIndex(DIGEST_LIKE)
        self.assertEqual(idx.match("世芯-KY"), "3661")
        idx2 = st._NameIndex({"4991": "環宇-KY", **DIGEST_LIKE})
        self.assertEqual(idx2.match("環宇-KY"), "4991")
        self.assertEqual(idx2.match("宇-KY"), "4991")  # substring: 宇-KY in 環宇-KY

    def test_ocr_misread_no_suffix(self):
        # Pre-existing positives, unchanged by the fix.
        idx = st._NameIndex(DIGEST_LIKE)
        self.assertEqual(idx.match("德而得"), "3707")   # shares "而得"
        self.assertEqual(idx.match("玉昌光"), "3406")   # first 玉 + last 光

    def test_ky_stem_fragment(self):
        # A real stem fragment of a -KY name still resolves: the stem
        # "雅特" shares a 2-char block with stem "雅特力".
        idx = st._NameIndex(DIGEST_LIKE)
        self.assertEqual(idx.match("雅特-KY"), "6907")

    def test_ky_stem_misread(self):
        # One wrong char in a 3-char stem, block evidence survives.
        idx = st._NameIndex(DIGEST_LIKE)
        self.assertEqual(idx.match("雅特刀-KY"), "6907")  # shares "雅特"

    def test_substring_still_works(self):
        idx = st._NameIndex(DIGEST_LIKE)
        self.assertEqual(idx.match("聯發"), "2454")
        self.assertEqual(idx.match("台積電"), "2330")


if __name__ == "__main__":
    unittest.main(verbosity=2)
