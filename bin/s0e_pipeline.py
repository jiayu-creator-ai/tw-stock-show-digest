#!/usr/bin/env python3
"""S0-E local full-episode pipeline: audio ASR + frame OCR + stock matching.

從 /tmp/s0e_pipeline.py 回收（2026-12-19），並修補 S0-E 發現的兩處臭蟲：
- 臭蟲一（步驟 8）：舊版以 OpenCC s2t 直接轉換，「台」→「臺」導致台字股名
  漏比對。已改為呼叫 bin/crosscheck.py（pipeline_lib.to_traditional：
  s2t 後把「臺」還原為「台」，並套用財經詞典校正層與排除規則）。
- 臭蟲二（步驟 7）：舊版把影格檔名序號直接存入 time_s。
  已修正為 time_s = (frame_idx - 1) * 10，並保留 frame_idx / time_s_orig。

S4 變更（G1／G2／G3）：
- G1：video_id 解析改用 pipeline_lib.video_id_from_url（支援 watch／
  youtu.be／embed／shorts／live／music／裸 ID），解析失敗在執行開始前
  就明確報錯，不會等 ASR 跑完才失敗（S3 run 1 教訓）。
- G2：影片下載改用 pipeline_lib.download_video（先探測格式、再依偏好
  順序嘗試、403/429/503 退避重試），不再假設 format 18 存在。
- G3：所有證據寫入 evidence/<video_id>/（影格、ASR、OCR、比對 JSON），
  不再覆蓋其他影片的證據。

用法：
  s0e_pipeline.py [--url YOUTUBE_URL] [--workdir DIR]
  預設 URL 為 S0 樣本片；--workdir 預設 /tmp/s0e（臨時檔，不列入證據）。

流程：下載音訊 → 轉 16k WAV → faster-whisper Base ASR → 刪除音訊 →
下載 360p 影片 → 每 10 秒抽影格 → OCR → 刪除影片 →
crosscheck.py 三方比對（輸出 schema 見 crosscheck.py --help）。
原始音訊／影片依專案規則在取證後刪除，僅保留逐字稿、影格與 JSON。

不含任何金鑰或憑證；不呼叫任何付費 API。
"""
import argparse
import json
import os
import subprocess
import sys
import time

from pathlib import Path

# A-stage：路徑改由本檔位置推導（專案根目錄＝bin/ 的上一層），不再寫死
# 本機絕對路徑；本機執行時推導結果與舊寫法相同。
_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "bin"))
from pipeline_lib import (video_id_from_url, download_video,  # noqa: E402
                          ytdlp_impersonate_args)

VENV = str(_ROOT / "venv" / "bin")
EVID = str(_ROOT / "evidence")
BIN = str(_ROOT / "bin")
DEFAULT_URL = "https://www.youtube.com/watch?v=KoyV4LuUEn4"


def log(msg, log_path):
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def run(cmd, log_path, **kw):
    log("RUN: " + " ".join(cmd), log_path)
    r = subprocess.run(cmd, capture_output=True, text=True, **kw)
    if r.returncode != 0:
        log(f"FAILED rc={r.returncode}\nSTDOUT tail: {r.stdout[-800:]}\n"
            f"STDERR tail: {r.stderr[-1500:]}", log_path)
        raise SystemExit(f"step failed: {cmd[0]}")
    log(f"OK rc=0 (stdout tail: {r.stdout[-300:]!r})", log_path)
    return r


