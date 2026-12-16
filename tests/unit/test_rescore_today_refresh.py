"""Post-rescore QA orchestration; all inference, source and Sheet IO mocked."""
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

from radar.admin import settings
from radar.qa.today import TodayCheckResult, TodayQaReport
from radar.store.db import Db
from tests.fakes import seed_companies


@pytest.fixture
def admin_qa_worker_allowed():
    yield


@pytest.fixture
def state(tmp_path, monkeypatch, admin_qa_worker_allowed):
    db = Db(tmp_path / 'test.db')
    db.migrate()
    seed_companies(db, count=3, shortlist=1)
    calls = []
    report = TodayQaReport(checked=1, passed=1, cards=1, model_used=True)

    def qa(handle, cfg):
        assert handle.path == db.path
        assert db.scalar('SELECT COUNT(*) FROM admin_change') == 1
        assert {r[0] for r in db.query('SELECT DISTINCT config_hash FROM score')} == {cfg.hash()}
        calls.append(cfg)
        return report

    monkeypatch.setattr('radar.qa.today.run_today_qa', qa)
    schedule = settings._schedule_today_qa
    monkeypatch.setattr(settings, '_start_qa_worker', lambda path: None)

    def drain(handle, cfg):
        schedule(handle, cfg)
        settings._run_qa_worker(str(Path(handle.path).resolve()))
        return settings._today_qa_status(handle)

    monkeypatch.setattr(settings, '_schedule_today_qa', drain)
    yield db, calls, report
    db.close()


@pytest.mark.parametrize('operation', ['settings', 'source', 'add', 'rescore'])
def test_every_admin_rescore_runs_qa(state, operation):
    db, calls, _ = state
    if operation == 'settings':
        result = settings.apply_settings(db, {'shortlist_fit': '65'}, gateway=None).as_dict()
    elif operation == 'source':
        cfg, _ = settings.current_config(db)
        source = cfg.sources[0]
        result = settings.apply_source(db, source.key, not source.enabled, gateway=None).as_dict()
    elif operation == 'add':
        result = settings.add_feed_source(db, 'Test feed', 'https://example.com/feed',
                                         gateway=None, check=lambda *_: None).as_dict()
    else:
        result = settings.rescore_now(db)
    assert len(calls) == 1
    assert calls[0].hash() == result['config_hash']
    assert result['today_qa']['status'] == 'complete'
    assert result['today_qa_needed'] is False


@pytest.mark.parametrize('field,value', [('aborted', 'unavailable'), ('incomplete', 1),
                                        ('uncovered', 3), ('skipped', 1), ('rules_only', True)])
def test_report_errors_are_not_silently_successful(state, field, value):
    db, _, report = state
    setattr(report, field, value)
    result = settings.rescore_now(db)
    assert result['today_qa_needed'] is True
    assert result['today_qa']['status'] == 'incomplete'
    assert result['today_qa'][field] == value


def test_veto_is_a_completed_check(state):
    db, _, report = state
    report.rejected, report.passed = 1, 0
    report.warnings = ['One company rejected']
    result = settings.rescore_now(db)
    assert not result['today_qa_needed']
    assert result['today_qa']['warnings'] == report.warnings


def test_qa_exception_preserves_edit_and_exposes_failure(state, monkeypatch):
    db, _, _ = state
    def fail(*args):
        raise RuntimeError('private provider details')
    monkeypatch.setattr('radar.qa.today.run_today_qa', fail)
    result = settings.apply_settings(db, {'shortlist_fit': '65'}, gateway=None).as_dict()
    assert result['ok'] is True
    assert result['today_qa_needed'] is True
    assert result['today_qa']['status'] == 'failed'
    assert 'private provider details' not in json.dumps(result)
    assert settings.current_config(db)[0].settings.shortlist_fit == 65
    assert db.scalar('SELECT COUNT(*) FROM admin_change') == 1


def test_noop_or_invalid_edit_does_not_run_qa(state):
    db, calls, _ = state
    cfg, _ = settings.current_config(db)
    settings.apply_settings(db, {'shortlist_fit': str(cfg.settings.shortlist_fit)}, gateway=None)
    with pytest.raises(settings.SettingsInvalid):
        settings.apply_settings(db, {'shortlist_fit': 'bad'}, gateway=None)
    assert calls == []


