"""不靠模型的固定規則：截止日、來源連不上、重複識別碼。每次執行都會重算。"""
from __future__ import annotations

import hashlib
import re
from datetime import date

DEADLINE_KEY = re.compile(r"締切|〆切|締め切り|締切り|応募期間|募集期間|受付期間|エントリー期間|応募期限|募集期限")
DATE = re.compile(r"(20\d{2})\s*[年./／-]\s*(\d{1,2})\s*[月./／-]\s*(\d{1,2})")


def deadlines(text: str) -> list[tuple[date, str]]:
    """找「締切」這類字樣旁邊（同一行或下一行）的日期。一段期間取最後一天。"""
    lines = [ln.strip() for ln in text.splitlines()]
    out: list[tuple[date, str]] = []
    for i, ln in enumerate(lines):
        if not DEADLINE_KEY.search(ln) or len(ln) > 200:
            continue
        found = DATE.findall(ln)
        ctx = ln
        if not found and i + 1 < len(lines) and len(lines[i + 1]) <= 120:
            found = DATE.findall(lines[i + 1])
            ctx = f"{ln} {lines[i + 1]}"
        if not found:
            continue
        y, m, d = (int(x) for x in found[-1])
        try:
            out.append((date(y, m, d), ctx))
        except ValueError:
            continue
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


def unique_keys(jobs: list[dict]) -> None:
    """同一間公司裡識別碼相同的職缺（例如同頁的東京與大阪）加上序號。"""
    seen: dict[str, int] = {}
    for j in jobs:
        n = seen.get(j["key"], 0) + 1
        seen[j["key"]] = n
        if n > 1:
            j["key"] = f"{j['key']}-{n}"
