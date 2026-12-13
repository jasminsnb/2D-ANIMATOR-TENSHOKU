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

MODEL = os.environ.get("GEMINI_MODEL", "gemini-flash-latest")
API = "https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent"
GAP_SECONDS = float(os.environ.get("GEMINI_GAP", "6"))  # 免費額度每分鐘次數有限

ROLES = ["動画", "動検", "二原・LO", "原画"]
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
    source_url: str
    source_quote: str = ""
    quote_verified: bool = False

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


SCHEMA = {
    "type": "OBJECT",
    "properties": {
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
                    "source_url": {"type": "STRING"},
                    "source_quote": {"type": "STRING"},
                },
                "required": ["role", "status", "target", "contract", "pay_type", "source_url", "source_quote"],
            },
        }
    },
    "required": ["jobs"],
}

PROMPT = """你是日本動畫業界的招募資訊整理員。以下是「{name}」的招募相關頁面（可能有多頁、PDF 或圖片）。
請只根據頁面上寫的事實，列出 2D 作画職缺（動画、動検、二原・LO、原画）。

規則：
- 一個職種一筆。「動画・原画」寫在同一個職缺裡就拆成兩筆。作監、演出、3DCG、製作進行、撮影、仕上、背景不要列。
- status：頁面明確在招＝◯；看不出是否還在招（例如很舊的頁面、只寫「隨時受理」）＝△；明寫募集終了或只有過去的資訊＝✕。
- target：中途（經驗者）、新卒、新卒・既卒、不限、不明。
- monthly_min_man：月收下限，單位萬日圓（月給 225,000 円 → 22.5）。年薪就除以 12。沒寫就 null。
- fixed_overtime_hours：固定残業（みなし残業）時數，沒寫就 null。
- promotion_training：升格或研修制度，10 字內，例如「有研修」「第3年起可考原画」；沒寫就空字串。
- experience：經驗要求，20 字內。
- note：其他重要條件，30 字內（裁量労働、試用期間、計酬細節等）。
- source_url：這筆資訊來自哪個網址（從下面的「網址：」挑）。
- source_quote：從頁面原文「一字不改」複製最能支持薪資或招募條件的一句（60 字內）。PDF 或圖片則照圖上文字抄。
- 找不到任何 2D 作画職缺就回傳空的 jobs。絕對不要猜。

{pages}
"""


def _norm(s: str) -> str:
    return re.sub(r"[\s,，、。・:：()（）「」]", "", s)


def extract(name: str, pages: list[Page], api_key: str) -> list[dict]:
    parts: list[dict] = []
    blocks = []
    for p in pages:
        if p.text and p.text != "(PDF)":
            blocks.append(f"=== 網址：{p.url} ===\n{p.text}")
        else:
            blocks.append(f"=== 網址：{p.url} ===\n（內容見附件）")
    parts.append({"text": PROMPT.format(name=name, pages="\n\n".join(blocks))})
    for p in pages:
        if p.pdf:
            parts.append({"inline_data": {"mime_type": "application/pdf",
                                          "data": base64.b64encode(p.pdf).decode()}})
        for mime, b in p.images:
            parts.append({"inline_data": {"mime_type": mime, "data": base64.b64encode(b).decode()}})

    body = {
        "contents": [{"parts": parts}],
        "generationConfig": {"temperature": 0, "responseMimeType": "application/json",
                             "responseSchema": SCHEMA},
    }
    data = _call(body, api_key)
    raw = json.loads(data["candidates"][0]["content"]["parts"][0]["text"])

    all_text = _norm(" ".join(p.text for p in pages))
    has_binary = any(p.pdf or p.images for p in pages)
    jobs = []
    for j in raw.get("jobs", []):
        try:
            job = Job(**j)
        except ValidationError:
            continue
        q = _norm(job.source_quote)
        job.quote_verified = bool(q) and (q in all_text or has_binary)
        jobs.append(job.model_dump())
    return jobs


class QuotaExceeded(RuntimeError):
    """今天的免費額度用完了，剩下的公司留到下次。"""


def _call(body: dict, api_key: str) -> dict:
    url = API.format(m=MODEL)
    for attempt in range(4):
        r = httpx.post(url, json=body, headers={"x-goog-api-key": api_key}, timeout=120)
        if r.status_code == 429:
            print(f"  Gemini 429：{r.text[:300]}", flush=True)
            if "PerDay" in r.text or "per day" in r.text.lower():
                raise QuotaExceeded(r.text[:200])
            time.sleep(min(60, 15 * (attempt + 1)))
            continue
        if r.status_code in (500, 503):
            time.sleep(10 * (attempt + 1))
            continue
        if r.status_code >= 400:
            print(f"  Gemini {r.status_code}：{r.text[:300]}", flush=True)
        r.raise_for_status()
        time.sleep(GAP_SECONDS)
        return r.json()
    r.raise_for_status()
    raise RuntimeError("Gemini 重試五次都失敗")
