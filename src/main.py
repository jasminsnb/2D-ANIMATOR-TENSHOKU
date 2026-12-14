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
from extractor import MODEL, PROMPT_VERSION, QuotaExceeded, batches, closure_notice, extract_batch  # noqa: E402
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

    # 第一輪：整理每間公司的抓取結果，找出內容有變的公司
    recs, todo = [], []
    for s in studios:
        prev = old.get(s["name"], {})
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
        combined = hashlib.sha256((PROMPT_VERSION + "".join(sorted(p.fingerprint for p in ok_pages))).encode()).hexdigest()
        rec = {**s, "jobs": prev.get("jobs", []), "checked_at": now,
               "extracted_at": prev.get("extracted_at", ""), "error": "",
               "fingerprint": prev.get("fingerprint", "")}
        if not ok_pages and s["sources"]:
            rec["error"] = "所有網址都抓不到，沿用上次資料"
        elif ok_pages and combined != rec["fingerprint"]:
            todo.append((rec, ok_pages, failed, combined))
            rec["error"] = "內容有變，還沒交給 Gemini" if api_key else "沒有 GEMINI_API_KEY，沒更新內容"
        recs.append(rec)

    # 第二輪：把有變的公司打包交給 Gemini
    print(f"內容有變的公司：{len(todo)} 間", flush=True)
    if api_key and todo:
        lookup = {rec["name"]: (rec, ok, failed, comb) for rec, ok, failed, comb in todo}
        for batch in batches([(rec["name"], ok) for rec, ok, _, _ in todo]):
            if time.monotonic() > budget_end:
                for name, _ in batch:
                    lookup[name][0]["error"] = "這次時間用完，下次執行再處理"
                continue
            names = "、".join(n for n, _ in batch)
            try:
                t1 = time.monotonic()
                result = extract_batch(batch, api_key)
                print(f"  {len(batch)} 間（{time.monotonic() - t1:.0f} 秒）：{names}", flush=True)
            except QuotaExceeded:
                print("  Gemini 今天的額度用完，剩下的下次處理", flush=True)
                for rec, _, _, _ in todo:
                    if rec["error"] == "內容有變，還沒交給 Gemini":
                        rec["error"] = "Gemini 今天的額度用完，下次執行再處理"
                break
            except Exception as e:  # noqa: BLE001
                print(f"  失敗 {type(e).__name__}：{e}；{names}", file=sys.stderr, flush=True)
                for name, _ in batch:
                    lookup[name][0]["error"] = f"Gemini 失敗：{type(e).__name__}"
                continue
            for name, _ in batch:
                rec, _, failed, comb = lookup[name]
                if name not in result:
                    rec["error"] = "Gemini 漏掉這間，下次再試"
                    continue
                # 這次抓失敗的網址，沿用上次從那裡抽到的職缺
                jobs = result[name] + [j for j in rec["jobs"] if j["source_url"] in failed]
                rec.update(jobs=jobs, extracted_at=now, fingerprint=comb, error="")

    out = []
    for rec in recs:
        prev_jobs = old.get(rec["name"], {}).get("jobs", [])
        kinds = {src["url"]: src["kind"] for src in rec["sources"]}
        first_seen = {j["key"]: j.get("first_seen", now) for j in prev_jobs if "key" in j}
        for j in rec["jobs"]:
            page = pages.get(j["source_url"])
            notice = closure_notice(j, page.text) if page and page.ok else ""
            if notice and j["status"] != "✕":
                j["status"] = "✕"
                j["note"] = f"頁面公告：{notice[:40]}"
            j["key"] = job_key(rec["name"], j)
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
