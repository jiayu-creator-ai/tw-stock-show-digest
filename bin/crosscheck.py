#!/usr/bin/env python3
"""crosscheck.py — ASR＋OCR＋Gemini 三方核對（VIDEO-AI 管線 v1.0.0）。

用法：
  crosscheck.py --asr ASR_JSON --ocr OCR_JSON [--gemini GEMINI_JSON ...]
                [--isin ISIN_ALL_JSON] [--isin-listed ISIN_LISTED_JSON]
                [--dict DICT_JSON] --out OUT_JSON
                [--corrected-asr OUT_JSON] [--corrected-ocr OUT_JSON]
                [--write-fixed-ocr OUT_JSON] [--verbose]

輸入：
  --asr       faster-whisper 全片 ASR JSON（segments: start/end/text）。
  --ocr       EasyOCR 全片影格 JSON（results: time_s/lines）。time_s 若為
              影格序號會自動換算為 (序號-1)*10 秒（臭蟲二修正）。
  --gemini    Gemini 原始回應 JSON，可重複指定（多段）。解析逐字稿
              [MM:SS] 與股票清單「名稱 (代號)」。
  --isin      ISIN 清單（上市＋上櫃，預設 evidence/tw_stock_list_all.json）。
  --isin-listed 僅上市清單（預設 evidence/tw_stock_list_isin.json），
              用於判斷市場別（上市／上櫃）。
  --dict      財經詞典（預設 bin/finance_dict.json）。

輸出：
  --out           比對 JSON：ASR／OCR 各自比對、Gemini 驗證、三方交集、
                  local_verified 聯集、suspects、fuzzy_suggests、統計。
  --corrected-asr 校正版 ASR（D2 TranscriptSegment 語義：raw_text /
                  corrected_text / source_start_ms / corrections）。
  --corrected-ocr 校正版 OCR（D2 FrameEvidence 語義：時間已修正，
                  每行 raw_text / text_corrected）。
  --write-fixed-ocr 僅修正 time_s 的 OCR（不改文字，保留 time_s_orig）。

本腳本不寫死影片 ID、不含任何金鑰或憑證、不下載、不呼叫 API。
"""
import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pipeline_lib import (  # noqa: E402
    apply_dict, fix_ocr_times, gemini_stock_kind, load_dict, load_etf,
    load_isin, match_asr_segments, match_names_in_text, match_ocr_frames,
    parse_gemini_raw, to_traditional)

VERSION = "1.7.0"  # S20-A：單次 OCR 名稱提及不進核實集（_exclude_single_ocr_name_only）；S13-1c：_merge_matches 帶出 first_price／first_price_time_s（舊版遺失致全片 None）；S8-2：整段判定排除規則（scope=="segment"，基金名稱類 pattern；行為變更來自 pipeline_lib 與詞典 v1.4.0）；S6：年份欄頭規則（pipeline_lib）＋詞典 v1.3.0（3167 量能語境排除）
PROJECT = Path(__file__).resolve().parent.parent
EVIDENCE = PROJECT / "evidence"


def _sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _summary(matches):
    return [{"code": m["code"], "name": m["name"],
             "market": m.get("market", "—"),
             "n": m["n"], "first_time_s": m["first_time_s"],
             "methods": m.get("methods", []),
             "first_price": m.get("first_price"),
             "mention_type": m.get("mention_type")}
            for m in sorted(matches.values(), key=lambda x: x["code"])]


