from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def test_issues_snapshot_covers_findings_and_limits():
    page = (ROOT / "prototype/issues.html").read_text()
    for text in (
        "Northern Accelerator", "Bdaily", "Edinburgh Innovations",
        "UKRI", "Conception X", "Outward and Mercia", "QA-withheld",
        "Manually maintained, not live monitoring", "2026-12-08",
        "Deployed repairs", "Still blocked or incomplete", "Verification limits",
        "1,783 offline unit tests passed", "published filtered listing",
    ):
        assert text in page
    assert "<script" not in page


def test_issues_navigation_and_explicit_route():
    page = (ROOT / "prototype/header.html").read_text()
    server = (ROOT / "prototype/server.py").read_text()
    assert 'href="/issues"' in page
    assert 'in ("/issues", "/issues.html")' in server
    assert '(HERE / "issues.html").read_bytes()' in server


def test_fixed_and_open_issues_have_unambiguous_current_states():
    from selectolax.parser import HTMLParser
    doc = HTMLParser((ROOT / "prototype/issues.html").read_text())
    for key in ("feed-duplicates", "run-counters", "edinburgh", "conception-x", "diagnostics"):
        assert doc.css_first(f"#{key}").attributes["data-state"] == "fixed"
    for key in ("northern-accelerator", "bdaily", "durham", "ukri"):
        assert doc.css_first(f"#{key}").attributes["data-state"] == "blocked"
    assert doc.css_first("#next-steps") is not None


def test_validation_is_not_described_as_new_production_recommendations():
    from selectolax.parser import HTMLParser
    doc = HTMLParser((ROOT / "prototype/issues.html").read_text())
    text = doc.css_first("#validation").text()
    for expected in ("private database copy", "1,134", "625", "52", "13", "9", "4", "No new publishable recommendations", "no Telegram delivery", "no Sheet writes"):
        assert expected in text
    counters = doc.css_first("#run-counters").text()
    assert "Historical run logs were not rewritten" in counters


def test_public_issues_excludes_private_operational_details_and_stale_statuses():
    page = (ROOT / "prototype/issues.html").read_text()
    for forbidden in ("/root/", "/opt/", "/var/lib/", "radar.db", "providers.json", "TELEGRAM_BOT_TOKEN", "GOOGLE_SA_JSON", "01M7S8", "quarantined by the layout guard", "Parser validation needed", "current generic warning suggests a layout change"):
        assert forbidden not in page
