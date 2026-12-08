"""Codex provider for Today card QA and the publish gate.

`RADAR_AGENT_PROVIDER` selects which agent runs the review. Hermes stays the
default; `codex` routes the same prompts and verdict contracts through the
shared `radar.agents.codex` runner. These tests pin that a Codex review is a
real check (its passes still need source-link proof), that a Codex outage is
`incomplete` rather than a silent pass, and that the publish gate treats
Codex exactly like Hermes.
"""

from __future__ import annotations

import sys
import types

import pytest

from prototype.server import build_today
from radar.config.defaults import default_config
from radar.qa.today import (
    CodexSubagent,
    HermesSubagent,
    HermesUnavailable,
    TodayCard,
    TodayCheckResult,
    build_today_checker,
    check_one,
    is_rejected,
    load_today_cards,
    qa_state,
    record_check,
    run_today_qa,
)
from tests.fakes import seed_companies, source_link_proof


@pytest.fixture(autouse=True)
def _agent_env(monkeypatch, tmp_path):
    monkeypatch.setenv("RADAR_PROVIDER_STATE", str(tmp_path / "providers.json"))
    for name in ("HERMES_HOME", "HERMES_BIN", "HERMES_USER", "HERMES_ENV_FILE",
                 "RADAR_AGENT_PROVIDER"):
        monkeypatch.delenv(name, raising=False)


def _card(**kw) -> TodayCard:
    base = dict(company_id="c1", name="Kelvin Bio", city="Newcastle",
                region="north_east", stage="pre_seed")
    base.update(kw)
    return TodayCard(**base)


def _install_fake_codex(monkeypatch, *, run=None, binary="/usr/bin/codex"):
    """Stand in for `radar.agents.codex`, which may not exist yet.

    Returns (calls, CodexUnavailable): every runner invocation is recorded so
    tests can assert on the prompt and timeout actually used.
    """
    class CodexUnavailable(Exception):
        pass

    calls: list[dict] = []

    class CodexRunner:
        def __init__(self, timeout=120, binary=None, runner=None):
            self.timeout = timeout
            self.binary = binary
            self.runner = runner

        def run(self, prompt, *, schema=None, allow_tools=True, allow_web_search=False):
            calls.append({"prompt": prompt, "schema": schema,
                          "allow_tools": allow_tools, "allow_web_search": allow_web_search,
                          "timeout": self.timeout, "binary": self.binary})
            if run is not None:
                return run(prompt)
            return "VERDICT: PASS\nSUMMARY: Looks early-stage."

    module = types.ModuleType("radar.agents.codex")
    module.CodexRunner = CodexRunner
    module.CodexUnavailable = CodexUnavailable
    module.resolve_codex_binary = lambda: binary
    if "radar.agents" not in sys.modules:
        pkg = types.ModuleType("radar.agents")
        pkg.__path__ = []
        monkeypatch.setitem(sys.modules, "radar.agents", pkg)
    monkeypatch.setitem(sys.modules, "radar.agents.codex", module)
    return calls, CodexUnavailable


# ----------------------------------------------------------- selection


def test_default_provider_stays_hermes(monkeypatch):
    monkeypatch.setattr("radar.qa.today.resolve_hermes_binary",
                        lambda: "/usr/bin/hermes")
    checker = build_today_checker()
    assert isinstance(checker, HermesSubagent)


def test_persistent_provider_is_reloaded_for_qa(monkeypatch, tmp_path):
    from radar.qa.today import agent_provider

    state = tmp_path / "providers.json"
    assert agent_provider() == "hermes"
    state.write_text('{"version": 1, "provider": "codex"}')
    assert agent_provider() == "codex"
    state.unlink()
    assert agent_provider() == "hermes"


def test_qa_provider_preserves_unknown_selection_fallback(monkeypatch):
    from radar.qa.today import agent_provider

    seen = []

    def selected_provider(kind, env=None):
        seen.append(kind)
        return "bogus"

    monkeypatch.setattr("radar.agents.providers.selected_provider", selected_provider)
    assert agent_provider() == "hermes"
    assert seen == ["qa"]


def test_codex_provider_selects_codex_checker(monkeypatch):
    _install_fake_codex(monkeypatch)
    monkeypatch.setenv("RADAR_AGENT_PROVIDER", "codex")
    checker = build_today_checker()
    assert isinstance(checker, CodexSubagent)
    assert checker.name == "codex"


def test_codex_provider_without_binary_yields_no_checker(monkeypatch):
    _install_fake_codex(monkeypatch, binary=None)
    monkeypatch.setenv("RADAR_AGENT_PROVIDER", "codex")
    assert build_today_checker() is None


