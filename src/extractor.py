"""用 Gemini 把一間公司的招募頁（可多頁）抽成職缺清單，並檢查原文摘錄是否真的在頁面裡。"""
from __future__ import annotations

import base64
import json
import os
import re
import time

import httpx
from pydantic import BaseModel, ValidationError, field_validator

from crawler import Page

# 依序嘗試：前面的模型今天額度用完就換下一個
MODELS = os.environ.get("GEMINI_MODELS", "gemini-flash-latest,gemini-flash-lite-latest").split(",")
MODEL = MODELS[0]
PROMPT_VERSION = "5"  # 改了抽取規則就加一，讓所有公司重新抽取
API = "https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent"
GAP_SECONDS = float(os.environ.get("GEMINI_GAP", "6"))  # 免費額度每分鐘次數有限

ROLES = ["動画", "動検", "二原・LO", "原画", "作監"]
STATUS = ["◯", "△", "✕"]
TARGETS = ["中途", "新卒", "新卒・既卒", "不限", "不明"]
CONTRACTS = ["正社員", "契約社員", "正社員／契約社員", "業務委託", "不明"]
PAY = ["固定月薪", "固定月薪＋固定残業", "固定月額報酬", "保底＋出来高", "純出来高", "不明"]


class Job(BaseModel):
    role: str
    status: str
    target: str
    age_limit: int | None = None
    contract: str
    pay_type: str
    monthly_min_man: float | None = None
    fixed_overtime_hours: float | None = None
    promotion_training: str = ""
    experience: str = ""
    note: str = ""
    deadline: str | None = None   # 應徵截止日 YYYY-MM-DD
    location: str = ""            # 勤務地
    source_url: str
    source_quote: str = ""
    quote_verified: bool = False

    @field_validator("deadline")
    @classmethod
    def _deadline(cls, v):
        return v if v and re.fullmatch(r"20\d\d-\d\d-\d\d", v) else None

    @field_validator("role")
    @classmethod
    def _role(cls, v):
        if v not in ROLES:
            raise ValueError(v)
        return v

    @field_validator("status")
    @classmethod
    def _status(cls, v):
        return v if v in STATUS else "△"

    @field_validator("target")
    @classmethod
    def _target(cls, v):
        return v if v in TARGETS else "不明"

    @field_validator("contract")
    @classmethod
    def _contract(cls, v):
        return v if v in CONTRACTS else "不明"

    @field_validator("pay_type")
    @classmethod
    def _pay(cls, v):
        return v if v in PAY else "不明"


def _enum(values):
    return {"type": "STRING", "enum": values}


JOBS_SCHEMA = {
        "jobs": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "role": _enum(ROLES),
                    "status": _enum(STATUS),
                    "target": _enum(TARGETS),
                    "age_limit": {"type": "INTEGER", "nullable": True},
                    "contract": _enum(CONTRACTS),
                    "pay_type": _enum(PAY),
                    "monthly_min_man": {"type": "NUMBER", "nullable": True},
                    "fixed_overtime_hours": {"type": "NUMBER", "nullable": True},
                    "promotion_training": {"type": "STRING"},
                    "experience": {"type": "STRING"},
                    "note": {"type": "STRING"},
                    "deadline": {"type": "STRING", "nullable": True},
                    "location": {"type": "STRING"},
                    "source_url": {"type": "STRING"},
                    "source_quote": {"type": "STRING"},
                },
                "required": ["role", "status", "target", "contract", "pay_type", "source_url", "source_quote"],
            },
        }
}
SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "studios": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {"studio": {"type": "STRING"}, **JOBS_SCHEMA},
                "required": ["studio", "jobs"],
            },
        }
    },
    "required": ["studios"],
}

