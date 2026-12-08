import http.client
import json
import sqlite3
import threading
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from prototype.server import make_handler


@pytest.fixture
def codex_admin(monkeypatch):
    from radar.admin import codex_auth

    calls = []
    manager = SimpleNamespace(**{
        name: (lambda name=name: calls.append(name) or {"status": "pending", "message": name})
        for name in ("status", "connect", "check", "test", "cancel")
    })
    monkeypatch.setattr(codex_auth, "get_manager", lambda: manager)
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(conn))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_port, calls
    finally:
        server.shutdown()
        server.server_close()
        conn.close()


def request(server, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", server[0], timeout=5)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        response = conn.getresponse()
        return response.status, dict(response.getheaders()), json.loads(response.read())
    finally:
        conn.close()


def test_status_is_cached_and_never_starts_login(codex_admin):
    code, headers, body = request(codex_admin, "GET", "/api/admin/codex")
    assert code == 200
    assert headers["Cache-Control"] == "no-store"
    assert body["message"] == "status"
    assert codex_admin[1] == ["status"]


@pytest.mark.parametrize("action", ["connect", "check", "test", "cancel"])
def test_actions_use_json_post_only(codex_admin, action):
    code, _, body = request(codex_admin, "POST", f"/api/admin/codex/{action}", "{}", {
        "Content-Type": "application/json", "Sec-Fetch-Site": "same-origin",
    })
    assert code == 200
    assert body["message"] == action
    assert codex_admin[1] == [action]


@pytest.mark.parametrize("action", ["connect", "check", "test", "cancel"])
def test_cross_site_actions_are_refused_before_manager(codex_admin, action):
    code, _, _ = request(codex_admin, "POST", f"/api/admin/codex/{action}", "{}", {
        "Content-Type": "application/json", "Sec-Fetch-Site": "cross-site",
    })
    assert code == 403
    assert codex_admin[1] == []


def test_form_posts_are_refused(codex_admin):
    code, _, _ = request(codex_admin, "POST", "/api/admin/codex/connect", "", {
        "Content-Type": "application/x-www-form-urlencoded",
    })
    assert code == 415
    assert codex_admin[1] == []


def test_login_arguments_cannot_be_supplied_by_browser(codex_admin):
    code, _, _ = request(codex_admin, "POST", "/api/admin/codex/connect", '{"binary":"/bin/sh"}', {
        "Content-Type": "application/json",
    })
    assert code == 400
    assert codex_admin[1] == []


def test_get_cannot_start_login(codex_admin):
    code, _, _ = request(codex_admin, "GET", "/api/admin/codex/connect")
    assert code == 404
    assert codex_admin[1] == []


def test_backend_errors_do_not_expose_process_output(codex_admin, monkeypatch):
    from radar.admin import codex_auth

    def fail():
        raise RuntimeError("secret-output-must-not-appear")

    monkeypatch.setattr(codex_auth, "get_manager", fail)
    code, _, body = request(codex_admin, "POST", "/api/admin/codex/check", "{}", {
        "Content-Type": "application/json",
    })
    assert code == 500
    assert "secret-output" not in json.dumps(body)


def test_unknown_action_is_not_dispatched(codex_admin):
    code, _, _ = request(codex_admin, "POST", "/api/admin/codex/enable", "{}", {
        "Content-Type": "application/json",
    })
    assert code == 404
    assert codex_admin[1] == []
