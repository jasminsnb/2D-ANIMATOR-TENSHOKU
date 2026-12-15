"""抓招募頁：先用普通 HTTP，字太少再用瀏覽器（Playwright）。PDF 和圖片原檔交給 Gemini 讀。"""
from __future__ import annotations

import asyncio
import hashlib
import random
import re
from dataclasses import dataclass, field
from urllib.parse import urlparse

import httpx
import trafilatura

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
MIN_CHARS = 200
MAX_CHARS = 20000  # 送進 Gemini 的上限，避免 token 爆掉
KEYWORDS = ["募集", "応募", "月給", "給与", "報酬", "職種", "動画", "原画", "採用"]
DATE_NOISE = re.compile(r"\d{4}[./年-]\d{1,2}[./月-]\d{1,2}日?|\d{1,2}:\d{2}")


@dataclass
class Page:
    url: str
    ok: bool = False
    status: str = ""
    text: str = ""   # 交給模型的部分（最多 MAX_CHARS）
    full: str = ""   # 完整正文，給固定規則用
    method: str = ""
    pdf: bytes | None = None
    images: list[tuple[str, bytes]] = field(default_factory=list)  # (mime, bytes)

    @property
    def fingerprint(self) -> str:
        h = hashlib.sha256()
        h.update(DATE_NOISE.sub("", re.sub(r"\s+", " ", self.text)).encode())
        if self.pdf:
            h.update(self.pdf)
        for _, b in self.images:
            h.update(b)
        return h.hexdigest()


def _clean_html(html: str) -> str:
    text = trafilatura.extract(html, include_tables=True, favor_recall=True) or ""
    if len(text) < MIN_CHARS:  # trafilatura 有時砍太多，退回粗略去標籤
        raw = re.sub(r"(?is)<(script|style|noscript|nav|header|footer)[^>]*>.*?</\1>", " ", html)
        raw = re.sub(r"<[^>]+>", " ", raw)
        if len(raw.strip()) > len(text):
            text = raw
    return re.sub(r"[ \t　]+", " ", re.sub(r"\n\s*\n+", "\n", text)).strip()


def _looks_thin(text: str) -> bool:
    return len(text) < MIN_CHARS or sum(k in text for k in KEYWORDS) < 2


def _big_images(html: str, base: str) -> list[str]:
    """正文很少但有大張圖時，猜募集要項是做成圖片。只取檔名看起來相關的。"""
    srcs = re.findall(r'<img[^>]+src="([^"]+)"', html, re.I)
    keep = [s for s in srcs if re.search(r"(recruit|boshu|youkou|saiyo|job|career)", s, re.I)]
    return [httpx.URL(base).join(s).__str__() for s in keep[:3]]


async def fetch_static(client: httpx.AsyncClient, url: str) -> Page:
    p = Page(url=url, method="static")
    try:
        try:
            r = await client.get(url)
        except httpx.TimeoutException:  # 慢的網站再給一次機會
            await asyncio.sleep(5)
            r = await client.get(url)
        p.status = str(r.status_code)
        if r.status_code >= 400:
            return p
        ctype = r.headers.get("content-type", "")
        if "pdf" in ctype or url.lower().endswith(".pdf"):
            p.pdf, p.text, p.ok = r.content, "(PDF)", True
            return p
        html = r.text
        p.full = _clean_html(html)
        p.text = p.full[:MAX_CHARS]
        p.ok = True
        if _looks_thin(p.text):
            for img in _big_images(html, str(r.url)):
                try:
                    ir = await client.get(img)
                    if ir.status_code == 200 and len(ir.content) > 30_000:
                        p.images.append((ir.headers.get("content-type", "image/jpeg").split(";")[0], ir.content))
                except httpx.HTTPError:
                    pass
    except httpx.HTTPError as e:
        p.status = type(e).__name__
    return p


async def fetch_dynamic(browser, url: str) -> Page:
    p = Page(url=url, method="browser")
    ctx = await browser.new_context(user_agent=UA, locale="ja-JP")
    page = await ctx.new_page()
    try:
        r = await page.goto(url, timeout=40000, wait_until="domcontentloaded")
        p.status = str(r.status) if r else "?"
        try:
            await page.wait_for_load_state("networkidle", timeout=8000)
        except Exception:  # noqa: BLE001  一直有連線的頁面等不到 idle，直接讀
            pass
        await page.wait_for_timeout(1000)
        p.full = _clean_html(await page.content())
        if len(p.full) < MIN_CHARS:
            p.full = await page.inner_text("body")
        p.text = p.full[:MAX_CHARS]
        p.ok = bool(r and r.status < 400)
    except Exception as e:  # noqa: BLE001  瀏覽器錯誤種類很多，一律記下來
        p.status = type(e).__name__
    finally:
        await ctx.close()
    return p


async def fetch_all(urls: list[str], force_browser: set[str]) -> dict[str, Page]:
    """同一網域依序抓並加隨機延遲，不同網域最多 5 個同時。"""
    sem = asyncio.Semaphore(5)
    by_host: dict[str, list[str]] = {}
    for u in urls:
        by_host.setdefault(urlparse(u).netloc, []).append(u)

    results: dict[str, Page] = {}
    async with httpx.AsyncClient(headers={"User-Agent": UA, "Accept-Language": "ja"},
                                 timeout=30, follow_redirects=True) as client:
        async def host_worker(us: list[str]):
            async with sem:
                for u in us:
                    if u not in force_browser:
                        results[u] = await fetch_static(client, u)
                    await asyncio.sleep(random.uniform(1, 3))

        await asyncio.gather(*(host_worker(us) for us in by_host.values()))

    need_browser = [u for u in urls if u in force_browser
                    or (not results[u].pdf and not results[u].images and _looks_thin(results[u].text))]
    if need_browser:
        from playwright.async_api import async_playwright
        async with async_playwright() as pw:
            browser = await pw.chromium.launch()
            bsem = asyncio.Semaphore(4)

            async def one(u: str):
                async with bsem:
                    dyn = await fetch_dynamic(browser, u)
                old = results.get(u)
                # 瀏覽器也失敗時不要蓋掉原本抓到的內容
                if old is None or (dyn.ok and (not old.ok or len(dyn.text) > len(old.text))):
                    results[u] = dyn

            await asyncio.gather(*(one(u) for u in need_browser))
            await browser.close()
    return results
