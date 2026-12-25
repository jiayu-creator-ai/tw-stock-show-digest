#!/usr/bin/env python3
"""新片偵測（A-stage 每日排程第一步）。

從理財達人秀頻道的 uploads 播放清單取最新影片，不需 YouTube Data API
金鑰（只用 yt-dlp 讀取公開播放清單中繼資料，不下載媒體）。

判定規則（通用，不寫死片名、日期或影片 ID）：
- 目標日以台股開市日為準（bin/twse_holidays.json，證交所公告核對）：
  今天是開市日 → 抓今天的節目；今天休市 → 抓前一個開市日的節目。
  接受窗口為 {目標日，前一個開市日}：節目晚間播出、上傳時間不定，
  嚴格「僅目標日」會把逾時上傳的集數永久漏掉；漏掉的集數隔天可補上。
- 片長門檻（預設 ≥300 秒）：短片剪輯（2026-12-19 當日短片僅 43–76 秒）
  不算當日節目；完整節目約 2900 秒、分段約 850 秒，門檻可明確區分。
  清單取前 20 筆（短片會佔據前幾名，取 5 筆到不了完整節目）。
- 候選影片先比目標日再比片長：目標日有候選就取其中片長最長者（完整節目
  最長，分段次之，短片最短），目標日無候選才退到前一個開市日；平手時取
  清單較前者（較新）。跨日直接比片長是錯的：12/17 完整版 2984 秒比
  12/18 完整版 2931 秒長，但目標日是 12/18，該取後者。
- 上傳日以 yt-dlp 回傳的 upload_date 為準，缺失時依序以頻道 RSS、
  單部 --dump-json 補齊；片長缺失時以單部 --dump-json 補齊。
  YouTube 的 upload_date 以太平洋時間計日，與台北有時差，兩天窗口
  同時吸收此誤差。
- 已在 data/processed.json 的影片跳過（成功跳過，非失敗）。防呆機制
  預設開啟；測試階段可以 --allow-reprocess 關掉（只供手動觸發使用，
  排程永遠開啟防呆）。
- 目標日或前一個開市日已有摘要（data/<YYYY-MM-DD>/digest.json 且有
  video_id）時，該日整日排除、不挑該日其他影片；兩日皆已產出就整天
  跳過（2026-12-26 run #32 教訓：休市日只排除已處理影片，會改挑
  同日短片覆寫摘要）。--allow-reprocess 與 --force-url 不受此限。
- 節目偵測條件（shows.yaml 的 detect，依 --channel-id 對應節目）：
  title_must_contain（標題須含該字串，例「全集」）、max_duration_s
  （片長上限，例 7200 秒，過濾數小時直播 VOD）、min_duration_s
  （片長下限，與 --min-duration 取較大者）。條件為空的節目行為不變。
  標題不符者整筆排除（不是只降優先順序：VOD 片長更長，若只降順序
  仍會以「同日最長」勝出）；上限內無符合者退到前一個開市日，兩日
  皆無則跳過當日。--force-url 手動指定模式不套用此過濾。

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
import os
import re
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
PLAYLIST_END = 20  # flat 清單取前 20 筆：短片會佔據前幾名，取 5 筆到不了完整節目
DEFAULT_MIN_DURATION = 300  # 片長門檻（秒）：短片 43–76 秒，完整節目約 2900 秒、分段約 850 秒

TAIPEI = ZoneInfo("Asia/Taipei")


def log(msg):
    print(f"[detect] {msg}", flush=True)


def load_holidays():
    """讀取台股休市日表（bin/twse_holidays.json，證交所公告核對）。

    回傳 {date: True}（僅週一至週五休市日；週末本來就不交易）。
    檔案缺失或損毀時回傳空表（退回純週末規則）並記錄警告。
    """
    path = Path(__file__).resolve().parent / "twse_holidays.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        out = set()
        for dates in data.get("holidays", {}).values():
            out.update(dates)
        return out
    except (OSError, json.JSONDecodeError) as e:
        log(f"警告：讀不到休市日表 {path}（{e}），退回純週末規則")
        return set()


def is_trading_day(d, holidays):
    """台股開市日：週一至週五且不在休市日表內。"""
    return d.weekday() < 5 and d.isoformat() not in holidays


def prev_trading_day(d, holidays):
    """往前找最近的開市日（不含 d 本身）。"""
    d = d - timedelta(days=1)
    while not is_trading_day(d, holidays):
        d = d - timedelta(days=1)
    return d


def target_dates(today, holidays):
    """接受的上傳日集合（YYYYMMDD）：{目標日，前一個開市日}。

    今天是開市日 → 目標日為今天；今天休市 → 目標日為前一個開市日。
    含前一個開市日是為了吸收逾時上傳（集數晚到隔天可補上）。
    回傳 (accepted, target, prev)。
    """
    target = today if is_trading_day(today, holidays) else prev_trading_day(today, holidays)
    prev = prev_trading_day(target, holidays)
    return {target.strftime("%Y%m%d"), prev.strftime("%Y%m%d")}, target, prev


def _ytdlp():
    # sys.executable 是 venv/bin/python；不可 .resolve()：venv 的 python
    # 是指向系統 python 的 symlink，resolve 後 parent 變成 /usr/bin，
    # 找不到 venv/bin/yt-dlp，fallback 的裸 'yt-dlp' 也不在 PATH 上。
    # 2026-12-19 首次手動執行即因此在偵測步驟失敗（FileNotFoundError）。
    here = Path(sys.executable).parent / "yt-dlp"
    if here.exists():
        return str(here)
    return "yt-dlp"


def _impersonate_args():
    """--impersonate chrome（curl_cffi 已裝時才回傳，否則回 []，行為不變）。

    與 pipeline_lib.ytdlp_impersonate_args 相同邏輯；本檔為獨立程式不 import
    pipeline_lib，故自帶一份。2026-12-19 GitHub runner 下載被 YouTube 403 擋
    而補（TLS 指紋偽裝成 Chrome）＋ PO Token 供應器＋ Deno。
    """
    try:
        import importlib.util
        if importlib.util.find_spec("curl_cffi") is not None:
            return ["--impersonate", "chrome"]
    except Exception:
        pass
    return []


def _run(argv, timeout=180):
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)


def _retryable(text):
    return any(m in text for m in ("403", "429", "Forbidden", "Too Many Requests"))


def fetch_playlist(playlist_id):
    """取 uploads 清單前 PLAYLIST_END 筆（flat 模式，只讀中繼資料）。"""
    url = f"https://www.youtube.com/playlist?list={playlist_id}"
    last_err = ""
    for n in range(1, 4):
        r = _run([_ytdlp(), "--force-ipv4"] + _impersonate_args()
                 + ["--flat-playlist",
                    "--dump-single-json", "--playlist-end", str(PLAYLIST_END), url])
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
    """從頻道公開 RSS 讀取最近影片的上傳日與標題（免金鑰、免 yt-dlp）。

    回傳 ({video_id: "YYYYMMDD"}, {video_id: title})；失敗回傳 ({}, {})。
    published 為 UTC 時間，與台北日差至多 1 天，兩天窗口可吸收此誤差。
    2026-12-19 run #2 教訓：runner 上 flat 清單條目缺 upload_date 且
    單部 --dump-json 也取不到，導致當日新片被誤判跳過；RSS 是不經
    yt-dlp 的獨立來源，優先於單部查詢。
    2026-12-24 fortune 乾跑教訓：flat 清單標題有時是 YouTube 自動翻譯
    的英文版（不含「全集」），RSS 標題為原始中文；標題比對須以 RSS
    標題、再以單部中繼資料標題為備援，否則真全集會被誤排除。
    """
    url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=30) as r:
            root = ET.fromstring(r.read())
    except Exception as e:  # noqa: BLE001 - RSS 只是備援來源，失敗就換來源
        log(f"RSS 讀取失敗：{e}（改用其他來源）")
        return {}, {}
    ns = {"a": "http://www.w3.org/2005/Atom",
          "yt": "http://www.youtube.com/xml/schemas/2015"}
    dates, titles = {}, {}
    for e in root.findall("a:entry", ns):
        vid = (e.findtext("yt:videoId", "", ns) or "").strip()
        pub = (e.findtext("a:published", "", ns) or "").strip()
        if vid and len(pub) >= 10:
            dates[vid] = pub[:10].replace("-", "")
        if vid:
            titles[vid] = (e.findtext("a:title", "", ns) or "").strip()
    return dates, titles


def fetch_video_meta(video_id):
    """單部影片取中繼資料（不下載）：回傳解析後的 dict，失敗回傳 None。

    用途：flat 條目缺 upload_date 或 duration 時補齊。注意：watch 頁
    的擷取比播放清單更容易被 YouTube 阻擋，失敗是預期內的，呼叫端
    須有其他來源（RSS）或接受缺失。
    """
    url = f"https://www.youtube.com/watch?v={video_id}"
    r = _run([_ytdlp(), "--force-ipv4"] + _impersonate_args()
             + ["--dump-json", "--no-playlist", url])
    if r.returncode != 0:
        return None
    try:
        return json.loads(r.stdout)
    except json.JSONDecodeError:
        return None


def fetch_upload_date(video_id):
    """flat 條目缺 upload_date 時，單部影片取中繼資料補齊（不下載）。"""
    meta = fetch_video_meta(video_id)
    return meta.get("upload_date") if meta else None


def load_processed(path):
    p = Path(path)
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    return data.get("videos", {}) if isinstance(data, dict) else {}


def target_digest_video(data_dir, target):
    """目標日已有摘要時回傳其 video_id，否則回傳 None。

    2026-12-26 教訓（run #32）：休市日目標日摘要已產出時，偵測只排除
    已處理影片、改挑同日另一支（兆華艾綸說短片）並覆寫摘要。已有摘要的
    日期整日排除，不挑該日其他影片（見 select_candidate 的 produced_dates）。
    data_dir 由 --processed-file 的父目錄推導（data/ 或 data/fortune/）。
    檔案不存在或損毀（無 video_id）視為未產出，不阻擋偵測。
    """
    try:
        d = json.loads((Path(data_dir) / target.strftime("%Y-%m-%d")
                        / "digest.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    vid = d.get("video_id") if isinstance(d, dict) else None
    return vid or None


def _unquote(v):
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        return v[1:-1]
    return v


def _parse_shows_yaml(path):
    """極簡 shows.yaml 解析（stdlib only，不依賴 PyYAML）。

    只讀 shows 清單中每節目的 key／channel_id／detect 三層
    （title_must_contain／max_duration_s／min_duration_s）。
    格式不符或檔案缺失時回傳 {}（不拋錯，呼叫端退回無條件行為）。
    """
    shows, cur, in_detect = {}, None, False
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return shows
    for raw in lines:
        line = raw.rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        s = line.strip()
        m = re.match(r"-\s+key:\s*(\S+)\s*$", s)
        if m and indent <= 2:
            cur = _unquote(m.group(1))
            shows[cur] = {"channel_id": "", "detect": {}}
            in_detect = False
            continue
        if cur is None:
            continue
        if indent <= 4:
            in_detect = False
            if s.startswith("detect:"):
                if s != "detect: {}":
                    in_detect = True
                continue
            m = re.match(r"channel_id:\s*(.+)$", s)
            if m:
                shows[cur]["channel_id"] = _unquote(m.group(1))
            continue
        if in_detect:
            m = re.match(r"title_must_contain:\s*(.+)$", s)
            if m:
                shows[cur]["detect"]["title_must_contain"] = _unquote(m.group(1))
                continue
            m = re.match(r"(max_duration_s|min_duration_s):\s*(\d+)", s)
            if m:
                shows[cur]["detect"][m.group(1)] = int(m.group(2))
    return shows


def find_shows_yaml(explicit=""):
    """找 shows.yaml：--shows-yaml＞SHOWS_YAML 環境變數＞bin/../shows.yaml
    ＞cwd/shows.yaml＞cwd/github-a-stage/shows.yaml。找不到回 None。"""
    cands = []
    if explicit:
        cands.append(Path(explicit))
    if os.environ.get("SHOWS_YAML"):
        cands.append(Path(os.environ["SHOWS_YAML"]))
    here = Path(__file__).resolve().parent
    cands += [here.parent / "shows.yaml", Path.cwd() / "shows.yaml",
              Path.cwd() / "github-a-stage" / "shows.yaml"]
    for p in cands:
        if p.is_file():
            return p
    return None


def load_show_detect(channel_id, shows_yaml=""):
    """依 channel_id 從 shows.yaml 讀偵測條件；找不到檔案／節目／條件
    時回 {}（行為不變）。回傳例：{"title_must_contain": "全集",
    "max_duration_s": 7200}。"""
    path = find_shows_yaml(shows_yaml)
    if path is None:
        log("未找到 shows.yaml，偵測條件為空（行為不變）")
        return {}
    shows = _parse_shows_yaml(path)
    for key, show in shows.items():
        if show.get("channel_id") == channel_id:
            detect = show.get("detect") or {}
            if detect:
                log(f"節目 {key} 偵測條件（{path}）：{detect}")
            return detect
    return {}


def select_candidate(entries, accepted, target, prev, processed,
                     min_duration, detect, fetch_meta, rss_dates,
                     rss_titles=None, produced_dates=None):
    """候選影片選擇（純邏輯，可單元測試；不做網路呼叫以外的事）。

    entries：flat 清單條目；fetch_meta：vid -> dict|None（單部中繼資料，
    呼叫端可帶快取）；rss_dates：{vid: YYYYMMDD}；rss_titles：
    {vid: title}（RSS 原始標題）。
    detect：{"title_must_contain": str, "max_duration_s": int}（可空）。
    produced_dates：已有摘要的日期集合（YYYYMMDD 字串），該日整日排除，
    不挑該日其他影片（2026-12-26 run #32 教訓）。
    回傳 (result, logs)：result 與 main 輸出的 JSON 同格式。

    選片順序：先比目標日再比片長（見 main 註解）；detect 條件為硬性
    過濾——標題不含 title_must_contain 者整筆排除（VOD 片長更長，
    只降順序仍會以同日最長勝出），片長超過 max_duration_s 者排除；
    兩日皆無符合者跳過當日，不退回不符條件的影片。
    標題來源順序（2026-12-24 fortune 乾跑教訓）：flat 清單標題有時
    是 YouTube 自動翻譯的英文版（不含「全集」），故比對先用 flat
    標題，不符再看 RSS 原始標題，最後以單部中繼資料標題為準；
    三者皆不含才排除。
    """
    logs = []
    title_must = (detect or {}).get("title_must_contain") or ""
    max_dur = (detect or {}).get("max_duration_s")
    meta_cache = {}

    def _meta(vid):
        if vid not in meta_cache:
            meta_cache[vid] = fetch_meta(vid)
        return meta_cache[vid]

    by_date = {}  # upload_date -> best candidate dict
    best_dur = {}  # upload_date -> best duration
    saw_in_window = False
    saw_processed = False
    saw_title_mismatch = False
    saw_over_max = False
    saw_produced_date = False
    produced_dates = produced_dates or set()
    for e in entries:
        vid = e.get("id", "")
        if not vid:
            continue
        meta = _meta(vid) if not (e.get("upload_date") or rss_dates.get(vid)) else None
        up = (e.get("upload_date") or rss_dates.get(vid)
              or (meta or {}).get("upload_date") or "")
        if up not in accepted:
            continue
        saw_in_window = True
        if up in produced_dates:
            saw_produced_date = True
            logs.append(f"影片 {vid}（上傳日 {up}）該日摘要已產出，整日跳過")
            continue
        title = e.get("title") or ""
        if title_must and title_must not in title:
            title = (rss_titles or {}).get(vid) or title
        if title_must and title_must not in title:
            meta = meta if meta is not None else _meta(vid)
            title = (meta or {}).get("title") or title
        if title_must and title_must not in title:
            saw_title_mismatch = True
            logs.append(f"影片 {vid}（上傳日 {up}）標題不含「{title_must}」，跳過")
            continue
        dur = e.get("duration")
        if dur is None:
            meta = meta if meta is not None else _meta(vid)
            dur = (meta or {}).get("duration")
        if dur is None or dur < min_duration:
            logs.append(f"影片 {vid}（上傳日 {up}，片長 {dur} 秒）低於門檻，跳過")
            continue
        if max_dur is not None and dur > max_dur:
            saw_over_max = True
            logs.append(f"影片 {vid}（上傳日 {up}，片長 {dur} 秒）"
                        f"超過上限 {max_dur} 秒（疑似直播 VOD），跳過")
            continue
        if vid in processed:
            saw_processed = True
            logs.append(f"影片 {vid}（上傳日 {up}，片長 {dur} 秒）已處理過，跳過")
            continue
        if dur > best_dur.get(up, -1):
            best_dur[up] = dur
            by_date[up] = {"status": "new", "video_id": vid,
                           "url": f"https://www.youtube.com/watch?v={vid}",
                           "title": title, "upload_date": up,
                           "reason": f"上傳日 {up} 在接受窗口內、片長 {dur} 秒且未處理過"}
    result = {"status": "skip", "video_id": "", "url": "", "title": "",
              "upload_date": "", "reason": ""}
    for d in (target.strftime("%Y%m%d"), prev.strftime("%Y%m%d")):
        if d in by_date:
            result = by_date[d]
            break
    else:
        if saw_produced_date:
            result["reason"] = "接受窗口內的目標日摘要已產出，跳過"
        elif saw_processed:
            result["reason"] = "接受窗口內的影片皆已處理過，跳過"
        elif saw_title_mismatch or saw_over_max:
            bits = []
            if saw_title_mismatch:
                bits.append(f"標題須含「{title_must}」")
            if saw_over_max:
                bits.append(f"片長上限 {max_dur} 秒")
            result["reason"] = ("接受窗口內無符合偵測條件（" + "／".join(bits)
                                + "）的未處理影片，跳過")
        elif saw_in_window:
            result["reason"] = "接受窗口內無符合片長門檻的未處理影片，跳過"
        else:
            result["reason"] = "清單為空或無可用條目，跳過"
    if not result["reason"]:
        result["reason"] = "無符合條件的新片，跳過"
    return result, logs


def main():
    ap = argparse.ArgumentParser(description="偵測理財達人秀最新一集（未處理者）")
    ap.add_argument("--channel-id", default=CHANNEL_ID)
    ap.add_argument("--processed-file", default="data/processed.json",
                    help="已處理影片紀錄（data/processed.json）")
    ap.add_argument("--min-duration", type=int, default=DEFAULT_MIN_DURATION,
                    help="片長門檻（秒），低於此值視為短片剪輯而非當日節目（預設 300）")
    ap.add_argument("--allow-reprocess", action="store_true",
                    help="關閉防呆：忽略已處理紀錄，允許重複產製同一集數。只供測試階段手動觸發使用，排程永遠開啟防呆")
    ap.add_argument("--force-url", default="",
                    help="手動指定影片網址（workflow_dispatch 測試用），跳過偵測")
    ap.add_argument("--shows-yaml", default="",
                    help="shows.yaml 路徑（預設自動尋找：bin/../shows.yaml、cwd/shows.yaml 等）")
    ap.add_argument("--out", required=True, help="偵測結果 JSON 輸出路徑")
    args = ap.parse_args()

    today = datetime.now(TAIPEI).date()
    holidays = load_holidays()
    accepted, target, prev = target_dates(today, holidays)
    log(f"今天 {today}（{'開市日' if is_trading_day(today, holidays) else '休市日'}）"
        f"，目標日 {target}，接受窗口 {sorted(accepted)}，片長門檻 {args.min_duration} 秒")
    if args.allow_reprocess:
        log("防呆已關閉（測試模式）：忽略已處理紀錄")
        processed = {}
    else:
        processed = load_processed(args.processed_file)

    if args.force_url:
        from urllib.parse import urlparse, parse_qs
        q = parse_qs(urlparse(args.force_url).query)
        vid = (q.get("v") or [""])[0] or args.force_url.rstrip("/").split("/")[-1]
        # 手動指定模式也要補中繼資料：否則 upload_date / title 為空，
        # workflow 算出的 program-date 會變 "--"，build_digest.py 的
        # argparse 會把 "--" 當選項結束符而報錯（run #27 教訓）。
        # 先取線上中繼資料，失敗則讀 checkpoint 種子的 yt-dlp-dump.json；
        # 兩邊都拿不到就直接失敗，不要等管線跑完 25 分鐘才在摘要步驟死掉。
        title, upload_date = "", ""
        meta = fetch_video_meta(vid)
        if meta:
            title = meta.get("title") or ""
            upload_date = meta.get("upload_date") or ""
        if not upload_date:
            seed_dump = Path(f"/home/ghrunner/checkpoints-seed/{vid}/yt-dlp-dump.json")
            try:
                seed = json.loads(seed_dump.read_text(encoding="utf-8"))
                title = title or seed.get("title") or ""
                upload_date = seed.get("upload_date") or ""
                if upload_date:
                    log(f"upload_date 取自 checkpoint 種子：{upload_date}")
            except (OSError, json.JSONDecodeError):
                pass
        if not upload_date:
            print("::error::手動指定模式取不到 upload_date，"
                  "無法算出 program-date（線上中繼資料與 checkpoint 種子皆失敗）",
                  file=sys.stderr)
            sys.exit(1)
        result = {"status": "new", "video_id": vid, "url": args.force_url,
                  "title": title, "upload_date": upload_date,
                  "reason": "手動指定（workflow_dispatch），跳過偵測與已處理檢查"}
        Path(args.out).write_text(json.dumps(result, ensure_ascii=False, indent=2),
                                  encoding="utf-8")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return

    playlist_id = "UU" + args.channel_id[2:] if args.channel_id.startswith("UC") else args.channel_id
    url = f"https://www.youtube.com/playlist?list={playlist_id}"

    # 已有摘要的日期整日排除（2026-12-26 run #32 教訓：休市日目標日
    # 摘要已產出時，只排除已處理影片會改挑同日短片覆寫摘要）。
    # 放 playlist 讀取之前：已產出的日子不需碰網路，直接跳過。
    # --allow-reprocess（手動重跑）不受此限；--force-url 已在上方提早回傳。
    produced_dates = set()
    if not args.allow_reprocess:
        data_dir = Path(args.processed_file).parent
        for d in (target, prev):
            if target_digest_video(data_dir, d):
                produced_dates.add(d.strftime("%Y%m%d"))
                log(f"{d} 摘要已產出，整日排除")
    if produced_dates == {target.strftime("%Y%m%d"),
                           prev.strftime("%Y%m%d")}:
        result = {"status": "skip", "video_id": "", "url": "", "title": "",
                  "upload_date": target.strftime("%Y%m%d"),
                  "reason": f"目標日 {target} 與前一開市日 {prev} 摘要皆已產出，跳過"}
        Path(args.out).write_text(json.dumps(result, ensure_ascii=False, indent=2),
                                  encoding="utf-8")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return

    log(f"讀取 uploads 清單：{url}")
    data = fetch_playlist(playlist_id)
    entries = data.get("entries") or []
    log(f"清單取回 {len(entries)} 筆")
    rss_dates, rss_titles = fetch_rss_dates(args.channel_id)
    if rss_dates:
        log(f"RSS 取回 {len(rss_dates)} 筆上傳日")

    # 節目偵測條件（shows.yaml 的 detect，依 --channel-id 對應節目）：
    # 無條件的節目（例理財達人秀 detect: {}）回 {}，行為不變。
    detect = load_show_detect(args.channel_id, args.shows_yaml)
    min_duration = args.min_duration
    if detect.get("min_duration_s"):
        min_duration = max(min_duration, int(detect["min_duration_s"]))
        log(f"片長下限改為 {min_duration} 秒（shows.yaml detect）")

    # 候選影片：上傳日在接受窗口內、符合偵測條件（標題／片長上限）、
    # 片長達門檻、未處理過（防呆開啟時）。
    # 選片順序：先比目標日（今天是開市日就是今天，休市日就是前一個開市日），
    # 目標日無候選才退到前一個開市日（逾時上傳的補上）；同一日內取片長最長者
    # （完整節目最長，分段次之，短片最短）；平手取清單較前者（較新）。
    # 教訓：2026-12-19 實測，跨日直接比片長會選到 12/17 的 2984 秒完整版，
    # 而非目標日 12/18 的 2931 秒完整版——長短差 53 秒不能凌駕目標日。
    # 偵測條件為硬性過濾（見 select_candidate）：標題不含指定字串或片長
    # 超過上限者整筆排除，兩日皆無符合者跳過當日，不退回不符條件的影片。
    meta_cache = {}

    def _meta(vid):
        if vid not in meta_cache:
            meta_cache[vid] = fetch_video_meta(vid)
        return meta_cache[vid]

    result, sel_logs = select_candidate(
        entries, accepted, target, prev, processed, min_duration, detect,
        _meta, rss_dates, rss_titles, produced_dates)
    for line in sel_logs:
        log(line)

    Path(args.out).write_text(json.dumps(result, ensure_ascii=False, indent=2),
                              encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
