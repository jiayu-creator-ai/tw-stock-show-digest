#!/usr/bin/env python3
"""S1/S2/S4 管線執行器（VIDEO-AI v1.3.0）。

S4 變更（G1／G2／G3）：
- G1：video_id 解析委派給 pipeline_lib.video_id_from_url（watch／
  youtu.be／embed／shorts／live／music／裸 ID），解析失敗在執行開始前
  就明確報錯，不會等 ASR 跑完才失敗。
- G2：影片下載改用 pipeline_lib.download_video（先探測格式、再依偏好
  順序嘗試、403/429/503 退避重試），不再假設 format 18 存在。
- G3：新證據一律寫入 evidence/<video_id>/；讀取走相容路徑（先
  evidence/<video_id>/，再舊路徑 evidence/）。舊檔保持不動。

輸入一個 YouTube 網址，依序執行：
  (a) 取得中繼資料與章節（yt-dlp --dump-json，不下載媒體）
  (b) Gemini 分段理解（沿用 S0-E 已驗證的 2 段切法與提示結構）
  (c) 本機 ASR 全片轉錄＋每 10 秒影格 OCR
  (d) 詞典校正＋crosscheck 三方核對
  (e) 產出結構化結果 JSON（對齊移交文件 D2 欄位語義）與自包含 HTML 報告

模式：
  --reuse-evidence   用已驗證的現有證據跳過重下載（產出 S1 首份報告）
  --segment-only A B 對 A–B 秒片段做一次新鮮端到端冒煙測試（跑完即刪媒體）
  （預設）全片模式：Gemini 2 段＋本機全片管線（約 23 分鐘）

規定：原始音訊／影片轉完即刪，只留逐字稿、影格與 JSON 證據。
金鑰絕不能進前端、檔案或日誌：Gemini 金鑰只由 helper 經 Secure Vault
讀取，本執行器不經手、不印出。
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
BIN = PROJECT / "bin"
EVIDENCE = PROJECT / "evidence"
REPORTS = PROJECT / "reports"
VENV = PROJECT / "venv"
VENV_PY = str(VENV / "bin" / "python")
YTDLP = str(VENV / "bin" / "yt-dlp")
GEMINI_PY = (
    Path(os.environ["VIDEOAI_GEMINI_PY"])
    if os.environ.get("VIDEOAI_GEMINI_PY")
    else Path.home() / "workspace" / "custom-connectors" / "custom.gemini" / "bin" / "gemini.py"
)  # A-stage：GitHub runner 上無 Muse 憑證交換器，Gemini 呼叫改走 bin/gemini_client.py
# （直接呼叫 Gemini REST API，金鑰來自環境變數 GEMINI_API_KEY）；以環境變數
# VIDEOAI_GEMINI_PY 覆寫，未設定時沿用本機 Muse helper，行為不變。
MODEL = "gemini-3.5-flash-lite"
# 斷點續傳 A（2026-12-24）：checkpoint 根目錄（可由 --checkpoint-root 或
# 環境變數 VIDEOAI_CHECKPOINT_ROOT 覆寫；預設 workflow 工作目錄下的
# checkpoints/）。checkpoint 只含本集暫存（活幾天），成功後刪除；絕不進
# 公開庫 git／artifacts／data/；--allow-reprocess 時以 --ignore-checkpoint
# 全部忽略。
CHECKPOINT_ROOT = Path(os.environ.get(
    "VIDEOAI_CHECKPOINT_ROOT", "/tmp/videoai/checkpoints"))
VERSION = "1.8.0"  # S17-2：片段執行 quick_read 改用片段口徑（_quick_read 遇 --segment-only 傳 segment_range，交易水位行省略）＋scope 帶 requested_scope 實際範圍；S13-1a：快速閱讀通用版 v2（證據衍生要點；手寫樣本片版歸檔，僅該片可用）；S13-1c：交易參考水位（眾數參考價＋機械停利停損，CSV 新增參考價欄位）；S10：S10-1 片段執行完成後自動持久保存執行目錄到 evidence/<vid>/segments/；S8：S8-1 片段報告指定重切範圍（gemini_resegment_range）；S5 G12：提示詞強制列出所有股票（表格股不得省略、代號存疑標示不省略）

# S2：Gemini 可重試錯誤（provider 容量／限流）與退避間隔（秒）
GEMINI_RETRYABLE_MARKERS = ("503", "429", "high demand", "overloaded",
                            "Service Unavailable", "RESOURCE_EXHAUSTED")
GEMINI_RETRY_DELAYS = (60, 180)  # 第 1→2 次、第 2→3 次之間；最多 3 次嘗試


class GeminiUnavailable(Exception):
    """Gemini 在重試上限內仍不可用；攜帶每次嘗試紀錄。"""

    def __init__(self, attempts):
        self.attempts = attempts
        super().__init__(
            f"Gemini 不可用（{len(attempts)} 次嘗試皆失敗）：" +
            "; ".join(f"{a['at_utc']} {a['status']}" for a in attempts))


def _gemini_retryable(text):
    return any(m in text for m in GEMINI_RETRYABLE_MARKERS)

GEMINI_PROMPT_TEMPLATE = """這是一支臺灣財經節目的 YouTube 影片。請只根據這段影片 {start}-{end} 的實際內容回答，不要推測沒有出現的內容。

請用繁體中文輸出以下三個部分：

一、逐字稿：把這段時間內所有可辨識的口述內容，依時間順序逐字寫出，每段附上開始時間（例如 [00:12]）。講者不明時標示「講者不明」。聽不清楚的地方標示「（聽不清楚）」，不要猜測補字。請逐字轉錄，不要摘要省略；聽不清楚標示（聽不清楚）。

二、畫面文字：列出這段時間內畫面上出現的重要文字、字卡標題、圖表數值（例如指數、K 線數值），每項附上出現時間。

三、股票清單：請逐項列出這段時間內口述或畫面提到的所有股票，不得省略、不得只舉例；畫面表格中的每一列都要列出，表格股是最重要的股票來源。含股票名稱、代號（若有提到）、提及時間、是口述還是畫面、以及節目對它的觀點（看多／看空／中立／僅提及）。代號不確定時請標示「存疑」而非省略該檔。沒有提到的股票不要列。

