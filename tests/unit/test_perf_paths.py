from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from types import SimpleNamespace

import httpx
import pytest

from radar.fetch.http import HttpClient
from radar.fetch.ratelimit import RateLimiter
from radar.sources.base import FetchContext, RawItem


def _fast_http(handler):
    return HttpClient(
        transport=httpx.MockTransport(handler),
        limiter=RateLimiter(default_delay=0.001),
        obey_robots=False,
        sleep=lambda _s: None,
        max_retries=0,
    )


class _Adapter:
    kind = "other"
    schedule = "daily"
    requires_browser = False

    def __init__(self, key, http, *, delay=0.0, boom=False):
        self.key = key
        self._http = http
        self._delay = delay
        self._boom = boom

    def fetch(self, ctx):
        if self._boom:
            raise RuntimeError("boom")
        self._http.get(f"https://{self.key}.example/feed")
        if self._delay:
            time.sleep(self._delay)
        return [RawItem(self.key, f"https://{self.key}.example/story", self.key,
                        date(2026, 9, 30), "Title", "Body", {})]


def test_parallel_fetch_overlaps_real_http_and_preserves_order():
    from radar.sources import fetch_all

    def handler(request):
        time.sleep(0.15)
        return httpx.Response(200, text="ok")

    http = _fast_http(handler)
    adapters = [_Adapter(f"s{i}", http) for i in range(4)]
    started = time.monotonic()
    result = fetch_all(FetchContext(http=http, config=None), adapters=adapters)
    elapsed = time.monotonic() - started

    assert elapsed < 0.45
    assert [s.key for s in result.sources] == [f"s{i}" for i in range(4)]
    assert [i.source_key for i in result.items] == [f"s{i}" for i in range(4)]
    assert all(s.status == "ok" for s in result.sources)


def test_parallel_fetch_isolates_one_failure():
    from radar.sources import fetch_all

    def handler(request):
        return httpx.Response(200, text="ok")

    http = _fast_http(handler)
    adapters = [_Adapter("a", http), _Adapter("b", http, boom=True), _Adapter("c", http)]
    result = fetch_all(FetchContext(http=http, config=None), adapters=adapters)

    assert [s.status for s in result.sources] == ["ok", "failed", "ok"]
    assert "boom" in result.sources[1].error
    assert [i.source_key for i in result.items] == ["a", "c"]


def test_fake_http_clients_stay_sequential():
    from radar.sources import _parallel_fetch_enabled

    class Fake:
        def get(self, *a, **kw):
            raise AssertionError

    assert _parallel_fetch_enabled(Fake()) is False


def test_extract_stage_parallel_preserves_order(monkeypatch, db, config):
    from radar import extract as extract_mod
    from radar import pipeline

    monkeypatch.setenv("RADAR_EXTRACT_WORKERS", "4")

    def fake_extract(item, ctx):
        time.sleep(0.15)
        return SimpleNamespace(is_usable=True, external_id=item.external_id)

    monkeypatch.setattr(extract_mod, "extract", fake_extract)
    llm = SimpleNamespace(concurrent_safe=True, model_id="fake")
    items = [RawItem("news", f"https://example.org/{n}", str(n), date(2026, 9, 30),
                     "Title", "Body", {}) for n in range(4)]

    started = time.monotonic()
    out = pipeline.extract_stage(items, config, use_llm=True, db=db, llm=llm)
    elapsed = time.monotonic() - started

    assert elapsed < 0.45
    assert [i.external_id for i in out] == ["0", "1", "2", "3"]
    assert [i.extraction.external_id for i in out] == ["0", "1", "2", "3"]


def test_extract_stage_sequential_for_unsafe_llm(monkeypatch, db, config):
    from radar import extract as extract_mod
    from radar import pipeline

    monkeypatch.setenv("RADAR_EXTRACT_WORKERS", "4")

    def fake_extract(item, ctx):
        time.sleep(0.12)
        return SimpleNamespace(is_usable=True, external_id=item.external_id)

    monkeypatch.setattr(extract_mod, "extract", fake_extract)
    llm = SimpleNamespace(concurrent_safe=False, model_id="fake")
    items = [RawItem("news", f"https://example.org/{n}", str(n), date(2026, 9, 30),
                     "Title", "Body", {}) for n in range(3)]

    started = time.monotonic()
    pipeline.extract_stage(items, config, use_llm=True, db=db, llm=llm)
    assert time.monotonic() - started >= 0.3


def test_run_llm_counts_concurrent_calls_exactly():
    from radar.pipeline import RunResult, _RunLLM

    class Client:
        model_id = "fake"

        def complete(self, **kwargs):
            time.sleep(0.01)
            return kwargs

    result = RunResult()
    llm = _RunLLM(Client(), result)
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda n: llm.complete(key=str(n), system="", user=""), range(24)))
    assert result.llm_calls == 24


def test_bulk_and_daily_agree_on_unqualified_old_registry_company(db, config):
    from radar.pipeline import _bulk_score_pass, score_company
    from tests.factories import registry_company, store_company

    today = date(2026, 8, 8)
    company = registry_company(age_months=60, canonical_name="Old Registry Co",
                               norm_key="oldregistryco")
    cid = store_company(db, company)

    assert score_company(db, cid, config, today=today) == 0
    assert db.scalar("SELECT qualified FROM company WHERE id = ?", (cid,)) == 0
    assert db.scalar("SELECT COUNT(*) FROM score WHERE company_id = ?", (cid,)) == 0

    bulk = _bulk_score_pass(db, config, today=today)
    assert cid not in bulk["shortlisted_ids"]
    assert db.scalar("SELECT qualified FROM company WHERE id = ?", (cid,)) == 0
    assert db.scalar("SELECT COUNT(*) FROM score WHERE company_id = ?", (cid,)) == 0


def test_db_serialises_concurrent_writers(tmp_path):
    from radar.store.db import Db

    db = Db(tmp_path / "concurrent.db")
    try:
        db.migrate()
        errors: list[BaseException] = []

        def work(n: int):
            try:
                for i in range(20):
                    db.execute(
                        "INSERT INTO _meta(key, value) VALUES (?, ?)",
                        (f"k{n}-{i}", str(i)),
                    )
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=work, args=(n,)) for n in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert not errors
        assert db.scalar("SELECT COUNT(*) FROM _meta WHERE key LIKE 'k%'") == 120
    finally:
        db.close()