def _merge_matches(*match_dicts):
    merged = {}
    for md in match_dicts:
        for code, m in md.items():
            e = merged.setdefault(code, {
                "code": code, "name": m["name"],
                "market": m.get("market", "—"),
                "sources": [], "mentions": []})
            src = m.get("source_kind", "?")
            if src not in e["sources"]:
                e["sources"].append(src)
            e["mentions"].extend(
                {**mm, "source": src} for mm in m["mentions"])
    for e in merged.values():
        e["mentions"].sort(key=lambda mm: mm["time_s"])
        e["first_time_s"] = e["mentions"][0]["time_s"]
        # S13-1c：first_price 是提及層級欄位；合併後仍須帶到條目層級
        # 供報告引用——舊版此處遺失，S12 止全片 first_price 皆為 None。
        for mm in e["mentions"]:
            if mm.get("first_price"):
                e["first_price"] = mm["first_price"]
                e["first_price_time_s"] = mm.get("time_s")
                break
        e["n_total"] = len(e["mentions"])
        e["n_asr"] = sum(1 for mm in e["mentions"]
                         if mm["source"] == "ASR")
        e["n_ocr"] = sum(1 for mm in e["mentions"]
                         if mm["source"] == "OCR")
        # S5 G9：單次提及可信度（表格代號鄰接配對為強證據；名稱比對
        # 的單次提及若無 Gemini 佐證，列為存疑，不剔除、只標示）。
        table_backed = any(str(mm.get("method", "")).startswith("table_code")
                           for mm in e["mentions"])
        e["table_backed"] = table_backed
    return merged


def _exclude_single_ocr_name_only(local_verified, gemini_codes):
    """S20-A：單次 OCR 名稱提及不進核實集（通用規則）。

    排除條件（須同時成立）：
    - 全片僅 1 次提及（n_total == 1）；
    - 唯一提及來自 OCR，且方法為名稱比對（method == "name"，非
      table_code* 代號鄰接配對——表格配對為強證據，3623／3718
      單次表格提及仍保留）；
    - 唯一提及無價位（first_price 為空）；
    - Gemini 清單亦未列入（無任何佐證）。
    ASR 單次提及不在此限（口述單次仍列 single-suspect、只標示不剔除，
    沿用 S5 政策）；提及 ≥2 次者亦不在此限。
    背景：run #15 的 1435 中福、2614 東森皆為此型（OCR 單次、本地
    ASR／OCR 皆無、Gemini 未列），舊政策「只標示、不剔除」使兩檔
    誤判流入公開摘要。排除者寫入回傳的 excluded 清單（代號、原因、
    首次提及），資訊不遺失，供人工覆核。
    回傳 (kept_dict, excluded_list)；不修改傳入的 dict。
    """
    kept = {}
    excluded = []
    for code, e in local_verified.items():
        if e.get("n_total") != 1:
            kept[code] = e
            continue
        mentions = e.get("mentions", [])
        if len(mentions) != 1:
            kept[code] = e
            continue
        m = mentions[0]
        if (m.get("source") == "OCR" and m.get("method") == "name"
                and not m.get("first_price")
                and code not in (gemini_codes or set())):
            excluded.append({
                "code": code, "name": e.get("name"),
                "market": e.get("market", "—"),
                "first_time_s": e.get("first_time_s"),
                "reason": ("單次 OCR 名稱提及，無價位、無 ASR、"
                           "Gemini 清單亦未列入，證據不足，不計入核實數"),
                "mention": m})
            continue
        kept[code] = e
    return kept, excluded


def _confidence(entry, gemini_codes):
    """S5 G9：單檔可信度分級（通用規則）。

    strong：表格代號鄰接配對佐證，或提及 ≥2 次。
    gemini-corroborated：僅 1 次名稱比對提及，但 Gemini 清單亦列入。
    single-suspect：僅 1 次名稱比對提及，且無表格／Gemini 佐證——列為存疑。
    """
    if entry["table_backed"] or entry["n_total"] >= 2:
        return "strong"
    if entry["code"] in gemini_codes:
        return "gemini-corroborated"
    return "single-suspect"


