"""不靠模型的固定規則：截止日、來源連不上、重複識別碼。每次執行都會重算。"""
from __future__ import annotations

import hashlib
import re
from datetime import date

DEADLINE_KEY = re.compile(r"締切|〆切|締め切り|締切り|応募期間|募集期間|受付期間|エントリー期間|応募期限|募集期限")
DATE = re.compile(r"(20\d{2})\s*[年./／-]\s*(\d{1,2})\s*[月./／-]\s*(\d{1,2})")


PARTIAL = re.compile(r"(?<![\d年./／-])(\d{1,2})\s*月\s*(\d{1,2})\s*日")


def _dates_in(text: str) -> list[date]:
    """一行裡的日期，含「2026年12月1日～12月31日」這種省略年份的後半段。"""
    out: list[date] = []
    for m in DATE.finditer(text):
        y, mo, d = (int(x) for x in m.groups())
        try:
            out.append(date(y, mo, d))
        except ValueError:
            continue
        rest = text[m.end():m.end() + 30]
        pm = PARTIAL.search(rest)
        if pm and re.match(r"\s*日?\s*(?:（[^）]*）|\([^)]*\))?\s*[～〜~\-ー－から至]", rest):
            mo2, d2 = int(pm.group(1)), int(pm.group(2))
            y2 = y + 1 if mo2 < mo else y
            try:
                out.append(date(y2, mo2, d2))
            except ValueError:
                pass
    return out


def deadlines(text: str) -> list[tuple[date, str]]:
    """找「締切」這類字樣旁邊（同一行或下一行）的日期。一段期間取最後一天。"""
    lines = [ln.strip() for ln in text.splitlines()]
    out: list[tuple[date, str]] = []
    for i, ln in enumerate(lines):
        if not DEADLINE_KEY.search(ln) or len(ln) > 200:
            continue
        found = _dates_in(ln)
        ctx = ln
        if not found and i + 1 < len(lines) and len(lines[i + 1]) <= 120:
            found = _dates_in(lines[i + 1])
            ctx = f"{ln} {lines[i + 1]}"
        if found:
            out.append((max(found), ctx))
    return out


def deadline_hash(text: str) -> str:
    return hashlib.sha256("|".join(f"{d.isoformat()}" for d, _ in deadlines(text)).encode()).hexdigest()


def _applies(ctx: str, target: str) -> bool:
    if "新卒" in ctx and "中途" not in ctx and target == "中途":
        return False
    if re.search(r"中途|キャリア|経験者", ctx) and "新卒" not in ctx and target.startswith("新卒"):
        return False
    return True


def expired(job: dict, text: str, today: date, mixed_targets: bool) -> tuple[str, str]:
    """回傳 (新狀態, 理由)。頁面上適用這筆職缺的截止日全部已過才算。"""
    ds = [(d, c) for d, c in deadlines(text) if _applies(c, job.get("target", ""))]
    if not ds or any(d >= today for d, _ in ds):
        return "", ""
    last = max(d for d, _ in ds)
    if mixed_targets:
        return "△", f"頁面上的截止日 {last.isoformat()} 已過，但同頁有不同對象的招募，請自行確認"
    return "✕", f"應徵截止日 {last.isoformat()} 已過"


WARDS = ("千代田|中央区|港区|新宿|文京|台東|墨田|江東|品川|目黒|大田|世田谷|渋谷|中野|杉並|豊島|北区|荒川|板橋|練馬|足立|"
         "葛飾|江戸川")
TAMA = ("八王子|立川|武蔵野|吉祥寺|三鷹|青梅|府中|昭島|調布|町田|小金井|小平|日野|東村山|国分寺|国立|福生|狛江|東大和|"
        "清瀬|東久留米|武蔵村山|多摩|稲城|羽村|あきる野|西東京|荻窪|高円寺|阿佐ヶ谷|吉祥寺|東中野|下井草|上井草")
