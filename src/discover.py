"""從已知的招募頁自動找作画職的子頁（不用人工把每個子頁網址填進試算表）。

規則：
- 只跟同一間公司的網域，或官網直接連出去的招募系統（HRMOS、HERP、en-gage 等，限同一家公司的路徑）。
- 不跟求人網站的搜尋頁（doda、マイナビ、Indeed…），也不跟 robots.txt 不允許的網址（抓取時會檢查）。
- 連結文字、網址或連結所在區塊要有作画職的字（動画、原画、作画監督…），
  或是招募目錄的字（中途採用、募集要項…）且來源頁本身還沒有作画職的內容。
"""
from __future__ import annotations

import re
from urllib.parse import urldefrag, urljoin, urlparse

from lxml import html as lhtml

ART = re.compile(r"作画|作畫|動画(?!編集|制作|撮影|配信|クリエイター)|原画|二原|第二原画|作監|作画監督|動検|動画検査|動画チェック|"
                 r"アニメーター|レイアウト|douga|genga|animator|sakuga|sakkan", re.I)
DIRECTORY = re.compile(r"採用|求人|募集|中途|キャリア|経験者|職種|recruit|career|jobs?\b|entry-?list|opening", re.I)
OTHER_ROLE = re.compile(r"制作進行|進行|デスク|撮影|3D|ＣＧ|CG|背景|美術|仕上|色彩|色指定|経理|総務|人事|広報|管理|事務|"
                        r"営業|企画|プロデューサー|演出|編集|システム|SE部門|エンジニア|オペレーター|ライター|イラスト|"
                        r"MD|グッズ|デザイナー|アシスタント", re.I)
ONLY_3D = re.compile(r"3DCG|3D ?Division|CGアニメーター|3Dアニメーター", re.I)
OLD_YEAR = re.compile(r"(20\d\d)\s*年?\s*(?:度|卒|新卒|4月入社)")
SKIP = re.compile(r"privacy|policy|プライバシー|個人情報|interview|インタビュー|社員紹介|voice|声|faq|よくある|会社概要|"
                  r"/company/?$|/about|access|アクセス|contact|お問い?合わせ|news|ニュース|blog|form|フォーム|応募する|"
                  r"エントリーする|login|signin|works|作品|benefit|福利厚生|curriculum|カリキュラム|講師|member|staff|"
                  r"紹介|特長|特徴|について|message|メッセージ|"
                  r"twitter|x\.com|instagram|youtube|facebook|tiktok|line\.me", re.I)
SKIP_EXT = re.compile(r"\.(jpe?g|png|gif|svg|webp|zip|mp4|css|js)(\?|$)", re.I)
CLOSED_CTX = re.compile(r"募集終了|受付終了|募集は終了|締め?切り?ました|締め?切ら")

# 官網直接連出去時可以跟的招募系統；值＝網站上的分頁種類
ATS = {"hrmos.co": "求人網站", "herp.careers": "求人網站", "en-gage.net": "求人網站",
       "open.talentio.com": "求人網站", "ats.jobcan.jp": "求人網站", "arwrk.net": "求人網站",
       "snar.jp": "官網", "jbplt.jp": "官網"}
# 求人網站的搜尋頁不自動展開（條款或 robots.txt 限制）
BOARDS = re.compile(r"doda\.jp|mynavi\.jp|indeed\.|kyujinbox|rikunabi|directscout|type\.jp|green-japan|wantedly|"
                    r"en-japan\.com|baitoru|townwork|hellowork", re.I)
SLD2 = {"co", "ne", "or", "ac", "go", "gr", "ed", "lg"}

MAX_NEW_PER_STUDIO = 6       # 每間公司每次最多新加幾個子頁
MAX_DISCOVERED_PER_STUDIO = 10


def site(host: str) -> str:
    """example.co.jp / recruit.example.co.jp → example.co.jp"""
    parts = host.lower().split(".")
    if len(parts) >= 3 and parts[-2] in SLD2 and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def ats_of(host: str) -> str | None:
    host = host.lower()
    for h in ATS:
        if host == h or host.endswith("." + h):
            return h
    return None


def tenant(url: str) -> str:
    """招募系統裡「哪一家公司」的路徑前綴，例如 hrmos.co/pages/twinengine。"""
    u = urlparse(url)
    seg = [s for s in u.path.split("/") if s]
    host = u.netloc.lower()
    if ats_of(host) == "herp.careers" and len(seg) >= 3:
        return f"{host}/{seg[0]}/{seg[1]}/{seg[2]}"   # herp.careers/careers/companies/<公司>
    if ats_of(host) in ("hrmos.co", "herp.careers") and len(seg) >= 2:
        return f"{host}/{seg[0]}/{seg[1]}"
    if ats_of(host) in ("snar.jp", "jbplt.jp"):
        return host  # 子網域本身就是公司
    return f"{host}/{seg[0]}" if seg else host


def is_listing(url: str) -> bool:
    """招募系統上「整家公司（或整個集團）的求人一覽」：只拿來找子頁，不直接交給 AI。"""
    if not ats_of(urlparse(url).netloc):
        return False
    rest = norm_url(url)[len(tenant(url)):].strip("/")
    return rest in ("", "jobs", "joblist")


def kind_for(url: str, parent_kind: str) -> str:
    a = ats_of(urlparse(url).netloc)
    return ATS[a] if a else parent_kind


