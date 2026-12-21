"""The review UI's write endpoints, over real HTTP (audit M-10 and M-12).

`prototype/server.py` sits behind Caddy Basic Auth. A browser re-sends cached
Basic credentials on a request another site triggers, so the write endpoints
have to tell "the page the person is looking at" from "a page they happen to
have open". These tests drive the real handler on a loopback socket (the
suite's socket guard allows loopback) with the headers a browser or a script
would send, including a forged cross-origin form post.

The same server carries `POST /api/undo`; its answers (`undone: true` only
once the stored state is really back) are pinned here too.
"""

from __future__ import annotations

import http.client
import json
import sqlite3
import threading
from dataclasses import dataclass
from datetime import date
from http.server import ThreadingHTTPServer
from typing import Any

import pytest

from radar.render.formatting import COMPANIES
from radar.render.sheet import mirror_verdict, sync_sheet
from radar.store.db import Db
from radar.verdict import record_verdict
from tests.fakes import FakeSheetGateway, seed_companies

@pytest.mark.parametrize("roles,manage_users", [
    ("authp/user authp/admin", True),
    ("authp/user authp/member", False),
    ("authp/user radar/writer", False),
    ("authp/user", False),
    ("admin", False),
    ("", False),
])
def test_dashboard_account_options(web, roles, manage_users):
    client = http.client.HTTPConnection("127.0.0.1", web.port)
    try:
        client.request("GET", "/dashboard?m=2026-08",
                       headers={"X-Token-User-Roles": roles})
        response = client.getresponse()
        page = response.read().decode()
        assert response.status == 200
        assert 'href="/auth/profile/"' in page
        assert "Change password" in page
        assert ('href="/admin#users"' in page) is manage_users
        assert ('href="/admin#ai-connection"' in page) is manage_users
        assert ('id="agentmail-connection"' in page) is manage_users
        assert ('id="monid-connection"' in page) is manage_users
        assert "{{ACCOUNT_MANAGEMENT}}" not in page
    finally:
        client.close()


VERDICT = "/api/verdict"
REVIEW_AGAIN = "/api/review-again"
UNDO = "/api/undo"


@dataclass
class Web:
    port: int
    path: str
    ids: list[str]
    sheet: FakeSheetGateway
    sheet_down: list[bool]        # [True] makes every Sheet call raise

    @property
    def host(self) -> str:
        return f"127.0.0.1:{self.port}"

    @property
    def origin(self) -> str:
        return f"http://{self.host}"

    def read(self, sql: str, params: tuple = ()) -> list[tuple]:
        conn = sqlite3.connect(self.path)
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def verdicts(self, cid: str) -> list[tuple]:
        return self.read(
            "SELECT value FROM user_field WHERE company_id = ? AND field = 'verdict'",
            (cid,))

    def markers(self) -> int:
        return self.read("SELECT COUNT(*) FROM daily_review")[0][0]

    def today_ids(self) -> set[str]:
        status, body = get(self, "/api/today")
        assert status == 200
        return {c["company_id"] for c in body["companies"]}


@pytest.fixture
def web(tmp_path, monkeypatch):
    from prototype.server import _conn, make_handler

    for name in ("SHEET_ID", "RADAR_SHEET_ID", "GOOGLE_SA_JSON"):
        monkeypatch.delenv(name, raising=False)

    path = tmp_path / "web.db"
    setup = Db(str(path))
    setup.migrate()
    ids = seed_companies(setup, count=3, shortlist=3)
    sheet = FakeSheetGateway()
    sync_sheet(setup, gateway=sheet, today=date(2026, 8, 8))
    # The render snapshots the config, after which Today only reads scores from
    # that config's hash; the seeded scores predate it. Drop it (as the
    # tests without a snapshot do) so the seeded queue is what Today serves.
    setup.execute("DELETE FROM config_snapshot")
    setup.close()

    conn = _conn(str(path))
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(conn))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield Web(server.server_port, str(path), ids, sheet, [False])
    finally:
        server.shutdown()
        server.server_close()
        conn.close()


@pytest.fixture
def sheet_on(web, monkeypatch):
    """Point the server's Sheet mirror at the fake spreadsheet."""
    monkeypatch.setenv("SHEET_ID", "scratch")
    monkeypatch.setenv("GOOGLE_SA_JSON", "/nonexistent.json")

    def mirror(company_id, verdict):
        if web.sheet_down[0]:
            raise ConnectionError("Sheets is unreachable")
        return mirror_verdict(company_id, verdict, gateway=web.sheet)

    monkeypatch.setattr("radar.render.sheet.mirror_verdict", mirror)
    return web


