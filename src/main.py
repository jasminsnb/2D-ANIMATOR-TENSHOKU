"""讀 Google 試算表「公司名單」→ 抓招募頁 → 有變動才叫 Gemini → 寫出 docs/data/jobs.json。"""
from __future__ import annotations

import asyncio
import copy
import csv
import hashlib
import io
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlparse

import httpx

sys.path.insert(0, str(Path(__file__).parent))
from crawler import fetch_all  # noqa: E402
from crawler import Page  # noqa: E402
from extractor import INVALID, MODEL, PROMPT_VERSION, QuotaExceeded, batches, closure_notice, extract_batch, split  # noqa: E402
from rules import deadline_hash, exp_years, expired, model_deadline_passed, outside_tokyo, skip_reason, unique_keys  # noqa: E402
import discover  # noqa: E402
import re  # noqa: E402
import time  # noqa: E402

# 使用條款限制轉載的求人網站：不讀、不顯示，以官網為準（2026-12-16 她決定）
MANUAL_HOSTS = re.compile(r"(^|\.)doda\.jp$")
MANUAL_NOTE = "這個網站的條款限制轉載，不讀取"
# 只是抽取規則改版（頁面沒變）的公司，每次最多重抽幾間，其餘慢慢補
MIGRATE_MAX = int(os.environ.get("MIGRATE_MAX", "40"))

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
    rows = [{(k or "").strip(): (v or "").strip() for k, v in row.items()} for row in csv.DictReader(io.StringIO(text))]
    if not rows or not {"公司名", "網址"} <= set(rows[0]):
        sys.exit("試算表「公司名單」讀到的內容不對（沒有資料，或少了「公司名」「網址」欄）。這次不更新，網站保留上一版。")
    return rows


def sheet_fp(rows: list[dict]) -> str:
    """公司名單內容的指紋：每小時檢查用，名單有改才跑完整流程。"""
    return hashlib.sha256(json.dumps(sorted(json.dumps(r, sort_keys=True, ensure_ascii=False) for r in rows),
                                     ensure_ascii=False).encode()).hexdigest()


def group(rows: list[dict]) -> list[dict]:
    studios: dict[str, dict] = {}
    for r in rows:
        name = r.get("公司名", "")
        if not name:
            continue
        s = studios.setdefault(name, {
            "name": name, "station": "", "lines": [], "work": "", "work_url": "", "sources": [], "tier": "",
        })
        s["station"] = s["station"] or r.get("車站", "")
        for line in r.get("路線", "").replace("・", "、").split("、"):
            if line and line not in s["lines"]:
                s["lines"].append(line)
        s["work"] = s["work"] or r.get("代表作", "")
        s["tier"] = s["tier"] or r.get("元請/下請", "")  # 元請／下請（Gemini 補的會帶「（待確認）」）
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
    base = f"{studio}|{job['role']}|{job['source_url']}|{job['target']}"
    away = outside_tokyo(job.get("location", ""))
    if away:  # 東京以外的職缺另外算（東京的維持原本的識別碼，「新」標籤才不會全部重來）
        base += f"|{away}"
    return hashlib.md5(base.encode()).hexdigest()[:12]


