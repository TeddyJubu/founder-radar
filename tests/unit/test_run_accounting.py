from types import SimpleNamespace

import pytest

from radar.config.loader import with_default_sources
from radar.config.models import SourceConfig
from radar.sources import enabled_adapters
from tests.factories import C, store_company


def test_identical_source_keys_are_selected_once(config):
    source = SourceConfig(key="feed_accounting", url="https://example.org/feed")
    config.sources = [source, source.model_copy(update={"note": "runtime health"})]
    assert len([s for s in with_default_sources(config.sources) if s.key == source.key]) == 1
    assert [a.key for a in enabled_adapters(config)] == [source.key]
    assert len(config.sources) == 2


@pytest.mark.parametrize("updates", [
    {"url": "https://different.example/feed"}, {"enabled": False},
    {"ignore_robots": True}, {"use_browser": True}, {"funds": ["northstar"]},
])
def test_conflicting_duplicate_sources_fail_closed(config, updates):
    source = SourceConfig(key="feed_accounting", url="https://example.org/feed")
    config.sources = [source, source.model_copy(update=updates)]
    with pytest.raises(ValueError, match="conflicting duplicate source"):
        with_default_sources(config.sources)
    with pytest.raises(ValueError, match="conflicting duplicate source"):
        enabled_adapters(config)


@pytest.fixture
def quiet_pipeline(monkeypatch):
    from radar import pipeline, fx
    from radar.qa import today
    monkeypatch.setattr(fx, "load_rates", lambda *args: None)
    monkeypatch.setattr(pipeline, "fetch_stage", lambda *args, **kw: ([], SimpleNamespace(status="ok", sources=[])))
    monkeypatch.setattr(pipeline, "enrich_stage", lambda *args, **kw: None)
    monkeypatch.setattr(pipeline, "score_company", lambda *args, **kw: 0)
    monkeypatch.setattr(today, "run_today_qa", lambda *args, **kw: SimpleNamespace(warnings=[], incomplete=0))
    return pipeline


def test_run_id_and_new_company_count_are_per_run(db, config, monkeypatch, quiet_pipeline):
    pipeline = quiet_pipeline
    existing = C(canonical_name="Earlier Today", norm_key="earliertoday")
    store_company(db, existing)
    def extract(items, cfg, *, db, **kwargs):
        store_company(db, C(canonical_name="New This Run", norm_key="newthisrun"))
        return []
    monkeypatch.setattr(pipeline, "extract_stage", extract)
    first = pipeline.run_pipeline(db, config=config, http=object(), use_llm=False)
    assert first.companies_new == 1
    assert first.run_id == db.scalar("SELECT MAX(id) FROM run")
    assert db.scalar("SELECT companies_new FROM run WHERE id=?", (first.run_id,)) == 1
    monkeypatch.setattr(pipeline, "extract_stage", lambda *args, **kw: [])
    second = pipeline.run_pipeline(db, config=config, http=object(), use_llm=False)
    assert second.companies_new == 0
    assert second.run_id != first.run_id


@pytest.mark.parametrize("fail_after", [False, True])
def test_completion_attempts_count_retries_failures_and_reset(db, config, monkeypatch, quiet_pipeline, fail_after):
    pipeline = quiet_pipeline
    class Client:
        model_id = "fixture"
        def complete(self, **kwargs):
            raise RuntimeError("provider unavailable")
    client = Client()
    def extract(items, cfg, *, llm, **kwargs):
        for _ in range(2):
            with pytest.raises(RuntimeError):
                llm.complete(key="fixture", system="fixture", user="fixture")
        if fail_after:
            raise RuntimeError("stage interrupted")
        return []
    monkeypatch.setattr(pipeline, "extract_stage", extract)
    for _ in range(2):
        result = pipeline.run_pipeline(db, config=config, http=object(), llm=client)
        assert result.llm_calls == 2
        assert db.scalar("SELECT llm_calls FROM run WHERE id=?", (result.run_id,)) == 2
        assert result.status == ("failed" if fail_after else "ok")


