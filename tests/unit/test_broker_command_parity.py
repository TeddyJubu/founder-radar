import pytest

from radar.notify.action_broker import ActionBroker, BrokerPolicy, CliResult, compile_action


READ_ACTIONS = [
    ({"name": "week"}, ["digest", "--week"]),
    ({"name": "fund", "fund": "outward"}, ["fund", "outward"]),
    ({"name": "focus_status"}, ["focus"]),
    ({"name": "schedule"}, ["rotation"]),
    ({"name": "help"}, []),
    ({"name": "sheet"}, []),
]
MUTATIONS = [
    ({"name": "focus", "fund": "outward", "days": 7}, "/focus outward 7",
     ["focus", "outward", "--days", "7", "--note", "Telegram"]),
    ({"name": "clearfocus"}, "/clearfocus", ["focus", "--clear", "--note", "Telegram"]),
    ({"name": "rotation", "slots": ["mon=outward", "wed=dsw"]}, "/schedule mon=outward wed=dsw",
     ["rotation", "mon=outward", "wed=dsw", "--note", "Telegram"]),
    ({"name": "clearrotation"}, "/rotation clear", ["rotation", "--clear", "--note", "Telegram"]),
]


def broker_at(tmp_path, mutations):
    calls = []
    def run(argv):
        calls.append(argv)
        return CliResult(0, "real CLI response")
    broker = ActionBroker(BrokerPolicy(1234, 42, 99, mutations), tmp_path / "journal.db",
                          ("/trusted/founder-radar",), runner=run)
    return broker, calls


def envelope(action, text):
    return {"version": 1, "bot_id": 99, "update_id": 10, "user_id": 42, "chat_id": 42,
            "source_text": text, "forwarded": False, "action": action}


@pytest.mark.parametrize("action,argv", READ_ACTIONS)
def test_read_only_command_parity(action, argv):
    assert compile_action(action) == argv


@pytest.mark.parametrize("action,text,argv", MUTATIONS)
def test_control_mutations_require_exact_owner_intent(tmp_path, action, text, argv):
    broker, calls = broker_at(tmp_path, True)
    assert compile_action(action) == argv
    assert broker.handle(1234, envelope(action, "/status"))["status"] == "denied"
    assert calls == []
    assert broker.handle(1234, envelope(action, text))["status"] == "done"
    assert calls == [["/trusted/founder-radar", *argv]]
    assert broker.handle(1234, envelope(action, text))["status"] == "done"
    assert len(calls) == 1


@pytest.mark.parametrize("action,text,argv", MUTATIONS)
def test_control_mutations_default_disabled(tmp_path, action, text, argv):
    broker, calls = broker_at(tmp_path, False)
    assert broker.handle(1234, envelope(action, text))["status"] == "disabled"
    assert calls == []


@pytest.mark.parametrize("action", [
    {"name": "focus", "fund": "outward", "days": True},
    {"name": "focus", "fund": "outward", "days": 61},
    {"name": "focus", "fund": "outward", "days": 0},
    {"name": "focus", "fund": "other", "days": 7},
    {"name": "rotation", "slots": ["--help"]},
    {"name": "rotation", "slots": ["mon=outward", "mon=dsw"]},
    {"name": "rotation", "slots": ["abc=outward"]},
    {"name": "rotation", "slots": ["mon=outward;id"]},
    {"name": "rotation", "slots": []},
    {"name": "rotation", "slots": "mon=outward"},
    {"name": "fund", "fund": "--help"},
    {"name": "sheet", "path": "/etc/shadow"},
])
def test_parity_actions_reject_unbounded_or_injected_fields(action):
    with pytest.raises(ValueError):
        compile_action(action)


def test_sheet_and_help_are_distinct_cached_actions(tmp_path, monkeypatch):
    broker, calls = broker_at(tmp_path, False)
    monkeypatch.setenv("RADAR_SHEET_ID", "test-sheet-id")
    sheet = broker.handle(1234, envelope({"name": "sheet"}, "/sheet"))
    assert sheet["status"] == "done"
    assert "test-sheet-id" in sheet["message"]
    assert calls == []
    assert broker.handle(1234, envelope({"name": "help"}, "/help"))["status"] == "conflict"