@pytest.mark.parametrize('report', [
    TodayQaReport(uncovered=2, incomplete=2, aborted='checker failed'),
    TodayQaReport(uncovered=2, incomplete=2, skipped=1),
    TodayQaReport(uncovered=2, incomplete=2, rules_only=True),
    TodayQaReport(uncovered=2, incomplete=3, checked=1),
    TodayQaReport(uncovered=2, incomplete=2, checked=5, cached=5),
])
def test_qa_batches_stop_on_failure_or_no_progress(db, monkeypatch, report):
    calls = []
    monkeypatch.setattr('radar.qa.today.run_today_qa',
                        lambda *args: calls.append(args) or report)
    cfg, _ = settings.current_config(db)
    result = settings._refresh_today_qa(db, cfg)
    assert len(calls) == 1
    assert result['batches'] == 1
    assert result['status'] == 'incomplete'


def test_qa_batches_are_capped(db, monkeypatch):
    calls = []
    report = TodayQaReport(checked=1, passed=1, cards=2, uncovered=1,
                           incomplete=1, review_providers=['stub'])
    monkeypatch.setattr('radar.qa.today.run_today_qa',
                        lambda *args: calls.append(args) or report)
    cfg, _ = settings.current_config(db)
    result = settings._refresh_today_qa(db, cfg)
    assert len(calls) == settings._QA_MAX_BATCHES == 10
    assert result['batches'] == 10
    assert result['checked'] == 1
    assert result['new_checks'] == 10
    assert result['uncovered'] == result['incomplete'] == 1
    assert result['status'] == 'incomplete'
    assert result['needed']


SCRIPT = Path(__file__).resolve().parents[2] / 'deploy/update-from-main.sh'


@pytest.mark.parametrize('payload,exitcode', [
    ({}, 1),
    ({'aborted': None, 'incomplete': 0, 'uncovered': 0, 'skipped': 0, 'rules_only': False}, 0),
    *[({'aborted': None, 'incomplete': 0, 'uncovered': 0, 'skipped': 0,
        'rules_only': False, key: value}, 1)
      for key, value in [('aborted', 'error'), ('incomplete', 1), ('uncovered', 1),
                         ('skipped', 1), ('rules_only', True)]],
])
def test_deploy_post_rescore_block(tmp_path, payload, exitcode):
    text = SCRIPT.read_text()
    block = text[text.index('if [ "$before" != "$(run_git rev-parse HEAD)" ]'):]
    block = block[:block.index('\nif command -v systemctl')]
    (tmp_path / 'venv/bin').mkdir(parents=True)
    (tmp_path / 'venv/bin/python').symlink_to(sys.executable)
    prelude = '''set -euo pipefail
before=${BEFORE:-old}
FORCE=0
QA_PENDING="$ROOT/pending-qa"
run_git() { echo new; }
truthy() { [ "$1" = 1 ]; }
say() { echo "$*"; }
run_cli() {
  echo "CLI:$*" >&2
  if [ "$1" = --json ]; then printf '%s' "$REPORT"; fi
}
'''
    done = subprocess.run(['bash', '-c', prelude + block], text=True, capture_output=True,
                          env={**os.environ, 'ROOT': str(tmp_path), 'REPORT': json.dumps(payload)})
    assert done.returncode == exitcode, done.stdout + done.stderr
    assert done.stderr.splitlines()[:2] == ['CLI:rescore --all', 'CLI:--json today-qa']
    pending = tmp_path / 'pending-qa'
    assert pending.exists() is bool(exitcode)
    if exitcode:
        retry = subprocess.run(['bash', '-c', prelude + block], text=True, capture_output=True,
                               env={**os.environ, 'ROOT': str(tmp_path), 'BEFORE': 'new',
                                    'REPORT': json.dumps({'aborted': None, 'incomplete': 0,
                                                         'uncovered': 0, 'skipped': 0,
                                                         'rules_only': False})})
        assert retry.returncode == 0, retry.stdout + retry.stderr
        assert retry.stderr.splitlines() == ['CLI:--json today-qa']
        assert not pending.exists()


def test_unchanged_deploy_selects_retry_instead_of_exit(tmp_path):
    text = SCRIPT.read_text()
    branch = text[text.index('if [ "$before" = "$remote" ]; then'):]
    branch = branch[:branch.index('\nif [ "$DRY"')]
    marker = tmp_path / 'pending'
    marker.touch()
    result = subprocess.run(['bash', '-c', '''set -eu
before=same
remote=same
FORCE=0
QA_RETRY=0
truthy() { return 1; }
say() { :; }
''' + branch + '\necho "retry=$QA_RETRY"'], capture_output=True, text=True,
                            env={**os.environ, 'QA_PENDING': str(marker)})
    assert result.returncode == 0
    assert result.stdout.strip() == 'retry=1'


