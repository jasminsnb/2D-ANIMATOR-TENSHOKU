"""不連網、不叫模型的回歸測試。執行：python tests/test_rules.py（Actions 每次抓之前也會跑）。"""
from __future__ import annotations

import copy
import json
import sys
import tempfile
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import discover  # noqa: E402
import main  # noqa: E402
from extractor import closure_notice  # noqa: E402
from rules import exp_years, deadlines, expired, model_deadline_passed, outside_tokyo, skip_reason, unique_keys  # noqa: E402

TODAY = date(2026, 12, 16)
JOB = {"role": "動画", "target": "中途", "status": "◯", "deadline": "", "location": ""}
CASES: list = []


def case(fn):
    CASES.append(fn)
    return fn


# ---- 截止日 ----
@case
def deadline_past_is_closed():
    st, _ = expired(JOB, "応募締切：2026年11月30日", TODAY, False)
    assert st == "✕", st


@case
def deadline_future_stays_open():
    assert expired(JOB, "応募締切：2027年1月31日", TODAY, False)[0] == ""


@case
def deadline_range_uses_last_day():
    ds = deadlines("募集期間：2026年12月1日～12月31日")
    assert max(d for d, _ in ds) == date(2026, 12, 31), ds
    assert expired(JOB, "募集期間：2026年12月1日～12月31日", TODAY, False)[0] == ""


@case
def deadline_range_across_year():
    ds = deadlines("応募期間 2026年12月1日〜1月15日")
    assert max(d for d, _ in ds) == date(2027, 1, 15), ds


@case
def deadline_next_line():
    assert expired(JOB, "応募締切\n2026/10/01", TODAY, False)[0] == "✕"


@case
def deadline_only_for_shinsotsu_does_not_close_chuto():
    assert expired(JOB, "新卒採用 エントリー締切 2026年3月31日", TODAY, False)[0] == ""


@case
def deadline_mixed_targets_is_unsure():
    assert expired(JOB, "応募締切 2026年11月1日", TODAY, True)[0] == "△"


@case
def model_deadline():
    assert model_deadline_passed({**JOB, "deadline": "2026-12-01"}, TODAY)
    assert not model_deadline_passed({**JOB, "deadline": "2027-01-01"}, TODAY)
    assert not model_deadline_passed({**JOB, "deadline": ""}, TODAY)


# ---- 勤務地 ----
@case
def location_tokyo():
    for loc in ("東京都杉並区", "八王子市", "三鷹", "都内", "", "応相談"):
        assert outside_tokyo(loc) == "", loc


@case
def location_away():
    for loc in ("大阪市北区", "徳島県徳島市", "京都", "福岡"):
        assert outside_tokyo(loc), loc


@case
def location_remote_not_away():
    assert outside_tokyo("在宅可（全国）") == ""


# ---- 終了公告只管點名的職種、對象 ----
@case
def closure_names_role():
    assert closure_notice(JOB, "動画の募集は終了しました。")


@case
def closure_other_role_ignored():
    assert not closure_notice(JOB, "原画の募集は終了しました。動画は引き続き募集中です。")


@case
def closure_shinsotsu_ignored_for_chuto():
    assert not closure_notice(JOB, "新卒動画の募集は終了しました。")


@case
def closure_chuto_ignored_for_shinsotsu():
    assert not closure_notice({**JOB, "target": "新卒"}, "中途採用の動画募集は終了しました。")


# ---- 子頁：招募系統的公司邊界 ----
@case
def tenant_boundary():
    p = "https://hrmos.co/pages/abc/jobs"
    assert discover.allowed_link(p, "https://hrmos.co/pages/abc/jobs/123")
    assert not discover.allowed_link(p, "https://hrmos.co/pages/abcd/jobs/123")


@case
def same_site_and_ats_links():
    p = "https://www.example.co.jp/recruit/"
    assert discover.allowed_link(p, "https://recruit.example.co.jp/a")
    assert discover.allowed_link(p, "https://hrmos.co/pages/example/jobs/1")
    assert not discover.allowed_link(p, "https://other.co.jp/recruit")


