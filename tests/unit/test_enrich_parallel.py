"""Stage ⑤ pass 2/3 overlap HTTP latency without changing results.

Only a real `HttpClient` may be hit concurrently: scripted test clients answer
positionally, so they must stay sequential.
"""

from __future__ import annotations

import dataclasses
import threading
import time

import httpx

from radar.enrich import (
    RequestBudget,
    enrich_companies,
    enrich_workers,
    hydrate_missing_ages,
    parallel_fetch_enabled,
)
from radar.fetch.http import HttpClient
from radar.fetch.ratelimit import RateLimiter
from radar.store.db import Db
from tests.factories import registry_company, store_company


class _FastLimiter(RateLimiter):
    def acquire(self, host: str, *, sleep=time.sleep) -> float:
        return 0.0


class _ChTransport:
    def __init__(self, *, delay: float = 0.0, officers: int = 2) -> None:
        self.delay = delay
        self.officers = officers
        self.lock = threading.Lock()
        self.active = 0
        self.max_active = 0
        self.urls: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        with self.lock:
            self.urls.append(str(request.url))
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            if self.delay:
                time.sleep(self.delay)
            return self._respond(request.url.path)
        finally:
            with self.lock:
                self.active -= 1

    def _respond(self, path: str) -> httpx.Response:
        parts = [p for p in path.split("/") if p]
        if parts[0] == "officers":
            total = 4 if parts[1].endswith("-a") else 1
            return httpx.Response(200, json={"total_results": total, "items": []})
        if parts[0] != "company":
            return httpx.Response(404)
        number = parts[1]
        if len(parts) >= 3 and parts[2] == "officers":
            return httpx.Response(200, json={"items": [
                {
                    "name": f"OFFICER{index}, Test",
                    "officer_role": "director",
                    "appointed_on": "2026-01-05",
                    "links": {"officer": {
                        "appointments":
                            f"/officers/off-{number}-{chr(97 + index)}/appointments",
                    }},
                }
                for index in range(self.officers)
            ]})
        if len(parts) >= 3 and parts[2] == "persons-with-significant-control":
            return httpx.Response(200, json={"items": [{
                "name": "Test Officer0",
                "kind": "individual-person-with-significant-control",
                "natures_of_control": ["ownership-of-shares-75-to-100-percent"],
            }]})
        if len(parts) >= 3 and parts[2] == "filing-history":
            return httpx.Response(200, json={"items": []})
        return httpx.Response(200, json={"date_of_creation": "2025-04-02"})


def _client(transport: _ChTransport) -> HttpClient:
    return HttpClient(
        transport=httpx.MockTransport(transport),
        limiter=_FastLimiter(),
        obey_robots=False,
        sleep=lambda _: None,
    )


def _fresh_db() -> Db:
    conn = Db(":memory:")
    conn.migrate()
    return conn


def _seed(db: Db, count: int = 4) -> None:
    for index in range(count):
        store_company(db, registry_company(
            id=f"co-{index:02d}",
            canonical_name=f"Parallel Co {index} Ltd",
            norm_key=f"parallelco{index}ltd",
            companies_house_no=f"{15_000_000 + index}",
            age_months=5,
        ))


def _snapshot(db: Db):
    companies = [tuple(row) for row in db.query(
        "SELECT id, companies_house_no, enriched_at IS NOT NULL, officer_count, "
        "has_share_issue FROM company ORDER BY id")]
    founders = [tuple(row) for row in db.query(
        "SELECT company_id, name, norm_name, role, is_psc, appointed_on, "
        "prior_appointments, source_url FROM founder ORDER BY id")]
    return companies, founders


def _run(db: Db, transport: _ChTransport, limit: int = 200):
    result = enrich_companies(
        db, _client(transport), api_key="k", budget=RequestBudget(limit=limit),
    )
    return result, _snapshot(db)


def test_parallel_fetch_helper_gates():
    class Sub(HttpClient):
        pass

    sub = Sub(transport=httpx.MockTransport(lambda request: httpx.Response(404)),
              obey_robots=False, limiter=_FastLimiter())
    assert parallel_fetch_enabled(sub, 4) is True
    assert parallel_fetch_enabled(sub, 1) is False
    assert parallel_fetch_enabled(object(), 4) is False
    assert parallel_fetch_enabled(_FakeHttp(), 4) is False