def discover_subpages(studios: list[dict], disc_all: dict, pages: dict, sheet_urls: set, now: str) -> dict:
    """從招募頁找作画職的子頁（最多兩層），抓下來，並把有作画內容的子頁加進公司的來源。"""
    fetched: dict = {}
    today = datetime.now(JST).date()
    sheet_norm = {discover.norm_url(u) for u in sheet_urls}
    for depth in (1, 2):
        new: list[str] = []
        for s in studios:
            d = disc_all.setdefault(s["name"], {})
            if depth == 1:
                parents = [(src["url"], src["kind"]) for src in s["sources"]]
            else:
                parents = [(u, v["kind"]) for u, v in d.items() if v.get("depth") == 1]
            n_new = sum(1 for v in d.values() if v.get("found") == now)
            for parent, kind in parents:
                pg = pages.get(parent) or fetched.get(parent)
                if not pg or not pg.ok or not pg.html:
                    continue
                linked = set()
                for score, url, ctx in discover.candidates(pg.final_url or parent, pg.html, pg.full,
                                                               s["name"], depth, today.year):
                    if discover.norm_url(url) in sheet_norm:
                        continue
                    linked.add(url)
                    if url in d:
                        d[url]["miss"] = 0
                        continue
                    if discover.norm_url(url) in {discover.norm_url(x) for x in d}:
                        continue
                    if (discover.is_closed_ctx(ctx) or n_new >= discover.MAX_NEW_PER_STUDIO
                            or len(d) >= discover.MAX_DISCOVERED_PER_STUDIO or url in fetched or url in pages):
                        continue
                    d[url] = {"from": parent, "kind": discover.kind_for(url, kind), "depth": depth,
                              "found": now, "miss": 0, "why": ctx[:80]}
                    n_new += 1
                    new.append(url)
                # 來源頁這次抓得到、卻不再連到這個子頁：記一次，連續兩次就拿掉
                for u, v in list(d.items()):
                    if v["from"] == parent and u not in linked:
                        v["miss"] = v.get("miss", 0) + 1
                        if v["miss"] >= 2:
                            del d[u]
        if new:
            print(f"  自動找到 {len(new)} 個新子頁（第 {depth} 層）", flush=True)
            fetched.update(asyncio.run(fetch_all(new, set())))

    allp = {**pages, **fetched}
    for s in studios:
        d = disc_all.get(s["name"], {})
        for u, v in list(d.items()):
            pg = allp.get(u)
            if pg is None:
                continue
            v["fails"] = 0 if pg.ok else v.get("fails", 0) + 1
            if v["fails"] >= 3:
                del d[u]
                continue
            if pg.ok:
                v["art"] = bool(not discover.is_listing(u)
                                and (pg.pdf or pg.images or discover.ART.search(pg.full)))
            # 抓失敗時沿用上次的判斷，讓這個子頁的舊職缺照樣受到「連不上就保留」的保護
            if v.get("art"):
                s["sources"].append({"url": u, "kind": v["kind"], "target_hint": "", "browser": False,
                                     "discovered": True, "from": v["from"]})
            elif v.get("depth") == 2 and pg.ok:
                del d[u]  # 第二層又沒有作画內容的頁面沒用處
    return fetched


EVENT_DAYS = 120   # 變更紀錄保留天數
WATCH = {"monthly_min_man": "月收下限", "fixed_overtime_hours": "固定残業", "contract": "契約",
         "deadline": "截止日", "pay_type": "計酬"}   # 對象（target）是識別碼的一部分，改了會變成新增＋消失


def write_events(out: list[dict], old: dict, pages: dict, now: str) -> None:
    """跟上次比，記下新增／結束／重新開放／消失／條件變更，存進 events.json。"""
    path = DATA / "events.json"
    log = load_json("events.json", {"events": []})
    events = log["events"]
    cutoff = (datetime.now(JST) - timedelta(days=EVENT_DAYS)).strftime("%Y-%m-%d")
    events[:] = [e for e in events if e["at"] >= cutoff]
    first_run = not path.exists()

    def add(rec, j, kind, text):
        events.append({"at": now, "studio": rec["name"], "role": j["role"], "key": j["key"], "type": kind,
                       "text": text, "source_url": j["source_url"], "source_kind": j.get("source_kind", "官網")})

    for rec in out:
        prev = old.get(rec["name"])
        # 第一次跑、新公司：只當基準。剛用新版抽取規則重讀的頁也只當基準（否則規則改版會被當成公司改條件）
        if first_run or prev is None:
            continue
        mig = rec.get("_migrated", set())
        before = {j["key"]: j for j in prev.get("jobs", []) if "key" in j and j["source_url"] not in mig}
        after = {j["key"]: j for j in rec["jobs"] if j["source_url"] not in mig}
        for k, j in after.items():
            o = before.get(k)
            if o is None:
                if j["status"] != "✕":
                    add(rec, j, "新增", f"新出現（{j['target']}・{j['contract']}）")
                continue
            if o["status"] != "✕" and j["status"] == "✕":
                add(rec, j, "結束", j["note"].split("｜")[0] or "標為已結束")
            elif o["status"] == "✕" and j["status"] == "◯":
                add(rec, j, "重新開放", "又開始招募")
            elif o["status"] == "◯" and j["status"] == "△":
                add(rec, j, "待確認", j["note"].split("｜")[0] or "暫時無法確認還在招")
            diffs = [f"{label} {o.get(f) if o.get(f) not in (None, '') else '—'} → {j.get(f) if j.get(f) not in (None, '') else '—'}"
                     for f, label in WATCH.items() if f in o and o.get(f) != j.get(f)]
            if diffs and j["status"] != "✕":
                add(rec, j, "條件變更", "；".join(diffs))
        reread = rec.get("_reread", set())  # 這次 AI 有重新讀過那一頁，才能說「找不到了」
        for k, o in before.items():
            pg = pages.get(o["source_url"])
            if o["source_url"] in reread and k not in after and o["status"] != "✕" and pg is not None and pg.ok:
                add(rec, o, "消失", "頁面上已經找不到這個職缺")
    log["events"] = events
    path.write_text(json.dumps(log, ensure_ascii=False, indent=1), encoding="utf-8")