@case
def norm_url_strips_tracking():
    assert discover.norm_url("https://a.jp/r/index.html?utm_source=x") == discover.norm_url("https://a.jp/r/")


# ---- 識別碼不重複 ----
@case
def keys_unique():
    jobs = [{"key": "a"}, {"key": "a"}, {"key": "b"}]
    unique_keys(jobs)
    assert len({j["key"] for j in jobs}) == 3, jobs


# ---- 變更紀錄 ----
class P:
    ok = True


def _events(prev_jobs, new_jobs, reread=("u",), migrated=()):
    with tempfile.TemporaryDirectory() as d:
        main.DATA = Path(d)
        (main.DATA / "events.json").write_text('{"events": []}', encoding="utf-8")
        main.load_json = lambda name, default: json.loads((Path(d) / name).read_text(encoding="utf-8"))
        old = {"X": {"name": "X", "prompt_version": "5", "jobs": prev_jobs}}
        rec = {"name": "X", "prompt_version": "5", "jobs": new_jobs,
               "_reread": set(reread), "_migrated": set(migrated)}
        main.write_events([rec], old, {"u": P()}, "2026-12-16 18:17")
        return [e["type"] for e in json.loads((Path(d) / "events.json").read_text(encoding="utf-8"))["events"]]


def _job(status, **kw):
    return {"key": "k", "role": "動画", "target": "中途", "contract": "契約社員", "status": status,
            "note": "", "source_url": "u", **kw}


@case
def events_close():
    assert _events([_job("◯")], [_job("✕")]) == ["結束"]


@case
def events_unsure_is_not_reopen():
    assert _events([_job("✕")], [_job("△")]) == []


@case
def events_reopen():
    assert _events([_job("✕")], [_job("◯")]) == ["重新開放"]


@case
def events_condition_change():
    assert _events([_job("◯", monthly_min_man=20)], [_job("◯", monthly_min_man=22)]) == ["條件變更"]


@case
def events_gone_only_when_reread():
    assert _events([_job("◯")], [], reread=("u",)) == ["消失"]
    assert _events([_job("◯")], [], reread=()) == []


@case
def events_skip_pages_reread_under_new_rules():
    # 規則改版重讀的頁只當基準：職種、條件被新規則改寫不算公司改條件
    assert _events([_job("◯", monthly_min_man=20)], [_job("◯", monthly_min_man=22)], migrated=("u",)) == []


@case
def events_see_status_change_after_copy():
    # 舊資料要深複製：改新的不能連舊的一起改，否則比不出差別
    prev = [_job("◯")]
    new = copy.deepcopy(prev)
    new[0]["status"] = "✕"
    assert prev[0]["status"] == "◯"
    assert _events(prev, new) == ["結束"]


# ---- R3：robots.txt 讀不到就不抓、失敗包拆半、格式全錯不算「沒職缺」、摘錄要在同一頁 ----
def _robots(status=200, body="", exc=None):
    import asyncio
    import httpx
    import crawler
    crawler.ROBOTS.clear()

    def handler(req):
        if exc:
            raise exc("x", request=req)
        return httpx.Response(status, text=body, headers={"content-type": "text/plain"})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await crawler._robots_ok(c, "https://a.jp/recruit/")
    return asyncio.run(go())


@case
def robots_rules():
    import httpx
    assert _robots(200, "User-agent: *\nDisallow: /recruit/") is False
    assert _robots(200, "User-agent: *\nDisallow: /x/") is True
    assert _robots(404) is True
    assert _robots(403) is False
    assert _robots(503) is None
    assert _robots(exc=httpx.ConnectTimeout) is None


@case
def split_batch():
    from extractor import split
    assert split([1, 2, 3, 4, 5, 6, 7, 8]) == [[1, 2, 3, 4], [5, 6, 7, 8]]
    assert split([1]) == [[1]]


