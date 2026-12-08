import json

import pytest
from click.testing import CliRunner

from radar.cli import _qa_label, cli
from radar.qa.today import TodayQaReport


@pytest.mark.parametrize("as_json", [False, True])
@pytest.mark.parametrize("state", ["codex", "rules", "incomplete"])
def test_today_qa_reports_actual_mode(monkeypatch, as_json, state):
    report = TodayQaReport(cards=1, checked=1, passed=1,
                           checker_name="codex", model_used=True)
    if state == "rules":
        report.checker_name = None
        report.model_used = False
        report.rules_only = True
    if state == "incomplete":
        report.model_used = False
        report.incomplete = 1
    monkeypatch.setattr("radar.cli._db", lambda ctx: object())
    monkeypatch.setattr("radar.config.loader.load_runtime_config",
                        lambda db: (None, None, []))
    monkeypatch.setattr("radar.qa.today.run_today_qa", lambda *a, **k: report)
    args = (["--json"] if as_json else []) + ["today-qa"]
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 0, result.output
    if as_json:
        data = json.loads(result.output)
        assert data["hermes_used"] is False
        assert data["model_used"] is report.model_used
        assert data["checker_name"] == report.checker_name
        assert data["rules_only"] is report.rules_only
        assert data["incomplete"] == report.incomplete
    else:
        expected = {"codex": "codex", "rules": "rules-only",
                    "incomplete": "incomplete"}[state]
        assert f" · {expected}" in result.output
        if state != "rules":
            assert "rules-only" not in result.output


def test_cli_label_uses_cached_review_provider_not_selected_provider():
    report = TodayQaReport(checker_name="codex", model_used=True,
                           review_providers=["hermes"])
    assert _qa_label(report) == "hermes"
    report.aborted = "unavailable"
    assert _qa_label(report) == "incomplete"


@pytest.mark.parametrize("first,second", [("hermes", "codex"), ("codex", "hermes")])
def test_provider_switch_preserves_cache_and_provenance(db, first, second):
    from radar.config.defaults import default_config
    from radar.qa.today import TodayCheckResult, qa_state, run_today_qa
    from tests.fakes import seed_companies, source_link_proof

    class Checker:
        name = first

        def review(self, card):
            return TodayCheckResult(verdict="pass", checker=self.name)

    ids = seed_companies(db, count=1, shortlist=1)
    checks = []

    def verify(db, url):
        checks.append(url)
        return source_link_proof(db, url)

    checker = Checker()
    run_today_qa(db, default_config(), checker=checker, source_verifier=verify)
    checker.name = second
    report = run_today_qa(db, default_config(), checker=checker, source_verifier=verify)
    assert report.cached == 1
    assert report.model_used
    assert report.review_providers == [first]
    assert len(checks) == 2
    assert qa_state(db, ids[0]) == "pass"
    db.execute("DELETE FROM source_link_check")
    assert qa_state(db, ids[0]) == "incomplete"
