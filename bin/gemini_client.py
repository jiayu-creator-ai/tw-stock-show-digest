#!/usr/bin/env python3
"""Gemini API 直接呼叫端（A-stage GitHub runner 用）。

與本機 custom.gemini helper 相同的命令列介面（`video --model --url
--start --end --prompt-file`），但不經過 Muse 憑證交換器，改為直接呼叫
Gemini REST API，金鑰來自環境變數 GEMINI_API_KEY（GitHub Secrets 注入，
絕不寫進檔案、日誌或命令列參數）。

請求內容與本機 helper 完全一致：YouTube 網址以 fileData 傳入（Gemini
直接讀取 YouTube 影片，不下載）、temperature 0.0、maxOutputTokens 65536。
回應（原始 JSON）印到 stdout；失敗時把 HTTP 狀態與錯誤摘要印到 stderr
並以非零結束——run_analysis.py 會依錯誤文字中的 429／503 標記決定是否
退避重試（既有 S2 機制），因此錯誤文字必須保留 HTTP 狀態碼。

用法：
  GEMINI_API_KEY=... python3 bin/gemini_client.py video --model gemini-3.5-flash-lite \\
      --url https://www.youtube.com/watch?v=VIDEO_ID \\
      --start 0s --end 300s --prompt-file /tmp/prompt.txt
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.request

BASE = "https://generativelanguage.googleapis.com/v1beta"


def _fail(msg):
    print(f"gemini_client 錯誤：{msg}", file=sys.stderr)
    sys.exit(1)


def cmd_video(args):
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        _fail("未設定 GEMINI_API_KEY 環境變數（應由 GitHub Secrets 注入；"
              "絕不要把金鑰寫進檔案或命令列）")
    try:
        with open(args.prompt_file, encoding="utf-8") as f:
            prompt = f.read()
    except OSError as e:
        _fail(f"讀取 prompt 檔失敗：{e}")

    part = {
        "fileData": {
            "fileUri": args.url,
            "mimeType": "video/mp4",
        }
    }
    metadata = {}
    if args.start:
        metadata["startOffset"] = args.start
    if args.end:
        metadata["endOffset"] = args.end
    if metadata:
        part["videoMetadata"] = metadata
    body = {
        "contents": [{
            "parts": [part, {"text": prompt}],
        }],
        "generationConfig": {
            "temperature": 0.0,
            "maxOutputTokens": 65536,
        },
    }
    req = urllib.request.Request(
        f"{BASE}/models/{args.model}:generateContent",
        data=json.dumps(body).encode("utf-8"),
        method="POST",
    )
    req.add_header("Content-Type", "application/json")
    req.add_header("x-goog-api-key", key)
    try:
        with urllib.request.urlopen(req, timeout=600) as resp:
            result = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")[:800]
        # 保留 HTTP 狀態碼與原因在錯誤文字中，供上層退避重試判斷（S2）。
        _fail(f"HTTP {e.code} {e.reason}: {detail}")
    except urllib.error.URLError as e:
        _fail(f"連線失敗：{e.reason}")
    print(json.dumps(result, ensure_ascii=False, indent=2))


def main():
    parser = argparse.ArgumentParser(description="Gemini API 直接呼叫端（A-stage）")
    sub = parser.add_subparsers(dest="command", required=True)

    p_video = sub.add_parser("video", help="Understand a YouTube video URL")
    p_video.add_argument("--model", required=True)
    p_video.add_argument("--url", required=True)
    p_video.add_argument("--start", default=None, help="e.g. 0s")
    p_video.add_argument("--end", default=None, help="e.g. 300s")
    p_video.add_argument("--prompt-file", required=True)

    args = parser.parse_args()
    if args.command == "video":
        cmd_video(args)


if __name__ == "__main__":
    main()