def request(web: Web, method: str, path: str, *, body: bytes | None = None,
            headers: dict[str, str] | None = None) -> tuple[int, Any]:
    conn = http.client.HTTPConnection("127.0.0.1", web.port, timeout=10)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        response = conn.getresponse()
        raw = response.read()
    finally:
        conn.close()
    try:
        return response.status, json.loads(raw)
    except ValueError:
        return response.status, raw


def get(web: Web, path: str) -> tuple[int, Any]:
    return request(web, "GET", path)


def post(web: Web, path: str, payload: Any = None, *, headers: dict[str, str] | None = None,
         content_type: str | None = "application/json",
         raw: bytes | None = None) -> tuple[int, Any]:
    head = {"Content-Type": content_type} if content_type else {}
    head.update(headers or {})
    body = raw if raw is not None else json.dumps(payload).encode()
    return request(web, "POST", path, body=body, headers=head)


def decide(web: Web, cid: str, verdict: str, **kwargs) -> tuple[int, Any]:
    return post(web, VERDICT, {"company_id": cid, "verdict": verdict}, **kwargs)


# ------------------------------------------------------ M-12: same-origin writes


CROSS_SITE = [
    pytest.param({"Sec-Fetch-Site": "cross-site"}, id="fetch-metadata-cross-site"),
    pytest.param({"Sec-Fetch-Site": "same-site"}, id="fetch-metadata-sibling-subdomain"),
    pytest.param({"Sec-Fetch-Site": "none"}, id="fetch-metadata-none"),
    pytest.param({"Sec-Fetch-Site": "cross-site", "Origin": "OWN"}, id="metadata-beats-origin"),
    pytest.param({"Origin": "https://evil.example"}, id="foreign-origin"),
    pytest.param({"Origin": "null"}, id="null-origin"),
    pytest.param({"Origin": "http://127.0.0.1:1"}, id="same-host-other-port"),
]

SAME_ORIGIN = [
    pytest.param({}, id="non-browser-client-sends-neither"),
    pytest.param({"Sec-Fetch-Site": "same-origin"}, id="fetch-metadata"),
    pytest.param({"Origin": "OWN"}, id="origin-matches-host"),
    pytest.param({"Origin": "OWN", "Sec-Fetch-Site": "same-origin"}, id="both"),
]


def _headers(web: Web, headers: dict[str, str]) -> dict[str, str]:
    return {k: (web.origin if v == "OWN" else v) for k, v in headers.items()}


@pytest.mark.parametrize("headers", CROSS_SITE)
def test_a_cross_site_verdict_post_is_refused_and_writes_nothing(web, headers):
    status, body = decide(web, web.ids[0], "not for me", headers=_headers(web, headers))

    assert status == 403 and "error" in body
    assert web.verdicts(web.ids[0]) == []
    assert web.markers() == 0


@pytest.mark.parametrize("headers", SAME_ORIGIN)
def test_a_same_origin_or_non_browser_verdict_post_is_accepted(web, headers):
    status, body = decide(web, web.ids[0], "not for me", headers=_headers(web, headers))

    assert status == 200 and body["ok"] is True
    assert web.verdicts(web.ids[0]) == [("not for me",)]


def test_a_forged_cross_origin_form_cannot_clear_todays_review_markers(web):
    """The audit's scenario: a hostile page auto-submits a form to
    /api/review-again. A form can only send urlencoded/multipart/text and no
    custom headers, and the browser labels it cross-site."""
    decide(web, web.ids[0], "unsure")
    decide(web, web.ids[1], "not for me")
    assert web.markers() == 2

    forged = post(
        web, REVIEW_AGAIN, content_type="application/x-www-form-urlencoded", raw=b"",
        headers={"Sec-Fetch-Site": "cross-site", "Origin": "https://evil.example"})

    assert forged[0] == 403
    assert web.markers() == 2


def test_review_again_needs_a_json_content_type_even_without_a_body(web):
    """The old endpoint cleared the markers for any body-less POST."""
    decide(web, web.ids[0], "unsure")

    for content_type in (None, "text/plain", "application/x-www-form-urlencoded"):
        status, body = post(web, REVIEW_AGAIN, content_type=content_type, raw=b"")
        assert status == 415, content_type
        assert "application/json" in body["error"]
    assert web.markers() == 1

    status, body = post(web, REVIEW_AGAIN, {})
    assert status == 200 and body == {"ok": True, "reset_count": 1}
    assert web.markers() == 0


