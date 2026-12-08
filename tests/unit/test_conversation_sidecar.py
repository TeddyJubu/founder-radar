"""Offline tests for the restricted bridge conversation sidecar."""

import io
import json
import sys
from unittest.mock import patch

import pytest

from radar.notify import conversation_sidecar
from radar.agents.codex import CodexUnavailable


class _FakeStdout(io.StringIO):
    pass


def _run_main(payload: bytes):
    class FakeStdin:
        def __init__(self, data):
            self.buffer = io.BytesIO(data)

    stdout = _FakeStdout()
    code = conversation_sidecar.main(stdin=FakeStdin(payload), stdout=stdout)
    return code, stdout.getvalue()


def test_main_returns_reply_for_valid_request():
    with patch.object(conversation_sidecar, "converse", return_value="a plain answer"):
        code, out = _run_main(json.dumps({"text": "hello"}).encode() + b"\n")
    assert code == 0
    assert json.loads(out) == {"reply": "a plain answer"}


@pytest.mark.parametrize("payload", [
    b"not-json",
    b"{}",
    json.dumps({"text": ""}).encode(),
    json.dumps({"text": "hi", "extra": True}).encode(),
    json.dumps({"text": "x" * 5000}).encode(),
    json.dumps({"text": 42}).encode(),
])
def test_main_rejects_malformed_or_oversized_requests(payload):
    code, out = _run_main(payload)
    assert code != 0
    assert out == ""


def test_main_fails_closed_on_runner_errors():
    with patch.object(conversation_sidecar, "converse", side_effect=CodexUnavailable("exit 1")):
        code, out = _run_main(json.dumps({"text": "hi"}).encode())
    assert code != 0
    assert out == ""


def test_converse_invokes_codex_runner_tool_free_and_bounds_reply():
    calls = {}

    class FakeRunner:
        def __init__(self, timeout=0, **kwargs):
            calls["timeout"] = timeout

        def run(self, prompt, **kwargs):
            calls["prompt"] = prompt
            calls["kwargs"] = kwargs
            return "y" * 20000

    with patch.dict(sys.modules, {}):
        import radar.agents.codex as codex_mod
        with patch.object(codex_mod, "CodexRunner", FakeRunner):
            reply = conversation_sidecar.converse("what is radar?", timeout=30)

    assert calls["timeout"] == 30
    assert calls["prompt"] == "what is radar?"
    assert calls["kwargs"]["allow_tools"] is False
    assert len(reply) == 12000
