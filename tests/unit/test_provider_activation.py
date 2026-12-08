import json
import os
import threading

import pytest

from radar.agents import providers
from tests.unit.test_codex_auth import PipeProc, setup, wait


def test_selection_defaults_and_atomic_activation(tmp_path):
    home = tmp_path / "private"
    home.mkdir(mode=0o700)
    env = {"CODEX_HOME": str(home), "LLM_PROVIDER": "hermes"}
    assert providers.selected_provider("extraction", env) == "hermes"
    assert providers.selected_provider("qa", env) == "hermes"
    providers.activate_codex(env)
    assert providers.selected_provider("extraction", env) == "codex"
    assert providers.selected_provider("qa", env) == "codex"
    assert providers.state_path(env).stat().st_mode & 0o777 == 0o600
    assert json.loads(providers.state_path(env).read_text()) == {"version": 1, "provider": "codex"}
    assert env["LLM_PROVIDER"] == "hermes"


def test_failed_replace_keeps_previous_provider(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    env = {"RADAR_PROVIDER_STATE": str(tmp_path / "providers.json"), "LLM_PROVIDER": "hermes"}
    monkeypatch.setattr(providers.os, "replace", lambda *args: (_ for _ in ()).throw(OSError("disk")))
    with pytest.raises(providers.ProviderStateError):
        providers.activate_codex(env)
    assert providers.selected_provider("extraction", env) == "hermes"
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("contents", ['{}', '{"provider":"codex"}', 'not json'])
def test_corrupt_selection_fails_closed(tmp_path, contents):
    path = tmp_path / "providers.json"
    path.write_text(contents)
    with pytest.raises(providers.ProviderStateError):
        providers.selected_provider("qa", {"RADAR_PROVIDER_STATE": str(path)})


def test_selection_refuses_symlink(tmp_path):
    path = tmp_path / "providers.json"
    target = tmp_path / "target"
    target.write_text('{"version":1,"provider":"codex"}')
    path.symlink_to(target)
    with pytest.raises(providers.ProviderStateError):
        providers.selection({"RADAR_PROVIDER_STATE": str(path)})


def test_login_auto_verifies_before_activating(setup):
    make, _, _ = setup
    proc = PipeProc()
    started, release = threading.Event(), threading.Event()
    calls = []

    def inference(*args):
        started.set()
        release.wait(2)
        return '{"ok":true}'

    manager = make(popen_factory=lambda *a, **kw: proc, inference=inference,
                   activate=lambda: calls.append("activate"))
    try:
        manager.connect()
        proc.rc = 0
        assert started.wait(2)
        assert manager.status()["status"] == "testing"
        assert calls == []
        release.set()
        wait(manager, lambda v: v["status"] == "connected")
        assert calls == ["activate"]
        assert manager.status()["connection_test"] == "passed"
    finally:
        release.set()
        proc.close()


@pytest.mark.parametrize("answer", ['{"ok":false}', 'bad json'])
def test_login_failed_verification_never_activates(setup, answer):
    make, _, _ = setup
    proc = PipeProc()
    calls = []
    manager = make(popen_factory=lambda *a, **kw: proc, inference=lambda *a: answer,
                   activate=lambda: calls.append("activate"))
    try:
        manager.connect()
        proc.rc = 0
        wait(manager, lambda v: v["status"] == "error")
        assert calls == []
        assert manager.status()["connection_test"] == "failed"
    finally:
        proc.close()


def test_failed_persistence_is_not_reported_connected(setup):
    make, _, _ = setup

    def fail():
        raise providers.ProviderStateError("write failed")

    manager = make(inference=lambda *a: '{"ok":true}', activate=fail)
    manager.test()
    view = wait(manager, lambda v: v["status"] == "error")
    assert view["connection_test"] == "passed"
    assert view["activation"] == "failed"


def test_stored_selection_reaches_both_factories(tmp_path, monkeypatch):
    from radar.extract.llm import build_llm, CodexLLM
    from radar.qa.today import agent_provider

    tmp_path.chmod(0o700)
    monkeypatch.setenv("RADAR_PROVIDER_STATE", str(tmp_path / "providers.json"))
    monkeypatch.setenv("LLM_PROVIDER", "hermes")
    monkeypatch.setenv("RADAR_AGENT_PROVIDER", "hermes")
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    providers.activate_codex()
    assert isinstance(build_llm(), CodexLLM)
    assert agent_provider() == "codex"