def test_review_again_from_another_origin_is_refused_even_as_json(web):
    decide(web, web.ids[0], "unsure")

    status, _ = post(web, REVIEW_AGAIN, {}, headers={"Origin": "https://evil.example"})

    assert status == 403
    assert web.markers() == 1


@pytest.mark.parametrize("content_type", [
    None, "text/plain", "application/x-www-form-urlencoded", "multipart/form-data",
])
def test_verdict_post_must_be_json(web, content_type):
    body = json.dumps({"company_id": web.ids[0], "verdict": "unsure"}).encode()

    status, _ = post(web, VERDICT, content_type=content_type, raw=body)

    assert status == 415
    assert web.verdicts(web.ids[0]) == []


def test_json_content_type_with_a_charset_is_accepted(web):
    status, _ = decide(web, web.ids[0], "unsure",
                       headers={"Content-Type": "application/json; charset=utf-8"})
    assert status == 200


@pytest.mark.parametrize("raw", [b"{not json", b"[1, 2]", b'"text"', b"\xff\xfe"])
def test_a_malformed_body_is_a_400_not_a_crash(web, raw):
    status, body = post(web, VERDICT, raw=raw)
    assert status == 400 and "error" in body
    assert web.markers() == 0


def test_a_non_string_company_id_is_a_400(web):
    status, _ = post(web, VERDICT, {"company_id": ["x"], "verdict": "unsure"})
    assert status == 400


def test_unknown_post_routes_still_404(web):
    assert post(web, "/api/nonsense", {})[0] == 404


def test_reads_are_not_gated(web):
    """Only writes are same-origin-checked: the page and its API stay GETtable
    with any headers (the guide, curl, Caddy health checks)."""
    assert request(web, "GET", "/api/today",
                   headers={"Sec-Fetch-Site": "cross-site"})[0] == 200


# ------------------------------------------------------------- M-10: POST /api/undo


def test_undo_restores_the_stored_verdict_and_returns_the_card_to_the_queue(web):
    cid = web.ids[0]
    status, saved = decide(web, cid, "not for me")
    assert status == 200 and isinstance(saved["undo_id"], str) and saved["undo_id"]
    assert web.verdicts(cid) == [("not for me",)]
    assert cid not in web.today_ids()

    status, body = post(web, UNDO, {"undo_id": saved["undo_id"], "company_id": cid})

    assert status == 200
    assert body["undone"] is True and body["kept_count"] == 0
    assert web.verdicts(cid) == []
    assert web.markers() == 0
    assert cid in web.today_ids()


def test_undo_gives_back_the_kept_count(web):
    _, first = decide(web, web.ids[0], "worth contacting")
    _, second = decide(web, web.ids[1], "unsure")
    assert second["kept_count"] == 2

    status, body = post(web, UNDO, {"undo_id": second["undo_id"], "company_id": web.ids[1]})

    assert status == 200 and body["kept_count"] == 1
    assert web.verdicts(web.ids[0]) == [("worth contacting",)]
    assert first["undo_id"] != second["undo_id"]


def test_an_undo_can_only_be_used_once(web):
    cid = web.ids[0]
    _, saved = decide(web, cid, "unsure")
    ask = {"undo_id": saved["undo_id"], "company_id": cid}
    assert post(web, UNDO, ask)[0] == 200

    decide(web, cid, "not for me")            # decided again afterwards
    status, body = post(web, UNDO, ask)       # the old token must not reach it

    assert status == 404 and body["reason"] == "unknown_or_expired"
    assert web.verdicts(cid) == [("not for me",)]


@pytest.mark.parametrize("ask", [
    {"undo_id": "no-such-token", "company_id": "OWN"},
    {"undo_id": "TOKEN", "company_id": "someone-else"},
])
def test_undo_with_an_unknown_or_foreign_token_changes_nothing(web, ask):
    cid = web.ids[0]
    _, saved = decide(web, cid, "not for me")
    ask = {k: (saved["undo_id"] if v == "TOKEN" else cid if v == "OWN" else v)
           for k, v in ask.items()}

    status, _ = post(web, UNDO, ask)

    assert status == 404
    assert web.verdicts(cid) == [("not for me",)]


