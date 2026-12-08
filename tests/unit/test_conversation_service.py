import json
from pathlib import Path
import socket

import pytest

from radar.notify import conversation_client, conversation_service


@pytest.mark.parametrize("payload", [None, [], {}, {"text": ""}, {"text": 1}, {"text": "x" * 4097},
                                     {"text": "hi", "action": "decide"}, {"text": "hi", "peer_uid": 42}])
def test_only_bounded_conversation_text_is_accepted(payload):
    with pytest.raises((ValueError, TypeError)):
        conversation_service.parse_request(json.dumps(payload).encode())


def test_unicode_text_budget_is_not_confused_with_wire_bytes():
    text = "界" * 4096
    assert conversation_service.parse_request(json.dumps({"text": text}, ensure_ascii=False).encode()) == text


def exchange(monkeypatch, uid, payload, runner):
    monkeypatch.setattr(conversation_service, "peer_uid", lambda conn: uid)
    left, right = socket.socketpair()
    try:
        right.sendall(json.dumps(payload, ensure_ascii=False).encode() + b"\n")
        conversation_service.handle_connection(left, 42, runner)
        return json.loads(right.recv(131072))
    finally:
        left.close()
        right.close()


def test_wrong_kernel_peer_cannot_invoke_inference(monkeypatch):
    result = exchange(monkeypatch, 43, {"text": "hello"}, lambda _: pytest.fail("wrong peer ran inference"))
    assert result == {"error": "Conversation unavailable"}


def test_valid_peer_receives_only_the_text_reply(monkeypatch):
    seen = []
    def runner(text):
        seen.append(text)
        return "reply"
    assert exchange(monkeypatch, 42, {"text": "hello"}, runner) == {"reply": "reply"}
    assert seen == ["hello"]


def test_action_or_identity_fields_cannot_reach_inference(monkeypatch):
    assert exchange(monkeypatch, 42, {"text": "hello", "action": {"name": "decide"}},
                    lambda _: pytest.fail("action reached inference")) == {"error": "Conversation unavailable"}


def test_inference_errors_do_not_leak_details(monkeypatch):
    def fail(text):
        raise RuntimeError("private diagnostic must not leave the service")
    assert exchange(monkeypatch, 42, {"text": "hello"}, fail) == {"error": "Conversation unavailable"}


@pytest.mark.parametrize("reply", [None, {}, "", "x" * 12001])
def test_invalid_model_reply_is_not_returned(monkeypatch, reply):
    assert exchange(monkeypatch, 42, {"text": "hello"}, lambda _: reply) == {"error": "Conversation unavailable"}


@pytest.mark.parametrize("uid", [0, -1, True])
def test_client_refuses_untrusted_service_identity_before_connect(uid):
    with pytest.raises(ValueError):
        conversation_client.request(Path("/not/a/socket"), uid, "hello")


def test_service_refuses_root_or_shared_identity(tmp_path, monkeypatch):
    monkeypatch.setattr(conversation_service.os, "geteuid", lambda: 0)
    with pytest.raises(ValueError):
        conversation_service.serve(tmp_path / "service.sock", 42, 42)
    monkeypatch.setattr(conversation_service.os, "geteuid", lambda: 42)
    with pytest.raises(ValueError):
        conversation_service.serve(tmp_path / "service.sock", 42, 42)
