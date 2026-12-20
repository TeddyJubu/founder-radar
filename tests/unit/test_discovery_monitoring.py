from datetime import date
from types import SimpleNamespace

import httpx
import pytest

from radar.fetch.http import HttpClient, RobotsDenied
from radar.fetch.layout import check_health, record_health, health_report
from radar.notify.heartbeat import blocked_sources
from radar.sources import fetch_all
from radar.sources.base import FetchContext


@pytest.mark.parametrize("reason", ["robots_policy", "robots_unavailable", "noindex"])
def test_source_reports_specific_denial_reason(db, config, reason):
    def fail(ctx):
        raise RobotsDenied("https://example.org/feed", reason=reason)
    adapter = SimpleNamespace(key="ukri_gtr", fetch=fail)
    result = fetch_all(FetchContext(http=None, config=config, db=db), adapters=[adapter])
    source = result.sources[0]
    assert source.failure_kind == reason
    assert source.status == "degraded"
    assert source.error.startswith(f"[{reason}]")
    assert "suspected layout change" not in (source.warning or "")


def test_robots_unavailable_is_distinct_from_published_disallow():
    def respond(request):
        return httpx.Response(503, text="Unavailable")
    client = HttpClient(transport=httpx.MockTransport(respond), max_retries=0)
    with pytest.raises(RobotsDenied) as caught:
        client.get("https://example.org/feed")
    assert caught.value.reason == "robots_unavailable"


def test_blocked_streak_stops_at_first_healthy_observation(db):
    for day, status in [(1, "degraded"), (2, "ok"), (3, "degraded"), (4, "degraded")]:
        record_health(db, "northern_accelerator", 10 if status == "ok" else 0,
                      status=status, observed_on=date(2026, 12, day))
    assert blocked_sources(db) == [("northern_accelerator", 2)]
    record_health(db, "northern_accelerator", 10, observed_on=date(2026, 12, 5))
    assert blocked_sources(db) == []


def test_a_disabled_source_is_not_reported_as_blocked(db):
    """Switching a blocked source off ends the alert: it writes no new
    health rows, so its old degraded streak must not re-alert weekly
    forever (ukri_gtr was disabled for exactly this reason)."""
    for day in (3, 4):
        record_health(db, "northern_accelerator", 0, status="degraded",
                      observed_on=date(2026, 12, day))
    assert blocked_sources(db) == [("northern_accelerator", 2)]

    from radar.admin import settings
    settings.apply_source(db, "northern_accelerator", False, gateway=None)
    assert blocked_sources(db) == []


def test_explicit_block_does_not_claim_a_parser_change(db):
    record_health(db, "example", 20, observed_on=date(2026, 12, 1))
    verdict = check_health(db, "example", 0, status="degraded",
                           note="[http_blocked] HTTP 403", observed_on=date(2026, 12, 2))
    assert verdict.warning is None
    report = health_report(db, ["example"])[0]
    assert report["last_successful_fetch"] == "2026-12-01"
    assert report["last_new_company"] is None
    assert report["last_complete_snapshot"] is None