def test_undo_is_refused_when_the_verdict_changed_since(web):
    """Telegram (`founder-radar decide`) or a Sheet edit got there after the
    page: undoing must not put the older choice over the newer one."""
    cid = web.ids[0]
    _, saved = decide(web, cid, "not for me")
    other = sqlite3.connect(web.path)
    try:
        record_verdict(other, cid, "worth contacting")
    finally:
        other.close()

    status, body = post(web, UNDO, {"undo_id": saved["undo_id"], "company_id": cid})

    assert status == 409 and body["reason"] == "changed"
    assert web.verdicts(cid) == [("worth contacting",)]


def test_undo_is_refused_from_another_origin(web):
    cid = web.ids[0]
    _, saved = decide(web, cid, "not for me")

    status, _ = post(web, UNDO, {"undo_id": saved["undo_id"], "company_id": cid},
                     headers={"Sec-Fetch-Site": "cross-site"})

    assert status == 403
    assert web.verdicts(cid) == [("not for me",)]


def test_undo_requires_both_fields(web):
    assert post(web, UNDO, {"company_id": web.ids[0]})[0] == 400
    assert post(web, UNDO, {"undo_id": "x"})[0] == 400


# ----------------------------------------------------- undo and the Google Sheet


def _z(web: Web, cid: str) -> str:
    return web.sheet.at(COMPANIES, web.sheet.row_of(COMPANIES, cid), "Z")


def test_undo_clears_the_sheet_cell_a_first_decision_wrote(web, sheet_on):
    cid = web.ids[0]
    _, saved = decide(web, cid, "not for me")
    assert saved["sheet_sync"] == "synced" and _z(web, cid) == "not for me"

    status, body = post(web, UNDO, {"undo_id": saved["undo_id"], "company_id": cid})

    assert status == 200 and body["sheet_sync"] == "synced"
    assert _z(web, cid) == ""
    assert web.verdicts(cid) == []


def test_undo_puts_the_earlier_verdict_back_in_the_sheet_too(web, sheet_on):
    cid = web.ids[0]
    _, first = decide(web, cid, "unsure")
    assert _z(web, cid) == "unsure"
    _, second = decide(web, cid, "not for me")
    assert _z(web, cid) == "not for me"

    status, _ = post(web, UNDO, {"undo_id": second["undo_id"], "company_id": cid})

    assert status == 200
    assert _z(web, cid) == "unsure"
    assert web.verdicts(cid) == [("unsure",)]


def test_undo_changes_nothing_if_the_sheet_cannot_be_restored(web, sheet_on):
    """The Sheet wins the next sync, so restoring SQLite while the Sheet still
    holds the undone verdict would bring it straight back. Refuse instead, and
    let a retry succeed once the Sheet is reachable."""
    cid = web.ids[0]
    _, saved = decide(web, cid, "not for me")
    ask = {"undo_id": saved["undo_id"], "company_id": cid}

    web.sheet_down[0] = True
    status, body = post(web, UNDO, ask)

    assert status == 502 and body["reason"] == "sheet_unavailable"
    assert web.verdicts(cid) == [("not for me",)]
    assert web.markers() == 1
    assert _z(web, cid) == "not for me"

    web.sheet_down[0] = False
    assert post(web, UNDO, ask)[0] == 200
    assert web.verdicts(cid) == [] and _z(web, cid) == ""


def test_undo_skips_the_sheet_when_the_decision_never_reached_it(web, sheet_on):
    """A decision made during a Sheets outage left Z untouched, so its undo has
    nothing to restore there and must not fail just because the outage lasts."""
    cid = web.ids[0]
    web.sheet_down[0] = True
    _, saved = decide(web, cid, "not for me")
    assert saved["sheet_sync"] == "failed"

    status, body = post(web, UNDO, {"undo_id": saved["undo_id"], "company_id": cid})

    assert status == 200 and body["sheet_sync"] == "skipped"
    assert web.verdicts(cid) == []