def test_new_records_are_counted_when_later_stage_fails(db, config, monkeypatch, quiet_pipeline):
    pipeline = quiet_pipeline
    def extract(items, cfg, *, db, **kwargs):
        store_company(db, C())
        raise RuntimeError("interrupted after resolve")
    monkeypatch.setattr(pipeline, "extract_stage", extract)
    result = pipeline.run_pipeline(db, config=config, http=object(), use_llm=False)
    assert result.status == "failed"
    assert result.companies_new == 1


def test_no_completion_call_means_zero_even_with_client(db, config, monkeypatch, quiet_pipeline):
    pipeline = quiet_pipeline
    monkeypatch.setattr(pipeline, "extract_stage", lambda *args, **kw: [])
    result = pipeline.run_pipeline(db, config=config, http=object(), llm=object(), dry_run=True)
    assert result.llm_calls == 0
    assert result.run_id is None
    assert db.scalar("SELECT COUNT(*) FROM run") == 0


def test_identical_source_multiplicity_does_not_change_hash_or_persistence(db, config):
    import json
    from radar.config.loader import save_snapshot
    baseline = config.hash()
    config.sources.append(config.sources[0].model_copy(update={"note": "health note"}))
    assert config.hash() == baseline
    save_snapshot(db, config)
    saved = json.loads(db.scalar("SELECT config_json FROM config_snapshot WHERE is_last_good=1"))
    assert len(saved["sources"]) == len({s["key"] for s in saved["sources"]})


def legacy_snapshot(db, config):
    import hashlib
    import json
    from radar.pipeline import score_company
    from radar.store.db import now_iso
    config.sources.append(config.sources[0].model_copy())
    payload = config.model_dump(mode="json", exclude={"errors": True, "sources": {"__all__": {"note"}}})
    old = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]
    company = C(age_months=3)
    store_company(db, company)
    score_company(db, company.id, config)
    db.execute("UPDATE score SET config_hash=?", (old,))
    db.execute("INSERT INTO config_snapshot VALUES (?,?,1,?)", (old, config.model_dump_json(exclude={"errors"}), now_iso()))
    return old


def test_snapshot_repair_preserves_score_values_history_and_is_idempotent(db, config):
    from radar.config.loader import repair_duplicate_source_snapshot
    old = legacy_snapshot(db, config)
    old_json = db.scalar("SELECT config_json FROM config_snapshot WHERE config_hash=?", (old,))
    before = [{k: v for k, v in dict(row).items() if k != "config_hash"} for row in db.query("SELECT * FROM score ORDER BY id")]
    result = repair_duplicate_source_snapshot(db, expected_cards=[])
    assert result["duplicates_removed"] == 1
    assert result["new_hash"] == config.hash() != old
    assert result["score_rows_rekeyed"] == len(before) > 0
    assert db.scalar("SELECT config_json FROM config_snapshot WHERE config_hash=?", (old,)) == old_json
    assert before == [{k: v for k, v in dict(row).items() if k != "config_hash"} for row in db.query("SELECT * FROM score ORDER BY id")]
    assert repair_duplicate_source_snapshot(db, expected_cards=[])["duplicates_removed"] == 0


def test_snapshot_repair_rolls_back_if_visible_cards_change(db, config, monkeypatch):
    from radar.config.loader import repair_duplicate_source_snapshot
    from radar.render import sheet
    old = legacy_snapshot(db, config)
    def cards(db, cfg):
        active = db.scalar("SELECT config_hash FROM config_snapshot WHERE is_last_good=1")
        return [SimpleNamespace(company_id=active, snapshot_hash=lambda: "fixture")]
    monkeypatch.setattr(sheet, "today_cards", cards)
    with pytest.raises(ValueError, match="would change visible cards"):
        repair_duplicate_source_snapshot(db, expected_cards=[])
    assert db.scalar("SELECT config_hash FROM config_snapshot WHERE is_last_good=1") == old
    assert {r[0] for r in db.query("SELECT DISTINCT config_hash FROM score")} == {old}
    assert db.scalar("SELECT COUNT(*) FROM config_snapshot") == 1


