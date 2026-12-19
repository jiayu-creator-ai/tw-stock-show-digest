#!/usr/bin/env python3
"""S12-1：把外部 CA bundle 以冪等方式併入一個 PEM 憑證檔（預設為 venv
certifi 的 cacert.pem），使 yt-dlp 等經 certifi 驗證的工具信任 egress
代理 CA，同時保持完整 TLS 驗證（不關閉憑證驗證、不加
--no-check-certificates）。

背景：S11 首次執行 --segment-only 時，yt-dlp 因 venv certifi 不含
egress 代理 CA 而 CERTIFICATE_VERIFY_FAILED；當時以「整份 bundle
附加」修復（236 → 357 個區塊），但備份只留在 /tmp（隨重啟消失），
且 venv 重建後須重新併入。本模組把修復變成可重複的持久程序：
只附加「尚未存在」的憑證區塊（以正規化後內容去重），重複執行不
膨脹檔案；首次修改前先備份原檔到持久位置（預設備份目錄
evidence/venv-ca），備份已存在時不覆寫。

區塊切分與 S11 回歸測試（test_s11_egress_ca）同一口徑：以
"-----END CERTIFICATE-----" 切分、原樣比對，確保合併後該測試
仍以同樣方式驗證通過。

用法（CLI）：
  python3 bin/ca_merge.py --cacert <cacert.pem> --bundle <ca-bundle.pem>
      [--backup-path <cacert.pem.orig>] [--dry-run]
回傳 JSON：total_before／total_after（區塊數）、unique_before／
unique_after（去重後憑證數）、added（本次新增區塊數）、
missing_before（併入前 bundle 中缺失的憑證數）、backup（備份路徑
或 null）、backup_sha256、verified（併入後 bundle 憑證是否全數
在 cacert 內）。

本模組只處理 PEM 檔案，不寫死憑證張數、路徑或專案名稱。
"""
import argparse
import hashlib
import json
import sys
import time
from pathlib import Path

BEGIN = "-----BEGIN CERTIFICATE-----"
END = "-----END CERTIFICATE-----"


def split_blocks(text):
    """以 S11 回歸測試同一口徑切分 PEM 區塊：每塊為前一 END 標記
    （或檔首）起到本塊 END 標記為止的原樣文字（含分隔空白）。"""
    parts = text.split(END)[:-1]
    return [p + END for p in parts]


def norm(block):
    """去重用正規化：僅保留 BEGIN…END 區間內的 base64（去空白）。"""
    start = block.find(BEGIN)
    if start == -1:
        return block.strip()
    body = block[start + len(BEGIN):]
    end = body.find(END)
    if end != -1:
        body = body[:end]
    return "".join(body.split())


def count_unique(blocks):
    return len({norm(b) for b in blocks})


def merge_ca_bundle(cacert_path, bundle_path, backup_path=None,
                    dry_run=False):
    """把 bundle 中缺失的憑證區塊附加到 cacert。回傳摘要 dict。

    - backup_path：首次修改前把 cacert 原檔複製到此路徑；已存在
      時不覆寫（驗證其內容為目前 cacert 的子集，否則報錯）。
    - dry_run：只計算、不寫入。
    - 冪等：第二次執行 added == 0、檔案雜湊不變。
    """
    cacert_path = Path(cacert_path)
    bundle_path = Path(bundle_path)
    if not cacert_path.is_file():
        raise FileNotFoundError(f"cacert 不存在：{cacert_path}")
    if not bundle_path.is_file():
        raise FileNotFoundError(f"CA bundle 不存在：{bundle_path}")

    cacert_text = cacert_path.read_text(encoding="utf-8")
    bundle_text = bundle_path.read_text(encoding="utf-8")
    cacert_blocks = split_blocks(cacert_text)
    bundle_blocks = split_blocks(bundle_text)
    if not bundle_blocks:
        raise ValueError(f"CA bundle 內無憑證區塊：{bundle_path}")
    present_norm = {norm(b) for b in cacert_blocks}
    missing = [b for b in bundle_blocks if norm(b) not in present_norm]
    # 同一 bundle 內重複區塊只附加一次。
    seen = set()
    missing_unique = []
    for b in missing:
        n = norm(b)
        if n not in seen:
            seen.add(n)
            missing_unique.append(b)

    total_before = len(cacert_blocks)
    unique_before = len(present_norm)
    backup_sha256 = None
    if backup_path is not None:
        backup_path = Path(backup_path)
        if backup_path.is_file():
            bak_blocks = split_blocks(
                backup_path.read_text(encoding="utf-8"))
            bak_norm = {norm(b) for b in bak_blocks}
            if not bak_norm <= present_norm:
                raise ValueError(
                    f"既有備份 {backup_path} 含目前 cacert 沒有的憑證，"
                    "不覆寫、不合併（請人工確認備份來源）")
            backup_sha256 = hashlib.sha256(
                backup_path.read_bytes()).hexdigest()
        elif not dry_run:
            backup_path.parent.mkdir(parents=True, exist_ok=True)
            backup_path.write_bytes(cacert_path.read_bytes())
            backup_sha256 = hashlib.sha256(
                backup_path.read_bytes()).hexdigest()

    added = 0
    if missing_unique and not dry_run:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())
        header = (
            f"\n# S12-1 merge ({stamp}): appended {len(missing_unique)} "
            f"certificate block(s) from {bundle_path} "
            "(egress proxy CA bundle); deduped by normalized content; "
            "original backed up before first merge.\n")
        with cacert_path.open("a", encoding="utf-8") as f:
            f.write(header)
            for b in missing_unique:
                f.write(b if b.endswith("\n") else b + "\n")
        added = len(missing_unique)

    after_text = cacert_path.read_text(encoding="utf-8")
    after_blocks = split_blocks(after_text)
    after_norm = {norm(b) for b in after_blocks}
    bundle_norm = {norm(b) for b in bundle_blocks}
    verified = bundle_norm <= after_norm
    return {
        "cacert": str(cacert_path),
        "bundle": str(bundle_path),
        "backup": str(backup_path) if backup_path is not None else None,
        "backup_sha256": backup_sha256,
        "total_before": total_before,
        "total_after": len(after_blocks),
        "unique_before": unique_before,
        "unique_after": len(after_norm),
        "missing_before": len(missing_unique),
        "added": added,
        "dry_run": dry_run,
        "verified": verified,
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description="冪等合併外部 CA bundle 到 PEM 憑證檔")
    ap.add_argument("--cacert", required=True, help="目標 PEM 憑證檔（如 venv certifi cacert.pem）")
    ap.add_argument("--bundle", required=True, help="要併入的 CA bundle（如 /run/hatch/egress-tls/ca-bundle.pem）")
    ap.add_argument("--backup-path", default=None,
                    help="首次修改前備份原檔的路徑（已存在時不覆寫）")
    ap.add_argument("--dry-run", action="store_true",
                    help="只計算、不寫入")
    args = ap.parse_args(argv)
    try:
        summary = merge_ca_bundle(args.cacert, args.bundle,
                                  backup_path=args.backup_path,
                                  dry_run=args.dry_run)
    except (FileNotFoundError, ValueError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if not summary["verified"] and not args.dry_run:
        print("ERROR: 併入後 bundle 憑證未全數在 cacert 內", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
