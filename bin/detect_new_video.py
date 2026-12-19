#!/usr/bin/env python3
"""新片偵測（A-stage 每日排程第一步）。

從理財達人秀頻道的 uploads 播放清單取最新影片，不需 YouTube Data API
金鑰（只用 yt-dlp 讀取公開播放清單中繼資料，不下載媒體）。

判定規則（通用，不寫死片名、日期或影片 ID）：
- 接受上傳日為台北今天或昨天（days_back=2）：節目晚間播出、YouTube
  上傳時間不定，嚴格「僅當天」會把逾時上傳的集數永久漏掉；兩天窗口
  加上已處理紀錄，漏掉的集數隔天會被補上，不會重複處理。
- 上傳日以 yt-dlp 回傳的 upload_date 為準；YouTube 的 upload_date
  以太平洋時間計日，與台北有時差，兩天窗口同時吸收此誤差。
- 已在 data/processed.json 的影片跳過（成功跳過，非失敗）。

輸出 JSON（同時寫 --out 與 stdout）：
  {"status": "new"|"skip", "video_id": ..., "url": ..., "title": ...,
   "upload_date": "YYYYMMDD", "reason": ...}
偵測本身失敗（yt-dlp 重試後仍失敗）時以非零結束，供 workflow 重試一次。

用法：
  python3 bin/detect_new_video.py --out detect.json
  python3 bin/detect_new_video.py --force-url https://www.youtube.com/watch?v=VIDEO_ID --out detect.json
"""
import argparse
import json
import subprocess
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

CHANNEL_ID = "UCQvsuaih5lE0n_Ne54nNezg"  # 理財達人秀 EBCmoneyshow
UPLOADS_PLAYLIST = "UU" + CHANNEL_ID[2:]  # uploads 清單：UU + channel_id 去掉 UC
RETRY_DELAYS = (60, 150)  # 與管線 yt-dlp 退避一致（S1／S4 G2）

TAIPEI = ZoneInfo("Asia/Taipei")


def log(msg):
    print(f"[detect] {msg}", flush=True)


def _ytdlp():
    # sys.executable 是 venv/bin/python；不可 .resolve()：venv 的 python
    # 是指向系統 python 的 symlink，resolve 後 parent 變成 /usr/bin，
    # 找不到 venv/bin/yt-dlp，fallback 的裸 'yt-dlp' 也不在 PATH 上。
    # 2026-12-19 首次手動執行即因此在偵測步驟失敗（FileNotFoundError）。
    here = Path(sys.executable).parent / "yt-dlp"
    if here.exists():
        return str(here)
    return "yt-dlp"


def _run(argv, timeout=180):
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)


def _retryable(text):
    return any(m in text for m in ("403", "429", "Forbidden", "Too Many Requests"))


def fetch_playlist(playlist_id):
    """取 uploads 清單前 5 筆（flat 模式，只讀中繼資料）。"""
    url = f"https://www.youtube.com/playlist?list={playlist_id}"
    last_err = ""
    for n in range(1, 4):
        r = _run([_ytdlp(), "--force-ipv4", "--flat-playlist",
                  "--dump-single-json", "--playlist-end", "5", url])
        if r.returncode == 0:
            try:
                return json.loads(r.stdout)
            except json.JSONDecodeError:
                last_err = "播放清單回應非 JSON"
                break
        err = (r.stderr or "") + (r.stdout or "")
        last_err = err.strip().splitlines()[-1][:200] if err.strip() else f"rc={r.returncode}"
        log(f"播放清單第 {n} 次嘗試失敗：{last_err}")
        if not _retryable(err) or n == 3:
            break
        log(f"可重試錯誤，等待 {RETRY_DELAYS[n - 1]}s 後重試（{n}/3）…")
        time.sleep(RETRY_DELAYS[n - 1])
    raise SystemExit(f"播放清單讀取失敗（3 次嘗試）：{last_err}")


def fetch_rss_dates(channel_id):
    """從頻道公開 RSS 讀取最近影片的上傳日（免金鑰、免 yt-dlp）。

    回傳 {video_id: "YYYYMMDD"}；失敗回傳 {}（不拋錯，交給其他來源）。
    published 為 UTC 時間，與台北日差至多 1 天，兩天窗口可吸收此誤差。
    2026-12-19 run #2 教訓：runner 上 flat 清單條目缺 upload_date 且
    單部 --dump-json 也取不到，導致當日新片被誤判跳過；RSS 是不經
    yt-dlp 的獨立來源，優先於單部查詢。
    """
    url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=30) as r:
            root = ET.fromstring(r.read())
    except Exception as e:  # noqa: BLE001 - RSS 只是備援來源，失敗就換來源
        log(f"RSS 讀取失敗：{e}（改用其他來源）")
        return {}
    ns = {"a": "http://www.w3.org/2005/Atom",
          "yt": "http://www.youtube.com/xml/schemas/2015"}
    dates = {}
    for e in root.findall("a:entry", ns):
        vid = (e.findtext("yt:videoId", "", ns) or "").strip()
        pub = (e.findtext("a:published", "", ns) or "").strip()
        if vid and len(pub) >= 10:
            dates[vid] = pub[:10].replace("-", "")
    return dates