@pytest.mark.parametrize('interrupted', [False, True])
def test_background_queue_survives_request_close_and_hides_config(
        tmp_path, monkeypatch, interrupted, admin_qa_worker_allowed):
    path = tmp_path / 'queue.db'
    db = Db(path)
    db.migrate()
    starts = []
    monkeypatch.setattr(settings, '_start_qa_worker', starts.append)
    result = settings.apply_settings(db, {'shortlist_fit': '65'}, gateway=None).as_dict()
    assert result['today_qa']['status'] == 'queued'
    assert result['today_qa_needed']
    assert 'config_json' not in result['today_qa']
    if interrupted:
        job = settings._qa_job(db)
        job['status'] = 'running'
        db.set_meta(settings._QA_JOB_KEY, json.dumps(job))
    db.close()
    seen = []

    def qa(handle, cfg):
        seen.append((handle.path, cfg.settings.shortlist_fit))
        return TodayQaReport()

    monkeypatch.setattr('radar.qa.today.run_today_qa', qa)
    db = Db(path)
    status = settings.settings_view(db)['today_qa']
    assert status['status'] == ('running' if interrupted else 'queued')
    assert len(starts) == 2
    settings._run_qa_worker(str(path))
    status = settings.settings_view(db)['today_qa']
    assert status['status'] == 'complete'
    assert not status['needed']
    assert seen == [(str(path), 65)]
    db.close()


def test_real_today_qa_runs_through_guarded_worker(tmp_path, monkeypatch,
                                                    admin_qa_worker_allowed):
    db = Db(tmp_path / 'queue.db')
    db.migrate()
    company_id = seed_companies(db, count=1, shortlist=1)[0]
    monkeypatch.setattr(settings, '_start_qa_worker', lambda path: None)
    settings.apply_settings(db, {'shortlist_fit': '65'}, gateway=None)
    db.execute("DELETE FROM today_check")
    reviewed = []

    class OfflineChecker:
        name = 'offline-stub'

        def review(self, card):
            reviewed.append((card.company_id, card.snapshot_hash()))
            return TodayCheckResult(verdict='pass', checker='offline-stub',
                                    summary='Offline checker pass')

    stub = OfflineChecker()
    monkeypatch.setattr('radar.qa.today.build_today_checker',
                        lambda *, checker=None: checker or stub)
    monkeypatch.setattr('radar.qa.provenance.verify_source',
                        lambda db, url: SimpleNamespace(state='reachable'))
    settings._run_qa_worker(db.path)
    status = settings._today_qa_status(db)
    row = db.one("SELECT verdict, checker, snapshot_hash FROM today_check "
                 "WHERE company_id = ?", (company_id,))
    assert status['status'] == 'complete'
    assert status['checked'] == status['passed'] == 1
    assert len(reviewed) == 1
    assert reviewed[0][0] == company_id
    assert row is not None
    assert (row['verdict'], row['checker'], row['snapshot_hash']) == (
        'pass', 'offline-stub', reviewed[0][1])
    db.close()


def test_worker_continues_past_default_batch_to_cover_backlog(
        tmp_path, monkeypatch, admin_qa_worker_allowed):
    db = Db(tmp_path / 'queue.db')
    db.migrate()
    company_ids = seed_companies(db, count=30, shortlist=30)
    keys = ['uktn', 'businesscloud', 'govuk_search', 'ukri_gtr',
            'innovate_uk', 'techscaler_catalyst']
    for index, source_key in enumerate(keys * 5):
        db.execute("UPDATE company_source SET source_key = ? WHERE external_id = ?",
                   (source_key, f"ext-{index}"))
    monkeypatch.setattr(settings, '_start_qa_worker', lambda path: None)
    settings.apply_settings(db, {'shortlist_fit': '65'}, gateway=None)
    db.execute("DELETE FROM today_check")
    reviewed = []

    class OfflineChecker:
        name = 'offline-stub'

        def review(self, card):
            reviewed.append(card.company_id)
            return TodayCheckResult(verdict='pass', checker='offline-stub',
                                    summary='Offline checker pass')

    stub = OfflineChecker()
    monkeypatch.setattr('radar.qa.today.build_today_checker',
                        lambda *, checker=None: checker or stub)
    monkeypatch.setattr('radar.qa.provenance.verify_source',
                        lambda db, url: SimpleNamespace(state='reachable'))
    settings._run_qa_worker(db.path)
    status = settings._today_qa_status(db)
    assert status['status'] == 'complete'
    assert status['batches'] == 2
    assert status['uncovered'] == status['incomplete'] == 0
    assert status['checked'] == status['passed'] == 30
    assert status['new_checks'] == 30
    assert status['cached'] == 24
    assert len(reviewed) == 30
    assert set(reviewed) == set(company_ids)
    assert db.scalar("SELECT COUNT(*) FROM today_check WHERE verdict = 'pass'") == 30
    db.close()


