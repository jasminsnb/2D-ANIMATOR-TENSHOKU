"""在妳的筆電上跑：抓 relay/urls.txt 裡的招募頁，存進 relay/，推上 GitHub。

這些網站擋海外或資料中心的連線，GitHub Actions 讀不到；筆電在日本、用家裡的網路，等於自己開網頁看。
只用 Python 標準函式庫。尊重 robots.txt，每頁間隔幾秒，只抓清單上的頁。
用法：python tools/relay_fetch.py（在 repo 資料夾裡）
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser

ROOT = Path(__file__).resolve().parent.parent
RELAY = ROOT / "relay"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
JST = timezone(timedelta(hours=9))


def get(url: str, timeout: int = 30) -> tuple[int, bytes, str]:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "ja"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read(), r.headers.get("content-type", "")
    except urllib.error.HTTPError as e:
        return e.code, b"", ""


def robots_ok(url: str) -> bool:
    u = urlparse(url)
    try:
        code, body, ctype = get(f"{u.scheme}://{u.netloc}/robots.txt", 15)
    except Exception:  # noqa: BLE001  讀不到 robots.txt（伺服器或網路問題）就先不抓
        return False
    if code in (401, 403) or code == 429 or code >= 500:
        return False
    if code != 200 or "html" in ctype:
        return True  # 沒有 robots.txt
    rp = RobotFileParser()
    rp.parse(body.decode("utf-8", "replace").splitlines())
    return rp.can_fetch("*", url)


def main() -> None:
    urls = [ln.strip() for ln in (RELAY / "urls.txt").read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.startswith("#")]
    idx_path = RELAY / "index.json"
    idx = json.loads(idx_path.read_text(encoding="utf-8")) if idx_path.exists() else {}
    (RELAY / "pages").mkdir(parents=True, exist_ok=True)
    now = datetime.now(JST).strftime("%Y-%m-%d %H:%M")
    for url in urls:
        name = hashlib.sha1(url.encode()).hexdigest()[:16] + ".html"
        try:
            if not robots_ok(url):
                idx.setdefault(url, {}).update(status="robots.txt 不允許或讀不到", tried_at=now)
                continue
            time.sleep(2)
            code, body, ctype = get(url)
        except Exception as e:  # noqa: BLE001
            idx.setdefault(url, {}).update(status=type(e).__name__, tried_at=now)
            print(f"{url}：{type(e).__name__}")
            continue
        if code != 200 or not body:
            idx.setdefault(url, {}).update(status=str(code), tried_at=now)
            print(f"{url}：HTTP {code}")
            continue
        charset = "utf-8"
        if "charset=" in ctype:
            charset = ctype.split("charset=")[-1].split(";")[0].strip()
        html = body.decode(charset, "replace")
        (RELAY / "pages" / name).write_text(html, encoding="utf-8")
        idx[url] = {"file": f"pages/{name}", "fetched_at": now, "tried_at": now, "status": "200"}
        print(f"{url}：OK {len(body)} bytes")
        time.sleep(3)
    idx_path.write_text(json.dumps(idx, ensure_ascii=False, indent=1), encoding="utf-8")

    def git(*a: str) -> int:
        return subprocess.call(["git", "-C", str(ROOT), *a])
    git("add", "relay")
    if subprocess.call(["git", "-C", str(ROOT), "diff", "--cached", "--quiet"]) == 0:
        print("沒有變化，不用推")
        return
    git("commit", "-q", "-m", f"筆電代抓招募頁 {now}")
    for i in range(3):
        if git("pull", "-q", "--rebase", "origin", "main") == 0 and git("push", "-q", "origin", "HEAD:main") == 0:
            print("已推上 GitHub")
            return
        time.sleep(10 * (i + 1))
    sys.exit("推不上 GitHub，下次再試")


if __name__ == "__main__":
    main()
