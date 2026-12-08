from radar.notify import telegram


def test_codex_provider_sends_directly_without_hermes(monkeypatch):
    monkeypatch.setenv("RADAR_AGENT_PROVIDER", "codex")
    calls = []
    monkeypatch.setattr(telegram, "hermes_transport", lambda text: calls.append("hermes") or True)
    monkeypatch.setattr(telegram, "bot_api_transport", lambda text: calls.append("bot") or True)
    assert telegram.send_message("Today's review is ready")
    assert calls == ["bot"]


def test_explicit_transport_override_remains_available(monkeypatch):
    monkeypatch.setenv("RADAR_AGENT_PROVIDER", "codex")
    calls = []
    assert telegram.send_message("Ready", hermes=lambda text: calls.append(text) or True)
    assert calls == ["Ready"]