TOKYO = re.compile(rf"東京|都内|{WARDS}|{TAMA}")
REMOTE = re.compile(r"在宅|リモート|テレワーク|全国")
AWAY = re.compile(r"北海道|札幌|青森|岩手|宮城|仙台|秋田|山形|福島|茨城|栃木|群馬|埼玉|所沢|千葉|神奈川|横浜|川崎|新潟|"
                  r"富山|石川|金沢|福井|山梨|長野|岐阜|静岡|愛知|名古屋|三重|滋賀|京都|大阪|兵庫|神戸|奈良|和歌山|"
                  r"鳥取|島根|岡山|広島|山口|徳島|香川|愛媛|高知|福岡|佐賀|長崎|熊本|大分|宮崎|鹿児島|沖縄|"
                  r"海外|韓国|中国|台湾|ソウル|上海|北京")


def outside_tokyo(location: str) -> str:
    """勤務地明確只在東京以外時回傳那個地名；東京、遠端、東京＋其他地點、沒寫或看不出來都回傳空字串。"""
    loc = (location or "").strip()
    if not loc or re.search(r"東京|都内", loc) or REMOTE.search(loc):
        return ""
    # 「北区」「中央区」大阪也有：一段一段看，那一段有東京以外的地名就算那邊的區
    parts = [x for x in re.split(r"[、,，／/・\s]+", loc) if x]
    if any(TOKYO.search(x) and not AWAY.search(x) for x in parts):
        return ""
    return loc if any(AWAY.search(x) for x in parts) else ""


def model_deadline_passed(job: dict, today: date) -> str:
    d = job.get("deadline")
    try:
        return d if d and date.fromisoformat(d) < today else ""
    except ValueError:
        return ""


def unique_keys(jobs: list[dict]) -> None:
    """同一間公司裡識別碼相同的職缺（例如同頁的東京與大阪）加上序號。"""
    seen: dict[str, int] = {}
    for j in jobs:
        n = seen.get(j["key"], 0) + 1
        seen[j["key"]] = n
        if n > 1:
            j["key"] = f"{j['key']}-{n}"


# 送 Gemini 前的關鍵字過濾：沒提到作画職、或只寫新卒的頁不送（省免費額度）
ART_WORD = re.compile(r"作画|作畫|動画(?!編集|制作|撮影|配信|クリエイター)|原画|二原|作監|作画監督|動検|動画検査|動画チェック|"
                      r"アニメーター|douga|genga|animator|sakuga", re.I)
MID_WORD = re.compile(r"中途|キャリア|経験者|既卒|第二新卒|契約社員|業務委託|通年|随時")
SHIN_WORD = re.compile(r"新卒|卒業見込|卒業予定|\d{2,4}年[3３]月卒")


def skip_reason(text: str, has_attachment: bool = False) -> str:
    """回傳不送 AI 的理由；空字串＝要送。有 PDF／圖片的頁文字不完整，一律送。"""
    if has_attachment:
        return ""
    if not ART_WORD.search(text):
        return "頁面沒提到作画職"
    if SHIN_WORD.search(text) and not MID_WORD.search(text):
        return "頁面只有新卒招募"
    return ""


# 經驗年數：從 experience 文字推出「至少要幾年」。0＝不問／未經驗可；None＝沒寫年數
NO_EXP = re.compile(r"^\s*不問\s*$|経験不問|經驗不問|未経験|未經驗|経験なし|経験無し|新卒|卒業見込|卒業予定|畢業")
YEARS = re.compile(r"(\d+(?:\.\d+)?)\s*(?:[~〜～\-ー－]\s*\d+\s*)?(?:年|years?)", re.I)


def exp_years(text: str) -> float | None:
    t = (text or "").translate(str.maketrans("０１２３４５６７８９", "0123456789"))
    if re.search(r"\d+\s*年未満", t):
        return 0
    m = next((m for m in YEARS.finditer(t) if float(m.group(1)) < 30), None)
    if m:
        return float(m.group(1)) if "." in m.group(1) else int(m.group(1))
    if NO_EXP.search(t):
        return 0
    return None
