"""The Control room (`/admin`) over real HTTP.

The routes live in `prototype/server.py` and the logic in `radar/admin/`. These
tests drive the real handler on a loopback socket against a migrated file
database, the way the browser page and the Caddy-fronted server would. No
Google Sheet is touched: the Sheet env vars are removed, and where a Sheet
write is wanted it is a fake gateway patched in at `radar.admin.settings`.
"""

from __future__ import annotations

import http.client
import json
import sqlite3
import threading
from dataclasses import dataclass
from http.server import ThreadingHTTPServer
from typing import Any

import pytest

from radar.admin import settings as admin_settings
from radar.admin import source_check
from radar.config.defaults import default_config
from radar.config.loader import save_snapshot
from radar.store.db import Db
from tests.fakes import FakeSheetGateway, seed_companies

STAGE_IDS = ["config", "fetch", "extract", "resolve", "enrich", "score", "today_qa", "render"]


@dataclass
class Admin:
    port: int
    path: str

    def read(self, sql: str, params: tuple = ()) -> list[tuple]:
        conn = sqlite3.connect(self.path)
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def shortlist_fit(self) -> str:
        status, body = get(self, "/api/admin/settings")
        assert status == 200
        return next(s["value"] for s in body["settings"] if s["key"] == "shortlist_fit")

    def change_count(self) -> int:
        return self.read("SELECT COUNT(*) FROM admin_change")[0][0]

    def last_good_hash(self) -> str | None:
        rows = self.read(
            "SELECT config_hash FROM config_snapshot WHERE is_last_good = 1 "
            "ORDER BY created_at DESC LIMIT 1")
        return rows[0][0] if rows else None


@pytest.fixture
def admin(tmp_path, monkeypatch):
    from prototype.server import _conn, make_handler

    for name in ("SHEET_ID", "RADAR_SHEET_ID", "GOOGLE_SA_JSON"):
        monkeypatch.delenv(name, raising=False)

    path = tmp_path / "admin.db"
    setup = Db(str(path))
    setup.migrate()
    seed_companies(setup, count=3, shortlist=3)
    setup.close()

    conn = _conn(str(path))
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(conn))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield Admin(server.server_port, str(path))
    finally:
        server.shutdown()
        server.server_close()
        conn.close()


