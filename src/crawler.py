"""抓招募頁：先用普通 HTTP，字太少再用瀏覽器（Playwright）。PDF 和圖片原檔交給 Gemini 讀。"""
from __future__ import annotations

import asyncio
import hashlib
import random
import re
from dataclasses import dataclass, field
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser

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
    html: str = ""   # 原始 HTML，找子頁用（不存檔）
    final_url: str = ""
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
        p.html = html
        p.final_url = str(r.url)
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
        p.html = await page.content()
        p.final_url = page.url
        p.full = _clean_html(p.html)
        if len(p.full) < MIN_CHARS:
            p.full = await page.inner_text("body")
        p.text = p.full[:MAX_CHARS]
        p.ok = bool(r and r.status < 400)
    except Exception as e:  # noqa: BLE001  瀏覽器錯誤種類很多，一律記下來
        p.status = type(e).__name__
    finally:
        await ctx.close()
    return p


ROBOTS: dict[str, RobotFileParser | None] = {}
ROBOTS_BLOCKED = "robots.txt 不允許自動抓取"


ROBOTS_UNREACHABLE = "robots.txt 暫時讀不到，這次先不抓"
_NO_RULES, _UNREACHABLE = "none", "unreachable"


async def _robots_ok(client: httpx.AsyncClient, url: str) -> bool | None:
    """照網站的 robots.txt（RFC 9309）。

    True＝可以抓；False＝不允許；None＝robots.txt 因伺服器或網路問題讀不到，這次先不抓。
    404 等「沒有這個檔案」才當作沒有限制。
    """
    u = urlparse(url)
    key = f"{u.scheme}://{u.netloc}"
    if key not in ROBOTS:
        try:
            r = await client.get(key + "/robots.txt", timeout=15)
            if r.status_code == 200 and "text/html" not in r.headers.get("content-type", ""):
                rp = RobotFileParser()
                rp.parse(r.text.splitlines())
            elif r.status_code in (401, 403):
                rp = RobotFileParser()
                rp.disallow_all = True
            elif r.status_code == 429 or r.status_code >= 500:
                rp = _UNREACHABLE
            else:
                rp = _NO_RULES  # 404、410，或首頁導回 HTML：沒有 robots.txt
        except httpx.HTTPError:
            rp = _UNREACHABLE
        ROBOTS[key] = rp
    rp = ROBOTS[key]
    if rp == _UNREACHABLE:
        return None
    return rp == _NO_RULES or rp.can_fetch("*", url)


async def fetch_all(urls: list[str], force_browser: set[str]) -> dict[str, Page]:
    """同一網域依序抓並加隨機延遲，不同網域最多 5 個同時。"""
    sem = asyncio.Semaphore(5)
    by_host: dict[str, list[str]] = {}
    for u in urls:
        by_host.setdefault(urlparse(u).netloc, []).append(u)

    results: dict[str, Page] = {}
    blocked: set[str] = set()
    async with httpx.AsyncClient(headers={"User-Agent": UA, "Accept-Language": "ja"},
                                 timeout=30, follow_redirects=True) as client:
        async def host_worker(us: list[str]):
            async with sem:
                for u in us:
                    allowed = await _robots_ok(client, u)
                    if not allowed:
                        results[u] = Page(url=u, status=ROBOTS_BLOCKED if allowed is False else ROBOTS_UNREACHABLE,
                                          method="robots")
                        blocked.add(u)
                        continue
                    if u not in force_browser:
                        results[u] = await fetch_static(client, u)
                    await asyncio.sleep(random.uniform(1, 3))

        await asyncio.gather(*(host_worker(us) for us in by_host.values()))

    # 只有「抓得到但內容太少」（多半是 JavaScript 才畫出來的頁面）才改用瀏覽器；
    # 403 這類拒絕不換方法硬抓
    def thin_ok(p: Page) -> bool:
        return p.ok and not p.pdf and not p.images and _looks_thin(p.text)
    need_browser = [u for u in urls if u not in blocked and (u in force_browser or thin_ok(results[u])
                    or "Timeout" in results[u].status)]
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
