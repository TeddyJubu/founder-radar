"""Standalone Telegram polling gateway: allow-list, deterministic plans, CLI calls.

No network: the bot client and the CLI runner are fakes throughout.
"""

from __future__ import annotations

import logging

import pytest

from radar.notify import telegram_gateway as gw


def make_settings(tmp_path, **overrides):
    base = dict(
        token="TEST_TOKEN",
        allowed_users=frozenset({"111"}),
        allowed_chats=frozenset(),
        radar_argv=("founder-radar",),
        state_file=tmp_path / "offset.json",
    )
    base.update(overrides)
    return gw.Settings(**base)


def update(update_id, text, *, user_id=111, chat_id=222):
    return {
        "update_id": update_id,
        "message": {
            "text": text,
            "chat": {"id": chat_id},
            "from": {"id": user_id},
        },
    }


class FakeClient:
    def __init__(self, batches=None, failures=0):
        self.batches = list(batches or [])
        self.failures = failures
        self.sent = []
        self.calls = 0

    def get_updates(self, offset, timeout_s):
        self.calls += 1
        if self.failures:
            self.failures -= 1
            raise RuntimeError("boom")
        return self.batches.pop(0) if self.batches else []

    def send(self, chat_id, text):
        self.sent.append((chat_id, text))
        return True