def test_missing_codex_module_yields_no_checker(monkeypatch):
    monkeypatch.setenv("RADAR_AGENT_PROVIDER", "codex")
    monkeypatch.setitem(sys.modules, "radar.agents.codex", None)
    assert build_today_checker() is None


def test_unknown_provider_falls_back_to_hermes(monkeypatch):
    monkeypatch.setenv("RADAR_AGENT_PROVIDER", "bogus")
    monkeypatch.setattr("radar.qa.today.resolve_hermes_binary",
                        lambda: "/usr/bin/hermes")
    assert isinstance(build_today_checker(), HermesSubagent)


def test_today_qa_env_zero_still_disables(monkeypatch):
    monkeypatch.setenv("RADAR_AGENT_PROVIDER", "codex")
    monkeypatch.setenv("TODAY_QA", "0")
    _install_fake_codex(monkeypatch)
    assert build_today_checker() is None


# -------------------------------------------------------------- review


def test_codex_review_parses_verdict_and_reuses_prompt(monkeypatch):
    calls, _ = _install_fake_codex(
        monkeypatch,
        run=lambda prompt: "VERDICT: REJECT\nREASON: ipo\nSUMMARY: Filed.",
    )
    checker = CodexSubagent(binary="/usr/bin/codex")
    got = checker.review(_card(city="Oxford"))
    assert got.verdict == "reject"
    assert got.reason == "ipo"
    assert got.checker == "codex"
    assert "<today_card>" in calls[0]["prompt"]
    assert calls[0]["binary"] == "/usr/bin/codex"
    assert calls[0]["schema"] is None
    assert calls[0]["allow_tools"] is False
    assert calls[0]["allow_web_search"] is True


def test_codex_review_parses_json_verdict(monkeypatch):
    _install_fake_codex(
        monkeypatch,
        run=lambda prompt: '{"verdict": "pass", "summary": "Early-stage."}',
    )
    got = CodexSubagent(binary="/usr/bin/codex").review(_card())
    assert got.verdict == "pass"
    assert got.checker == "codex"


def test_codex_unparseable_answer_is_invalid_verdict(monkeypatch):
    from radar.qa.today import InvalidVerdict

    _install_fake_codex(monkeypatch, run=lambda prompt: "looks fine to me")
    with pytest.raises(InvalidVerdict):
        CodexSubagent(binary="/usr/bin/codex").review(_card())


def test_codex_outage_raises_unavailable_not_a_pass(db, monkeypatch):
    _, CodexUnavailable = _install_fake_codex(
        monkeypatch,
        run=lambda prompt: (_ for _ in ()).throw(CodexUnavailable("dead")),
    )
    ids = seed_companies(db, count=1, shortlist=1)
    checker = CodexSubagent(binary="/usr/bin/codex")
    with pytest.raises(HermesUnavailable):
        checker.review(_card())
    got = check_one(db, _card(company_id=ids[0]), checker=checker)
    assert got.verdict == "incomplete"
    assert qa_state(db, ids[0]) == "incomplete"


def test_codex_missing_binary_is_unavailable(db, monkeypatch):
    _install_fake_codex(monkeypatch, binary=None)
    ids = seed_companies(db, count=1, shortlist=1)
    checker = CodexSubagent()
    got = check_one(db, _card(company_id=ids[0]), checker=checker)
    assert got.verdict == "incomplete"
    assert qa_state(db, ids[0]) == "incomplete"


# ------------------------------------------------ safety of a codex pass


def test_codex_pass_without_link_proof_stays_incomplete(db, monkeypatch):
    ids = seed_companies(db, count=1, shortlist=1)
    card = _card(company_id=ids[0], source_url="https://evidence.example/x")
    monkeypatch.setattr("radar.qa.today.load_today_cards",
                        lambda *a, **k: [card])
    record_check(db, card, TodayCheckResult(
        verdict="pass", checker="codex", summary="Looks early."))
    assert qa_state(db, ids[0]) == "incomplete"


def test_codex_pass_with_link_proof_shows(db):
    ids = seed_companies(db, count=1, shortlist=1)
    card = load_today_cards(db, default_config(), company_id=ids[0])[0]
    source_link_proof(db, card.source_url)
    record_check(db, card, TodayCheckResult(
        verdict="pass", checker="codex", summary="Looks early."))
    assert qa_state(db, ids[0]) == "pass"
    shown = {row["company_id"] for row in build_today(db.conn)["companies"]}
    assert ids[0] in shown


def test_codex_reject_is_a_veto(db):
    ids = seed_companies(db, count=1, shortlist=1)
    record_check(
        db, _card(company_id=ids[0], name="Dropped Co"),
        TodayCheckResult(verdict="reject", reason="already_backed",
                         summary="Backed.", checker="codex"),
    )
    assert is_rejected(db, ids[0])
    shown = {row["company_id"] for row in build_today(db.conn)["companies"]}
    assert ids[0] not in shown