def _fake_extract(jobs_json, pages):
    import extractor
    extractor.INVALID.clear()
    orig = extractor._call
    extractor._call = lambda body, key: {"candidates": [{"content": {"parts": [{"text": json.dumps(
        {"studios": [{"studio": "X", "jobs": jobs_json}]}, ensure_ascii=False)}]}}]}
    try:
        return extractor.extract_batch([("X", pages)], "k"), extractor.INVALID
    finally:
        extractor._call = orig


def _page(url, text):
    from crawler import Page
    return Page(url=url, ok=True, text=text, full=text)


@case
def invalid_jobs_are_not_empty():
    out, bad = _fake_extract([{"role": "不存在的職種"}], [_page("u1", "動画募集")])
    assert "X" not in out and "X" in bad, (out, bad)


@case
def quote_must_be_on_its_own_page():
    import extractor
    base = {"role": "動画", "status": "◯", "target": "中途", "contract": "契約社員", "pay_type": "固定月薪",
            "source_quote": "動画マン募集中", "note": ""}
    fields = set(extractor.Job.model_fields)
    j = {k: v for k, v in base.items() if k in fields}
    pages = [_page("u1", "動画マン募集中です"), _page("u2", "会社概要")]
    out, _ = _fake_extract([{**j, "source_url": "u2"}, {**j, "source_url": "u1"}], pages)
    got = {x["source_url"]: x["quote_verified"] for x in out.get("X", [])}
    assert got == {"u2": False, "u1": True}, (got, out)


@case
def relay_page_freshness():
    import main
    from datetime import datetime, timedelta
    with tempfile.TemporaryDirectory() as d:
        main.RELAY = Path(d)
        (Path(d) / "pages").mkdir()
        (Path(d) / "pages" / "a.html").write_text("<html><body><p>動画マン募集 月給22万円</p>" + "あ" * 300 +
                                               "</body></html>", encoding="utf-8")
        fresh = (datetime.now(main.JST) - timedelta(days=1)).strftime("%Y-%m-%d %H:%M")
        old = (datetime.now(main.JST) - timedelta(days=9)).strftime("%Y-%m-%d %H:%M")
        p = main.relay_page("u", {"file": "pages/a.html", "fetched_at": fresh}, "")
        assert p.ok and "動画マン募集" in p.full, p
        assert not main.relay_page("u", {"file": "pages/a.html", "fetched_at": old}, "").ok
        assert not main.relay_page("u", {}, "").ok


# ---- 送 AI 前的關鍵字過濾 ----
@case
def prefilter_keywords():
    assert skip_reason("制作進行 募集中 中途採用") == "頁面沒提到作画職"
    assert skip_reason("2027年3月卒業見込みの方 新卒採用 動画マン") == "頁面只有新卒招募"
    assert skip_reason("新卒採用・既卒可 動画マン") == ""
    assert skip_reason("動画マン 中途採用 契約社員") == ""
    assert skip_reason("アニメーター募集（経験者）") == ""
    assert skip_reason("動画編集スタッフ募集") == "頁面沒提到作画職"
    assert skip_reason("会社概要", has_attachment=True) == ""


@case
def experience_years():
    assert exp_years("実務3年以上又は同等") == 3
    assert exp_years("作画監督経験３年以上") == 3
    assert exp_years("制作会社で動画経験（1~3年程度）") == 1
    assert exp_years("1年未満可") == 0
    assert exp_years("未経験OK") == 0
    assert exp_years("不問") == 0
    assert exp_years("要経験") is None
    assert exp_years("") is None
    assert exp_years("2027年3月卒業見込み") == 0
    assert exp_years("商業用アニメ作画経験（動画〜原画不問）") is None
    assert exp_years("経験者、学歴不問") is None


if __name__ == "__main__":
    bad = 0
    for fn in CASES:
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            bad += 1
            print(f"✗ {fn.__name__}: {type(e).__name__} {e}")
    print(f"{len(CASES) - bad}/{len(CASES)} 通過")
    sys.exit(1 if bad else 0)
