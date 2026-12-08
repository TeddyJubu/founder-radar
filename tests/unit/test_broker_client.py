import io
import json
from pathlib import Path

import pytest

from radar.notify import broker_client as client


@pytest.fixture
def update():
    return {"update_id": 100, "message": {"from": {"id": 42, "is_bot": False},
            "chat": {"id": 42, "type": "private"}, "text": "/keep Acme Ltd"}}


def test_trusted_telegram_context_is_copied_not_taken_from_model_args(update):
    context = client.TelegramContext.from_update(99, update)
    assert context.user_id == context.chat_id == 42
    assert context.source_text == "/keep Acme Ltd" and not context.forwarded
    update["message"]["text"] = "changed after receipt"
    assert context.source_text == "/keep Acme Ltd"


@pytest.mark.parametrize("kind", ["bot", "group", "mismatched", "voice", "bool_id"])
def test_non_owner_text_context_shapes_are_rejected(update, kind):
    if kind == "bot":
        update["message"]["from"]["is_bot"] = True
    elif kind == "group":
        update["message"]["chat"]["type"] = "group"
    elif kind == "mismatched":
        update["message"]["chat"]["id"] = 43
    elif kind == "voice":
        update["message"].pop("text")
    else:
        update["update_id"] = True
    with pytest.raises(ValueError):
        client.TelegramContext.from_update(99, update)


def test_forward_origin_is_carried_even_for_owner(update):
    update["message"]["forward_origin"] = {"type": "channel"}
    assert client.TelegramContext.from_update(99, update).forwarded


@pytest.fixture
def transport(monkeypatch):
    class Connection:
        response = b'{"status":"done","message":"Completed"}\n'
        sent = None
        stream = None
        chunk = 4096

        def __init__(self):
            self.timeouts = []

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def settimeout(self, timeout):
            self.timeouts.append(timeout)
            self.timeout = self.timeouts[0]

        def connect(self, path):
            self.path = path

        def sendall(self, raw):
            self.sent = raw

        def recv(self, size):
            if self.stream is None:
                self.stream = io.BytesIO(self.response)
            return self.stream.read(min(size, self.chunk))

    conn = Connection()
    monkeypatch.setattr(client.socket, "socket", lambda *args: conn)
    monkeypatch.setattr(client, "peer_uid", lambda conn: 2345)
    return conn


def test_model_action_cannot_override_event_identity(update, transport):
    context = client.TelegramContext.from_update(99, update)
    broker = client.BrokerClient(Path("/private/actions.sock"), 2345)
    action = {"name": "decide", "company": "Acme Ltd", "verdict": "worth contacting"}
    assert broker.request(context, action)["status"] == "done"
    envelope = json.loads(transport.sent)
    assert envelope["bot_id"] == 99 and envelope["user_id"] == envelope["chat_id"] == 42
    assert envelope["source_text"] == "/keep Acme Ltd"
    assert transport.timeout == 65 and all(0 < value <= 65 for value in transport.timeouts)
    with pytest.raises(ValueError):
        broker.request(context, dict(action, user_id=999))


def test_wrong_broker_uid_receives_no_request(update, transport, monkeypatch):
    monkeypatch.setattr(client, "peer_uid", lambda conn: 9999)
    broker = client.BrokerClient(Path("/private/actions.sock"), 2345)
    assert broker.request(client.TelegramContext.from_update(99, update), {"name": "status"})["status"] == "uncertain"
    assert transport.sent is None


@pytest.mark.parametrize("response", [b"bad json\n", b'{}\n', b'{"status":"done","message":"missing newline"}', b"x" * 500000])
def test_bad_response_never_claims_action_success(update, transport, response):
    transport.response = response
    broker = client.BrokerClient(Path("/private/actions.sock"), 2345)
    assert broker.request(client.TelegramContext.from_update(99, update), {"name": "status"})["status"] == "uncertain"


@pytest.mark.parametrize("response", [
    b"[" * 4000 + b"]" * 4000 + b"\n", b'{"status":["done"],"message":"x"}\n',
    b'{"status":"done","message":"x","extra":1}\n', b'{"status":"ok","message":"x"}\n',
    b'{"status":"done","message":7}\n', b"\xff\xfe\n", b"",
])
def test_malformed_or_hostile_responses_are_uncertain(update, transport, response):
    transport.response = response
    broker = client.BrokerClient(Path("/private/actions.sock"), 2345)
    assert broker.request(client.TelegramContext.from_update(99, update), {"name": "status"}) == client.UNCERTAIN