@pytest.mark.parametrize("path,active", [
    ("/?fund=all", "today"), ("/kept", "kept"), ("/dashboard?m=2026-10", "dashboard"),
    ("/admin", "admin"), ("/help", "help"), ("/ops", "help"),
    ("/onboarding", "onboarding"),
])
def test_shared_navigation(web, path, active):
    from selectolax.parser import HTMLParser

    client = http.client.HTTPConnection("127.0.0.1", web.port)
    try:
        client.request("GET", path)
        response = client.getresponse()
        assert response.status == 200
        doc = HTMLParser(response.read().decode())
        links = doc.css(".site-header nav a")
        assert [a.attributes["href"] for a in links] == [
            "/", "/kept", "/dashboard", "/admin", "/onboarding", "/help",
        ]
        assert [a.attributes["data-testid"] for a in links
                if a.attributes.get("aria-current") == "page"] == [f"nav-{active}"]
        assert len(doc.css("#kept-badge")) == 1
    finally:
        client.close()


@pytest.mark.parametrize("roles,allowed", [
    ("authp/user authp/admin", True), ("authp/user", False),
    ("authp/user radar/writer", False), ("", False),
])
def test_users_page_is_admin_only(web, roles, allowed):
    headers = {"X-Token-User-Roles": roles}
    _, header = request(web, "GET", "/", headers=headers)
    assert (b'data-testid="nav-users"' in header) is allowed
    assert b'href="/issues"' not in header
    _, control_room = request(web, "GET", "/admin", headers=headers)
    assert (b'data-testid="tab-users"' in control_room) is allowed
    assert (b'id="users-create"' in control_room) is allowed
    for path in ("/users", "/users.html"):
        status, page = request(web, "GET", path, headers=headers)
        assert status == (200 if allowed else 403)
        assert (b'/auth/api/server/' in page) is allowed
    assert get(web, "/issues")[0] == get(web, "/issues.html")[0] == 404


def test_writer_can_review_but_cannot_manage_infrastructure(web):
    reader = {"X-Token-User-Roles": "authp/user"}
    writer = {"X-Token-User-Roles": "authp/user radar/writer"}
    assert decide(web, web.ids[0], "unsure", headers=reader)[0] == 403
    assert decide(web, web.ids[0], "unsure", headers=writer)[0] == 200
    for headers in [reader, writer]:
        for path in ("/api/admin/codex/connect", "/api/admin/backups/restore"):
            assert post(web, path, {}, headers=headers)[0] == 403


def test_codex_device_code_is_visible_only_to_administrators(web, monkeypatch):
    monkeypatch.setattr("prototype.server.codex_auth_response", lambda action: (200, {
        "status": "pending", "user_code": "TEST-CODE",
        "verification_uri": "https://auth.openai.com/codex/device", "expires_at": 123,
    }))
    for role in ("authp/admin", "radar/writer", "authp/member"):
        status, body = request(web, "GET", "/api/admin/codex", headers={
            "X-Token-User-Roles": f"authp/user {role}",
        })
        assert status == 200
        assert body["status"] == "pending"
        assert ("user_code" in body) is (role == "authp/admin")
        assert ("verification_uri" in body) is (role == "authp/admin")
        assert ("expires_at" in body) is (role == "authp/admin")


def test_dashboard_connections_require_admin_and_store_verified_keys_privately(web, monkeypatch, tmp_path):
    from radar.admin import integrations

    monkeypatch.setenv("RADAR_INTEGRATIONS_DIR", str(tmp_path))
    calls = []

    def provider(base, path, *, key):
        calls.append((base, path, key))
        if key == "invalid-key":
            raise integrations.IntegrationError("The provider rejected this key.")
        return {"inbox_id": "radar@agentmail.to"}

    monkeypatch.setattr(integrations, "_request", provider)
    admin = {"X-Token-User-Roles": "authp/user authp/admin"}
    member = {"X-Token-User-Roles": "authp/user radar/writer"}
    path = "/api/admin/integrations/agentmail"
    body = {"api_key": "valid-test-key", "inbox": "radar@agentmail.to"}
    assert request(web, "GET", path, headers=member)[0] == 403
    assert request(web, "GET", path + "/connect", headers=admin)[0] == 404
    assert post(web, path + "/connect", body, headers=member)[0] == 403
    assert post(web, path + "/connect", body, headers={**admin, "Sec-Fetch-Site": "cross-site"})[0] == 403
    assert not calls
    expected = {"connected": True, "label": "radar@agentmail.to"}
    assert post(web, path + "/connect", body, headers=admin) == (200, expected)
    state = tmp_path / "agentmail.json"
    assert (state.stat().st_mode & 0o777) == 0o600
    assert calls == [(integrations.AGENTMAIL, "/v0/inboxes/radar%40agentmail.to", "valid-test-key")]
    assert post(web, path + "/connect", {**body, "api_key": "invalid-key"}, headers=admin)[0] == 502
    assert request(web, "GET", path, headers=admin) == (200, expected)
    assert post(web, path + "/disconnect", {}, headers=admin) == (200, {"connected": False, "label": ""})
    assert not state.exists()