def test_workers_env_is_clamped_and_falls_back(monkeypatch):
    monkeypatch.delenv("RADAR_ENRICH_WORKERS", raising=False)
    assert enrich_workers() == 4
    monkeypatch.setenv("RADAR_ENRICH_WORKERS", "0")
    assert enrich_workers() == 1
    monkeypatch.setenv("RADAR_ENRICH_WORKERS", "3")
    assert enrich_workers() == 3
    monkeypatch.setenv("RADAR_ENRICH_WORKERS", "nonsense")
    assert enrich_workers() == 4


def test_concurrent_http_fetches_are_overlapped(db, monkeypatch):
    monkeypatch.setenv("RADAR_ENRICH_WORKERS", "4")
    _seed(db, 6)
    transport = _ChTransport(delay=0.02)
    started = time.monotonic()
    result, _ = _run(db, transport)
    elapsed = time.monotonic() - started

    assert result.enriched == 6
    assert transport.max_active >= 2, "HTTP latency was not overlapped"
    assert transport.max_active <= 4, "worker pool must stay bounded"
    assert len(transport.urls) == 6 + 12 + 12
    assert elapsed < 0.6, f"serial would take ~{0.02 * 30:.2f}s, took {elapsed:.2f}s"


def test_parallel_results_budget_and_founders_match_sequential(monkeypatch):
    sequential_db, parallel_db = _fresh_db(), _fresh_db()
    try:
        _seed(sequential_db, 5)
        _seed(parallel_db, 5)
        seq_transport, par_transport = _ChTransport(), _ChTransport()

        monkeypatch.setenv("RADAR_ENRICH_WORKERS", "1")
        seq_result, seq_snapshot = _run(sequential_db, seq_transport)
        monkeypatch.setenv("RADAR_ENRICH_WORKERS", "4")
        par_result, par_snapshot = _run(parallel_db, par_transport)

        assert par_result == seq_result
        assert par_result.budget_spent == seq_result.budget_spent
        assert par_snapshot == seq_snapshot
        assert par_transport.max_active == 1
        assert sorted(par_transport.urls) == sorted(seq_transport.urls)
        assert any(
            row[0] == "co-00" and row[1] == "Test Officer0" and row[4] == 1
            and row[6] == 3
            for row in par_snapshot[1]
        )
    finally:
        sequential_db.close()
        parallel_db.close()


def test_budget_capped_pass2_and_pass3_match_sequential(monkeypatch):
    """Four officers per company so pass 3 is cut mid-row by the budget."""
    sequential_db, parallel_db = _fresh_db(), _fresh_db()
    try:
        _seed(sequential_db, 3)
        _seed(parallel_db, 3)
        seq_transport = _ChTransport(delay=0.01, officers=4)
        par_transport = _ChTransport(delay=0.01, officers=4)

        monkeypatch.setenv("RADAR_ENRICH_WORKERS", "1")
        seq_result, seq_snapshot = _run(sequential_db, seq_transport, limit=12)
        monkeypatch.setenv("RADAR_ENRICH_WORKERS", "4")
        par_result, par_snapshot = _run(parallel_db, par_transport, limit=12)

        assert par_result == seq_result
        assert par_result.budget_spent == 12
        assert par_result.enriched < 3, "pass 3 should have been cut by the budget"
        assert par_snapshot == seq_snapshot
        assert sorted(par_transport.urls) == sorted(seq_transport.urls)
        assert par_transport.max_active >= 2
    finally:
        sequential_db.close()
        parallel_db.close()


def _seed_undated(db: Db, count: int = 6) -> None:
    for index in range(count):
        store_company(db, registry_company(
            id=f"undated-{index:02d}",
            canonical_name=f"Undated Co {index} Ltd",
            norm_key=f"undatedco{index}ltd",
            companies_house_no=f"{16_000_000 + index}",
            discovery_route="grant",
            incorporated_on=None,
            stage=None,
        ))
    db.execute("UPDATE company SET last_seen = '2026-01-01T00:00:00Z'")