def links(html: str, base: str) -> list[tuple[str, str]]:
    """回傳 (絕對網址, 連結文字 | 所在區塊的文字)。選單列（一區塊很多連結）不算區塊。"""
    try:
        doc = lhtml.fromstring(html)
    except (ValueError, lhtml.etree.ParserError):
        return []
    for bad in doc.xpath("//nav|//header|//footer|//script|//style"):
        bad.drop_tree()
    best: dict[str, str] = {}
    for a in doc.iter("a"):
        href = (a.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:")):
            continue
        url = urldefrag(urljoin(base, href))[0]
        if not url.startswith("http"):
            continue
        text = " ".join(a.text_content().split())
        imgs = " ".join(i.get("alt", "") for i in a.iter("img"))
        ctx, node = "", a
        for _ in range(3):  # 往上找到「一張卡片」大小的區塊，例如「原画　募集終了」
            node = node.getparent()
            if node is None or len(node.findall(".//a")) > 2:
                break
            t = " ".join(node.text_content().split())
            if len(t) > 160:
                break
            ctx = t
            if node.tag in ("li", "tr", "article", "dd", "dl"):
                break
        item = f"{text} {imgs}".strip() + f" | {ctx}"[:200]
        if len(item) > len(best.get(url, "")):  # 同一網址有好幾個連結時，留說明最完整的那個
            best[url] = item
    return list(best.items())


def allowed_link(parent_url: str, url: str) -> bool:
    p, u = urlparse(parent_url), urlparse(url)
    if BOARDS.search(u.netloc) or SKIP_EXT.search(u.path):
        return False
    if ats_of(p.netloc):  # 從招募系統出發：只留在同一家公司的路徑裡
        t = tenant(parent_url).lower().rstrip("/")
        rest = url.lower().split("://", 1)[1]
        return rest == t or rest.startswith(t + "/") or rest.startswith(t + "?")
    if site(u.netloc) == site(p.netloc):
        return True
    return ats_of(u.netloc) is not None  # 官網直接連出去的招募系統


LISTING = re.compile(r"一覧|募集要項|募集職種|求人情報|採用情報|中途採用|キャリア採用|経験者採用|職種別|job ?list|openings|positions", re.I)


def _path_extra(parent_url: str, url: str) -> str:
    """子頁網址比來源頁多出來的部分（避免來源頁網址本身的 sakuga 之類每個連結都算到）。"""
    pp, up = urlparse(parent_url).path, urlparse(url).path
    i = 0
    while i < min(len(pp), len(up)) and pp[i] == up[i]:
        i += 1
    return up[i:]


def norm_url(url: str) -> str:
    """比對用：去掉結尾的 / 和 index.html。"""
    u = re.sub(r"[?&](via_[^&]*|utm_[^&]*|ref=[^&]*)", "", url)  # 追蹤用參數不算不同頁
    return re.sub(r"(/index\.html?)?/?$", "", u.split("://", 1)[-1].lower())


def _squash(t: str) -> str:
    return re.sub(r"\s|株式会社|（株）|\(株\)", "", t).lower()


def candidates(parent_url: str, page_html: str, parent_text: str, studio: str = "",
               depth: int = 1, this_year: int = 2026) -> list[tuple[int, str, str]]:
    """回傳 (分數, 網址, 說明)，分數高的先抓。"""
    strip = (lambda t: t.replace(studio, " ")) if studio else (lambda t: t)
    # HRMOS、HERP 常是整個集團共用一個求人一覽：只跟寫著這間公司名字的職缺
    group_ats = ats_of(urlparse(parent_url).netloc) in ("hrmos.co", "herp.careers")
    parent_has_art = bool(ART.search(strip(parent_text)))
    out = []
    for url, ctx in links(page_html, parent_url):
        u = urlparse(url)
        if norm_url(url) == norm_url(parent_url) or not allowed_link(parent_url, url):
            continue
        if u.path.strip("/") in ("", "en", "ja", "jp", "zh", "ko", "index.html") and not u.query:
            continue  # 首頁、語言切換
        anchor = strip(ctx.split("|")[0])
        hay = f"{strip(ctx)} {_path_extra(parent_url, url)}"
        if (SKIP.search(u.path) or re.search(r"紹介|特長|特徴|インタビュー|塾生|卒業生", anchor)
                or (SKIP.search(anchor) and not ART.search(anchor))):
            continue
        if group_ats and studio and _squash(studio) not in _squash(ctx):
            continue
        years = [int(y) for y in OLD_YEAR.findall(anchor)]
        if years and max(years) <= this_year:
            continue  # 已經過去的年度（2026年卒、2025年度…）
        if re.search(r"管理|マネジメント|デスク|進行|事務|営業|人事", anchor):
            continue  # 「作画業務管理」這類不是作画職
        art = bool(ART.search(hay))
        if ONLY_3D.search(hay) and not re.search(r"2D|手描き|作画", hay):
            continue
        if not art and OTHER_ROLE.search(hay):
            continue  # 只寫其他職種（制作進行、撮影…）的連結
        if art:
            score = 3 + bool(DIRECTORY.search(hay))
        elif depth == 1 and LISTING.search(anchor):
            score = 2  # 求人一覧、募集要項之類的目錄頁
        elif depth == 1 and DIRECTORY.search(hay) and not parent_has_art:
            score = 1
        else:
            continue
        out.append((score, url, ctx))
    out.sort(key=lambda x: -x[0])
    return out


def is_closed_ctx(ctx: str) -> bool:
    return bool(CLOSED_CTX.search(ctx))
