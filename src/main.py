"""讀 Google 試算表「公司名單」→ 抓招募頁 → 有變動才叫 Gemini → 寫出 docs/data/jobs.json。"""
from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import httpx

sys.path.insert(0, str(Path(__file__).parent))
from crawler import fetch_all  # noqa: E402
from extractor import MODEL, QuotaExceeded, extract  # noqa: E402
import time  # noqa: E402

JST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "docs" / "data"
SHEET_ID = os.environ.get("SHEET_ID", "1S4fiSDm9VyHY4gyo3lhj2FUkqlC1yQ3NJa-8YV5WETU")
SHEET_TAB = os.environ.get("SHEET_TAB", "公司名單")


def load_sheet() -> list[dict]:
    local = os.environ.get("SHEET_CSV")  # 測試用：直接讀本機 CSV
    if local:
        text = Path(local).read_text(encoding="utf-8")
    else:
        url = (f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/gviz/tq"
               f"?tqx=out:csv&sheet={quote(SHEET_TAB)}")
        r = httpx.get(url, follow_redirects=True, timeout=30)
        if r.status_code != 200 or r.text.lstrip().startswith("<"):
            sys.exit("讀不到試算表：請把試算表設成「知道連結的任何人都能檢視」。")
        text = r.text
    return [{k.strip(): (v or "").strip() for k, v in row.items()} for row in csv.DictReader(io.StringIO(text))]


def group(rows: list[dict]) -> list[dict]:
    studios: dict[str, dict] = {}
    for r in rows:
        name = r.get("公司名", "")
        if not name:
            continue
        s = studios.setdefault(name, {
            "name": name, "station": "", "lines": [], "work": "", "work_url": "", "sources": [],
        })
        s["station"] = s["station"] or r.get("車站", "")
        for line in r.get("路線", "").replace("・", "、").split("、"):
            if line and line not in s["lines"]:
                s["lines"].append(line)
        s["work"] = s["work"] or r.get("代表作", "")
        s["work_url"] = s["work_url"] or r.get("作品官網", "")
        url = r.get("網址", "")
        if url and url not in [x["url"] for x in s["sources"]]:
            s["sources"].append({
                "url": url, "kind": r.get("種類", "") or "官網", "target_hint": r.get("對象", ""),
                "browser": "瀏覽器" in r.get("備註", ""),
            })
    return list(studios.values())


def load_json(name: str, default):
    p = DATA / name
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default


def job_key(studio: str, job: dict) -> str:
    return hashlib.md5(f"{studio}|{job['role']}|{job['source_url']}|{job['target']}".encode()).hexdigest()[:12]


def main() -> None:
    api_key = os.environ.get("GEMINI_API_KEY", "")
    if not api_key:
        print("::warning::沒有讀到 GEMINI_API_KEY，這次只抓網頁、不更新職缺內容。"
              "請確認 repo 的 Settings → Secrets and variables → Actions → Repository secrets 有這個名字。")
    now = datetime.now(JST).strftime("%Y-%m-%d %H:%M")
    studios = group(load_sheet())
    state = load_json("state.json", {})
    old = {s["name"]: s for s in load_json("jobs.json", {"studios": []})["studios"]}

    urls = [src["url"] for s in studios for src in s["sources"]]
    force = {src["url"] for s in studios for src in s["sources"] if src["browser"]}
    t0 = time.monotonic()
    pages = asyncio.run(fetch_all(urls, force))
    print(f"抓完 {len(urls)} 個網址，用了 {time.monotonic() - t0:.0f} 秒；模型 {MODEL}", flush=True)
    budget_end = time.monotonic() + float(os.environ.get("EXTRACT_MINUTES", "25")) * 60
    stop_reason = ""

    out = []
    for s in studios:
        prev = old.get(s["name"], {})
        prev_jobs = prev.get("jobs", [])
        ok_pages, failed = [], []
        for src in s["sources"]:
            p = pages[src["url"]]
            st = state.setdefault(src["url"], {"fails": 0})
            src.update(status=p.status, method=p.method, ok=p.ok)
            if p.ok:
                ok_pages.append(p)
                st.update(fails=0, last_ok=now, status=p.status)
            else:
                failed.append(src["url"])
                st.update(fails=st.get("fails", 0) + 1, status=p.status)
            src["fails"] = st["fails"]

        combined = hashlib.sha256("".join(sorted(p.fingerprint for p in ok_pages)).encode()).hexdigest()
        rec = {**s, "jobs": prev_jobs, "checked_at": now,
               "extracted_at": prev.get("extracted_at", ""), "error": ""}
        changed = combined != prev.get("fingerprint")
        if ok_pages and changed and not stop_reason and time.monotonic() > budget_end:
            stop_reason = "這次時間用完"
        if ok_pages and changed:
            if not api_key:
                rec["error"] = "沒有 GEMINI_API_KEY，沒更新內容"
            elif stop_reason:
                rec["error"] = f"{stop_reason}，下次執行再處理"
            else:
                try:
                    t1 = time.monotonic()
                    jobs = extract(s["name"], ok_pages, api_key)
                    print(f"  {s['name']}：{len(jobs)} 筆（{time.monotonic() - t1:.0f} 秒）", flush=True)
                    # 這次抓失敗的網址，沿用上次從那裡抽到的職缺
                    jobs += [j for j in prev_jobs if j["source_url"] in failed]
                    rec.update(jobs=jobs, extracted_at=now, fingerprint=combined)
                except QuotaExceeded:
                    stop_reason = "Gemini 今天的免費額度用完"
                    rec["error"] = f"{stop_reason}，下次執行再處理"
                    print("  " + stop_reason, flush=True)
                except Exception as e:  # noqa: BLE001
                    rec["error"] = f"Gemini 失敗：{type(e).__name__}"
                    print(s["name"], rec["error"], e, file=sys.stderr)
        else:
            rec["fingerprint"] = prev.get("fingerprint", "")
        if not ok_pages and s["sources"]:
            rec["error"] = "所有網址都抓不到，沿用上次資料"

        kinds = {src["url"]: src["kind"] for src in s["sources"]}
        first_seen = {j["key"]: j.get("first_seen", now) for j in prev_jobs if "key" in j}
        for j in rec["jobs"]:
            j["key"] = job_key(s["name"], j)
            j["first_seen"] = first_seen.get(j["key"], now)
            j["source_kind"] = kinds.get(j["source_url"], "官網")
        out.append(rec)

    DATA.mkdir(parents=True, exist_ok=True)
    (DATA / "jobs.json").write_text(json.dumps({"updated": now, "studios": out},
                                               ensure_ascii=False, indent=1), encoding="utf-8")
    (DATA / "state.json").write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    n_jobs = sum(len(s["jobs"]) for s in out)
    print(f"{now}：{len(out)} 間公司、{len(urls)} 個網址、{n_jobs} 筆職缺")


if __name__ == "__main__":
    main()