最後加一行：你對這段內容的信心程度（高／中／低）與一句理由。
"""


def log(msg):
    print(f"[{datetime.now(timezone.utc).strftime('%H:%M:%S')}Z] {msg}", flush=True)


def run(cmd, timeout=None):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return r


# S2：yt-dlp 下載遇 403／429 時的退避重試（S1 曾遇 403，等 150 秒後重試成功）
YTDLP_RETRY_DELAYS = (60, 150)  # 最多 3 次嘗試


def run_ytdlp_retry(argv, timeout, label):
    """yt-dlp 下載（含 403／429 退避重試）；成功回傳 CompletedProcess，否則 SystemExit。"""
    last = None
    for n in range(1, 4):
        r = run(argv, timeout=timeout)
        last = r
        if r.returncode == 0:
            if n > 1:
                log(f"{label}第 {n} 次嘗試成功")
            return r
        err = (r.stderr or "") + (r.stdout or "")
        retryable = any(m in err for m in ("403", "429", "Forbidden",
                                           "Too Many Requests"))
        log(f"{label}第 {n} 次嘗試失敗 rc={r.returncode}："
            f"{err.strip().splitlines()[-1][:160] if err.strip() else ''}")
        if not retryable or n == 3:
            break
        delay = YTDLP_RETRY_DELAYS[n - 1]
        log(f"可重試錯誤，等待 {delay}s 後重試（{n}/3）…")
        time.sleep(delay)
    raise SystemExit(f"{label}失敗（3 次嘗試）：{(last.stderr or '')[-800:]}")


def video_id_from_url(url):
    """S4 G1：委派給 pipeline_lib 的通用解析（支援 watch／youtu.be／
    embed／shorts／live／music／裸 ID）；解析失敗時在執行開始前就明確
    SystemExit，不會等 ASR 跑完才失敗。舊呼叫端（rebuild_segment.py）
    沿用此名稱，不受影響。"""
    try:
        return _pl_vid(url)
    except ValueError as e:
        raise SystemExit(str(e))


def evid_read(vid, name):
    """G3 相容讀取：先找 evidence/<vid>/<name>，找不到再找舊路徑
    evidence/<name>（舊檔保持不動）。"""
    return resolve_evidence_file(PROJECT, vid, name)


def evid_write(vid, name):
    """G3 寫入：新證據一律寫入 evidence/<vid>/<name>（建立目錄）。"""
    return evidence_path(PROJECT, vid, name, create_dir=True)


def fmt_mmss(s):
    s = int(round(float(s)))
    return f"{s // 60}:{s % 60:02d}"


def fetch_metadata(url, out_json):
    """yt-dlp --dump-json（不下載媒體）。"""
    r = run([YTDLP, "--force-ipv4"] + ytdlp_impersonate_args()
            + ["--dump-json", "--no-playlist", url],
            timeout=180)
    if r.returncode != 0:
        raise SystemExit(f"yt-dlp 中繼資料失敗：{r.stderr[-800:]}")
    dump = json.loads(r.stdout)
    Path(out_json).write_text(json.dumps(dump, ensure_ascii=False, indent=2),
                              encoding="utf-8")
    return dump


def video_meta_from_dump(dump):
    # S2：部分影片（如精華剪輯）無章節，yt-dlp 回傳 chapters=None；
    # dump.get("chapters", []) 在 key 存在但值為 None 時仍回傳 None，須用 or []。
    chapters = [{"start": c["start_time"], "end": c["end_time"],
                 "title": c["title"]} for c in (dump.get("chapters") or [])]
    return {
        "public_url": dump.get("webpage_url") or dump.get("original_url", ""),
        "source_id": dump.get("id", ""),
        "title": dump.get("title", ""),
        "channel": dump.get("channel") or dump.get("uploader", ""),
        "publish_at": dump.get("upload_date", ""),
        "duration_s": dump.get("duration"),
        "chapters": chapters,
    }


def gemini_prompt(start_s, end_s):
    return GEMINI_PROMPT_TEMPLATE.format(
        start=fmt_mmss(start_s), end=fmt_mmss(end_s))


def run_gemini(url, start_s, end_s, workdir, tag):
    """呼叫 custom.gemini helper；回傳 (raw_json, usage_dict, elapsed, attempts)。

    S2：遇 429／503 等可重試錯誤時退避重試，最多 3 次（間隔 60s、180s）；
    仍失敗則 raise GeminiUnavailable（不直接 SystemExit），由呼叫端決定
    是否降級為本機路線。attempts 為每次嘗試的 {n, at_utc, status} 紀錄。
    """
    workdir = Path(workdir)
    prompt_file = workdir / f"gemini_{tag}_prompt.txt"
    prompt_file.write_text(gemini_prompt(start_s, end_s), encoding="utf-8")
    attempts = []
    last_err = ""
    for n in range(1, 4):
        t0 = time.time()
        at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        r = run([VENV_PY, str(GEMINI_PY), "video", "--model", MODEL,
                 "--url", url, "--start", f"{int(start_s)}s",
                 "--end", f"{int(end_s)}s", "--prompt-file", str(prompt_file)],
                timeout=600)
        elapsed = round(time.time() - t0, 1)
        if r.returncode == 0:
            try:
                raw = json.loads(r.stdout)
            except json.JSONDecodeError:
                attempts.append({"n": n, "at_utc": at, "status": "回應非 JSON",
                                 "elapsed": elapsed})
                raise GeminiUnavailable(attempts)
            raw_path = workdir / f"gemini_{tag}_raw.json"
            raw_path.write_text(json.dumps(raw, ensure_ascii=False, indent=2),
                                encoding="utf-8")
            usage = raw.get("usageMetadata", {})
            log(f"Gemini {tag} ({start_s}–{end_s}s)：{elapsed}s，"
                f"prompt {usage.get('promptTokenCount')}／output "
                f"{usage.get('candidatesTokenCount')}／total {usage.get('totalTokenCount')}，"
                f"finish={raw.get('candidates', [{}])[0].get('finishReason')}")
            attempts.append({"n": n, "at_utc": at, "status": "成功",
                             "elapsed": elapsed})
            return raw, usage, elapsed, attempts
        err_text = (r.stderr or "") + (r.stdout or "")
        last_err = err_text[-500:]
        retryable = _gemini_retryable(err_text)
        status = (f"失敗 rc={r.returncode}：{err_text.strip()[-160:]}")
        attempts.append({"n": n, "at_utc": at, "status": status,
                         "elapsed": elapsed})
        log(f"Gemini {tag} 第 {n} 次嘗試失敗（{elapsed}s）：{status[:160]}")
        if not retryable or n == 3:
            break
        delay = GEMINI_RETRY_DELAYS[n - 1]
        log(f"可重試錯誤，等待 {delay}s 後重試（{n}/3）…")
        time.sleep(delay)
    log(f"Gemini {tag} 失敗（{len(attempts)} 次嘗試）：{last_err[:200]}")
    raise GeminiUnavailable(attempts)


def check_no_media_left(workdir):
    """驗證工作目錄無殘留音訊／影片（專案規定：轉完即刪）。"""
    leftovers = []
    for pat in ("*.m4a", "*.mp4", "*.webm", "*.wav", "*.mkv", "*.opus"):
        leftovers += [str(p) for p in Path(workdir).rglob(pat)]
    return leftovers


sys.path.insert(0, str(BIN))
from pipeline_lib import (parse_gemini_raw, video_id_from_url as _pl_vid,  # noqa: E402
                          evidence_path, resolve_evidence_file,
                          download_video, persist_run_dir,
                          compute_trading_reference, load_price_corrections,
                          ytdlp_impersonate_args,
                          checkpoint_dir_for, new_checkpoint_manifest,
                          write_checkpoint_manifest, read_checkpoint_manifest,
                          verify_checkpoint, record_checkpoint_stage,
                          checkpoint_stage_status, prune_checkpoint_dir)
from report_builder import (build_html, build_structured,  # noqa: E402
                            compose_quick_read_generic, fmt_time,
                            frame_to_jpeg_b64, viewpoint_for)

ASR_CODE = r'''
import json, time, wave, numpy as np
from faster_whisper import WhisperModel
t0 = time.time()
model = WhisperModel("base", device="cpu", compute_type="int8")
w = wave.open("__WAV__")
n = w.getnframes()
pcm = np.frombuffer(w.readframes(n), dtype=np.int16).astype(np.float32) / 32768.0
sr = w.getframerate()
print(f"wav: {n} frames @ {sr} Hz = {n/sr:.1f}s", flush=True)
segments, info = model.transcribe(pcm, language="zh", word_timestamps=True, vad_filter=True)
print(f"detected language {info.language} p={info.language_probability}", flush=True)
segs = []
for s in segments:
    segs.append({
        "start": round(s.start + __START__, 2), "end": round(s.end + __START__, 2),
        "text": s.text, "avg_logprob": round(s.avg_logprob, 3),
        "words": [{"start": round(x.start + __START__, 2), "end": round(x.end + __START__, 2), "word": x.word}
                  for x in (s.words or [])],
    })
    if len(segs) % 200 == 0:
        print(f"...{len(segs)} segments", flush=True)
out = {"model": "faster-whisper base (CPU int8)", "language": info.language,
       "duration_s": round(info.duration, 1),
       "segments": segs,
       "total_chars": sum(len(s["text"]) for s in segs),
       "transcribe_seconds": round(time.time() - t0, 1)}
json.dump(out, open("__ASR_JSON__", "w", encoding="utf-8"), ensure_ascii=False)
print(f"DONE segments={len(segs)} chars={out['total_chars']} in {out['transcribe_seconds']}s", flush=True)
'''

OCR_CODE = r'''
import json, os, time
from rapidocr_onnxruntime import RapidOCR
eng = RapidOCR()
frames_dir = "__FRAMES_DIR__"
start = __START__
out = []
t0 = time.time()
for i, fn in enumerate(sorted(os.listdir(frames_dir))):
    path = os.path.join(frames_dir, fn)
    frame_idx = int(fn.split("_t")[1].split("s.")[0])
    t = start + (frame_idx - 1) * 10
    result, _ = eng(path)
    lines = []
    if result:
        for box, text, conf in result:
            lines.append({"text": text, "conf": round(float(conf), 2)})
    out.append({"time_s": t, "frame_idx": frame_idx,
                "time_s_orig": frame_idx, "file": fn, "lines": lines})
    if (i + 1) % 50 == 0:
        print(f"...OCR {i+1} frames in {time.time()-t0:.0f}s", flush=True)
json.dump({"engine": "rapidocr-onnxruntime 1.4.4", "frames": len(out),
           "total_lines": sum(len(f["lines"]) for f in out),
           "ocr_seconds": round(time.time() - t0, 1), "results": out},
          open("__OCR_JSON__", "w", encoding="utf-8"), ensure_ascii=False)
print(f"OCR DONE frames={len(out)} lines={sum(len(f['lines']) for f in out)} in {time.time()-t0:.0f}s", flush=True)
'''


def _load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _load_crosscheck(vid):
    """Load a crosscheck result by schema, not by fixed name.

    General rule: the crosscheck output is whichever evidence file carries
    the current schema ("local_verified" present). The S0-E repair artifact
    is {vid}_full_stock_matches_corrected.json; the current pipeline writes
    {vid}_full_stock_matches.json. Prefer the repair artifact when both
    exist (it is the curated one for the sample episode).
    """
    for cand in (evid_read(vid, f"{vid}_full_stock_matches_corrected.json"),
                 evid_read(vid, f"{vid}_full_stock_matches.json")):
        if cand.exists():
            data = _load(cand)
            if "local_verified" in data:
                return data
    raise SystemExit(f"找不到含 local_verified 的 crosscheck 結果：{vid}")


def _load_external_verification(args, video_id=None):
    """S2 M07：--external-verification 指定的查核 JSON（無則 None）。
    S5 (a)：未指定新檔時，預設保留既有報告的 M07 分區（S2 曾因省略
    旗標而把 M07 洗掉一次）；既有報告無 M07 時回傳 None。"""
    p = getattr(args, "external_verification", None)
    if p:
        data = _load(p)
        log(f"外部查證（M07）已載入：{len(data.get('items', []))} 檔，"
            f"查核時點 {data.get('verified_at', '?')}")
        return data
    if video_id:
        existing = Path(getattr(args, "outdir", "")) / f"{video_id}-report.json"
        if existing.exists():
            old = _load(existing)
            ev = old.get("external_verification")
            if ev:
                log(f"外部查證（M07）未指定新檔，保留既有報告的 M07："
                    f"{len(ev.get('items', []))} 檔，"
                    f"查核時點 {ev.get('verified_at', '?')}")
                return ev
    return None


def _run_crosscheck(asr_path, ocr_path, out_path, corr_asr, corr_ocr,
                    gemini_paths=()):
    cmd = [VENV_PY, str(BIN / "crosscheck.py"),
           "--asr", str(asr_path), "--ocr", str(ocr_path),
           "--out", str(out_path),
           "--corrected-asr", str(corr_asr),
           "--corrected-ocr", str(corr_ocr)]
    for g in gemini_paths:
        cmd += ["--gemini", str(g)]
    r = run(cmd, timeout=300)
    if r.returncode != 0:
        raise SystemExit(f"crosscheck 失敗：{r.stderr[-1500:]}")
    log("crosscheck 完成：" + r.stdout.strip().splitlines()[-1]
        if r.stdout.strip() else "crosscheck 完成")
    return _load(out_path)


def _write_outputs(result, frames_b64, outdir, stem):
    outdir = Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    json_path = outdir / f"{stem}.json"
    html_path = outdir / f"{stem}.html"
    json_path.write_text(json.dumps(result, ensure_ascii=False, indent=2),
                         encoding="utf-8")
    html_path.write_text(build_html(result, frames_b64),
                         encoding="utf-8")
    txt = "\n".join(
        f"[{fmt_time(s['source_start_ms'] / 1000)}] 講者不明：{s['corrected_text']}"
        for s in result["transcript"]["segments"])
    (outdir / f"{stem}_transcript.txt").write_text(txt + "\n", encoding="utf-8")
    import csv as _csv
    import io as _io
    buf = _io.StringIO()
    w = _csv.writer(buf)
    w.writerow(["代號", "名稱", "市場", "首次提及(秒)", "首次提及", "來源",
                "節目脈絡", "觀點分類", "核對狀態", "提及次數",
                "參考價(元)", "停損(元)", "停利(元)", "風險報酬比",
                "波段狀態", "研究優先級"])
    for s in result["stocks"]:
        tr = s.get("trading") or {}
        w.writerow([s["ticker"], s["name"], s["market"], s["first_time_s"],
                    s["first_timestamp"], "+".join(s["sources"]), s["context"],
                    s["viewpoint"], s["crosscheck"], s["n_total"],
                    tr.get("reference_price") if tr.get("reference_price") is not None else "無資料",
                    tr.get("stop_loss") if tr.get("stop_loss") is not None else "—",
                    tr.get("take_profit") if tr.get("take_profit") is not None else "—",
                    tr.get("risk_reward") or "—",
                    tr.get("band_status", "無資料"),
                    tr.get("priority_tier", "資料不足，不分級")])
    (outdir / f"{stem}_stocks.csv").write_text(buf.getvalue(), encoding="utf-8")
    return json_path, html_path


def _frames_b64(evidence_dir, result):
    out = []
    for fr in result["frames"]:
        out.append(frame_to_jpeg_b64(
            Path(evidence_dir) / "frames_full" / fr["file"]))
    return out


def _gemini_timestamp_errors(parts, duration_s):
    """Detect Gemini timestamp anomalies from the per-part RAW order
    (before merging/sorting destroys it). General rules, no episode data:
    (a) a segment whose time_s goes backwards vs the previous segment in
    the same part's raw order (misplaced timestamp); (b) any segment timed
    beyond the video duration (timestamp drift). Returns a list of
    {"where", "note"} dicts for report_builder scope["timestamp_errors"].
    """
    errors = []
    for tag, segs in parts:
        prev = None
        for i, s in enumerate(segs):
            t = s["time_s"]
            if prev is not None and t < prev:
                errors.append({
                    "where": f"{tag} 第 {i + 1} 段 [{fmt_time(t)}]",
                    "note": (f"原始順序中本段出現在 [{fmt_time(prev)}] 之後，"
                             f"時間倒序（前一段 {fmt_time(prev)}）；時間定位以 ASR 為準"),
                })
            prev = t
    if duration_s:
        oor = [s["time_s"] for _, ss in parts for s in ss
               if s["time_s"] > duration_s]
        if oor:
            errors.append({
                "where": (f"超出片長（共 {len(oor)} 段，最大 {fmt_time(max(oor))}，"
                          f"片長 {fmt_time(duration_s)}）"),
                "note": ("Gemini 時間戳漂移：段落時間超出影片片長，時間定位以 ASR 為準；"
                         "原始回應留存未竄改"),
            })
    return errors


def _quick_read(args, meta, cc, gemini_stocks=None, trading_refs=None):
    if args.quick_read:
        return _load(args.quick_read)
    # S17-2：片段執行（--segment-only）用片段口徑，與 S14
    # compose_quick_read_segment 一致——首行「本片段……第 start–end
    # 片段」，不寫全片「本片……片長」；交易參考水位行省略（片段報告
    # 無價位證據，全部 first_price 皆為 None，不得以推估數字填補）。
    # 全片／reuse 模式不受影響（沿用通用版 v2 全片口徑）。
    seg = getattr(args, "segment_only", None)
    if seg:
        return compose_quick_read_generic(
            meta, cc, gemini_stocks, None, segment_range=tuple(seg))
    # S13-1a：手寫樣本片版（bin/quick_read_sample.json）已歸檔，不再
    # 作為任何影片的預設快速閱讀；兩部影片皆用通用版 v2（證據衍生）。
    return compose_quick_read_generic(meta, cc, gemini_stocks, trading_refs)


def _trading_refs_for_quick_read(cc, gemini_stocks):
    """S13-1a：快速閱讀 v2 用的交易參考覆蓋計數（僅計數，不含波段狀態）。

    快速閱讀在 build_structured 之前產生，故此處先以無 M07 最新價
    預算一次；計數（有價證據檔數、優先研究檔數）與 build_structured
    內含 M07 的版本一致（波段狀態不影響計數）。
    S20-A：人工核實價位更正表亦在此套用，與報告內文計數一致。"""
    verified = {e["code"] for e in cc.get("local_verified", [])}
    corrections = load_price_corrections()
    out = []
    for e in cc.get("local_verified", []):
        out.append(compute_trading_reference(
            e, verified, latest_close=None,
            viewpoint=viewpoint_for(e["code"], gemini_stocks or [],
                                    e.get("name")),
            confidence=e.get("confidence", "strong"),
            price_corrections=corrections))
    return out


def build_full_report(args, meta, asr_corr, ocr_corr, cc,
                      gemini_segments, gemini_stocks, gemini_usage,
                      evidence_dir, stem, scope=None, html_meta=None,
                      job_extra=None, external_verification=None):
    """共用報告組裝：reuse 模式與 full 模式皆走此處。"""
    qr = _quick_read(args, meta, cc, gemini_stocks,
                     _trading_refs_for_quick_read(cc, gemini_stocks))
    result = build_structured(
        evidence_dir, meta, asr_corr, ocr_corr, cc,
        gemini_segments, gemini_stocks, gemini_usage, qr,
        job_extra=job_extra, scope=scope,
        external_verification=external_verification)
    if html_meta:
        # build_html 接受 html_meta；_write_outputs 用預設時需另傳
        pass
    frames = _frames_b64(evidence_dir, result)
    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    json_path = outdir / f"{stem}.json"
    html_path = outdir / f"{stem}.html"
    json_path.write_text(json.dumps(result, ensure_ascii=False, indent=2),
                         encoding="utf-8")
    html_path.write_text(build_html(result, frames, html_meta),
                         encoding="utf-8")
    txt = "\n".join(
        f"[{fmt_time(s['source_start_ms'] / 1000)}] 講者不明：{s['corrected_text']}"
        for s in result["transcript"]["segments"])
    (outdir / f"{stem}_transcript.txt").write_text(txt + "\n", encoding="utf-8")
    import csv as _csv
    import io as _io
    buf = _io.StringIO()
    w = _csv.writer(buf)
    w.writerow(["代號", "名稱", "市場", "首次提及(秒)", "首次提及", "來源",
                "節目脈絡", "觀點分類", "核對狀態", "提及次數",
                "參考價(元)", "停損(元)", "停利(元)", "風險報酬比",
                "波段狀態", "研究優先級"])
    for s in result["stocks"]:
        tr = s.get("trading") or {}
        w.writerow([s["ticker"], s["name"], s["market"], s["first_time_s"],
                    s["first_timestamp"], "+".join(s["sources"]), s["context"],
                    s["viewpoint"], s["crosscheck"], s["n_total"],
                    tr.get("reference_price") if tr.get("reference_price") is not None else "無資料",
                    tr.get("stop_loss") if tr.get("stop_loss") is not None else "—",
                    tr.get("take_profit") if tr.get("take_profit") is not None else "—",
                    tr.get("risk_reward") or "—",
                    tr.get("band_status", "無資料"),
                    tr.get("priority_tier", "資料不足，不分級")])
    (outdir / f"{stem}_stocks.csv").write_text(buf.getvalue(), encoding="utf-8")
    return result, json_path, html_path


def _gemini_usage_totals(raws):
    segs = []
    total = 0
    for tag, raw in raws:
        u = raw.get("usageMetadata", {})
        p, o, t = (u.get("promptTokenCount", 0),
                   u.get("candidatesTokenCount", 0),
                   u.get("totalTokenCount", 0))
        segs.append({"range": tag, "prompt": p, "output": o, "total": t})
        total += t
    return {"segments": segs, "total": total}


def mode_reuse(args):
    """從已驗證的現有證據產出 S1 報告（不下載、不呼叫 API）。"""
    t0 = time.time()
    vid = args.video_id
    # G3：證據讀取走相容路徑（先 evidence/<vid>/，再舊路徑）。
    dump = _load(evid_read(vid, "yt-dlp-dump.json"))
    meta = video_meta_from_dump(dump)
    asr_corr = _load(evid_read(vid, f"{vid}_full_asr_base_corrected.json"))
    ocr_corr = _load(evid_read(vid, f"{vid}_full_frames_ocr_corrected.json"))
    # crosscheck output: resolved by schema (see _load_crosscheck) so the
    # S0-E repair artifact and the current pipeline output both work.
    cc = _load_crosscheck(vid)
    raw1 = _load(evid_read(vid, "gemini_full_seg1_raw.json"))
    raw2 = _load(evid_read(vid, "gemini_full_seg2_raw.json"))
    segs1, stocks1 = parse_gemini_raw(raw1)
    segs2, stocks2 = parse_gemini_raw(raw2)
    gemini_segments = sorted(segs1 + segs2, key=lambda s: s["time_s"])
    gemini_stocks = stocks1 + stocks2
    duration = meta.get("duration_s") or 2927
    usage = _gemini_usage_totals([("0-1500s", raw1), (f"1460-{duration}s", raw2)])
    log(f"Gemini 兩段逐字稿：{len(segs1)}＋{len(segs2)}＝{len(gemini_segments)} 段；"
        f"股票 {len(stocks1)}＋{len(stocks2)}＝{len(gemini_stocks)} 檔；"
        f"tokens prompt {sum(s['prompt'] for s in usage['segments'])}／"
        f"output {sum(s['output'] for s in usage['segments'])}／total {usage['total']}")
    result, jp, hp = build_full_report(
        args, meta, asr_corr, ocr_corr, cc, gemini_segments, gemini_stocks,
        usage, EVIDENCE / vid, f"{vid}-report",
        scope={"timestamp_errors": _gemini_timestamp_errors(
            [("第1段", segs1), ("第2段", segs2)], duration),
               # S8-1：全片報告重切範圍（0, 片長）。
               "gemini_resegment_range": (0, duration)},
        job_extra={"mode": "reuse-evidence",
                   "reuse_seconds": round(time.time() - t0, 1)},
        external_verification=_load_external_verification(args, vid))
    log(f"reuse-evidence 完成（{time.time() - t0:.1f}s）："
        f"逐字稿 {result['transcript']['n_segments']} 段、"
        f"股票 {len(result['stocks'])} 檔、影格 {len(result['frames'])} 張")
    print(f"JSON: {jp}\nHTML: {hp}")
    return result


def run_segment_asr(url, start, end, run_dir):
    """下載音訊片段 → 16k WAV → faster-whisper → 刪音訊。"""
    run_dir = Path(run_dir)
    dur = end - start
    audio_tpl = str(run_dir / "seg_audio.%(ext)s")
    run_ytdlp_retry([YTDLP, "--force-ipv4"] + ytdlp_impersonate_args()
                    + ["-f", "bestaudio", "-o", audio_tpl, url],
                    timeout=600, label="音訊下載")
    audio = next(run_dir.glob("seg_audio.*"), None)
    if audio is None:
        raise SystemExit("音訊下載後找不到檔案")
    wav = run_dir / "seg_audio_16k.wav"
    r = run(["ffmpeg", "-y", "-ss", str(start), "-t", str(dur),
             "-i", str(audio), "-ac", "1", "-ar", "16000",
             "-c:a", "pcm_s16le", str(wav)], timeout=300)
    if r.returncode != 0:
        raise SystemExit(f"ffmpeg 音訊轉碼失敗：{r.stderr[-800:]}")
    asr_json = run_dir / "asr_raw.json"
    code = (ASR_CODE.replace("__WAV__", str(wav))
            .replace("__ASR_JSON__", str(asr_json))
            .replace("__START__", str(start)))
    r = run([VENV_PY, "-c", code], timeout=1200)
    log("ASR stdout tail: " + r.stdout.strip().splitlines()[-1]
        if r.stdout.strip() else "ASR 無輸出")
    if r.returncode != 0:
        raise SystemExit(f"ASR 失敗：{r.stderr[-2000:]}")
    for p in (audio, wav):
        if p.exists():
            p.unlink()
    log("音訊已依規定刪除；逐字稿保留")
    return asr_json


def run_segment_ocr(url, start, end, run_dir, frames_dir):
    """下載 360p 影片片段 → 每 10 秒抽格 → OCR → 刪影片。"""
    run_dir = Path(run_dir)
    dur = end - start
    video = run_dir / "seg_video.mp4"
    # S4 G2：共用下載（先探測格式、再依偏好順序嘗試、403/429/503 退避重試）。
    try:
        info = download_video(YTDLP, url, video, log=log)
    except RuntimeError as e:
        raise SystemExit(f"影片下載失敗：{e}")
    log(f"影片下載成功（格式 {info['format']}，{info['bytes']} bytes，"
        f"{len(info['attempts'])} 次嘗試）")
    r = run(["ffmpeg", "-y", "-ss", str(start), "-t", str(dur),
             "-i", str(video), "-vf", "fps=1/10",
             str(frames_dir / "frame_t%04ds.png")], timeout=600)
    if r.returncode != 0:
        raise SystemExit(f"ffmpeg 抽格失敗：{r.stderr[-800:]}")
    video.unlink()
    log("影片已依規定刪除；影格保留")
    ocr_json = run_dir / "ocr_raw.json"
    code = (OCR_CODE.replace("__FRAMES_DIR__", str(frames_dir))
            .replace("__OCR_JSON__", str(ocr_json))
            .replace("__START__", str(start)))
    r = run([VENV_PY, "-c", code], timeout=1200)
    log("OCR stdout tail: " + r.stdout.strip().splitlines()[-1]
        if r.stdout.strip() else "OCR 無輸出")
    if r.returncode != 0:
        raise SystemExit(f"OCR 失敗：{r.stderr[-2000:]}")
    return ocr_json


def mode_segment(args):
    """新鮮端到端冒煙測試：網址 → 片段報告（跑完即刪媒體；S10-1：執行
    目錄於完成後自動持久保存到 evidence/<vid>/segments/seg<start>-<end>/）。"""
    t_all = time.time()
    start, end = args.segment_only
    vid = args.video_id
    run_dir = Path(args.workdir) / f"{vid}_seg{start}-{end}"
    run_dir.mkdir(parents=True, exist_ok=True)
    frames_dir = run_dir / "frames_full"
    frames_dir.mkdir(exist_ok=True)
    log(f"冒煙測試：{args.url} {start}–{end}s，工作目錄 {run_dir}")

    meta = video_meta_from_dump(
        fetch_metadata(args.url, run_dir / "yt-dlp-dump.json"))
    log(f"中繼資料：{meta['title'][:40]}… 片長 {meta['duration_s']}s，"
        f"章節 {len(meta['chapters'])} 個")

    gemini_segments, gemini_stocks, gemini_usage = [], [], {"segments": [], "total": 0}
    gemini_paths, gemini_elapsed, gemini_finish = [], 0, None
    gemini_failed, gemini_attempts = None, []
    if not args.skip_gemini:
        try:
            raw, usage, el, gemini_attempts = run_gemini(
                args.url, start, end, run_dir, f"seg{start}-{end}")
            gemini_segments, gemini_stocks = parse_gemini_raw(raw)
            gemini_usage = _gemini_usage_totals([(f"{start}-{end}s", raw)])
            gemini_paths = [run_dir / f"gemini_seg{start}-{end}_raw.json"]
            gemini_elapsed = el
            gemini_finish = raw.get("candidates", [{}])[0].get("finishReason")
            log(f"Gemini 逐字稿 {len(gemini_segments)} 段、股票 {len(gemini_stocks)} 檔")
        except GeminiUnavailable as e:
            # S2：Gemini 不可用時降級為本機路線，不中斷冒煙測試
            gemini_failed, gemini_attempts = e, e.attempts
            log(f"Gemini 段 HOLD（{len(gemini_attempts)} 次嘗試皆失敗）："
                "降級為本機 ASR／OCR 路線")

    asr_path = ocr_path = None
    if not args.skip_local:
        asr_path = run_segment_asr(args.url, start, end, run_dir)
        ocr_path = run_segment_ocr(args.url, start, end, run_dir, frames_dir)
        asr_raw = _load(asr_path)
        ocr_raw = _load(ocr_path)
        log(f"本機 ASR {len(asr_raw['segments'])} 段、"
            f"OCR {ocr_raw['frames']} 張／{ocr_raw['total_lines']} 行")

    cc = _run_crosscheck(asr_path, ocr_path, run_dir / "stock_matches.json",
                         run_dir / "asr_corrected.json",
                         run_dir / "ocr_corrected.json", gemini_paths)
    asr_corr = _load(run_dir / "asr_corrected.json")
    ocr_corr = _load(run_dir / "ocr_corrected.json")

    n_frames = len(ocr_corr["results"])
    step = max(10, (end - start) // 5)
    key_times = [(t, f"片段影格 {fmt_time(t)}")
                 for t in range(start, end, step)][:6]
    scope = {
        # S17-2：requested_scope 寫實際範圍（片段執行非 "full"）。
        "requested_scope": f"segment {start}-{end}s",
        "label": (f"冒煙測試：{start}–{end} 秒片段（全片 {meta['duration_s']} 秒）；"
                  f"逐字稿 ASR 覆蓋 {start}–{end} 秒；影格每 10 秒一張共 {n_frames} 張；"
                  f"股票核實 {len(cc['local_verified'])} 檔"),
        "key_times": key_times,
        "artifact_refs": {
            "asr_corrected": str(run_dir / "asr_corrected.json"),
            "ocr_corrected": str(run_dir / "ocr_corrected.json"),
            "crosscheck": str(run_dir / "stock_matches.json"),
        },
        # S8-1：片段報告重切範圍（片段起迄）。
        "gemini_resegment_range": (start, end),
    }
    job_extra = {"mode": "segment-smoke-test",
                 "segment": f"{start}-{end}s",
                 "timings": {"total_seconds": round(time.time() - t_all, 1),
                             "gemini_seconds": gemini_elapsed},
                 "gemini_status": ("failed" if gemini_failed else
                                   ("skipped" if args.skip_gemini else "ok")),
                 "gemini_attempts": gemini_attempts}
    result, jp, hp = build_full_report(
        args, meta, asr_corr, ocr_corr, cc, gemini_segments, gemini_stocks,
        gemini_usage, run_dir, f"{vid}_seg{start}-{end}-report",
        scope=scope,
        html_meta={"frames_total": n_frames,
                   "gemini_summary": (
                       f"Gemini（{MODEL}）單段理解 {start}–{end}s："
                       f"prompt {gemini_usage['segments'][0]['prompt'] if gemini_usage['segments'] else '—'}／"
                       f"output {gemini_usage['segments'][0]['output'] if gemini_usage['segments'] else '—'} tokens，"
                       f"合計 {gemini_usage['total']}，耗時 {gemini_elapsed}s，finish={gemini_finish}。"),
                   "gemini_usage_note": ""},
        job_extra=job_extra)
    # 分段報告不適用全片缺漏／風險清單：改為片段專屬說明
    result["gemini_transcript"]["gaps"] = []
    result["gemini_transcript"]["timestamp_errors"] = []
    if gemini_failed:
        times = "、".join(a["at_utc"] for a in gemini_attempts)
        gemini_note = (f"Gemini 段未執行：{len(gemini_attempts)} 次呼叫皆失敗"
                       f"（嘗試時間 {times}，見 job.gemini_attempts）；"
                       "本報告僅含本機 ASR／OCR 核對結果，股票核對狀態欄的"
                       "「Gemini 一致／本地獨有」以本地比對為準，未經 Gemini 三方核對")
    elif args.skip_gemini:
        gemini_note = ("Gemini 段由使用者指定跳過（--skip-gemini）；"
                       "本報告僅含本機 ASR／OCR 核對結果，未經 Gemini 三方核對")
    else:
        # S2：成功不代表股票清單有解析出來；0 檔時須明說，否則
        # 「已三方核對」會誤導（見 q2：Gemini 62 段但清單 0 檔）。
        if gemini_stocks:
            gemini_note = (f"本段 Gemini 逐字稿（{len(gemini_segments)} 段）與本機 ASR／OCR 已三方核對；"
                           f"Gemini 清單解析出 {len(gemini_stocks)} 檔（一次抽樣：同一片段多次呼叫的清單內容"
                           f"可能不同，股票完整性以本機 ASR／OCR 核實為準）；核對結果見上方股票全表與核對狀態欄")
        else:
            gemini_note = (f"Gemini 逐字稿已取得（{len(gemini_segments)} 段、finish={gemini_finish}），"
                           "但股票清單未解析出任何股票（回應格式變體，見 job.gemini_attempts 與原始回應）；"
                           "股票核對狀態欄的「本地獨有」僅表示 Gemini 清單未列入，不代表本機誤判；"
                           "三方核對僅完成逐字稿部分，股票清單未完成三方核對")
    result["report"]["risk_flags"] = [
        f"本報告僅涵蓋 {start}–{end} 秒片段（冒煙測試），非全片；全片缺漏（Gemini 缺 205 秒＋104 秒）與時間戳錯置為全片數據，不適用於本段",
        gemini_note,
        "價格皆為節目畫面當時顯示之數值，非即時行情",
    ]
    result["report"]["coverage"] = scope["label"]
    jp.write_text(json.dumps(result, ensure_ascii=False, indent=2),
                  encoding="utf-8")
    hp.write_text(build_html(result, _frames_b64(run_dir, result),
                             {"frames_total": n_frames,
                              "gemini_summary": (
                                  f"Gemini（{MODEL}）單段理解 {start}–{end}s："
                                  f"prompt {gemini_usage['segments'][0]['prompt'] if gemini_usage['segments'] else '—'}／"
                                  f"output {gemini_usage['segments'][0]['output'] if gemini_usage['segments'] else '—'} tokens，"
                                  f"合計 {gemini_usage['total']}，耗時 {gemini_elapsed}s，finish={gemini_finish}。")}),
                  encoding="utf-8")
    leftovers = check_no_media_left(run_dir)
    log(f"冒煙測試完成（{time.time() - t_all:.1f}s）："
        f"逐字稿 {result['transcript']['n_segments']} 段、"
        f"股票 {len(result['stocks'])} 檔、影格 {n_frames} 張；"
        f"殘留媒體：{leftovers if leftovers else '無'}")
    # S10-1：片段執行證據持久保存（預設自動；--skip-persist 可關閉）。
    # 報告已寫入，保存失敗不中斷執行，但必須明確記錄（不靜默跳過）。
    if not getattr(args, "skip_persist", False):
        try:
            info = persist_run_dir(run_dir, PROJECT, vid,
                                   f"seg{start}-{end}")
            log(f"片段執行證據已持久保存：{info['dest']}（{info['n_files']} 檔、"
                f"{info['n_bytes']} bytes，跳過媒體 {len(info['skipped_media'])} 檔，"
                f"SHA-256 清單 {info['manifest']}）")
        except Exception as e:  # noqa: BLE001 — 保存失敗僅警告，不洗掉報告
            log(f"警告：片段執行證據持久保存失敗（{e}）；"
                f"報告已寫入，執行目錄仍在 {run_dir}，"
                "可用 bin/persist_segment_run.py 手動歸檔")
    print(f"JSON: {jp}\nHTML: {hp}")
    return result


def _restore_checkpoint(ckpt_dir, manifest, vid):
    """把 checkpoint 中 done 階段的檔案複製回 evidence/<vid>/（缺檔或大小
    不符時才複製；.part 續傳檔與 frames 階段（無檔）不處理）。"""
    for stage, entry in (manifest.get("stages") or {}).items():
        if (entry or {}).get("status") != "done":
            continue
        files = []
        if entry.get("file"):
            files.append({"name": entry["file"], "bytes": entry.get("bytes")})
        for f in entry.get("files") or []:
            files.append(f)
        for f in files:
            src = Path(ckpt_dir) / f["name"]
            if not src.is_file():
                continue
            dst = EVIDENCE / vid / f["name"]
            dst.parent.mkdir(parents=True, exist_ok=True)
            if not dst.is_file() or dst.stat().st_size != f.get("bytes"):
                shutil.copyfile(src, dst)


def mode_full(args):
    """全片模式：Gemini 2 段＋本機全片管線＋crosscheck＋報告。

    斷點續傳 A（2026-12-24）：開頭還原 checkpoint（manifest 驗證通過才
    用；損毀／竄改視為無 checkpoint，從頭重跑）；metadata／Gemini 每段
    完成即寫 checkpoint，有 valid raw 即跳過；s0e 以 --workdir
    <workdir>/s0e（取代寫死的 /tmp/s0e）＋ --checkpoint-dir 執行；成功後
    清理該 video_id 的 checkpoint。--ignore-checkpoint 時全部忽略。"""
    t_all = time.time()
    vid = args.video_id
    workdir = Path(args.workdir) / f"{vid}_full"
    workdir.mkdir(parents=True, exist_ok=True)
    ckpt = None
    manifest = None
    if not args.ignore_checkpoint:
        ckpt = checkpoint_dir_for(args.checkpoint_root, vid)
        manifest = read_checkpoint_manifest(ckpt)
        if manifest is not None:
            ver = verify_checkpoint(ckpt, manifest)
            if not ver["ok"]:
                log(f"checkpoint 驗證失敗（{ver['mismatches'] or ver['missing']}），"
                    "視為無 checkpoint，從頭重跑")
                manifest = None
            else:
                _restore_checkpoint(ckpt, manifest, vid)
                done = sorted(s for s, e in ver["stages"].items()
                              if e["status"] == "done")
                log(f"checkpoint 還原：已完成階段 {done}")
        if manifest is None:
            manifest = new_checkpoint_manifest(vid)
            write_checkpoint_manifest(ckpt, manifest)
    dump_path = workdir / "yt-dlp-dump.json"
    evid_dump = EVIDENCE / vid / "yt-dlp-dump.json"
    if (manifest is not None
            and checkpoint_stage_status(manifest, "metadata") == "done"
            and evid_dump.is_file()):
        shutil.copyfile(evid_dump, dump_path)
        dump = json.loads(evid_dump.read_text(encoding="utf-8"))
        log("metadata 已在 checkpoint，跳過 yt-dlp --dump-json")
    else:
        dump = fetch_metadata(args.url, dump_path)
        # G3：中繼資料 dump 一併存入證據目錄（workdir 在 /tmp，非持久位置）。
        shutil.copyfile(dump_path, evid_write(vid, "yt-dlp-dump.json"))
        if ckpt is not None:
            manifest = record_checkpoint_stage(
                ckpt, vid, "metadata",
                [{"src": evid_dump, "name": "yt-dlp-dump.json"}], status="done")
    meta = video_meta_from_dump(dump)
    duration = meta["duration_s"]
    log(f"全片模式：{meta['title'][:40]}… 片長 {duration}s")
    # (b) Gemini 2 段：0–1500s、1460–duration（重疊 40 秒，沿用 S0-E 切法）
    mid = 1500
    segs = [(0, mid), (mid - 40, duration)]
    gemini_segments, gemini_stocks, raws = [], [], []
    gemini_parts = []  # (tag, per-part segments in RAW order) for timestamp checks
    if not args.skip_gemini:
        for i, (a, b) in enumerate(segs):
            stage = f"gemini_seg{i+1}"
            raw_path = evid_read(vid, f"gemini_full_seg{i+1}_raw.json")
            if (ckpt is not None
                    and checkpoint_stage_status(manifest, stage) == "done"
                    and raw_path.exists()):
                raw = json.loads(raw_path.read_text(encoding="utf-8"))
                s, st = parse_gemini_raw(raw)
                gemini_parts.append((f"第{i+1}段", s))
                gemini_segments += s
                gemini_stocks += st
                raws.append((f"{a}-{b}s", raw))
                log(f"Gemini 全片第 {i+1} 段已在 checkpoint，跳過呼叫")
                continue
            try:
                raw, usage, el, _att = run_gemini(
                    args.url, a, b, workdir, f"full_seg{i+1}")
            except GeminiUnavailable as e:
                # S2：單段失敗時降級為本機路線，不中斷全片流程
                log(f"Gemini 全片第 {i+1} 段 HOLD（{len(e.attempts)} 次嘗試皆失敗）："
                    "該段降級為本機 ASR／OCR 路線")
                continue
            s, st = parse_gemini_raw(raw)
            gemini_parts.append((f"第{i+1}段", s))
            gemini_segments += s
            gemini_stocks += st
            raws.append((f"{a}-{b}s", raw))
            # 存入證據目錄（G3：evidence/<video_id>/，沿用 S0-E 命名）
            evid_write(vid, f"gemini_full_seg{i+1}_raw.json").write_text(
                json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
            if ckpt is not None:
                manifest = record_checkpoint_stage(
                    ckpt, vid, stage,
                    [{"src": evid_read(vid, f"gemini_full_seg{i+1}_raw.json"),
                      "name": f"gemini_full_seg{i+1}_raw.json"}], status="done")
        gemini_segments = sorted(gemini_segments, key=lambda s: s["time_s"])
    usage = _gemini_usage_totals(raws) if raws else {"segments": [], "total": 0}
    # (c) 本機全片管線（s0e_pipeline.py；音訊／影片轉完即刪）
    if not args.skip_local:
        s0e_cmd = [VENV_PY, str(BIN / "s0e_pipeline.py"),
                   "--url", args.url, "--workdir", str(workdir / "s0e")]
        if ckpt is not None:
            s0e_cmd += ["--checkpoint-dir", str(ckpt)]
        r = run(s0e_cmd, timeout=3600)
        log("s0e_pipeline stdout tail: " + (r.stdout or "")[-500:])
        if r.returncode != 0:
            raise SystemExit(f"s0e_pipeline 失敗：{r.stderr[-2000:]}")
        gemini_paths = [evid_read(vid, "gemini_full_seg1_raw.json"),
                        evid_read(vid, "gemini_full_seg2_raw.json")]
        gemini_paths = [p for p in gemini_paths if p.exists()]
        cc = _run_crosscheck(
            evid_read(vid, f"{vid}_full_asr_base.json"),
            evid_read(vid, f"{vid}_full_frames_ocr.json"),
            evid_write(vid, f"{vid}_full_stock_matches.json"),
            evid_write(vid, f"{vid}_full_asr_base_corrected.json"),
            evid_write(vid, f"{vid}_full_frames_ocr_corrected.json"),
            gemini_paths)
        asr_corr = _load(evid_read(vid, f"{vid}_full_asr_base_corrected.json"))
        ocr_corr = _load(evid_read(vid, f"{vid}_full_frames_ocr_corrected.json"))
    else:
        asr_corr = _load(evid_read(vid, f"{vid}_full_asr_base_corrected.json"))
        ocr_corr = _load(evid_read(vid, f"{vid}_full_frames_ocr_corrected.json"))
        cc = _load_crosscheck(vid)
    result, jp, hp = build_full_report(
        args, meta, asr_corr, ocr_corr, cc, gemini_segments, gemini_stocks,
        usage, EVIDENCE / vid, f"{vid}-report",
        scope={"timestamp_errors":
               _gemini_timestamp_errors(gemini_parts, duration),
               # S8-1：全片報告重切範圍（0, 片長）。
               "gemini_resegment_range": (0, duration)},
        job_extra={"mode": "full",
                   "total_seconds": round(time.time() - t_all, 1)},
        external_verification=_load_external_verification(args, vid))
    log(f"全片完成（{(time.time() - t_all) / 60:.1f} 分鐘）："
        f"逐字稿 {result['transcript']['n_segments']} 段、"
        f"股票 {len(result['stocks'])} 檔")
    print(f"JSON: {jp}\nHTML: {hp}")
    if ckpt is not None:
        prune_checkpoint_dir(ckpt)
        log(f"全片成功，checkpoint {vid} 已清理")
    return result


def main():
    ap = argparse.ArgumentParser(
        description="S1 管線執行器：YouTube 網址 → 結構化 JSON ＋ 自包含 HTML 研究報告")
    ap.add_argument("--url", required=True, help="YouTube 影片網址")
    ap.add_argument("--video-id", help="覆寫 video_id（預設自網址解析）")
    ap.add_argument("--outdir", default=str(REPORTS), help="報告輸出目錄")
    ap.add_argument("--reuse-evidence", action="store_true",
                    help="用已驗證的現有證據跳過重下載")
    ap.add_argument("--segment-only", nargs=2, type=int, metavar=("START", "END"),
                    help="只跑 START–END 秒片段（冒煙測試，新鮮下載、跑完即刪媒體）")
    ap.add_argument("--skip-gemini", action="store_true", help="跳過 Gemini 呼叫")
    ap.add_argument("--skip-local", action="store_true", help="跳過本機 ASR／OCR")
    ap.add_argument("--quick-read", help="60 秒快速閱讀 JSON（預設用樣本檔或通用版）")
    ap.add_argument("--external-verification",
                    help="S2 M07 外部查證 JSON（查核結果寫入報告獨立分區）")
    ap.add_argument("--workdir", default="/tmp/videoai", help="臨時工作目錄")
    ap.add_argument("--checkpoint-root", default=str(CHECKPOINT_ROOT),
                    help="斷點續傳 checkpoint 根目錄（預設 /tmp/videoai/checkpoints，"
                         "可由環境變數 VIDEOAI_CHECKPOINT_ROOT 覆寫）")
    ap.add_argument("--ignore-checkpoint", action="store_true",
                    help="忽略 checkpoint，從頭重跑（對應 --allow-reprocess）")
    ap.add_argument("--skip-persist", action="store_true",
                    help="S10-1：片段執行完成後不自動持久保存執行目錄到 evidence/")
    ap.add_argument("--dry-run", action="store_true", help="只印出計畫，不執行")
    args = ap.parse_args()
    args.video_id = args.video_id or video_id_from_url(args.url)
    if args.dry_run:
        print("計畫：")
        print(f"  影片：{args.url}（{args.video_id}）")
        if args.reuse_evidence:
            print("  模式：reuse-evidence（現有證據，不下載、不呼叫 API）")
        elif args.segment_only:
            print(f"  模式：segment-only {args.segment_only[0]}–{args.segment_only[1]}s（冒煙測試）")
        else:
            print("  模式：full（Gemini 2 段＋本機全片管線）")
        print(f"  輸出：{args.outdir}")
        return
    if args.reuse_evidence:
        mode_reuse(args)
    elif args.segment_only:
        mode_segment(args)
    else:
        mode_full(args)


if __name__ == "__main__":
    main()