def test_run_today_qa_with_codex_checker_completes(db, monkeypatch):
    _install_fake_codex(monkeypatch)
    monkeypatch.setenv("RADAR_AGENT_PROVIDER", "codex")
    seed_companies(db, count=1, shortlist=1)
    report = run_today_qa(
        db, default_config(),
        source_verifier=source_link_proof,
    )
    assert report.passed == 1
    assert report.incomplete == 0
    assert report.hermes_used is False


def test_codex_runner_failure_leaves_card_withheld(db, monkeypatch):
    _install_fake_codex(
        monkeypatch,
        run=lambda prompt: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    monkeypatch.setenv("RADAR_AGENT_PROVIDER", "codex")
    ids = seed_companies(db, count=1, shortlist=1)
    report = run_today_qa(
        db, default_config(),
        source_verifier=source_link_proof,
    )
    assert report.passed == 0
    shown = {row["company_id"] for row in build_today(db.conn)["companies"]}
    assert ids[0] not in shown


# -------------------------------------------------------- publish gate


class _FakeDiag:
    def __init__(self, reviewable: int = 0, scored: int = 5):
        from radar.store.db import now_iso

        self.payload = {
            "poisoned_fund_criteria": False,
            "scored_for_active_hash": scored,
            "scores_on_other_hashes": 0,
            "tiers": {"shortlist": min(reviewable, 1),
                      "watchlist": max(reviewable - 1, 0), "reject": 0},
            "last_run": {"shortlisted": reviewable, "status": "ok",
                         "finished_at": now_iso()},
            "config_hash": "abc",
            "likely_causes": [],
            "reviewable": reviewable,
        }


def _fake_diagnose(diag):
    return lambda _db: diag.payload


def test_publish_gate_uses_codex_when_selected(db, monkeypatch):
    from radar.qa.publish import pre_publish_check

    calls, _ = _install_fake_codex(
        monkeypatch,
        run=lambda prompt: "VERDICT: PASS\nSUMMARY: ok\nACTIONS: none",
    )
    monkeypatch.setenv("RADAR_AGENT_PROVIDER", "codex")
    monkeypatch.setattr("radar.render.today_diagnose.diagnose_today",
                        _fake_diagnose(_FakeDiag(reviewable=2)))
    report = pre_publish_check(db, use_hermes=True, heal=False)
    assert report.ok is True
    assert report.hermes_verdict == "pass"
    assert "PUBLISH SNAPSHOT" in calls[0]["prompt"]
    assert calls[0]["allow_tools"] is False
    assert calls[0]["allow_web_search"] is False


def test_publish_gate_codex_outage_blocks_reviewable(db, monkeypatch):
    from radar.qa.publish import pre_publish_check

    _, CodexUnavailable = _install_fake_codex(
        monkeypatch,
        run=lambda prompt: (_ for _ in ()).throw(CodexUnavailable("down")),
    )
    monkeypatch.setenv("RADAR_AGENT_PROVIDER", "codex")
    monkeypatch.setattr("radar.render.today_diagnose.diagnose_today",
                        _fake_diagnose(_FakeDiag(reviewable=3)))
    report = pre_publish_check(db, use_hermes=True, heal=False)
    assert report.hermes_verdict == "skip"
    assert report.ok is False


def test_publish_gate_codex_block_verdict_blocks(db, monkeypatch):
    from radar.qa.publish import pre_publish_check

    _install_fake_codex(
        monkeypatch,
        run=lambda prompt: "VERDICT: BLOCK\nSUMMARY: drift\nACTIONS: rescore",
    )
    monkeypatch.setenv("RADAR_AGENT_PROVIDER", "codex")
    monkeypatch.setattr("radar.render.today_diagnose.diagnose_today",
                        _fake_diagnose(_FakeDiag(reviewable=2)))
    report = pre_publish_check(db, use_hermes=True, heal=False)
    assert report.hermes_verdict == "block"
    assert report.ok is False


def test_publish_gate_default_still_calls_hermes(db, monkeypatch):
    from radar.qa.publish import pre_publish_check

    seen = {}
    monkeypatch.setattr("radar.render.today_diagnose.diagnose_today",
                        _fake_diagnose(_FakeDiag(reviewable=0)))

    def fake(payload):
        seen["called"] = True
        return ("pass", "ok", "none")

    monkeypatch.setattr("radar.qa.publish._run_hermes_publish_check", fake)
    report = pre_publish_check(db, use_hermes=True, heal=False)
    assert seen["called"]
    assert report.hermes_verdict == "pass"