def _send(admin: Admin, method: str, path: str, *, body: bytes | None = None,
          headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", admin.port, timeout=10)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        response = conn.getresponse()
        raw = response.read()
        return response.status, {k.lower(): v for k, v in response.getheaders()}, raw
    finally:
        conn.close()


def request(admin: Admin, method: str, path: str, *, body: bytes | None = None,
            headers: dict[str, str] | None = None) -> tuple[int, Any]:
    status, _, raw = _send(admin, method, path, body=body, headers=headers)
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, raw


def get(admin: Admin, path: str) -> tuple[int, Any]:
    return request(admin, "GET", path)


def post(admin: Admin, path: str, payload: Any = None, *,
         content_type: str | None = "application/json",
         headers: dict[str, str] | None = None,
         raw: bytes | None = None) -> tuple[int, Any]:
    head = {"Content-Type": content_type} if content_type else {}
    head.update(headers or {})
    body = raw if raw is not None else json.dumps(payload).encode()
    return request(admin, "POST", path, body=body, headers=head)


class _SheetDown:
    """A configured Sheet whose reads fail, as when Google is unreachable."""

    def batch_get(self, ranges):
        raise RuntimeError("Sheets is unreachable")

    def batch_set(self, data, value_input_option):
        raise RuntimeError("Sheets is unreachable")


# ------------------------------------------------------------------- the page


def test_the_control_room_page_is_served(admin):
    status, headers, raw = _send(admin, "GET", "/admin")

    assert status == 200
    assert headers["content-type"].startswith("text/html")
    assert b"Control room" in raw


# ------------------------------------------------------------------ the flow


def test_flow_lists_the_eight_stages_in_run_order(admin):
    status, body = get(admin, "/api/admin/flow")

    assert status == 200
    assert [s["id"] for s in body["stages"]] == STAGE_IDS


# ------------------------------------------------------------------ settings


def test_settings_view_has_settings_and_sources(admin):
    status, body = get(admin, "/api/admin/settings")

    assert status == 200
    keys = {s["key"] for s in body["settings"]}
    assert "shortlist_fit" in keys
    assert body["sources"], "the Control room lists the sources"
    assert any(s["key"] == "uktn" for s in body["sources"])


def test_a_valid_setting_change_is_applied_logged_and_read_back(admin):
    status, body = post(admin, "/api/admin/settings",
                        {"changes": {"shortlist_fit": "65"}, "note": "t"})

    assert status == 200
    assert body["ok"] is True
    assert body["applied"] == {"shortlist_fit": "65"}
    assert body["sheet_sync"] == "skipped"          # no Sheet configured in this test
    assert "today_qa_needed" in body
    assert admin.shortlist_fit() == "65"

    status, changes = get(admin, "/api/admin/changes")
    assert status == 200
    row = next(c for c in changes["changes"] if c["kind"] == "setting")
    assert row["key"] == "shortlist_fit"
    assert row["old_value"] == "70"
    assert row["new_value"] == "65"
    assert row["note"] == "t"


def test_an_out_of_range_setting_is_a_400_and_changes_nothing(admin):
    status, body = post(admin, "/api/admin/settings",
                        {"changes": {"shortlist_fit": "999"}})

    assert status == 400
    assert body["error"] == "invalid settings"
    assert "shortlist_fit" in body["errors"]
    assert admin.shortlist_fit() == "70"
    assert admin.change_count() == 0


def test_a_cross_site_settings_post_is_refused_and_writes_nothing(admin):
    status, body = post(admin, "/api/admin/settings",
                        {"changes": {"shortlist_fit": "65"}},
                        headers={"Sec-Fetch-Site": "cross-site"})

    assert status == 403 and "error" in body
    assert admin.shortlist_fit() == "70"
    assert admin.change_count() == 0


def test_a_settings_post_without_json_content_type_is_a_415(admin):
    status, body = post(admin, "/api/admin/settings", content_type="text/plain",
                        raw=json.dumps({"changes": {"shortlist_fit": "65"}}).encode())

    assert status == 415
    assert admin.shortlist_fit() == "70"
    assert admin.change_count() == 0


def test_a_failed_sheet_write_is_a_502_and_nothing_changes(admin, monkeypatch):
    setup = Db(admin.path)
    setup.migrate()
    save_snapshot(setup, default_config(), is_last_good=True)
    setup.close()
    before_hash = admin.last_good_hash()
    assert before_hash is not None

    monkeypatch.setattr(admin_settings, "_gateway", lambda gateway: _SheetDown())

    status, body = post(admin, "/api/admin/settings",
                        {"changes": {"shortlist_fit": "65"}})

    assert status == 502
    assert "nothing was changed" in body["error"]
    assert admin.shortlist_fit() == "70"
    assert admin.change_count() == 0
    assert admin.last_good_hash() == before_hash


def test_a_successful_sheet_write_lands_in_the_settings_tab(admin, monkeypatch):
    sheet = FakeSheetGateway(["Settings"])
    sheet.grids["Settings"] = [
        ["Key", "Value", "Type", "Status", "Description"],
        ["shortlist_fit", "70", "int 0–100", "", ""],
    ]
    monkeypatch.setattr(admin_settings, "_gateway", lambda gateway: sheet)

    status, body = post(admin, "/api/admin/settings",
                        {"changes": {"shortlist_fit": "65"}})

    assert status == 200
    assert body["sheet_sync"] == "synced"
    assert sheet.grids["Settings"][1][1] == "65"
    assert admin.shortlist_fit() == "65"


# ------------------------------------------------------------------- sources


def test_a_source_can_be_switched_off(admin):
    status, body = post(admin, "/api/admin/sources", {"key": "uktn", "enabled": False})

    assert status == 200
    assert body["applied"] == {"uktn": "off"}
    _, view = get(admin, "/api/admin/settings")
    uktn = next(s for s in view["sources"] if s["key"] == "uktn")
    assert uktn["enabled"] is False


def test_an_unknown_source_is_a_404(admin):
    status, body = post(admin, "/api/admin/sources", {"key": "no-such-source", "enabled": False})

    assert status == 404
    assert "error" in body


def test_a_source_post_without_enabled_is_a_400(admin):
    status, body = post(admin, "/api/admin/sources", {"key": "uktn"})

    assert status == 400
    assert "error" in body


# ------------------------------------------------------------------- prompts


def test_the_three_prompts_are_listed(admin):
    status, body = get(admin, "/api/admin/prompts")

    assert status == 200
    keys = [p["key"] for p in body["prompts"]]
    assert sorted(keys) == sorted(["extract.system", "today_qa.brief", "publish.brief"])
    assert all(p["source"] == "default" for p in body["prompts"])


def test_a_prompt_override_round_trips_through_detail_preview_and_reset(admin):
    status, body = post(admin, "/api/admin/prompts",
                        {"key": "today_qa.brief", "text": "Be strict."})

    assert status == 200
    assert body["ok"] is True
    assert body["source"] == "override"
    assert "+" in body["version"]

    status, detail = get(admin, "/api/admin/prompts/today_qa.brief")
    assert status == 200
    assert detail["text"] == "Be strict."
    assert detail["source"] == "override"
    assert any(h["active"] for h in detail["history"])

    status, preview = get(admin, "/api/admin/prompts/today_qa.brief/preview")
    assert status == 200
    assert "Be strict." in preview["preview"]

    status, body = post(admin, "/api/admin/prompts/reset", {"key": "today_qa.brief"})
    assert status == 200
    assert body["source"] == "default"

    status, detail = get(admin, "/api/admin/prompts/today_qa.brief")
    assert detail["source"] == "default"
    assert detail["text"] == detail["default_text"]


def test_an_unknown_prompt_key_is_a_404(admin):
    status, body = get(admin, "/api/admin/prompts/no.such.prompt")

    assert status == 404
    assert "error" in body


def test_an_empty_prompt_text_is_a_400(admin):
    status, body = post(admin, "/api/admin/prompts",
                        {"key": "today_qa.brief", "text": "   "})

    assert status == 400
    assert "error" in body


# ------------------------------------------------------------------- rescore


def test_rescore_reports_the_same_config_hash_as_the_settings_view(admin):
    _, view = get(admin, "/api/admin/settings")

    status, body = post(admin, "/api/admin/rescore", {})

    assert status == 200
    assert body["ok"] is True
    assert body["rescore"]["config_hash"] == view["config_hash"]


# ------------------------------------------------- sources manager (Oct 2026)


def test_a_feed_source_can_be_added_mapped_and_removed(admin, monkeypatch):
    monkeypatch.setattr(source_check, "check_feed",
                        lambda key, url, **_kw: None)
    status, body = post(admin, "/api/admin/sources/add",
                        {"name": "Sifted", "url": "https://sifted.eu/feed", "funds": ["outward"]})
    assert status == 200, body
    assert body["applied"] == {"feed_sifted": "added"}
    _, view = get(admin, "/api/admin/settings")
    added = next(s for s in view["sources"] if s["key"] == "feed_sifted")
    assert added["url"] == "https://sifted.eu/feed" and added["funds"] == ["outward"]
    assert added["removable"] is True and added["enabled"] is True

    status, body = post(admin, "/api/admin/sources/funds",
                        {"key": "feed_sifted", "funds": "outward, anticus"})
    assert status == 200 and body["applied"] == {"feed_sifted": "outward, anticus"}

    status, body = post(admin, "/api/admin/sources/remove", {"key": "feed_sifted"})
    assert status == 200 and body["applied"] == {"feed_sifted": "removed"}
    _, view = get(admin, "/api/admin/settings")
    assert not any(s["key"] == "feed_sifted" for s in view["sources"])


def test_bad_source_requests_are_refused_with_a_reason(admin, monkeypatch):
    monkeypatch.setattr(source_check, "check_feed",
                        lambda key, url, **_kw: None)
    status, body = post(admin, "/api/admin/sources/add", {"name": "X", "url": "http://plain.test/feed"})
    assert status == 400 and "https" in body["error"]
    status, body = post(admin, "/api/admin/sources/funds", {"key": "uktn", "funds": "nosuchfund"})
    assert status == 400 and "unknown fund" in body["error"]
    status, body = post(admin, "/api/admin/sources/remove", {"key": "uktn"})
    assert status == 400 and "switch it off" in body["error"]


def test_every_setting_has_help_text_and_money_reads_in_pounds(admin):
    _, view = get(admin, "/api/admin/settings")
    assert all(s["help"] for s in view["settings"]), [s["key"] for s in view["settings"] if not s["help"]]
    money = next(s for s in view["settings"] if s["key"] == "max_total_funding_gbp")
    assert money["value"].startswith("£") and "," in money["value"]


def test_a_pound_formatted_money_value_saves(admin):
    status, body = post(admin, "/api/admin/settings",
                        {"changes": {"max_total_funding_gbp": "£2,500,000"}})
    assert status == 200, body
    _, view = get(admin, "/api/admin/settings")
    money = next(s for s in view["settings"] if s["key"] == "max_total_funding_gbp")
    assert money["value"] == "£2,500,000"


# ------------------------------------------------------ fund manager (Oct 2026)


def test_fund_vehicles_are_listed_and_editable(admin):
    status, view = get(admin, "/api/admin/funds")
    assert status == 200 and view["vehicles"] and "seed" in view["stages"]
    v = view["vehicles"][0]
    status, body = post(admin, "/api/admin/funds", {
        "fund_key": v["fund_key"], "vehicle_key": v["vehicle_key"],
        "changes": {"cheque_max": "£3,000,000", "max_age_years": "4", "active": False}})
    assert status == 200, body
    _, view = get(admin, "/api/admin/funds")
    after = next(x for x in view["vehicles"]
                 if (x["fund_key"], x["vehicle_key"]) == (v["fund_key"], v["vehicle_key"]))
    assert after["cheque_max"] == 3_000_000 and after["max_age_years"] == 4
    assert after["active"] is False


def test_bad_fund_edits_are_refused_per_field(admin):
    _, view = get(admin, "/api/admin/funds")
    v = view["vehicles"][0]
    status, body = post(admin, "/api/admin/funds", {
        "fund_key": v["fund_key"], "vehicle_key": v["vehicle_key"],
        "changes": {"stage_min": "unicorn", "geo_values": "atlantis",
                    "max_age_years": "0"}})
    assert status == 400
    # Every bad field is reported at once, so one save does not mean four round
    # trips. `geo_values` stays in the set: geography is editable here since
    # Oct 2026, but only against the same enum the loader validates with —
    # "atlantis" is refused, not silently dropped.
    assert set(body["errors"]) == {"stage_min", "geo_values", "max_age_years"}
    status, _ = post(admin, "/api/admin/funds", {
        "fund_key": "nofund", "vehicle_key": "x", "changes": {"active": True}})
    assert status == 404


def test_geography_and_sectors_are_editable_from_the_control_room(admin):
    """Aryan asked to edit places and sectors, not just money and stage.

    Kept separate from the refusal test above: that one would still pass if the
    field were rejected on *every* value, which is the bug this covers.
    """
    _, view = get(admin, "/api/admin/funds")
    v = view["vehicles"][0]
    key = {"fund_key": v["fund_key"], "vehicle_key": v["vehicle_key"]}

    status, body = post(admin, "/api/admin/funds", {**key, "changes": {
        "geo_rule": "SOFT", "geo_values": "yorkshire, north_east",
        "sectors_plus": "fintech, AI Data"}})
    assert status == 200, body

    _, view = get(admin, "/api/admin/funds")
    after = next(x for x in view["vehicles"]
                 if (x["fund_key"], x["vehicle_key"]) == (v["fund_key"], v["vehicle_key"]))
    assert after["geo_rule"] == "SOFT"
    # Canonicalised, so the Sheet text and the model agree on separators/case.
    assert after["geo_values"] == ["yorkshire", "north_east"]
    assert after["sectors_plus"] == ["fintech", "ai_data"]


def test_a_hard_geography_rule_cannot_be_left_without_places(admin):
    """Clearing the places on a HARD vehicle would make it match nothing."""
    _, view = get(admin, "/api/admin/funds")
    v = next(x for x in view["vehicles"] if x["geo_rule"] == "HARD")
    status, body = post(admin, "/api/admin/funds", {
        "fund_key": v["fund_key"], "vehicle_key": v["vehicle_key"],
        "changes": {"geo_values": ""}})
    assert status == 400
    assert "geo_values" in body["errors"]


def test_focus_and_rotation_from_the_control_room(admin):
    status, view = get(admin, "/api/admin/focus")
    assert status == 200 and view["active"] is None and len(view["weekdays"]) == 7
    status, body = post(admin, "/api/admin/focus", {"fund": "outward", "days": 3})
    assert status == 200 and body["active"]["fund"] == "outward"
    status, body = post(admin, "/api/admin/focus", {"fund": "nofund"})
    assert status == 400
    status, body = post(admin, "/api/admin/rotation", {"plan": {"mon": "dsw", "tue": None}})
    assert status == 200 and body["rotation"]["mon"] == "dsw"
    status, body = post(admin, "/api/admin/focus", {"clear": True})
    assert status == 200
    kinds = admin.read("SELECT kind FROM admin_change WHERE kind = 'focus'")
    assert len(kinds) >= 3


def test_fund_add_edit_pause_write_admin_change_kind_fund(admin):
    """Control-room fund mutations always land in Changes with kind=fund."""
    before = admin.change_count()
    status, body = post(admin, "/api/admin/funds/add", {
        "name": "Harbour", "geo_values": "yorkshire", "sectors_plus": "fintech",
        "one_liner": "Yorkshire fintech"})
    assert status == 200, body
    status, body = post(admin, "/api/admin/funds/pause",
                        {"fund_key": "harbour", "paused": True})
    assert status == 200, body
    _, view = get(admin, "/api/admin/funds")
    v = next(x for x in view["vehicles"] if x["fund_key"] == "harbour")
    status, body = post(admin, "/api/admin/funds", {
        "fund_key": v["fund_key"], "vehicle_key": v["vehicle_key"],
        "changes": {"cheque_max": "£500,000"}})
    assert status == 200, body

    rows = admin.read(
        "SELECT kind, key, new_value, sheet_sync FROM admin_change WHERE kind = 'fund' "
        "ORDER BY id")
    assert len(rows) >= 3
    assert admin.change_count() >= before + 3
    keys = {r[1] for r in rows}
    assert "harbour" in keys
    assert any(r[1] == "harbour.active" for r in rows)
    assert all(r[3] in ("skipped", "synced", "not_in_sheet") for r in rows)
    _, changes = get(admin, "/api/admin/changes")
    assert any(c["kind"] == "fund" for c in changes["changes"])


def test_add_feed_with_ignore_robots_and_toggle(admin, monkeypatch):
    monkeypatch.setattr(source_check, "check_feed",
                        lambda key, url, **_kw: None)
    status, body = post(admin, "/api/admin/sources/add", {
        "name": "BlockedFeed", "url": "https://example.test/feed",
        "ignore_robots": True})
    assert status == 200, body
    _, view = get(admin, "/api/admin/settings")
    added = next(s for s in view["sources"] if s["key"] == "feed_blockedfeed")
    assert added["ignore_robots"] is True
    note = admin.read(
        "SELECT note FROM admin_change WHERE key = 'feed_blockedfeed' ORDER BY id DESC")
    assert note and "ignore_robots=true" in (note[0][0] or "")

    status, body = post(admin, "/api/admin/sources/ignore-robots", {
        "key": "uktn", "ignore_robots": True})
    assert status == 200, body
    _, view = get(admin, "/api/admin/settings")
    uktn = next(s for s in view["sources"] if s["key"] == "uktn")
    assert uktn["ignore_robots"] is True
    note = admin.read(
        "SELECT note FROM admin_change WHERE key = 'uktn.ignore_robots' "
        "ORDER BY id DESC LIMIT 1")
    assert note and "ignore_robots=true" in (note[0][0] or "")


# ------------------------------------------------- browser capability (UI)


def _no_browser(monkeypatch):
    from radar.fetch import browser as browser_fetch

    monkeypatch.setattr(browser_fetch, "capability",
                        lambda: {"available": False, "installed": True,
                                 "license": False,
                                 "reason": "no CloakBrowser license key is configured"})


def test_settings_view_reports_browser_capability(admin, monkeypatch):
    _no_browser(monkeypatch)
    _, view = get(admin, "/api/admin/settings")
    assert view["browser"]["available"] is False
    assert "license key" in view["browser"]["reason"]


def test_use_browser_is_rejected_when_it_cannot_run(admin, monkeypatch):
    _no_browser(monkeypatch)
    monkeypatch.setattr(source_check, "check_feed",
                        lambda key, url, **_kw: pytest.fail("must not fetch"))
    status, body = post(admin, "/api/admin/sources/add", {
        "name": "B", "url": "https://b.test/feed", "use_browser": True})
    assert status == 400 and "not available" in body["error"]
    assert "license key" in body["error"]

    status, body = post(admin, "/api/admin/sources/use-browser",
                        {"key": "uktn", "use_browser": True})
    assert status == 400 and "not available" in body["error"]
    # Turning it off is always allowed, even with no browser installed.
    status, body = post(admin, "/api/admin/sources/use-browser",
                        {"key": "uktn", "use_browser": False})
    assert status == 200, body


def test_use_browser_passes_the_gate_when_capable(admin, monkeypatch):
    from radar.fetch import browser as browser_fetch

    monkeypatch.setattr(browser_fetch, "capability",
                        lambda: {"available": True, "installed": True,
                                 "license": True, "reason": None})
    seen = []
    monkeypatch.setattr(
        source_check, "check_feed",
        lambda key, url, **kw: seen.append(kw) or url)
    status, body = post(admin, "/api/admin/sources/add", {
        "name": "Capable", "url": "https://cap.test/feed", "use_browser": True})
    assert status == 200, body
    assert seen == [{"ignore_robots": True, "use_browser": True}]
    _, view = get(admin, "/api/admin/settings")
    added = next(s for s in view["sources"] if s["key"] == "feed_capable")
    assert added["use_browser"] is True and added["ignore_robots"] is True


def test_source_url_only_add_edit_and_delete_preserve_identity(admin, monkeypatch):
    checked = []

    def probe(key, url, **options):
        checked.append((key, url))
        if url.endswith("/bad"):
            raise admin_settings.SourceInvalid("No readable items")
        return url

    monkeypatch.setattr(source_check, "check_feed", probe)
    status, data = post(admin, "/api/admin/sources/add", {"url": "reports.example.test/startups"})
    assert status == 200, data
    key = "feed_reports_example_test"
    assert key in data["applied"]
    payload = {"key": key, "url": "https://reports.example.test/new",
               "funds": ["dsw"], "source_note": "Investment updates"}
    assert post(admin, "/api/admin/sources/edit", payload)[0] == 200
    assert post(admin, "/api/admin/sources/edit", {**payload, "url": "https://reports.example.test/bad"})[0] == 400
    assert post(admin, "/api/admin/sources/edit", {**payload, "url": "https://127.0.0.1/feed"})[0] == 400
    _, view = get(admin, "/api/admin/settings")
    source = next(row for row in view["sources"] if row["key"] == key)
    assert (source["url"], source["funds"], source["note"]) == (
        "https://reports.example.test/new", ["dsw"], "Investment updates",
    )
    assert checked == [(key, "https://reports.example.test/" + path) for path in ("startups", "new", "bad")]
    assert post(admin, "/api/admin/sources/remove", {"key": key})[0] == 200
    _, view = get(admin, "/api/admin/settings")
    assert all(row["key"] != key for row in view["sources"])
