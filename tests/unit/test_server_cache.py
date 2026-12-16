"""Caching around Today on the review server.

`build_today` is expensive and repeats work within a request and across
requests. These tests pin the cache key: same inputs reuse the answer, while a
local write, an external commit, or a config change recomputes it.
"""

from __future__ import annotations

import http.client
import json
import sqlite3
import threading
import time
from datetime import date
from http.server import ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest

from radar.render.sheet import sync_sheet
from radar.store.db import Db
from tests.fakes import FakeSheetGateway, seed_companies


@pytest.fixture
def server_db(tmp_path, monkeypatch):
    from prototype.server import _conn

    for name in ("SHEET_ID", "RADAR_SHEET_ID", "GOOGLE_SA_JSON"):
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "cache.db"
    setup = Db(str(path))
    setup.migrate()
    ids = seed_companies(setup, count=4, shortlist=4)
    sheet = FakeSheetGateway()
    sync_sheet(setup, gateway=sheet, today=date(2026, 8, 8))
    setup.execute("DELETE FROM config_snapshot")
    setup.close()
    conn = _conn(str(path))
    try:
        yield conn, str(path), ids
    finally:
        conn.close()


def _http(port: int, method: str, path: str, payload: dict | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        body = json.dumps(payload).encode() if payload is not None else None
        headers = {"Content-Type": "application/json"} if payload is not None else {}
        conn.request(method, path, body=body, headers=headers)
        response = conn.getresponse()
        raw = response.read()
    finally:
        conn.close()
    return response.status, json.loads(raw)


def test_repeated_build_today_calls_are_cached(server_db):
    from prototype.server import build_today

    conn, _, _ = server_db
    statements = [0]

    def count(_sql):
        statements[0] += 1

    conn.set_trace_callback(count)
    try:
        statements[0] = 0
        started = time.perf_counter()
        cold = build_today(conn, limit=10)
        cold_ms = (time.perf_counter() - started) * 1000
        cold_sql = statements[0]

        statements[0] = 0
        started = time.perf_counter()
        warm = build_today(conn, limit=10)
        warm_ms = (time.perf_counter() - started) * 1000
        warm_sql = statements[0]
    finally:
        conn.set_trace_callback(None)

    assert cold_sql > 10 and warm_sql <= 2
    assert warm_ms < 50 and warm_ms < cold_ms
    assert json.dumps(warm, default=str) == json.dumps(cold, default=str)


def test_a_local_write_through_the_connection_invalidates(server_db):
    from prototype.server import build_today, set_verdict

    conn, _, ids = server_db
    assert ids[0] in {c["company_id"] for c in build_today(conn)["companies"]}

    set_verdict(conn, ids[0], "not for me")

    assert ids[0] not in {c["company_id"] for c in build_today(conn)["companies"]}


def test_a_local_verdict_post_invalidates_and_api_today_reuses_the_cache(server_db):
    from prototype.server import make_handler

    conn, _, ids = server_db
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(conn))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        status, before = _http(server.server_port, "GET", "/api/today")
        assert status == 200
        assert ids[0] in {c["company_id"] for c in before["companies"]}
        status, again = _http(server.server_port, "GET", "/api/today")
        assert status == 200 and again == before

        status, saved = _http(server.server_port, "POST", "/api/verdict", {
            "company_id": ids[0], "verdict": "not for me",
        })
        assert status == 200 and saved["ok"] is True

        status, after = _http(server.server_port, "GET", "/api/today")
        assert status == 200
        assert ids[0] not in {c["company_id"] for c in after["companies"]}
    finally:
        server.shutdown()
        server.server_close()


def test_an_external_connection_write_invalidates_via_data_version(server_db):
    from prototype.server import build_today

    conn, path, ids = server_db
    assert ids[0] in {c["company_id"] for c in build_today(conn)["companies"]}

    other = sqlite3.connect(path)
    try:
        other.execute(
            "INSERT INTO daily_review(company_id, review_date, verdict, reviewed_at) "
            "VALUES (?,?,?,?)",
            (ids[0], date.today().isoformat(), "not for me", date.today().isoformat()),
        )
        other.commit()
    finally:
        other.close()

    assert ids[0] not in {c["company_id"] for c in build_today(conn)["companies"]}


def test_a_config_change_is_reflected_immediately(server_db):
    from radar.config.defaults import default_config
    from prototype.server import _config, build_today

    conn, _, _ = server_db
    assert len(build_today(conn)["companies"]) == 4

    changed = default_config().model_copy(deep=True)
    changed.funds[0].vehicles[0].one_liner = "Changed in the sheet"
    payload = json.dumps(changed.model_dump(mode="json", exclude={"errors"}))
    other = sqlite3.connect(server_db[1])
    try:
        other.execute(
            "INSERT INTO config_snapshot(config_hash, config_json, is_last_good, created_at) "
            "VALUES (?,?,1,?)",
            ("changed-hash", payload, "2026-08-08T00:00:00"),
        )
        other.commit()
    finally:
        other.close()

    assert _config(conn).funds[0].vehicles[0].one_liner == "Changed in the sheet"
    assert _config(conn) is _config(conn)
    assert build_today(conn)["companies"] == []


def test_fund_and_limit_are_keyed_separately(server_db):
    from prototype.server import build_today

    conn, _, _ = server_db
    everything = build_today(conn, limit=10)
    assert len(everything["companies"]) == 4

    one = build_today(conn, limit=1)
    assert len(one["companies"]) == 1

    focused = build_today(conn, limit=10, fund="dsw")
    assert focused["fund_filter"] == "dsw"
    assert {c["fund"] for c in focused["companies"]} <= {"dsw"}

    assert len(build_today(conn, limit=10)["companies"]) == 4
    assert len(build_today(conn, limit=10, fund="dsw")["companies"]) == len(focused["companies"])


@pytest.mark.parametrize("value", [
    None, "", "https://uktn.co.uk/story", "HTTP://Example.com/a", " http://x ",
    "http://", "http:///path", "http://?q", "http://#frag", "https:// ",
    "ftp://example.com", "//example.com", "http:/one-slash",
])
def test_is_http_url_matches_the_urlsplit_rule(value):
    from prototype.server import _is_http_url

    if value:
        parsed = urlsplit(str(value).strip())
        expected = parsed.scheme in {"http", "https"} and bool(parsed.netloc)
    else:
        expected = False
    assert _is_http_url(value) is expected