def main():
    ap = argparse.ArgumentParser(description="S0-E 本機全片管線（ASR＋OCR＋比對）")
    ap.add_argument("--url", default=DEFAULT_URL, help="YouTube 影片網址")
    ap.add_argument("--workdir", default="/tmp/s0e", help="臨時工作目錄")
    args = ap.parse_args()
    URL = args.url
    TMP = args.workdir
    LOG = os.path.join(TMP, "pipeline.log")
    # S4 G1：執行開始前就解析 video_id，失敗立即報錯（S3 run 1 教訓：
    # 舊版 split("v=") 在短網址上解析出整串網址，ASR 跑完才寫檔失敗）。
    try:
        video_id = video_id_from_url(URL)
    except ValueError as e:
        raise SystemExit(str(e))
    # S4 G3：本片證據寫入 evidence/<video_id>/，不覆蓋其他影片。
    EVID_VID = os.path.join(EVID, video_id)
    FRAMES_DIR = os.path.join(EVID_VID, "frames_full")

    os.makedirs(TMP, exist_ok=True)
    os.makedirs(FRAMES_DIR, exist_ok=True)
    t0 = time.time()
    log("=== S0-E local pipeline start (S4 v1.1.0) ===", LOG)

    # --- 1. Download full audio (bestaudio only) ---
    audio = os.path.join(TMP, "full_audio.m4a")
    if not os.path.exists(audio):
        run([os.path.join(VENV, "yt-dlp"), "--force-ipv4"]
            + ytdlp_impersonate_args()
            + ["-f", "bestaudio",
               "-o", os.path.join(TMP, "full_audio.%(ext)s"), URL], LOG)
        for f in os.listdir(TMP):
            if f.startswith("full_audio.") and f != "full_audio.wav":
                audio = os.path.join(TMP, f)
                break
    log(f"audio file: {audio} {os.path.getsize(audio)} bytes", LOG)

    # --- 2. Convert to 16kHz mono WAV ---
    wav = os.path.join(TMP, "full_audio_16k.wav")
    run(["ffmpeg", "-y", "-i", audio, "-ac", "1", "-ar", "16000",
         "-c:a", "pcm_s16le", wav], LOG)
    log(f"wav: {os.path.getsize(wav)} bytes", LOG)

    # --- 3. Transcribe with faster-whisper Base (CPU int8), numpy feed ---
    asr_json = os.path.join(EVID_VID, f"{video_id}_full_asr_base.json")
    if not os.path.exists(asr_json):
        code = r'''
import json, time, wave, numpy as np
from faster_whisper import WhisperModel
t0 = time.time()
model = WhisperModel("base", device="cpu", compute_type="int8")
w = wave.open("/tmp/s0e/full_audio_16k.wav")
n = w.getnframes()
pcm = np.frombuffer(w.readframes(n), dtype=np.int16).astype(np.float32) / 32768.0
sr = w.getframerate()
print(f"wav: {n} frames @ {sr} Hz = {n/sr:.1f}s", flush=True)
segments, info = model.transcribe(pcm, language="zh", word_timestamps=True, vad_filter=True)
print(f"detected language {info.language} p={info.language_probability}", flush=True)
segs = []
for s in segments:
    segs.append({
        "start": round(s.start, 2), "end": round(s.end, 2),
        "text": s.text, "avg_logprob": round(s.avg_logprob, 3),
        "words": [{"start": round(x.start, 2), "end": round(x.end, 2), "word": x.word}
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
'''.replace("__ASR_JSON__", asr_json)
        r = subprocess.run([os.path.join(VENV, "python"), "-c", code],
                           capture_output=True, text=True)
        log("ASR stdout tail: " + r.stdout[-1200:], LOG)
        if r.returncode != 0:
            log("ASR stderr tail: " + r.stderr[-2000:], LOG)
            raise SystemExit("ASR failed")
    log(f"ASR json: {os.path.getsize(asr_json)} bytes", LOG)

    # --- 4. Delete raw audio + WAV ---
    for p in [audio, wav]:
        if os.path.exists(p):
            os.remove(p)
            log(f"deleted {p}", LOG)
    log("audio deleted per project rule; transcript kept", LOG)

    # --- 5. Download 360p video (S4 G2：共用下載——先探測格式、再依偏好
    # 順序嘗試、403/429/503 退避重試；不再假設 format 18 存在）---
    video = os.path.join(TMP, "full_video.mp4")
    try:
        info = download_video(
            os.path.join(VENV, "yt-dlp"), URL, video,
            log=lambda m: log(m, LOG))
    except RuntimeError as e:
        raise SystemExit(f"video download failed: {e}")
    log(f"video downloaded with format {info['format']}: "
        f"{info['bytes']} bytes ({len(info['attempts'])} attempts)", LOG)

    # --- 6. Extract frames every 10s ---
    run(["ffmpeg", "-y", "-i", video, "-vf", "fps=1/10",
         os.path.join(FRAMES_DIR, "frame_t%04ds.png")], LOG)
    frames = sorted(os.listdir(FRAMES_DIR))
    log(f"frames extracted: {len(frames)}", LOG)
    os.remove(video)
    log("video deleted per project rule; frames kept", LOG)

    # --- 7. OCR all frames ---
    # FIX (臭蟲二)：舊版 t = 影格序號；現改為 time_s = (frame_idx - 1) * 10，
    # 並保留 frame_idx / time_s_orig。
    # S4 G3：影格目錄改為本片 evidence/<video_id>/frames_full（參數化，
    # 不再寫死根目錄）。
    ocr_json = os.path.join(EVID_VID, f"{video_id}_full_frames_ocr.json")
    if not os.path.exists(ocr_json):
        code = r'''
import json, os, time
from rapidocr_onnxruntime import RapidOCR
eng = RapidOCR()
frames_dir = "__FRAMES_DIR__"
out = []
t0 = time.time()
for i, fn in enumerate(sorted(os.listdir(frames_dir))):
    path = os.path.join(frames_dir, fn)
    frame_idx = int(fn.split("_t")[1].split("s.")[0])
    t = (frame_idx - 1) * 10  # FIX: 影格序號 -> 秒數（每 10 秒一格）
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
'''.replace("__OCR_JSON__", ocr_json).replace("__FRAMES_DIR__", FRAMES_DIR)
        r = subprocess.run([os.path.join(VENV, "python"), "-c", code],
                           capture_output=True, text=True)
        log("OCR stdout tail: " + r.stdout[-800:], LOG)
        if r.returncode != 0:
            log("OCR stderr tail: " + r.stderr[-2000:], LOG)
            raise SystemExit("OCR failed")
    log(f"OCR json: {os.path.getsize(ocr_json)} bytes", LOG)

    # --- 8. Stock matching (FIX 臭蟲一：改走 crosscheck.py) ---
    # 舊版步驟 8 以 OpenCC s2t 直轉（台→臺漏比對）且無詞典／排除規則；
    # 現改為呼叫可重用的 crosscheck.py，輸出其 schema 的比對 JSON，
    # 並同時產出校正版 ASR／OCR。Gemini 段若有原始回應 JSON 可再加
    # --gemini 參數三方核對（本步驟不呼叫 Gemini API）。
    out_json = os.path.join(EVID_VID, f"{video_id}_full_stock_matches.json")
    corr_asr = os.path.join(EVID_VID, f"{video_id}_full_asr_base_corrected.json")
    corr_ocr = os.path.join(EVID_VID, f"{video_id}_full_frames_ocr_corrected.json")
    fixed_ocr = os.path.join(EVID_VID, f"{video_id}_full_frames_ocr_fixed.json")
    r = subprocess.run(
        [os.path.join(VENV, "python"),
         os.path.join(BIN, "crosscheck.py"),
         "--asr", asr_json, "--ocr", ocr_json,
         "--out", out_json,
         "--corrected-asr", corr_asr,
         "--corrected-ocr", corr_ocr,
         "--write-fixed-ocr", fixed_ocr],
        capture_output=True, text=True)
    log("MATCH stdout: " + r.stdout[-2500:], LOG)
    if r.returncode != 0:
        log("MATCH stderr tail: " + r.stderr[-2000:], LOG)
        raise SystemExit("stock matching failed")
    log(f"=== S0-E local pipeline DONE in {(time.time()-t0)/60:.1f} min ===", LOG)


if __name__ == "__main__":
    main()