def test_snapshot_repair_requires_a_legacy_generation_baseline(db, config):
    from radar.config.loader import repair_duplicate_source_snapshot
    old = legacy_snapshot(db, config)
    with pytest.raises(ValueError, match="legacy-generation card baseline required"):
        repair_duplicate_source_snapshot(db)
    assert db.scalar("SELECT config_hash FROM config_snapshot WHERE is_last_good=1") == old


def test_snapshot_repair_preserves_explicit_legacy_card_baseline(db, config, monkeypatch):
    from radar.config.loader import repair_duplicate_source_snapshot
    from radar.render import sheet
    legacy_snapshot(db, config)
    card = SimpleNamespace(company_id="approved-fixture", snapshot_hash=lambda: "unchanged-snapshot")
    monkeypatch.setattr(sheet, "today_cards", lambda *args: [card])
    result = repair_duplicate_source_snapshot(db, expected_cards=[(card.company_id, card.snapshot_hash())])
    assert result["duplicates_removed"] == 1
    assert db.scalar("SELECT COUNT(*) FROM today_check") == 0


def test_snapshot_repair_refuses_changed_active_configuration(db, config):
    from radar.config.loader import repair_duplicate_source_snapshot
    old = legacy_snapshot(db, config)
    with pytest.raises(ValueError, match="changed since the repair was rehearsed"):
        repair_duplicate_source_snapshot(db, expected_hash="another-generation")
    assert db.scalar("SELECT config_hash FROM config_snapshot WHERE is_last_good=1") == old
    assert {r[0] for r in db.query("SELECT DISTINCT config_hash FROM score")} == {old}


def test_snapshot_repair_refuses_an_existing_target_score_generation(db, config):
    from radar.config.loader import repair_duplicate_source_snapshot
    old = legacy_snapshot(db, config)
    db.execute("UPDATE score SET config_hash=? WHERE id=(SELECT MIN(id) FROM score)", (config.hash(),))
    with pytest.raises(ValueError, match="target score generation already exists"):
        repair_duplicate_source_snapshot(db, expected_cards=[])
    assert db.scalar("SELECT config_hash FROM config_snapshot WHERE is_last_good=1") == old


def test_real_extraction_counts_cache_misses_only(db, config, monkeypatch, quiet_pipeline, offline_llm):
    from pathlib import Path
    from radar.sources.base import RawItem
    pipeline = quiet_pipeline
    html = (Path(__file__).parents[1] / "fixtures/articles/clean_funding_announcement_1.html").read_text()
    def fetch(*args, **kwargs):
        item = RawItem(source_key="fixture", source_url="https://example.news/clean_funding_announcement_1", external_id="fixture", published_at=None, title="Acme Robotics raises seed funding", body_text=html)
        return [item], SimpleNamespace(status="ok", sources=[])
    monkeypatch.setattr(pipeline, "fetch_stage", fetch)
    monkeypatch.setattr(pipeline, "resolve_item", lambda *args, **kw: None)
    from radar.extract.llm import DEFAULT_MODEL
    config.settings.llm_model = DEFAULT_MODEL
    first = pipeline.run_pipeline(db, config=config, http=object(), llm=offline_llm)
    second = pipeline.run_pipeline(db, config=config, http=object(), llm=offline_llm)
    assert first.status == second.status == "ok"
    assert first.llm_calls == 1
    assert second.llm_calls == 0


def test_only_new_merges_are_counted(db, config, monkeypatch, quiet_pipeline):
    pipeline = quiet_pipeline
    parent, already, newly = [C(canonical_name=name, norm_key=name) for name in ("parent", "already", "newly")]
    for company in (parent, already, newly):
        store_company(db, company)
    db.execute("UPDATE company SET merged_into=? WHERE id=?", (parent.id, already.id))
    def extract(*args, **kwargs):
        db.execute("UPDATE company SET merged_into=? WHERE id=?", (parent.id, newly.id))
        return []
    monkeypatch.setattr(pipeline, "extract_stage", extract)
    result = pipeline.run_pipeline(db, config=config, http=object(), use_llm=False)
    assert result.companies_new == 0
    assert result.companies_merged == 1
    assert db.scalar("SELECT companies_merged FROM run WHERE id=?", (result.run_id,)) == 1