def test_monid_chat_runs_only_readonly_fixed_free_endpoint(web, monkeypatch, tmp_path):
    from radar.admin import integrations
    from radar.agents.codex import CodexRunner

    monkeypatch.setenv("RADAR_INTEGRATIONS_DIR", str(tmp_path))
    zero = {"type": "PER_CALL", "amount": {"value": 0, "currency": "USD"}}
    paid = {"type": "PER_RESULT", "amount": {"value": 0.2, "currency": "USD"}}
    tool = {"provider": "tinyfish", "endpoint": "/free/search", "price": zero}
    calls = []
    changed_prices = False

    def provider(base, path, **kwargs):
        calls.append((path, kwargs))
        assert base == integrations.MONID
        if path == "/v1/auth/whoami":
            return {"workspace": {"name": "Radar test"}}
        if path == "/public/v1/endpoints":
            assert kwargs["params"]["readonly"] == "true"
            return {"items": [tool, {**tool, "endpoint": "/paid", "price": paid}]}
        if path == "/v1/inspect":
            assert kwargs["body"] == {"provider": tool["provider"], "endpoint": tool["endpoint"]}
            return {"price": paid if changed_prices else zero, "input": {"body": {}}}
        assert path == "/v1/run"
        assert kwargs["body"] == {
            "provider": tool["provider"], "endpoint": tool["endpoint"], "maxCost": 0,
            "input": {"body": {"query": "Radar example"}}, "tag": "founder-radar",
        }
        return {"status": "COMPLETED", "output": {"results": ["https://example.org/radar"]}}

    def model(self, prompt, *, schema, allow_tools):
        assert not allow_tools
        assert "secret-test-key" not in prompt
        if "tool" in schema["properties"]:
            assert "/paid" not in prompt
            return json.dumps({"tool": 0, "input": '{"body":{"query":"Radar example"}}'})
        assert "https://example.org/radar" in prompt
        return json.dumps({"reply": "Result: https://example.org/radar"})

    monkeypatch.setattr(integrations, "_request", provider)
    monkeypatch.setattr(CodexRunner, "run", model)
    admin = {"X-Token-User-Roles": "authp/user authp/admin", "X-Token-User-Email": "admin@example.test"}
    member = {**admin, "X-Token-User-Roles": "authp/user radar/writer"}
    chat = {"message": "/monid Radar example"}
    assert post(web, "/api/radar-chat", chat, headers=member)[0] == 403
    assert not calls
    code, response = post(web, "/api/radar-chat", chat, headers=admin)
    assert code == 200 and response["view"]["href"] == "/dashboard#monid-connection"
    assert post(web, "/api/admin/integrations/monid/connect", {"api_key": "secret-test-key"}, headers=admin) == (
        200, {"connected": True, "label": "Radar test"},
    )
    code, response = post(web, "/api/radar-chat", chat, headers=admin)
    assert code == 200 and "https://example.org/radar" in response["reply"]
    changed_prices = True
    assert post(web, "/api/radar-chat", chat, headers=admin)[0] == 502
    assert sum(path == "/v1/run" for path, _ in calls) == 1