def _pass0_snapshot(db: Db):
    companies = [tuple(row) for row in db.query(
        "SELECT id, incorporated_on, age_source, hq_postcode, hq_city "
        "FROM company ORDER BY id")]
    signals = [tuple(row) for row in db.query(
        "SELECT company_id, kind, occurred_on FROM signal "
        "ORDER BY company_id, id")]
    meta = [tuple(row) for row in db.query(
        "SELECT key FROM _meta WHERE key LIKE 'ch_profile_checked:%' ORDER BY key")]
    return companies, signals, meta


def test_pass0_profile_hydration_overlaps_and_matches_sequential(monkeypatch):
    sequential_db, parallel_db = _fresh_db(), _fresh_db()
    try:
        _seed_undated(sequential_db, 6)
        _seed_undated(parallel_db, 6)
        seq_transport = _ChTransport(delay=0.02)
        par_transport = _ChTransport(delay=0.02)

        monkeypatch.setenv("RADAR_ENRICH_WORKERS", "1")
        seq_budget = RequestBudget(limit=4)
        seq_result = hydrate_missing_ages(
            sequential_db, _client(seq_transport), api_key="k", budget=seq_budget,
        )
        monkeypatch.setenv("RADAR_ENRICH_WORKERS", "4")
        par_budget = RequestBudget(limit=4)
        par_result = hydrate_missing_ages(
            parallel_db, _client(par_transport), api_key="k", budget=par_budget,
        )

        assert par_result == seq_result
        assert par_result.enrich_requests == 4
        assert par_result.ages_hydrated == 4
        assert par_budget.spent == seq_budget.spent == 4
        assert _pass0_snapshot(parallel_db) == _pass0_snapshot(sequential_db)
        assert sorted(par_transport.urls) == sorted(seq_transport.urls)
        assert seq_transport.max_active == 1
        assert par_transport.max_active >= 2
    finally:
        sequential_db.close()
        parallel_db.close()


def test_pass0_fake_client_stays_sequential(db, monkeypatch):
    monkeypatch.setenv("RADAR_ENRICH_WORKERS", "4")
    _seed_undated(db, 3)
    http = _FakeHttp()
    budget = RequestBudget(limit=10)
    result = hydrate_missing_ages(db, http, api_key="k", budget=budget)
    assert result.enrich_requests == 3
    assert result.ages_hydrated == 3
    assert budget.spent == 3
    assert http.max_active == 1


class _FakeHttp:
    """Scripted client like the ones other tests inject."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.active = 0
        self.max_active = 0
        self.requests: list[str] = []

    def get(self, url, **kw):  # noqa: ARG002
        with self.lock:
            self.requests.append(url)
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            time.sleep(0.005)
            if "persons-with-significant-control" in url:
                return _Resp({"items": []})
            if "/appointments" in url:
                return _Resp({"total_results": 1, "items": []})
            if "/officers" in url:
                return _Resp({"items": [{
                    "name": "LOVELACE, Ada",
                    "officer_role": "director",
                    "appointed_on": "2026-01-05",
                    "links": {"officer": {
                        "appointments": "/officers/abc123/appointments",
                    }},
                }]})
            if "filing-history" in url:
                return _Resp({"items": []})
            return _Resp({"date_of_creation": "2025-04-02"})
        finally:
            with self.lock:
                self.active -= 1


class _Resp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status = status
        self.text = ""

    @property
    def ok(self):
        return 200 <= self.status < 400

    def json(self):
        return self._payload


def test_fake_client_still_runs_sequentially(db, monkeypatch):
    monkeypatch.setenv("RADAR_ENRICH_WORKERS", "4")
    _seed(db, 4)
    http = _FakeHttp()
    result = enrich_companies(
        db, http, api_key="k", budget=RequestBudget(limit=200),
    )
    assert result.enriched == 4
    assert http.max_active == 1, "non-HttpClient doubles must stay sequential"
    assert len(http.requests) == 4 + 8 + 4