def main():
    ap = argparse.ArgumentParser(
        description="ASR＋OCR＋Gemini 三方核對（VIDEO-AI 管線）",
        epilog="輸出 JSON 含 local_verified 聯集、Gemini 驗證旗標、"
               "suspects 與統計；不寫死影片 ID，不含金鑰。")
    ap.add_argument("--asr", required=True, help="全片 ASR JSON")
    ap.add_argument("--ocr", required=True, help="全片 OCR JSON")
    ap.add_argument("--gemini", action="append", default=[],
                    help="Gemini 原始回應 JSON（可重複指定）")
    ap.add_argument("--isin", default=str(EVIDENCE / "tw_stock_list_all.json"),
                    help="ISIN 清單（上市＋上櫃）")
    ap.add_argument("--isin-listed",
                    default=str(EVIDENCE / "tw_stock_list_isin.json"),
                    help="僅上市 ISIN 清單（判斷市場別）")
    ap.add_argument("--etf",
                    default=str(EVIDENCE / "tw_etf_list.json"),
                    help="台股 ETF 清單（S5 G11；不存在時以降級旗標分級處理）")
    ap.add_argument("--dict", default=str(PROJECT / "bin" / "finance_dict.json"),
                    help="財經詞典 JSON")
    ap.add_argument("--out", required=True, help="比對結果 JSON")
    ap.add_argument("--corrected-asr", help="校正版 ASR 輸出路徑")
    ap.add_argument("--corrected-ocr", help="校正版 OCR 輸出路徑")
    ap.add_argument("--write-fixed-ocr", help="僅修正 time_s 的 OCR 輸出路徑")
    ap.add_argument("--verbose", action="store_true", help="印出詳細統計")
    args = ap.parse_args()

    dict_data = load_dict(args.dict)
    name_to_code, code_to_name, code_to_market = load_isin(
        args.isin, args.isin_listed)
    # S5 G11：ETF 清單（種子版；不存在時為空 dict，降級為格式旗標分級）
    etf_name_to_code, etf_code_to_name, etf_code_to_market = load_etf(args.etf)

    asr = _load(args.asr)
    ocr = _load(args.ocr)
    asr_segs = asr["segments"]
    ocr_results = ocr["results"]

    # --- 臭蟲二：OCR 時間修正
    ocr_fixed, time_mode, time_changed = fix_ocr_times(
        ocr_results, duration_s=asr.get("duration_s"))

    # --- ASR / OCR 比對（詞典校正層內含於比對函式）
    asr_matches, corrected_asr, asr_apps = match_asr_segments(
        asr_segs, name_to_code, code_to_name, code_to_market, dict_data)
    ocr_matches, corrected_ocr, ocr_apps, suspects, fuzzy, ocr_etf = match_ocr_frames(
        ocr_fixed, name_to_code, code_to_name, code_to_market, dict_data,
        etf_name_to_code, etf_code_to_name, etf_code_to_market)
    # S5 G11：ASR 的 ETF 名稱比對（不計入台股核實數；與股票名掃描分開，
    # 避免 ETF 名內的股票名子字串（如「第一金全球加密科技」內的「第一金」）
    # 干擾排除規則——股票掃描的排除規則已另行處理）。
    asr_etf = {}
    for seg, corr in zip(asr_segs, corrected_asr):
        ems, _ = match_names_in_text(
            corr["corrected_text"], etf_name_to_code, etf_code_to_name, [])
        for m in ems:
            e = asr_etf.setdefault(m["code"], {
                "code": m["code"], "name": m["name"], "market": "ETF",
                "mentions": [], "source_kind": "ASR",
                "mention_type": "ETF 提及"})
            e["mentions"].append({
                "time_s": round(seg["start"], 1),
                "start": round(seg["start"], 1),
                "end": round(seg["end"], 1),
                "text": corr["corrected_text"],
                "matched_text": m["matched_text"], "method": "name"})
    for e in asr_etf.values():
        e["first_time_s"] = e["mentions"][0]["time_s"]
        e["n"] = len(e["mentions"])
    etf_matches = _merge_matches(asr_etf, ocr_etf)

    # --- Gemini 解析與驗證
    gemini_stocks = []
    gemini_segments = []
    gemini_flags = []
    gemini_etf = []
    for gpath in args.gemini:
        raw = _load(gpath)
        segs, stocks = parse_gemini_raw(raw)
        gemini_segments.extend(segs)
        for s in stocks:
            name = to_traditional(s["name"])
            # S5 G11：旗標分級（ETF／外股／查無此股），見 pipeline_lib。
            kind, code, flag = gemini_stock_kind(
                s["code"], name, name_to_code, code_to_name,
                etf_name_to_code, etf_code_to_name)
            entry = {**s, "code": code, "name_trad": name, "kind": kind,
                     "flag": flag,
                     "market": ("ETF" if kind == "etf"
                                else code_to_market.get(code, "—"))}
            if s["code"] is None and code is not None:
                entry["code_resolved_from_name"] = True
            gemini_stocks.append(entry)
            if kind in ("etf", "etf-format-unknown"):
                gemini_etf.append(entry)
            if flag:
                gemini_flags.append({"code": code, "name": name,
                                     "flag": flag, "kind": kind,
                                     "source": Path(gpath).name})
    gemini_segments.sort(key=lambda s: s["time_s"])

    # --- 三方合併
    local_verified = _merge_matches(asr_matches, ocr_matches)
    # S2：Gemini 未給代號時 code 為 None，不計入代號集合。
    # S5 G11：ETF 代號不計入台股代號集合（另見 etf 區）。
    gem_codes = {s["code"] for s in gemini_stocks
                 if s["code"] and s["kind"] == "stock"}
    gem_etf_codes = {s["code"] for s in gemini_stocks
                     if s["code"] and s["kind"] in ("etf", "etf-format-unknown")}
    local_codes = set(local_verified)
    # S20-A：單次 OCR 名稱提及不進核實集（見 _exclude_single_ocr_name_only）。
    local_verified, single_ocr_excluded = _exclude_single_ocr_name_only(
        local_verified, gem_codes)
    local_codes = set(local_verified)
    # S5 G9：逐檔可信度分級；單次提及存疑清單（不剔除，只標示）。
    for e in local_verified.values():
        e["confidence"] = _confidence(e, gem_codes)
    single_suspects = sorted(
        code for code, e in local_verified.items()
        if e["confidence"] == "single-suspect")
    result = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "tool": f"crosscheck.py {VERSION}",
        "inputs": {
            "asr": {"path": args.asr, "sha256": _sha256(args.asr)},
            "ocr": {"path": args.ocr, "sha256": _sha256(args.ocr)},
            "gemini": [{"path": g, "sha256": _sha256(g)}
                       for g in args.gemini],
            "isin": {"path": args.isin, "sha256": _sha256(args.isin)},
            "dict": {"path": args.dict, "sha256": _sha256(args.dict)},
            "video_id": asr.get("video_id", ocr.get("video_id", "")),
        },
        "ocr_time_fix": {"mode": time_mode, "changed_frames": time_changed},
        "asr": {
            "segments": len(asr_segs),
            "corrections_applied": len(asr_apps),
            "corrections": asr_apps,
            "matches": _summary(asr_matches),
            "n_codes": len(asr_matches),
        },
        "ocr": {
            "frames": len(ocr_fixed),
            "corrections_applied": len(ocr_apps),
            "corrections": ocr_apps,
            "matches": _summary(ocr_matches),
            "n_codes": len(ocr_matches),
            "suspects": suspects,
            "fuzzy_suggests": fuzzy,
        },
        "gemini": {
            "segments": len(gemini_segments),
            "stocks": gemini_stocks,
            "n_codes": len(gem_codes),
            "flags": gemini_flags,
        },
        "etf": {
            "local": [{"code": e["code"], "name": e["name"], "market": "ETF",
                       "n_total": e["n_total"], "n_asr": e["n_asr"],
                       "n_ocr": e["n_ocr"],
                       "first_time_s": e["first_time_s"],
                       "mentions": e["mentions"]}
                      for e in sorted(etf_matches.values(),
                                      key=lambda x: x["code"])],
            "n_codes": len(etf_matches),
            "gemini": [{"code": s["code"], "name": s["name_trad"],
                        "kind": s["kind"], "flag": s["flag"]}
                       for s in gemini_etf],
            "gemini_n_codes": len(gem_etf_codes),
        },
        "local_verified": [
            {"code": e["code"], "name": e["name"], "market": e["market"],
             "sources": e["sources"], "n_total": e["n_total"],
             "n_asr": e["n_asr"], "n_ocr": e["n_ocr"],
             "first_time_s": e["first_time_s"],
             "first_price": e.get("first_price"),
             "first_price_time_s": e.get("first_price_time_s"),
             "table_backed": e["table_backed"],
             "confidence": e["confidence"],
             "mentions": e["mentions"]}
            for e in sorted(local_verified.values(), key=lambda x: x["code"])],
        "single_mention_suspects": single_suspects,
        # S20-A：單次 OCR 名稱提及排除清單（不計入核實數，留稽核紀錄）。
        "single_mention_excluded": single_ocr_excluded,
        "both_gemini_and_local": sorted(local_codes & gem_codes),
        "gemini_only": sorted(gem_codes - local_codes),
        "local_only": sorted(local_codes - gem_codes),
        "stats": {
            "asr_codes": len(asr_matches),
            "ocr_codes": len(ocr_matches),
            "local_verified_codes": len(local_verified),
            "gemini_codes": len(gem_codes),
            "gemini_flags": len(gemini_flags),
            "suspects": len(suspects),
            "fuzzy_suggests": len(fuzzy),
            "asr_correction_events": len(asr_apps),
            "ocr_correction_events": len(ocr_apps),
            "single_mention_suspects": len(single_suspects),
            "single_mention_excluded": len(single_ocr_excluded),
            "etf_codes": len(etf_matches),
            "gemini_etf_codes": len(gem_etf_codes),
        },
    }

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2),
                        encoding="utf-8")

    if args.corrected_asr:
        p = Path(args.corrected_asr)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(
            {"video_id": asr.get("video_id", ""),
             "source": "faster-whisper base (CPU int8) + finance_dict "
                       f"{json.loads(Path(args.dict).read_text(encoding='utf-8')).get('version', '')}",
             "segments": corrected_asr},
            ensure_ascii=False, indent=2), encoding="utf-8")
    if args.corrected_ocr:
        p = Path(args.corrected_ocr)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(
            {"video_id": ocr.get("video_id", ""),
             "source": "EasyOCR (original frames) + time fix + finance_dict",
             "time_fix": {"mode": time_mode,
                          "changed_frames": time_changed},
             "results": corrected_ocr},
            ensure_ascii=False, indent=2), encoding="utf-8")
    if args.write_fixed_ocr:
        p = Path(args.write_fixed_ocr)
        p.parent.mkdir(parents=True, exist_ok=True)
        fixed_doc = dict(ocr)
        fixed_doc["results"] = ocr_fixed
        fixed_doc["time_fix"] = {
            "mode": time_mode, "changed_frames": time_changed,
            "rule": "time_s = (frame_idx - 1) * 10；原始值保留於 time_s_orig"}
        p.write_text(json.dumps(fixed_doc, ensure_ascii=False, indent=2),
                     encoding="utf-8")

    s = result["stats"]
    print(f"ASR: {s['asr_codes']} 檔（校正 {s['asr_correction_events']} 次）")
    print(f"OCR: {s['ocr_codes']} 檔（校正 {s['ocr_correction_events']} 次，"
          f"疑似 {s['suspects']} 筆，模糊建議 {s['fuzzy_suggests']} 筆）")
    print(f"local_verified 聯集：{s['local_verified_codes']} 檔"
          f"（單次提及存疑 {s['single_mention_suspects']} 檔："
          f"{'、'.join(single_suspects) if single_suspects else '無'}；"
          f"單次 OCR 名稱提及排除 {s['single_mention_excluded']} 檔"
          f"{'：' + '、'.join(e['code'] for e in single_ocr_excluded) if single_ocr_excluded else ''}）")
    print(f"Gemini: {s['gemini_codes']} 檔，旗標 {s['gemini_flags']} 項；"
          f"ETF 本地 {s['etf_codes']} 檔、Gemini {s['gemini_etf_codes']} 檔")
    print(f"三方交集：{len(result['both_gemini_and_local'])} 檔；"
          f"Gemini 獨有：{len(result['gemini_only'])} 檔；"
          f"本地獨有：{len(result['local_only'])} 檔")
    print(f"OCR 時間修正：{time_mode}，{time_changed} 筆")
    print(f"輸出：{out_path}")
    if args.verbose:
        print("Gemini 獨有：", result["gemini_only"])
        print("本地獨有（前 20）：", result["local_only"][:20])
        print("Gemini 旗標：")
        for f in gemini_flags:
            print("  -", f["code"], f["name"], "—", f["flag"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