def test_radar_chat_gets_sanitized_scan_performance_for_admin_only(web, monkeypatch):
    from radar.agents.codex import CodexRunner

    with sqlite3.connect(web.path) as conn:
        run = conn.execute(
            "INSERT INTO run (started_at, finished_at, mode, status, items_fetched, llm_calls, error) "
            "VALUES ('2026-08-01T06:00:00Z', '2026-08-01T06:07:00Z', 'daily', 'partial', 123, 9, 'raw error')"
        ).lastrowid
        conn.execute(
            "INSERT INTO run (started_at, mode, status) VALUES ('2026-08-02T06:00:00Z', 'rescore', 'ok')"
        )
        conn.execute(
            "INSERT INTO run_source (run_id, source_key, status, items, duration_ms, error) "
            "VALUES (?, 'sample_feed', 'degraded', 10, 500, 'raw source error')", (run,),
        )
    prompts = []

    def answer(self, prompt, **kwargs):
        prompts.append(prompt)
        assert kwargs["allow_tools"] is False
        return json.dumps({"reply": "Scan performance", "action": "none", "key": "", "value": ""})

    monkeypatch.setattr(CodexRunner, "run", answer)
    for role in ("authp/admin", "authp/member"):
        assert post(web, "/api/radar-chat", {"message": "How did the scan perform?"}, headers={
            "X-Token-User-Roles": f"authp/user {role}", "X-Token-User-Email": "user@example.test",
        })[0] == 200
    contexts = [json.loads(prompt.split("Live context: ", 1)[1].splitlines()[0]) for prompt in prompts]
    admin, member = contexts
    performance = admin["scan_performance"]
    daily_run, = performance["daily_core_runs"]
    assert (daily_run["id"], daily_run["duration_s"], daily_run["llm_calls"]) == (run, 420, 9)
    assert performance["latest_run_sources"] == [
        {"source_key": "sample_feed", "status": "degraded", "items": 10, "duration_ms": 500}
    ]
    assert "error" not in daily_run
    assert "scan_performance" not in member


def test_chat_proposals_require_admin_identity_and_are_single_use(web, monkeypatch):
    from radar.agents.codex import CodexRunner
    import prototype.server as server

    admin = {"X-Token-User-Roles": "authp/user authp/admin",
             "X-Token-User-Email": "owner@example.test"}
    other = {**admin, "X-Token-User-Email": "other@example.test"}
    member = {**admin, "X-Token-User-Roles": "authp/user"}
    monkeypatch.setattr(CodexRunner, "run", lambda *args, **kwargs: json.dumps({
        "reply": "I can clear the focus.", "action": "clear_focus", "key": "", "value": "",
    }))
    recorded = []

    def record(conn, path, body):
        recorded.append((path, body))
        return 200, {"ok": True}

    monkeypatch.setattr(server, "admin_post", record)
    assert b'class="radar-launch"' not in get(web, "/")[1]
    assert b'class="radar-launch"' in request(web, "GET", "/", headers=member)[1]
    assert post(web, "/api/radar-chat", {"message": "Clear focus"})[0] == 403
    code, answer = post(web, "/api/radar-chat", {"message": "Clear focus"}, headers=member)
    assert code == 200 and "proposal" not in answer
    code, answer = post(web, "/api/radar-chat", {"message": "Clear focus"}, headers=admin)
    assert code == 200 and not recorded
    payload = {"token": answer["proposal"]["token"], "path": "/api/admin/backups/restore"}
    assert post(web, "/api/radar-chat/apply", payload, headers=member)[0] == 403
    assert post(web, "/api/radar-chat/apply", payload, headers=other)[0] == 409
    assert post(web, "/api/radar-chat/apply", payload, headers=admin)[0] == 200
    assert post(web, "/api/radar-chat/apply", payload, headers=admin)[0] == 409
    assert recorded == [("/api/admin/focus", {"clear": True, "note": "Radar chat · owner@example.test"})]


def test_demo_can_see_a_read_only_user_management_preview(web):
    demo = {"X-Token-User-Roles": "authp/user authp/member",
            "X-Token-User-Email": "demo@localdomain.local"}
    status, page = request(web, "GET", "/admin", headers=demo)
    assert status == 200
    assert b'data-testid="tab-users"' in page
    assert b'data-testid="users-demo-preview"' in page
    assert b'id="users-create"' not in page
    assert b'/auth/api/server/' not in page
    assert request(web, "GET", "/users", headers=demo)[0] == 403


@pytest.mark.parametrize("role,key,href", [
    ("authp/user", "settings", "/admin#settings"),
    ("authp/user", "users", None),
    ("authp/user authp/admin", "users", "/admin#users"),
    ("authp/user authp/admin", "https://example.test/", None),
])
def test_radar_chat_shortcuts_are_allowlisted_and_respect_role(web, monkeypatch, role, key, href):
    from radar.agents.codex import CodexRunner

    monkeypatch.setattr(CodexRunner, "run", lambda *args, **kwargs: json.dumps({
        "reply": "Here is the view.", "action": "open_view", "key": key, "value": "",
    }))
    headers = {"X-Token-User-Roles": role, "X-Token-User-Email": "user@example.test"}
    code, answer = post(web, "/api/radar-chat", {"message": "Open a view"}, headers=headers)
    assert code == 200
    assert answer.get("view", {}).get("href") == href
    assert "proposal" not in answer