PROMPT = """你是日本動畫業界的招募資訊整理員。以下是幾間動畫公司的招募相關頁面（每間可能有多頁、PDF 或圖片）。
請逐間公司、只根據該公司頁面上寫的事實，列出 2D 作画職缺（動画、動検、二原・LO、原画、作監）。
回傳的 studios 要包含下面每一間公司（studio 填「## 公司：」後面的名字，一字不改），沒有職缺的公司 jobs 給空陣列。

規則：
- 只列「現在可以直接應徵」的職種，一個職種一筆。公告明寫同時招募多種（例如「動画・原画募集」「経験に応じて動画／原画／作画監督として採用」）才拆成多筆。
- 【重要】「動画からスタートし、適性に応じて原画・作画監督へ」「将来的に原画」這類是升格路線，不是職缺：只列入口職種（通常是動画），升格內容寫進 promotion_training。作監＝作画監督（含総作監）。演出、3DCG、製作進行、撮影、仕上、背景、作画の業務管理・マネジメント不要列。
- status：頁面明確在招＝◯；看不出是否還在招（例如很舊的頁面、只寫「隨時受理」）＝△；明寫募集終了或只有過去的資訊＝✕。
- 【重要】先讀整頁有沒有「募集は終了しました」「募集を締め切りました」「受付終了」「現在募集しておりません」這類公告（常在頁首的 ※ 註記）。公告點名的職缺，即使下面還留著完整的募集要項，status 也必須是 ✕，note 開頭寫「募集已結束」。公告只點名某個工作室或職種時，只把那幾筆標 ✕。
- 應徵期限（締切日）已經早於今天（{today}）的，也標 ✕。
- target：看「応募資格」判斷。要求實務經驗＝中途；只收應屆（卒業見込み）＝新卒；寫「卒業または卒業見込み」「既卒可」「20XX年4月入社／4月より作業可能」這種配合春季入社的＝新卒・既卒；明寫經驗、學歷、年齡都不問＝不限；完全沒寫＝不明。不要因為沒寫「新卒」兩個字就填不限。
- monthly_min_man：月收下限，單位萬日圓（月給 225,000 円 → 22.5）。年薪就除以 12。沒寫就 null。
- fixed_overtime_hours：固定残業（みなし残業）時數，沒寫就 null。
- promotion_training：升格或研修制度，10 字內，例如「有研修」「第3年起可考原画」；沒寫就空字串。
- experience：經驗要求，20 字內。頁面寫了年數（例「実務3年以上」）一定要保留年數。
- note：其他重要條件，30 字內（裁量労働、試用期間、計酬細節等）。
- deadline：應徵截止日，格式 YYYY-MM-DD（「2026年5月10日まで」→ 2026-05-10）。期間就填最後一天。沒寫、隨時受付、或只寫「定員になり次第」就 null。入社日、作業開始日不是截止日，不要填。
- location：勤務地，照頁面寫（例如「東京都杉並区」「大阪スタジオ」「在宅可」「東京・大阪」）。同一頁有不同勤務地的職缺要分開列。沒寫就空字串。
- source_url：這筆資訊來自哪個網址（從下面的「網址：」挑）。
- source_quote：從頁面原文「一字不改」複製最能支持薪資或招募條件的一句（60 字內）。PDF 或圖片則照圖上文字抄。
- 找不到任何 2D 作画職缺就回傳空的 jobs。絕對不要猜，也不要把別間公司的資訊混進來。

{pages}
"""


def _norm(s: str) -> str:
    return re.sub(r"[\s,，、。・:：()（）「」]", "", s)


BATCH_CHARS = int(os.environ.get("GEMINI_BATCH_CHARS", "60000"))
BATCH_MAX = int(os.environ.get("GEMINI_BATCH_MAX", "8"))


def batches(items: list[tuple[str, list[Page]]]):
    """把多間公司打包成一次呼叫，省每日次數額度。"""
    cur, size = [], 0
    for name, pages in items:
        n = sum(len(p.text) for p in pages) + 3000 * sum(bool(p.pdf or p.images) for p in pages)
        if cur and (size + n > BATCH_CHARS or len(cur) >= BATCH_MAX):
            yield cur
            cur, size = [], 0
        cur.append((name, pages))
        size += n
    if cur:
        yield cur


def extract_batch(batch: list[tuple[str, list[Page]]], api_key: str) -> dict[str, list[dict]]:
    blocks, files = [], []
    for name, pages in batch:
        blocks.append(f"## 公司：{name}")
        for p in pages:
            if p.text and p.text != "(PDF)":
                blocks.append(f"=== 網址：{p.url} ===\n{p.text}")
            else:
                blocks.append(f"=== 網址：{p.url} ===\n（內容見附件，附件標記：{name}）")
            if p.pdf or p.images:
                files.append({"text": f"以下附件屬於「{name}」，來自 {p.url}"})
            if p.pdf:
                files.append({"inline_data": {"mime_type": "application/pdf",
                                              "data": base64.b64encode(p.pdf).decode()}})
            for mime, b in p.images:
                files.append({"inline_data": {"mime_type": mime, "data": base64.b64encode(b).decode()}})
    today = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 9 * 3600))
    parts = [{"text": PROMPT.format(pages="\n\n".join(blocks), today=today)}] + files
    body = {
        "contents": [{"parts": parts}],
        "generationConfig": {"temperature": 0, "responseMimeType": "application/json",
                             "responseSchema": SCHEMA},
    }
    t0 = time.monotonic()
    data = _call(body, api_key)
    u = data.get("usageMetadata", {})
    chars = sum(len(b) for b in blocks)
    # 留下診斷用的數字（不印內容）：之後才分得出是輸入太大、想太久，還是伺服器塞車
    print(f"    {data.get('modelVersion', '?')}：{len(batch)} 間、{chars} 字、附件 {len(files)}、"
          f"輸入 {u.get('promptTokenCount', '?')}、思考 {u.get('thoughtsTokenCount', 0)}、"
          f"輸出 {u.get('candidatesTokenCount', '?')} token、{time.monotonic() - t0:.0f} 秒", flush=True)
    raw = json.loads(data["candidates"][0]["content"]["parts"][0]["text"])
    by_name = {r.get("studio", ""): r.get("jobs", []) for r in raw.get("studios", [])}

    out: dict[str, list[dict]] = {}
    for name, pages in batch:
        if name not in by_name:
            continue  # 模型漏掉這間，留到下次
        texts = {p.url: _norm(p.text) for p in pages}
        jobs = []
        for j in by_name[name]:
            try:
                job = Job(**j)
            except ValidationError:
                continue
            if job.source_url not in texts:  # 防止別間公司的資訊混進來
                continue
            q = _norm(job.source_quote)
            # 摘錄要出現在「它說的那一頁」；PDF、圖片上的字對不到，照實標未驗證
            job.quote_verified = bool(q) and q in texts[job.source_url]
            jobs.append(job.model_dump())
        if by_name[name] and not jobs:
            INVALID.add(name)  # 模型有回職缺，但全部格式不對：這是抽取失敗，不是「沒有職缺」
            continue
        out[name] = jobs
    return out


