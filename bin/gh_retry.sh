#!/bin/sh
# gh_retry.sh — 執行一次命令；失敗時等待 60 秒再重試一次，仍失敗即以失敗結束。
# 用途：呼應 S18 的 YouTube 擷取不穩定（第一次下載 5 次失敗、隔 60 秒重試
# 成功）；管線內部已有 yt-dlp／Gemini 各自的重試，此處是整輪執行層級的
# 最後一道重試。不靜默成功：兩次皆失敗時結束碼為失敗，workflow 會標示
# 失敗並開 issue 告警。
# 用法：bin/gh_retry.sh venv/bin/python bin/run_analysis.py --url ... --outdir ...
set -u

echo "[gh_retry] 第 1 次嘗試：$*"
"$@"
rc=$?
if [ "$rc" -eq 0 ]; then
  echo "[gh_retry] 第 1 次嘗試成功"
  exit 0
fi
echo "[gh_retry] 第 1 次嘗試失敗（rc=$rc），等待 60s 後重試一次…"
sleep 60
echo "[gh_retry] 第 2 次嘗試：$*"
"$@"
rc=$?
if [ "$rc" -eq 0 ]; then
  echo "[gh_retry] 第 2 次嘗試成功"
  exit 0
fi
echo "[gh_retry] 第 2 次嘗試亦失敗（rc=$rc），結束"
exit "$rc"