def test_settings_refuses_without_token(tmp_path, monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    with pytest.raises(SystemExit):
        gw.Settings.from_env({})


def test_settings_refuses_with_empty_user_list(tmp_path):
    with pytest.raises(SystemExit):
        gw.Settings.from_env({"TELEGRAM_BOT_TOKEN": "x"})


def test_settings_token_not_in_repr(tmp_path, monkeypatch):
    monkeypatch.setenv("RADAR_TELEGRAM_NO_SUDO", "1")
    monkeypatch.setenv("RADAR_TELEGRAM_STATE", str(tmp_path / "o.json"))
    settings = gw.Settings.from_env(
        {"TELEGRAM_BOT_TOKEN": "SECRET_TOKEN", "TELEGRAM_ALLOWED_USERS": "111"}
    )
    assert "SECRET_TOKEN" not in repr(settings)




def test_empty_allowlist_denies_everyone(tmp_path):
    settings = make_settings(tmp_path, allowed_users=frozenset())
    msg = gw.parse_update(update(1, "/today"))
    assert gw.authorized(msg, settings) is False


def test_unlisted_user_denied(tmp_path):
    settings = make_settings(tmp_path)
    msg = gw.parse_update(update(1, "/today", user_id=999))
    reply = gw.reply_for(msg, settings, lambda argv: "SHOULD NOT RUN")
    assert reply == "Not authorised."


def test_chat_allowlist_narrows(tmp_path):
    settings = make_settings(tmp_path, allowed_chats=frozenset({"222"}))
    ok = gw.parse_update(update(1, "/today", chat_id=222))
    bad = gw.parse_update(update(2, "/today", chat_id=333))
    assert gw.authorized(ok, settings) is True
    assert gw.authorized(bad, settings) is False


def test_denied_user_never_runs_cli(tmp_path):
    settings = make_settings(tmp_path)
    msg = gw.parse_update(update(1, "/run", user_id=999))
    ran = []
    reply = gw.reply_for(msg, settings, lambda argv: ran.append(argv) or "x")
    assert reply == "Not authorised."
    assert not ran




@pytest.mark.parametrize(
    "text,argv",
    [
        ("/run", ["search", "--background", "--send"]),
        ("/run dsw", ["search", "--background", "--send", "--fund", "dsw"]),
        ("/search@MyBot northstar",
         ["search", "--background", "--send", "--fund", "northstar"]),
        ("/today", ["today"]),
        ("/status", ["status"]),
        ("/week", ["digest", "--week"]),
        ("/fund outward", ["fund", "outward"]),
        ("/why Acme Ltd", ["show", "Acme Ltd"]),
        ("/focus outward 3", ["focus", "outward", "--days", "3", "--note", "Telegram"]),
        ("/clearfocus", ["focus", "--clear", "--note", "Telegram"]),
        ("/schedule mon=outward tue=dsw",
         ["rotation", "mon=outward", "tue=dsw", "--note", "Telegram"]),
    ],
)
def test_slash_commands_map_to_cli_argv(text, argv):
    kind, payload = gw.plan(text)
    assert kind == "argv"
    assert payload == argv


def test_run_with_nonfund_argument_scans_all_funds():
    kind, payload = gw.plan("/run everything")
    assert payload == ["search", "--background", "--send"]


def test_fund_without_key_asks():
    kind, payload = gw.plan("/fund")
    assert kind == "text"
    assert "Which fund" in payload


def test_why_without_name_asks():
    kind, payload = gw.plan("/why")
    assert kind == "text"


def test_help_and_start_answer_locally():
    for text in ("/help", "/start"):
        kind, payload = gw.plan(text)
        assert kind == "text"
        assert "Founder Radar" in payload


def test_unknown_command_gets_help_not_shell():
    kind, payload = gw.plan("/rm -rf /")
    assert kind == "text"
    assert "Unknown command" in payload




@pytest.mark.parametrize("text", ["search now", "Start", "scan", "run a scan",
                                  "kick off a search"])
def test_natural_search_starts_background_scan(text):
    kind, payload = gw.plan(text)
    assert kind == "argv"
    assert payload[:3] == ["search", "--background", "--send"]


def test_natural_search_with_fund_scopes():
    kind, payload = gw.plan("search outward")
    assert payload[-2:] == ["--fund", "outward"]


@pytest.mark.parametrize("text", ["dashboard", "today", "what's new"])
def test_natural_today_pings_dashboard(text):
    kind, payload = gw.plan(text)
    assert kind == "argv"
    assert payload == ["today"]


def test_unknown_natural_language_gets_help():
    kind, payload = gw.plan("tell me a joke")
    assert kind == "text"
    assert "Unknown command" in payload




@pytest.mark.parametrize(
    "text,verdict",
    [
        ("/keep Acme Ltd", "worth contacting"),
        ("keep Acme Ltd", "worth contacting"),
        ("worth contacting Acme Ltd", "worth contacting"),
        ("/reject Acme Ltd", "not for me"),
        ("not for me Acme Ltd", "not for me"),
        ("reject: Acme Ltd", "not for me"),
        ("/unsure Acme Ltd", "unsure"),
        ("unsure about Acme Ltd", "unsure"),
        ("/decide Acme Ltd reject", "not for me"),
        ("/decide Acme Ltd worth contacting", "worth contacting"),
        ('/reject "Acme Ltd".', "not for me"),
        ("/keep 'Acme Ltd'!", "worth contacting"),
        ('/unsure "Acme Ltd"', "unsure"),
    ],
)
def test_decisions_plan_cli_decide(text, verdict):
    kind, payload = gw.plan(text)
    assert kind == "argv"
    assert payload == ["decide", "Acme Ltd", "--verdict", verdict]


def test_decision_without_name_asks_instead_of_guessing():
    kind, payload = gw.plan("/keep")
    assert kind == "text"
    assert "Which company" in payload


def test_decide_without_verdict_asks():
    kind, payload = gw.plan("/decide Acme Ltd")
    assert kind == "text"
    assert "Keep, reject or unsure" in payload


def test_search_phrase_is_not_a_decision():
    kind, _ = gw.plan("not for me Globex")
    assert kind == "argv"


def test_cli_runner_uses_argv_prefix_and_returns_stdout(tmp_path, monkeypatch):
    settings = make_settings(tmp_path, radar_argv=("sudo", "-u", "radar", "founder-radar"))
    seen = {}

    class Done:
        returncode = 0
        stdout = "pong"
        stderr = ""

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        seen["kwargs"] = kwargs
        return Done()

    monkeypatch.setattr(gw.subprocess, "run", fake_run)
    runner = gw.cli_runner(settings)
    assert runner(["today"]) == "pong"
    assert seen["argv"] == ["sudo", "-u", "radar", "founder-radar", "today"]
    assert seen["kwargs"]["timeout"] == settings.cli_timeout_s


def test_cli_runner_timeout_is_bounded(tmp_path, monkeypatch):
    settings = make_settings(tmp_path)

    def hang(argv, **kwargs):
        raise gw.subprocess.TimeoutExpired(cmd=argv, timeout=1)

    monkeypatch.setattr(gw.subprocess, "run", hang)
    assert "too long" in gw.cli_runner(settings)(["status"])


def test_cli_runner_nonzero_exit_without_output(tmp_path, monkeypatch):
    settings = make_settings(tmp_path)

    class Done:
        returncode = 2
        stdout = ""
        stderr = "fatal"

    monkeypatch.setattr(gw.subprocess, "run", lambda *a, **k: Done())
    assert "failed" in gw.cli_runner(settings)(["status"])




def test_process_updates_replies_and_persists_offset(tmp_path):
    settings = make_settings(tmp_path)
    sent = []
    ran = []
    offset = gw.process_updates(
        [update(10, "/today"), update(11, "/help")],
        settings,
        lambda chat, text: sent.append((chat, text)) or True,
        lambda argv: ran.append(argv) or "PING",
    )
    assert offset == 12
    assert ran == [["today"]]
    assert [c for c, _ in sent] == [222, 222]
    assert "PING" in sent[0][1]
    assert gw.load_offset(settings.state_file) == 12


def test_process_updates_skips_non_text(tmp_path):
    settings = make_settings(tmp_path)
    sent = []
    offset = gw.process_updates(
        [{"update_id": 5, "message": {"chat": {"id": 1}, "from": {"id": 111},
                                      "photo": []}}],
        settings,
        lambda chat, text: sent.append(text) or True,
        lambda argv: "x",
    )
    assert offset == 6
    assert sent == []


def test_restart_resumes_from_saved_offset(tmp_path):
    settings = make_settings(tmp_path)
    gw.save_offset(settings.state_file, 40)
    client = FakeClient(batches=[[]])
    gw.run_once(settings, client, lambda argv: "x")
    assert client.calls == 1


def test_serve_retries_after_poll_failure(tmp_path):
    settings = make_settings(tmp_path)
    client = FakeClient(failures=2, batches=[[update(1, "/today")]])
    sleeps = []
    gw.serve(settings, client=client, runner=lambda argv: "PING",
             max_iterations=4, sleep=sleeps.append)
    assert client.sent == [(222, "PING")]
    assert sleeps == [gw.RETRY_DELAY_S, gw.RETRY_DELAY_S * 2]


def test_handler_exception_does_not_kill_batch(tmp_path):
    settings = make_settings(tmp_path)
    sent = []

    def bad_runner(argv):
        raise RuntimeError("cli exploded")

    offset = gw.process_updates(
        [update(1, "/today"), update(2, "/today")],
        settings,
        lambda chat, text: sent.append(text) or True,
        bad_runner,
    )
    assert offset == 3
    assert len(sent) == 2
    assert "broke" in sent[0]


def test_chat_id_is_the_default_chat_allowlist(tmp_path, monkeypatch):
    monkeypatch.setenv("RADAR_TELEGRAM_NO_SUDO", "1")
    monkeypatch.setenv("RADAR_TELEGRAM_STATE", str(tmp_path / "o.json"))
    settings = gw.Settings.from_env(
        {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_ALLOWED_USERS": "111",
         "TELEGRAM_CHAT_ID": "555"})
    assert settings.allowed_chats == frozenset({"555"})


def test_allowed_chats_overrides_chat_id(tmp_path, monkeypatch):
    monkeypatch.setenv("RADAR_TELEGRAM_NO_SUDO", "1")
    monkeypatch.setenv("RADAR_TELEGRAM_STATE", str(tmp_path / "o.json"))
    settings = gw.Settings.from_env(
        {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_ALLOWED_USERS": "111",
         "TELEGRAM_CHAT_ID": "555", "TELEGRAM_ALLOWED_CHATS": "777 888"})
    assert settings.allowed_chats == frozenset({"777", "888"})


def test_updates_below_persisted_offset_are_not_replayed(tmp_path):
    settings = make_settings(tmp_path)
    gw.save_offset(settings.state_file, 11)
    ran = []
    sent = []
    offset = gw.process_updates(
        [update(9, "/run"), update(10, "/keep Acme"), update(12, "/today")],
        settings,
        lambda chat, text: sent.append(text) or True,
        lambda argv: ran.append(argv) or "PING",
    )
    assert offset == 13
    assert ran == [["today"]]
    assert len(sent) == 1


def test_offset_saved_after_each_update(tmp_path):
    settings = make_settings(tmp_path)
    mid_batch_offsets = []
    calls = []

    def send(chat, text):
        calls.append(chat)
        mid_batch_offsets.append(gw.load_offset(settings.state_file))
        if len(calls) == 2:
            raise RuntimeError("send exploded")
        return True

    ran = []
    offset = gw.process_updates(
        [update(10, "/today"), update(11, "/today"), update(12, "/today")],
        settings, send, lambda argv: ran.append(argv) or "PING")
    assert offset == 13
    assert mid_batch_offsets == [11, 12, 13]
    assert gw.load_offset(settings.state_file) == 13
    assert ran == [["today"], ["today"], ["today"]]


def test_httpx_request_logs_never_contain_token(tmp_path, caplog):
    httpx = pytest.importorskip("httpx")
    settings = make_settings(tmp_path, token="TEST_TOKEN_SECRET")

    def handler(request):
        return httpx.Response(200, json={"ok": True, "result": []})

    client = gw.BotClient(settings, http=httpx.Client(
        transport=httpx.MockTransport(handler)))
    with caplog.at_level(logging.DEBUG):
        client.get_updates(offset=0, timeout_s=0)
        client.send(222, "hello")
    assert "TEST_TOKEN_SECRET" not in caplog.text


def test_httpx_error_paths_never_log_token(tmp_path, caplog):
    httpx = pytest.importorskip("httpx")
    settings = make_settings(tmp_path, token="TEST_TOKEN_SECRET")

    def handler(request):
        return httpx.Response(401, json={"ok": False, "error_code": 401,
                                         "description": "Unauthorized"})

    client = gw.BotClient(settings, http=httpx.Client(
        transport=httpx.MockTransport(handler)))
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(RuntimeError) as excinfo:
            client.get_updates(offset=0, timeout_s=0)
        client.send(222, "hello")
    assert "TEST_TOKEN_SECRET" not in caplog.text
    assert "TEST_TOKEN_SECRET" not in str(excinfo.value)