INVALID: set[str] = set()


def split(batch: list) -> list[list]:
    """失敗的包拆成兩半再試，讓一次失敗只影響一半的公司。"""
    if len(batch) <= 1:
        return [batch]
    h = len(batch) // 2
    return [batch[:h], batch[h:]]


class QuotaExceeded(RuntimeError):
    """今天的免費額度用完了，剩下的公司留到下次。"""


def _call(body: dict, api_key: str) -> dict:
    while True:
        try:
            return _call_model(MODELS[0], body, api_key)
        except QuotaExceeded:
            if len(MODELS) == 1:
                raise
            print(f"  {MODELS[0]} 今天額度用完，改用 {MODELS[1]}", flush=True)
            MODELS.pop(0)
        except (httpx.TimeoutException, httpx.HTTPStatusError) as e:
            # 第一順位的模型塞車（503、逾時）時，這一包先交給下一個模型，不要整包放棄
            busy = isinstance(e, httpx.TimeoutException) or e.response.status_code >= 500
            if len(MODELS) == 1 or not busy:
                raise
            print(f"  {MODELS[0]} 沒回應（{type(e).__name__}），這一包改用 {MODELS[1]}", flush=True)
            return _call_model(MODELS[1], body, api_key)


def _call_model(model: str, body: dict, api_key: str) -> dict:
    url = API.format(m=model)
    for attempt in range(3):
        if attempt:
            time.sleep(15 * attempt)  # 最後一次失敗後不再空等
        r = httpx.post(url, json=body, headers={"x-goog-api-key": api_key}, timeout=180)
        if r.status_code == 429:
            print(f"  Gemini 429：{r.text[:300]}", flush=True)
            if "PerDay" in r.text or "per day" in r.text.lower():
                raise QuotaExceeded(r.text[:200])
            continue
        if r.status_code in (500, 502, 503, 504):
            continue
        if r.status_code >= 400:
            print(f"  Gemini {r.status_code}：{r.text[:300]}", flush=True)
        r.raise_for_status()
        time.sleep(GAP_SECONDS)
        return r.json()
    r.raise_for_status()
    raise RuntimeError("Gemini 重試三次都失敗")


CLOSED = re.compile(
    r"(?:募集|受付|応募|エントリー)[^。]{0,15}?(?:終了|締め?切り?)(?:いた)?し?(?:ました|ております|となりました)"
    r"|募集.{0,8}(?:おりません|いません|ありません)")
ANIMATOR = re.compile(r"アニメーター|作画|動画|原画")
# 公告點名了哪些職種；只寫「アニメーター」「作画」就當作全部
ROLE_WORDS = {"動画": r"動画(?!検査|チェック)|動画マン", "動検": r"動画検査|動検|動画チェック",
              "二原・LO": r"第二原画|二原|レイアウト", "原画": r"(?<!第二)原画", "作監": r"作画監督|作監"}


def closure_notice(job: dict, page_text: str) -> str:
    """頁面上有點名這個職缺的「募集終了」公告就回傳那一行，沒有就回傳空字串。

    模型偶爾會忽略頁首的終了公告，這裡用固定規則再擋一次。
    """
    for line in page_text.splitlines():
        line = line.strip()
        if len(line) > 120 or not CLOSED.search(line):
            continue
        if not ANIMATOR.search(line):
            continue  # 沒點名作画職的公告可能是在講別的職種，交給模型判斷
        # 「動画の募集は終了しました。原画は募集中です」：只看結束那一句點名的對象與職種
        closed_part = " ".join(c for c in re.split(r"[。！!]", line) if CLOSED.search(c)) or line
        if "新卒" in closed_part and job["target"] == "中途":
            continue
        if re.search(r"中途|キャリア|経験者", closed_part) and job["target"] in ("新卒", "新卒・既卒"):
            continue
        named = [r for r, pat in ROLE_WORDS.items() if re.search(pat, closed_part)]
        if named and job["role"] not in named:
            continue
        return line
    return ""