RELAY = ROOT / "relay"
RELAY_DAYS = 5  # 筆電代抓的檔案超過幾天就不算數（筆電沒開）


def load_relay() -> dict:
    """relay/urls.txt 列的網址由筆電代抓（這些網站擋海外連線）；回傳 {網址: index 紀錄}。"""
    f = RELAY / "urls.txt"
    if not f.exists():
        return {}
    idx = json.loads((RELAY / "index.json").read_text(encoding="utf-8")) if (RELAY / "index.json").exists() else {}
    urls = [ln.strip() for ln in f.read_text(encoding="utf-8").splitlines() if ln.strip() and not ln.startswith("#")]
    return {u: idx.get(u, {}) for u in urls}


def relay_page(url: str, info: dict, now: str) -> Page:
    from crawler import MAX_CHARS, _clean_html
    got = info.get("fetched_at", "")
    limit = (datetime.now(JST) - timedelta(days=RELAY_DAYS)).strftime("%Y-%m-%d %H:%M")
    if not got or got < limit or not (RELAY / info.get("file", "-")).exists():
        return Page(url=url, method="relay",
                    status=f"筆電代抓：{RELAY_DAYS} 天內沒有新檔（上次 {got[:10] or '沒有紀錄'}）")
    html = (RELAY / info["file"]).read_text(encoding="utf-8")
    full = _clean_html(html)
    return Page(url=url, ok=True, status=f"200（筆電代抓 {got[:10]}）", method="relay", html=html,
                final_url=url, full=full, text=full[:MAX_CHARS])


def pages_of(rec: dict, pages: dict) -> list:
    """這間公司這次抓得到的頁。"""
    return [pages[src["url"]] for src in rec["sources"] if pages[src["url"]].ok]