def fetch_upload_date(video_id):
    """flat 條目缺 upload_date 時，單部影片取中繼資料補齊（不下載）。"""
    url = f"https://www.youtube.com/watch?v={video_id}"
    r = _run([_ytdlp(), "--force-ipv4", "--dump-json", "--no-playlist", url])
    if r.returncode != 0:
        return None
    try:
        return json.loads(r.stdout).get("upload_date")
    except json.JSONDecodeError:
        return None


def load_processed(path):
    p = Path(path)
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    return data.get("videos", {}) if isinstance(data, dict) else {}


def main():
    ap = argparse.ArgumentParser(description="偵測理財達人秀最新一集（未處理者）")
    ap.add_argument("--channel-id", default=CHANNEL_ID)
    ap.add_argument("--processed-file", default="data/processed.json",
                    help="已處理影片紀錄（data/processed.json）")
    ap.add_argument("--days-back", type=int, default=2,
                    help="接受上傳日為台北今天起算幾天內（預設 2：今天或昨天）")
    ap.add_argument("--force-url", default="",
                    help="手動指定影片網址（workflow_dispatch 測試用），跳過偵測")
    ap.add_argument("--out", required=True, help="偵測結果 JSON 輸出路徑")
    args = ap.parse_args()

    today = datetime.now(TAIPEI).date()
    accepted = {(today - timedelta(days=i)).strftime("%Y%m%d")
                for i in range(args.days_back)}
    processed = load_processed(args.processed_file)

    if args.force_url:
        from urllib.parse import urlparse, parse_qs
        q = parse_qs(urlparse(args.force_url).query)
        vid = (q.get("v") or [""])[0] or args.force_url.rstrip("/").split("/")[-1]
        result = {"status": "new", "video_id": vid, "url": args.force_url,
                  "title": "", "upload_date": "",
                  "reason": "手動指定（workflow_dispatch），跳過偵測與已處理檢查"}
        Path(args.out).write_text(json.dumps(result, ensure_ascii=False, indent=2),
                                  encoding="utf-8")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return

    playlist_id = "UU" + args.channel_id[2:] if args.channel_id.startswith("UC") else args.channel_id
    url = f"https://www.youtube.com/playlist?list={playlist_id}"
    log(f"讀取 uploads 清單：{url}")
    data = fetch_playlist(playlist_id)
    entries = data.get("entries") or []
    log(f"清單取回 {len(entries)} 筆")
    rss_dates = fetch_rss_dates(args.channel_id)
    if rss_dates:
        log(f"RSS 取回 {len(rss_dates)} 筆上傳日")

    result = {"status": "skip", "video_id": "", "url": "", "title": "",
              "upload_date": "", "reason": ""}
    saw_in_window = False
    for e in entries:
        vid = e.get("id", "")
        if not vid:
            continue
        up = (e.get("upload_date") or rss_dates.get(vid)
              or fetch_upload_date(vid) or "")
        title = e.get("title", "")
        if up not in accepted:
            # 條目依新到舊排列，超出窗口者之後皆更舊，可停止掃描。
            why = f"上傳日 {up}" if up else "無法取得上傳日（播放清單、RSS、單部查詢皆無）"
            result["reason"] = (f"最新影片 {vid}（{why}）不在接受窗口 "
                                f"{sorted(accepted)} 內，跳過（休市日無新片為正常跳過）")
            break
        saw_in_window = True
        if vid in processed:
            # 已處理者略過，繼續看較舊的條目（可能前一天的集數被漏掉）。
            log(f"影片 {vid}（上傳日 {up}）已處理過，繼續掃描")
            continue
        result = {"status": "new", "video_id": vid,
                  "url": f"https://www.youtube.com/watch?v={vid}",
                  "title": title, "upload_date": up,
                  "reason": f"上傳日 {up} 在接受窗口內且未處理過"}
        break
    else:
        if saw_in_window:
            result["reason"] = "接受窗口內的影片皆已處理過，跳過"
        else:
            result["reason"] = "清單為空或無可用條目，跳過"

    if not result["reason"]:
        result["reason"] = "無符合條件的新片，跳過"
    Path(args.out).write_text(json.dumps(result, ensure_ascii=False, indent=2),
                              encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