def test_fragmented_response_is_reassembled(update, transport):
    transport.chunk = 3
    broker = client.BrokerClient(Path("/private/actions.sock"), 2345)
    result = broker.request(client.TelegramContext.from_update(99, update), {"name": "status"})
    assert result == {"status": "done", "message": "Completed"}


def test_connect_failure_is_uncertain(update, monkeypatch):
    class Refused:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def settimeout(self, timeout):
            pass

        def connect(self, path):
            raise ConnectionRefusedError()

    monkeypatch.setattr(client.socket, "socket", lambda *args: Refused())
    broker = client.BrokerClient(Path("/private/actions.sock"), 2345)
    assert broker.request(client.TelegramContext.from_update(99, update), {"name": "status"})["status"] == "uncertain"


def test_invalid_action_is_refused_before_any_connection(update, monkeypatch):
    monkeypatch.setattr(client.socket, "socket", lambda *args: pytest.fail("connected"))
    broker = client.BrokerClient(Path("/private/actions.sock"), 2345)
    context = client.TelegramContext.from_update(99, update)
    for action in ({"name": "shell", "command": "id"}, {"name": "status", "chat_id": 1}, "status"):
        with pytest.raises(ValueError):
            broker.request(context, action)


def test_oversized_request_is_refused_before_any_connection(update, monkeypatch):
    monkeypatch.setattr(client.socket, "socket", lambda *args: pytest.fail("connected"))
    update["message"]["text"] = "\u2603" * 4096
    broker = client.BrokerClient(Path("/private/actions.sock"), 2345)
    with pytest.raises(ValueError):
        broker.request(client.TelegramContext.from_update(99, update), {"name": "status"})


def test_context_must_be_a_trusted_context_object(transport):
    broker = client.BrokerClient(Path("/private/actions.sock"), 2345)
    fake = {"bot_id": 99, "update_id": 1, "user_id": 42, "chat_id": 42, "source_text": "/keep A", "forwarded": False}
    with pytest.raises(ValueError):
        broker.request(fake, {"name": "status"})
    assert transport.sent is None


@pytest.mark.parametrize("kwargs", [
    {"chat_id": -42}, {"user_id": True}, {"forwarded": "no"}, {"source_text": "x" * 4097},
    {"bot_id": 0}, {"update_id": -1}, {"source_text": None},
])
def test_context_construction_is_validated(kwargs):
    values = dict(bot_id=99, update_id=1, user_id=42, chat_id=42, source_text="/status", forwarded=False)
    values.update(kwargs)
    with pytest.raises(ValueError):
        client.TelegramContext(**values)


@pytest.mark.parametrize("update", [
    {}, {"update_id": 1}, {"update_id": 1, "message": None}, {"update_id": 1, "message": {"text": "/keep A"}},
    {"update_id": 1, "message": {"from": 42, "chat": {"id": 42, "type": "private"}, "text": "x"}},
    {"update_id": 1, "edited_message": {"from": {"id": 42, "is_bot": False},
                                        "chat": {"id": 42, "type": "private"}, "text": "/keep A"}},
    [],
])
def test_malformed_updates_fail_closed_with_value_error(update):
    with pytest.raises(ValueError):
        client.TelegramContext.from_update(99, update)


def test_missing_is_bot_and_bad_bot_id_are_rejected(update):
    del update["message"]["from"]["is_bot"]
    with pytest.raises(ValueError):
        client.TelegramContext.from_update(99, update)
    update["message"]["from"]["is_bot"] = False
    for bot_id in (0, True, "99"):
        with pytest.raises(ValueError):
            client.TelegramContext.from_update(bot_id, update)


@pytest.mark.parametrize("key,value", [
    ("forward_from", {"id": 7}), ("forward_from_chat", {"id": -7}), ("forward_date", 1),
    ("forward_sender_name", "Someone"), ("via_bot", {"id": 8, "is_bot": True}), ("is_automatic_forward", True),
])
def test_forwarded_or_inline_bot_content_is_marked(update, key, value):
    update["message"][key] = value
    assert client.TelegramContext.from_update(99, update).forwarded


@pytest.mark.parametrize("args", [
    (Path("relative.sock"), 2345), ("/private/actions.sock", 2345), (Path("/private/actions.sock"), 0),
    (Path("/private/actions.sock"), True),
])
def test_client_construction_is_validated(args):
    with pytest.raises(ValueError):
        client.BrokerClient(*args)
    with pytest.raises(ValueError):
        client.BrokerClient(Path("/private/actions.sock"), 2345, timeout=0)