def main() -> None:
    api_key = os.environ.get("GEMINI_API_KEY", "")
    if not api_key:
        print("::warning::沒有讀到 GEMINI_API_KEY，這次只抓網頁、不更新職缺內容。"
              "請確認 repo 的 Settings → Secrets and variables → Actions → Repository secrets 有這個名字。")
    now = datetime.now(JST).strftime("%Y-%m-%d %H:%M")
    sheet_rows = load_sheet()
    studios = group(sheet_rows)
    # 條款限制轉載的求人網站（doda）不讀也不顯示，改以官網為準（官網會連過去）
    for st_ in studios:
        st_["sources"] = [src for src in st_["sources"] if not MANUAL_HOSTS.search(urlparse(src["url"]).netloc.lower())]
    state = load_json("state.json", {})
    old = {s["name"]: s for s in load_json("jobs.json", {"studios": []})["studios"]}
    if len(studios) < len(old) * 0.5:
        sys.exit(f"公司名單只剩 {len(studios)} 間（上次 {len(old)} 間），少太多了。這次不更新，網站保留上一版。")
    empty_once = state.setdefault("_empty_once", {})
    state["_sheet_fp"] = sheet_fp(sheet_rows)

    sheet_urls = [src["url"] for s in studios for src in s["sources"]]
    force = {src["url"] for s in studios for src in s["sources"] if src["browser"]}
    disc_all = state.setdefault("_discovered", {})  # 公司名 → {子頁網址: {...}}
    for name in list(disc_all):
        if name not in {s["name"] for s in studios}:
            del disc_all[name]
    known_sub = [u for s in studios for u in disc_all.get(s["name"], {}) if u not in sheet_urls]
    t0 = time.monotonic()
    def manual(u: str) -> bool:
        return bool(MANUAL_HOSTS.search(urlparse(u).netloc.lower()))
    relay = load_relay()
    pages = asyncio.run(fetch_all([u for u in sheet_urls + known_sub if not manual(u) and u not in relay], force))
    pages.update({u: Page(url=u, status=MANUAL_NOTE, method="manual") for u in sheet_urls if manual(u)})
    pages.update({u: relay_page(u, relay[u], now) for u in sheet_urls if u in relay})
    pages.update(discover_subpages(studios, disc_all, pages, set(sheet_urls), now))
    urls = sheet_urls + [u for s in studios for u in disc_all.get(s["name"], {}) if u not in sheet_urls]
    print(f"抓完 {len(urls)} 個網址（試算表 {len(sheet_urls)}、自動找到的子頁 {len(urls) - len(sheet_urls)}），"
          f"用了 {time.monotonic() - t0:.0f} 秒；模型 {MODEL}", flush=True)
    budget_end = time.monotonic() + float(os.environ.get("EXTRACT_MINUTES", "25")) * 60

    # 第一輪：整理每間公司的抓取結果，找出內容有變的公司
    recs, todo = [], []
    for s in studios:
        prev = old.get(s["name"], {})
        ok_pages, failed, dirty, changed = [], [], [], set()
        for src in s["sources"]:
            p = pages[src["url"]]
            st = state.setdefault(src["url"], {"fails": 0})
            src.update(status=p.status, method=p.method, ok=p.ok, manual=p.method == "manual")
            if p.method == "manual":
                st.update(fails=0, status=p.status)
            elif p.ok:
                ok_pages.append(p)
                st.update(fails=0, last_ok=now, status=p.status, fp=p.fingerprint)
            else:
                failed.append(src["url"])
                st.update(fails=st.get("fails", 0) + 1, status=p.status)
            src["fails"] = st["fails"]
            src["last_ok"] = st.get("last_ok", "")
        # 從公司級指紋（1e0688b 以前）接到頁面級：上次已用目前規則抽完、而且內容都沒變，就把每頁記成已讀
        raw = "".join(sorted([p.fingerprint for p in ok_pages] + [state.get(u, {}).get("fp", "") for u in failed]))
        if prev.get("prompt_version") == PROMPT_VERSION and prev.get("fingerprint") == \
                hashlib.sha256((PROMPT_VERSION + raw).encode()).hexdigest():
            for p in ok_pages:
                state[p.url].setdefault("ex_fp", p.fingerprint)
                state[p.url].setdefault("ex_dl", deadline_hash(p.full))
                state[p.url].setdefault("ex_pv", PROMPT_VERSION)
        for p in ok_pages:
            st = state[p.url]
            # 頁面級：這一頁上次成功交給 AI 時的指紋、截止日、規則版本，有一個不同才要重讀
            dl = deadline_hash(p.full)
            if st.get("ex_fp") and (p.fingerprint != st["ex_fp"] or dl != st.get("ex_dl", dl)):
                dirty.append(p)
                changed.add(p.url)       # 內容真的變了
                if os.environ.get("DEBUG_DIRTY"):
                    print("  變了", s["name"], p.url, flush=True)
            elif st.get("ex_pv") != PROMPT_VERSION:
                dirty.append(p)          # 頁面沒變，只是規則改版（或還沒有頁面級紀錄）
        # 關鍵字過濾：沒提到作画職、或只有新卒的頁不送 AI，直接記成已讀（這頁沒有要列的職缺）
        skipped = {}
        had_jobs = {j.get("source_url") for j in prev.get("jobs", [])}
        for p in dirty:
            why = skip_reason(p.full or p.text, bool(p.pdf or p.images))
            # 上次這頁還有職缺，這次卻突然沒有關鍵字：多半是網站暫時給了別的內容（12-18 Yostar），
            # 不能直接當職缺消失，照樣交給 AI 讀一次
            if why and p.url in had_jobs:
                print(f"  {s['name']}：上次有職缺的頁這次{why}，照樣送 AI 確認", flush=True)
                why = ""
            if why:
                skipped[p.url] = why
                state[p.url].update(ex_fp=p.fingerprint, ex_dl=deadline_hash(p.full), ex_pv=PROMPT_VERSION, skip=why)
            else:
                state[p.url].pop("skip", None)
        dirty = [p for p in dirty if p.url not in skipped]
        ok_send = [p for p in ok_pages if p.url not in skipped and not state[p.url].get("skip")]
        # 舊資料要複製一份：直接共用的話，後面改狀態會連舊快照一起改，變更紀錄就比不出差別
        rec = {**s, "jobs": copy.deepcopy(prev.get("jobs", [])), "checked_at": now,
               "extracted_at": prev.get("extracted_at", ""), "error": "", "error_kind": "",
               "prompt_version": prev.get("prompt_version", "")}
        rec["_changed_urls"] = changed
        if skipped:
            # 原本從這些頁抽到的職缺拿掉；內容真的變了才記「消失」，只是規則改版就當基準
            rec["jobs"] = [j for j in rec["jobs"] if j["source_url"] not in skipped]
            rec["_reread"] = {u for u in skipped if u in changed}
            rec["_migrated"] = {u for u in skipped if u not in changed}
            if os.environ.get("DEBUG_DIRTY"):
                print("  不送", s["name"], skipped, flush=True)
        if ok_pages and all(state[p.url].get("ex_pv") == PROMPT_VERSION for p in ok_pages):
            rec["prompt_version"] = PROMPT_VERSION
        if not ok_pages and s["sources"]:
            rec["error"] = "所有網址都抓不到，沿用上次資料"
            rec["error_kind"] = "fetch"
        elif dirty:
            # 公司的主招募頁（試算表那幾列）有動，就整間重讀：首頁的「全部募集終了」會影響子頁的職缺
            top = {src["url"] for src in s["sources"] if not src.get("discovered")}
            send = ok_send if any(p.url in top for p in dirty) else dirty
            rec["_changed"] = bool(changed)
            todo.append((rec, send))
            rec["error"] = "內容有變，還沒重新整理" if api_key else "沒有 GEMINI_API_KEY，沒更新內容"
            rec["error_kind"] = "ai"
        recs.append(rec)

    # 第二輪：把要重讀的頁（按公司打包）交給 Gemini
    print(f"要重讀的公司：{len(todo)} 間、{sum(len(t[1]) for t in todo)} 頁", flush=True)
    # 頁面沒變、只是規則改版的公司：有上限，超過的排隊（沿用舊資料，不降級）；最久沒成功抽取的先補
    migrate = sorted((t for t in todo if not t[0]["_changed"]), key=lambda t: t[0]["extracted_at"])
    for rec, _ in migrate[MIGRATE_MAX:]:
        rec.update(error="抽取規則改版，排隊中，之後自動補", error_kind="queue")
    later = {id(t[0]) for t in migrate[MIGRATE_MAX:]}
    # 內容真的變了的先做
    todo = sorted((t for t in todo if id(t[0]) not in later), key=lambda t: not t[0]["_changed"])
    if api_key and todo:
        lookup = {rec["name"]: (rec, sent) for rec, sent in todo}
        queue = list(batches([(rec["name"], sent) for rec, sent in todo]))
        retry, retried = [], False
        while queue or (retry and not retried):
            if not queue:
                # 塞車失敗的包，等其他包做完、隔一段時間拆半再試一次（只補一輪）
                retried, queue, retry = True, retry, []
                print(f"  等 60 秒後重試 {len(queue)} 包", flush=True)
                time.sleep(60)
            batch = queue.pop(0)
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
                for rec, _ in todo:
                    if rec["error"] == "內容有變，還沒重新整理":
                        rec["error"] = "今天的讀取次數用完，下次執行再處理"
                break
            except Exception as e:  # noqa: BLE001
                print(f"  失敗 {type(e).__name__}：{e}；{names}", file=sys.stderr, flush=True)
                for name, _ in batch:
                    lookup[name][0]["error"] = f"讀取失敗：{type(e).__name__}"
                if not retried:
                    retry.extend(split(batch))
                continue
            for name, _ in batch:
                rec, sent = lookup[name]
                if name not in result:
                    rec["error"] = ("讀到的資料格式不對，下次再試" if name in INVALID
                                    else "這次漏掉這間，下次再試")
                    continue
                sent_urls = {p.url for p in sent}
                sig = hashlib.sha256("".join(sorted(p.fingerprint for p in sent)).encode()).hexdigest()
                # 原本這幾頁有職缺、這次模型卻說一筆都沒有：先留著，下次再確認一次才拿掉
                had = [j for j in rec["jobs"] if j["source_url"] in sent_urls]
                if had and not result[name] and empty_once.get(name) != sig:
                    empty_once[name] = sig
                    rec["error"] = "這次沒讀到職缺，下次再確認一次"
                    rec["error_kind"] = "empty"
                    continue
                empty_once.pop(name, None)
                # 這次沒重讀的頁（沒變、或抓不到），沿用上次從那裡抽到的職缺
                rec["jobs"] = result[name] + [j for j in rec["jobs"] if j["source_url"] not in sent_urls]
                rec.update(extracted_at=now, error="", error_kind="")
                rec["_reread"] = rec.get("_reread", set()) | sent_urls
                rec["_migrated"] = rec.get("_migrated", set()) | {u for u in sent_urls if state[u].get("ex_pv") != PROMPT_VERSION}
                for p in sent:
                    state[p.url].update(ex_fp=p.fingerprint, ex_dl=deadline_hash(p.full), ex_pv=PROMPT_VERSION)
                if all(state[p.url].get("ex_pv") == PROMPT_VERSION for p in pages_of(rec, pages)):
                    rec["prompt_version"] = PROMPT_VERSION

    today = datetime.now(JST).date()
    out = []
    for rec in recs:
        prev_jobs = old.get(rec["name"], {}).get("jobs", [])
        kinds = {src["url"]: src["kind"] for src in rec["sources"]}
        first_seen = {j["key"]: j.get("first_seen", now) for j in prev_jobs if "key" in j}
        targets: dict[str, set] = {}
        for j in rec["jobs"]:
            targets.setdefault(j["source_url"], set()).add(j["target"])
        for j in rec["jobs"]:
            # status_raw、note_raw 是模型讀到的；status、note 是每次用固定規則重算後給網站看的
            if "status_raw" not in j:
                j["status_raw"] = j["status"]
                j["note_raw"] = "" if j["note"].startswith("頁面公告：") else j["note"]
            j["exp_years"] = exp_years(j.get("experience", ""))
            status, reason = j["status_raw"], ""
            page = pages.get(j["source_url"])
            if status != "✕" and model_deadline_passed(j, today):
                status, reason = "✕", f"應徵截止日 {j['deadline']} 已過"
            elif page and page.ok and j["source_url"] in rec["_changed_urls"] and \
                    j["source_url"] not in rec.get("_reread", ()):
                # 頁面改過了，但這次 AI 沒讀成功：不能說「確認過還在招」
                if status == "◯":
                    seen = j.get("last_verified") or rec.get("extracted_at") or "不明"
                    status, reason = "△", f"頁面有更新，還沒重新整理（上次確認 {seen[:10]}）"
            elif page and page.ok:
                j["last_verified"] = now
                notice = closure_notice(j, page.full)
                if notice:
                    status, reason = "✕", f"頁面公告：{notice[:40]}"
                elif status != "✕":
                    st, why = expired(j, page.full, today, len(targets[j["source_url"]]) > 1)
                    if st:
                        status, reason = st, why
            elif status == "◯":
                seen = j.get("last_verified") or rec.get("extracted_at") or "不明"
                status, reason = "△", f"這次連不上來源，沒辦法確認還在招（上次確認 {seen[:10]}）"
            j["status"] = status
            j["note"] = "｜".join(x for x in (reason, j["note_raw"]) if x)
            j["away"] = outside_tokyo(j.get("location", ""))
            j["key"] = job_key(rec["name"], j)
            j["source_kind"] = kinds.get(j["source_url"], "官網")
        unique_keys(rec["jobs"])
        for j in rec["jobs"]:
            j["first_seen"] = first_seen.get(j["key"], now)
        out.append(rec)

    DATA.mkdir(parents=True, exist_ok=True)
    write_events(out, old, pages, now)
    for rec in out:
        for k in ("_changed", "_changed_urls", "_reread", "_migrated"):
            rec.pop(k, None)
    (DATA / "jobs.json").write_text(json.dumps({"updated": now, "studios": out},
                                               ensure_ascii=False, indent=1), encoding="utf-8")
    (DATA / "state.json").write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    n_jobs = sum(len(s["jobs"]) for s in out)
    print(f"{now}：{len(out)} 間公司、{len(urls)} 個網址、{n_jobs} 筆職缺")


if __name__ == "__main__":
    main()