def test_superseded_worker_cannot_overwrite_new_job(tmp_path, monkeypatch, admin_qa_worker_allowed):
    db = Db(tmp_path / 'queue.db')
    db.migrate()
    monkeypatch.setattr(settings, '_start_qa_worker', lambda path: None)
    cfg, _ = settings.current_config(db)
    settings._schedule_today_qa(db, cfg)
    ids = []

    def qa(handle, actual):
        if not ids:
            newer = settings._schedule_today_qa(db, cfg)
            ids.append(newer['id'])
        return TodayQaReport()

    monkeypatch.setattr('radar.qa.today.run_today_qa', qa)
    settings._run_qa_worker(db.path)
    status = settings._today_qa_status(db)
    assert status['id'] == ids[0]
    assert status['status'] == 'complete'
    db.close()


def test_slow_background_qa_does_not_hold_request_and_is_singleton(
        tmp_path, monkeypatch, admin_qa_worker_allowed):
    db = Db(tmp_path / 'queue.db')
    db.migrate()
    entered, release = threading.Event(), threading.Event()
    workers, calls = [], []

    def start(path):
        thread = threading.Thread(target=settings._run_qa_worker, args=(path,))
        workers.append(thread)
        thread.start()

    def qa(handle, cfg):
        calls.append(cfg.hash())
        entered.set()
        assert release.wait(5)
        return TodayQaReport()

    monkeypatch.setattr(settings, '_start_qa_worker', start)
    monkeypatch.setattr('radar.qa.today.run_today_qa', qa)
    try:
        result = settings.rescore_now(db)
        assert result['today_qa']['status'] == 'queued'
        assert entered.wait(5)
        assert settings.settings_view(db)['today_qa']['status'] == 'running'
        settings._run_qa_worker(db.path)
        assert len(calls) == 1
    finally:
        release.set()
        for thread in workers:
            thread.join(5)
            assert not thread.is_alive()
        db.close()


def test_default_fixture_blocks_admin_qa_worker(tmp_path, monkeypatch):
    db = Db(tmp_path / 'queue.db')
    db.migrate()
    calls = []
    monkeypatch.setattr('radar.qa.today.run_today_qa',
                        lambda *args: calls.append(args) or TodayQaReport())
    result = settings.rescore_now(db)
    assert result['today_qa']['status'] == 'failed'
    assert calls == []
    db.close()


def test_config_drift_stops_stale_worker_before_qa_writes(tmp_path, monkeypatch,
                                                            admin_qa_worker_allowed):
    db = Db(tmp_path / 'queue.db')
    db.migrate()
    monkeypatch.setattr(settings, '_start_qa_worker', lambda path: None)
    result = settings.apply_settings(db, {'shortlist_fit': '65'}, gateway=None).as_dict()
    attempted = []

    def qa(handle, cfg):
        db.execute("UPDATE config_snapshot SET config_hash = 'newer-generation'")
        handle.execute("INSERT INTO admin_change(at, kind, key, old_value, new_value, note, sheet_sync) "
                       "VALUES ('now', 'stale', 'x', '', '', NULL, 'n/a')")
        attempted.append(True)
        return TodayQaReport()

    monkeypatch.setattr('radar.qa.today.run_today_qa', qa)
    settings._run_qa_worker(db.path)
    status = settings._today_qa_status(db)
    assert status['status'] == 'failed'
    assert status['error'] == 'StaleConfig'
    assert attempted == []
    assert db.scalar("SELECT COUNT(*) FROM admin_change WHERE kind = 'stale'") == 0
    assert result['today_qa']['status'] == 'queued'
    db.close()


def test_background_start_failure_is_durable(tmp_path, monkeypatch, admin_qa_worker_allowed):
    db = Db(tmp_path / 'queue.db')
    db.migrate()

    def fail(path):
        raise RuntimeError('private detail')

    monkeypatch.setattr(settings, '_start_qa_worker', fail)
    result = settings.rescore_now(db)
    assert result['today_qa']['status'] == 'failed'
    assert settings.settings_view(db)['today_qa']['status'] == 'failed'
    assert 'private detail' not in json.dumps(result)
    db.close()
