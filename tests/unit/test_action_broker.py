import json
import os
from pathlib import Path
import socket
import socketserver
import sys

import pytest

from radar.notify.action_broker import (
    ActionBroker, BrokerPolicy, CliResult, compile_action, handle_connection,
    peer_uid, run_cli,
)


@pytest.fixture
def policy():
    return BrokerPolicy(bridge_uid=1234, owner_id=42, bot_id=99, allow_mutations=True)


@pytest.fixture
def request_data():
    return {"version": 1, "bot_id": 99, "update_id": 100, "user_id": 42,
            "chat_id": 42, "action": {"name": "status"}, "source_text": "/status", "forwarded": False}


@pytest.fixture
def harness(tmp_path, policy):
    tmp_path.chmod(0o700)
    calls = []

    def runner(argv):
        calls.append(argv)
        return CliResult(0, "Completed")

    broker = ActionBroker(policy, tmp_path / "actions.db", ("/trusted/founder-radar",), runner=runner)
    return broker, calls


@pytest.mark.parametrize("action,argv", [
    ({"name": "status"}, ["status"]),
    ({"name": "today"}, ["today"]),
    ({"name": "search"}, ["search", "--background", "--send"]),
    ({"name": "search", "fund": "outward"}, ["search", "--background", "--send", "--fund", "outward"]),
    ({"name": "why", "company": "Acme Ltd"}, ["show", "--", "Acme Ltd"]),
    ({"name": "decide", "company": "Acme Ltd", "verdict": "not for me"},
     ["decide", "--verdict", "not for me", "--", "Acme Ltd"]),
])
def test_only_typed_actions_compile(action, argv):
    assert compile_action(action) == argv


@pytest.mark.parametrize("action", [
    {"name": "shell", "command": "id"}, {"name": "status", "argv": ["doctor"]},
    {"name": "search", "fund": "unknown"}, {"name": "search", "query": "anything"},
    {"name": "decide", "company": "--help", "verdict": "unsure"},
    {"name": "decide", "company": "Acme\nLtd", "verdict": "unsure"},
    {"name": "decide", "company": "Acme", "verdict": "pass"},
    {"name": "why", "company": "x" * 241}, [], None,
])
def test_unknown_fields_flags_and_invalid_values_fail_closed(action):
    with pytest.raises(ValueError):
        compile_action(action)


def test_authorized_action_uses_real_cli_shape_and_no_shell(harness, request_data):
    broker, calls = harness
    request_data["action"] = {"name": "decide", "company": "Acme; echo no", "verdict": "worth contacting"}
    request_data["source_text"] = '/keep "Acme; echo no"'
    assert broker.handle(1234, request_data)["status"] == "done"
    assert calls == [["/trusted/founder-radar", "decide", "--verdict", "worth contacting", "--", "Acme; echo no"]]


@pytest.mark.parametrize("field,value", [("user_id", 43), ("chat_id", -42), ("bot_id", 100)])
def test_sender_private_chat_and_bot_are_all_enforced(harness, request_data, field, value):
    broker, calls = harness
    request_data[field] = value
    assert broker.handle(1234, request_data)["status"] == "denied"
    assert calls == []


@pytest.mark.parametrize("text,forwarded", [("Tell me about Acme", False), ("/reject Different Ltd", False), ("/keep Acme", False), ("/reject Acme", True)])
def test_model_cannot_invent_or_forward_a_decision(harness, request_data, text, forwarded):
    broker, calls = harness
    request_data.update(source_text=text, forwarded=forwarded,
                        action={"name": "decide", "company": "Acme", "verdict": "not for me"})
    assert broker.handle(1234, request_data)["status"] == "denied"
    assert calls == []


def test_search_must_match_owner_fund(harness, request_data):
    broker, calls = harness
    request_data.update(source_text="/search outward", action={"name": "search", "fund": "dsw"})
    assert broker.handle(1234, request_data)["status"] == "denied"
    request_data["action"]["fund"] = "outward"
    assert broker.handle(1234, request_data)["status"] == "done"
    assert calls == [["/trusted/founder-radar", "search", "--background", "--send", "--fund", "outward"]]


def test_mutations_are_disabled_by_default(tmp_path, request_data):
    policy = BrokerPolicy(1234, 42, 99)
    broker = ActionBroker(policy, tmp_path / "actions.db", ("/trusted/founder-radar",),
                          runner=lambda argv: pytest.fail("mutating action"))
    request_data.update(source_text="/search", action={"name": "search"})
    assert broker.handle(1234, request_data)["status"] == "disabled"


def test_peer_identity_cannot_be_supplied_in_json(harness, request_data):
    broker, calls = harness
    assert broker.handle(9999, request_data)["status"] == "denied"
    request_data["peer_uid"] = 1234
    assert broker.handle(1234, request_data)["status"] == "invalid"
    assert calls == []


@pytest.mark.parametrize("field,value", [("update_id", True), ("update_id", -1), ("version", True)])
def test_strict_envelope_types(harness, request_data, field, value):
    broker, calls = harness
    request_data[field] = value
    assert broker.handle(1234, request_data)["status"] == "invalid"
    assert calls == []


def test_duplicate_is_cached_across_broker_restart(harness, request_data, policy, tmp_path):
    broker, calls = harness
    first = broker.handle(1234, request_data)
    restarted = ActionBroker(policy, tmp_path / "actions.db", ("/trusted/founder-radar",),
                             runner=lambda argv: pytest.fail("duplicate executed"))
    assert restarted.handle(1234, request_data) == first
    assert len(calls) == 1
    assert (tmp_path / "actions.db").stat().st_mode & 0o777 == 0o600


def test_reused_update_with_different_action_is_refused(harness, request_data):
    broker, calls = harness
    broker.handle(1234, request_data)
    request_data["action"] = {"name": "today"}
    assert broker.handle(1234, request_data)["status"] == "conflict"
    assert len(calls) == 1


def test_crash_after_reservation_does_not_replay(policy, request_data, tmp_path):
    def crash(argv):
        raise KeyboardInterrupt()

    broker = ActionBroker(policy, tmp_path / "actions.db", ("/trusted/founder-radar",), runner=crash)
    with pytest.raises(KeyboardInterrupt):
        broker.handle(1234, request_data)
    restarted = ActionBroker(policy, tmp_path / "actions.db", ("/trusted/founder-radar",),
                             runner=lambda argv: pytest.fail("uncertain action replayed"))
    assert restarted.handle(1234, request_data)["status"] == "uncertain"


def test_uncertain_failure_is_sanitized_and_never_retried(policy, request_data, tmp_path):
    calls = []

    def fail(argv):
        calls.append(argv)
        raise RuntimeError("SECRET must not leak")

    broker = ActionBroker(policy, tmp_path / "actions.db", ("/trusted/founder-radar",), runner=fail)
    result = broker.handle(1234, request_data)
    assert result["status"] == "uncertain"
    assert "SECRET" not in json.dumps(result)
    assert broker.handle(1234, request_data) == result
    assert len(calls) == 1


def test_nonzero_exit_is_not_reported_success(policy, request_data, tmp_path):
    broker = ActionBroker(policy, tmp_path / "actions.db", ("/trusted/founder-radar",),
                          runner=lambda argv: CliResult(1, "partial SECRET"))
    result = broker.handle(1234, request_data)
    assert result["status"] == "uncertain" and "SECRET" not in json.dumps(result)


def test_journal_refuses_shared_directory_and_symlinks(tmp_path, policy):
    tmp_path.chmod(0o755)
    with pytest.raises(ValueError):
        ActionBroker(policy, tmp_path / "db", ("/trusted/founder-radar",))
    tmp_path.chmod(0o700)
    (tmp_path / "db").symlink_to(tmp_path / "other")
    with pytest.raises(ValueError):
        ActionBroker(policy, tmp_path / "db", ("/trusted/founder-radar",))


def test_cli_runner_limits_output_and_timeout():
    assert run_cli([sys.executable, "-c", "print('ok')"]).stdout.strip() == "ok"
    with pytest.raises(RuntimeError):
        run_cli([sys.executable, "-c", "print('x' * 100000)"], output_limit=100)
    with pytest.raises(TimeoutError):
        run_cli([sys.executable, "-c", "import time;time.sleep(5)"], timeout=.05)


def test_kernel_peer_uid_is_used():
    left, right = socket.socketpair()
    try:
        assert peer_uid(left) == os.geteuid()
    finally:
        left.close()
        right.close()


def test_socket_handler_has_bounded_input_and_generic_errors(harness, monkeypatch):
    from radar.notify import action_broker

    broker, calls = harness
    monkeypatch.setattr(action_broker, "peer_uid", lambda conn: 1234)
    left, right = socket.socketpair()
    try:
        right.sendall(b"x" * 8193 + b"\n")
        handle_connection(left, broker)
        response = json.loads(right.recv(4096))
        assert response["status"] == "invalid" and calls == []
    finally:
        left.close()
        right.close()


def _proc_alive(pid):
    try:
        with open(f"/proc/{pid}/stat") as handle:
            return handle.read().rsplit(")", 1)[1].split()[0] != "Z"
    except FileNotFoundError:
        return False


def _wait_dead(pid, seconds=3.0):
    import time

    deadline = time.monotonic() + seconds
    while _proc_alive(pid) and time.monotonic() < deadline:
        time.sleep(.02)
    return not _proc_alive(pid)


@pytest.mark.parametrize("company", [
    "Acme\u202eLtd", "Acme\u200bLtd", "Acme\x85Ltd", "Acme\u2028Ltd", "Acme\x7fLtd", "   ", "  -rf",
])
def test_company_rejects_unicode_controls_and_flag_like_values(company):
    with pytest.raises(ValueError):
        compile_action({"name": "why", "company": company})


def test_company_is_stripped_and_unicode_names_allowed():
    assert compile_action({"name": "why", "company": "  Café Ltd "}) == ["show", "--", "Café Ltd"]


@pytest.mark.parametrize("action", [
    {"name": "today", "fund": "dsw"}, {"name": "search", "fund": ["dsw"]}, {"name": "decide", "company": "A"},
    {"name": "decide", "company": "A", "verdict": ["unsure"]}, {"name": ["status"]}, {"name": "why", "company": 7},
    {"name": "search", "fund": "DSW"},
])
def test_more_malformed_actions_fail_closed(action):
    with pytest.raises(ValueError):
        compile_action(action)


@pytest.mark.parametrize("kwargs", [
    dict(bridge_uid=0, owner_id=42, bot_id=99), dict(bridge_uid=True, owner_id=42, bot_id=99),
    dict(bridge_uid=1234, owner_id=-42, bot_id=99), dict(bridge_uid=1234, owner_id=42, bot_id="99"),
    dict(bridge_uid=1234, owner_id=42, bot_id=99, allow_mutations=1),
])
def test_policy_requires_explicit_identities(kwargs):
    with pytest.raises(ValueError):
        BrokerPolicy(**kwargs)


@pytest.mark.parametrize("text,verdict", [
    ("/keep acme ltd", "worth contacting"), ("/decide Acme Ltd reject", "not for me"),
    ("unsure about Acme Ltd", "unsure"), ('/reject "Acme Ltd"', "not for me"),
])
def test_matching_owner_decision_phrasings_are_accepted(harness, request_data, text, verdict):
    broker, calls = harness
    request_data.update(source_text=text, action={"name": "decide", "company": "Acme Ltd", "verdict": verdict})
    assert broker.handle(1234, request_data)["status"] == "done"
    assert calls == [["/trusted/founder-radar", "decide", "--verdict", verdict, "--", "Acme Ltd"]]


@pytest.mark.parametrize("text", ["/decide Acme Ltd", "/keep", "/keep Acme Ltd and Other Ltd", "/search", ""])
def test_ambiguous_owner_text_does_not_authorize_decision(harness, request_data, text):
    broker, calls = harness
    request_data.update(source_text=text, action={"name": "decide", "company": "Acme Ltd",
                                                  "verdict": "worth contacting"})
    assert broker.handle(1234, request_data)["status"] == "denied"
    assert calls == []


def test_search_without_owner_search_intent_is_denied(harness, request_data):
    broker, calls = harness
    request_data.update(source_text="/keep Acme", action={"name": "search"})
    assert broker.handle(1234, request_data)["status"] == "denied"
    assert calls == []


def test_intent_parser_failure_fails_closed(harness, request_data, monkeypatch):
    from radar.notify import telegram_gateway

    broker, calls = harness
    monkeypatch.setattr(telegram_gateway, "decision_intent", lambda text: 1 / 0)
    request_data.update(source_text="/keep Acme", action={"name": "decide", "company": "Acme",
                                                          "verdict": "worth contacting"})
    assert broker.handle(1234, request_data)["status"] == "denied"
    assert calls == []


def test_read_only_actions_work_with_mutations_disabled(tmp_path, request_data):
    calls = []
    broker = ActionBroker(BrokerPolicy(1234, 42, 99), tmp_path / "actions.db", ("/trusted/founder-radar",),
                          runner=lambda argv: calls.append(argv) or CliResult(0, "ok"))
    request_data.update(source_text="what about acme", action={"name": "why", "company": "Acme"})
    assert broker.handle(1234, request_data)["status"] == "done"
    request_data.update(update_id=101, source_text="/keep Acme",
                        action={"name": "decide", "company": "Acme", "verdict": "worth contacting"})
    assert broker.handle(1234, request_data)["status"] == "disabled"
    assert calls == [["/trusted/founder-radar", "show", "--", "Acme"]]


def test_forwarded_content_cannot_authorize_even_read_only(harness, request_data):
    broker, calls = harness
    request_data["forwarded"] = True
    assert broker.handle(1234, request_data)["status"] == "denied"
    assert calls == []


def test_refused_requests_do_not_consume_the_update(harness, request_data):
    broker, calls = harness
    request_data.update(source_text="/reject Other", action={"name": "decide", "company": "Acme",
                                                             "verdict": "not for me"})
    assert broker.handle(1234, request_data)["status"] == "denied"
    request_data["action"] = {"name": "status"}
    assert broker.handle(1234, request_data)["status"] == "done"
    assert len(calls) == 1


@pytest.mark.parametrize("mutate", [
    lambda r: r.pop("forwarded"), lambda r: r.update(source_text=None), lambda r: r.update(source_text="x" * 4097),
    lambda r: r.update(forwarded=0), lambda r: r.update(version=2), lambda r: r.update(user_id="42"),
    lambda r: r.update(action="status"),
])
def test_envelope_shape_is_strict(harness, request_data, mutate):
    broker, calls = harness
    mutate(request_data)
    assert broker.handle(1234, request_data)["status"] == "invalid"
    assert calls == []


def test_non_dict_request_is_invalid(harness):
    broker, calls = harness
    for value in ([], "x", None, 1):
        assert broker.handle(1234, value)["status"] == "invalid"
    assert calls == []


def test_large_or_wide_output_is_bounded_for_the_wire(policy, request_data, tmp_path):
    from radar.notify.action_broker import MAX_RESPONSE

    broker = ActionBroker(policy, tmp_path / "actions.db", ("/trusted/founder-radar",),
                          runner=lambda argv: CliResult(0, "\U0001F600" * 200000))
    result = broker.handle(1234, request_data)
    assert result["status"] == "done" and result["message"]
    assert len(json.dumps(result).encode()) + 1 <= MAX_RESPONSE


def test_journal_write_failure_after_run_is_uncertain_and_not_replayed(policy, request_data, tmp_path, monkeypatch):
    import sqlite3

    calls = []
    broker = ActionBroker(policy, tmp_path / "actions.db", ("/trusted/founder-radar",),
                          runner=lambda argv: calls.append(argv) or CliResult(0, "ok"))
    real_connect = broker._connect
    opened = []

    def flaky():
        opened.append(1)
        if len(opened) == 2:
            raise sqlite3.OperationalError("disk I/O error")
        return real_connect()

    monkeypatch.setattr(broker, "_connect", flaky)
    assert broker.handle(1234, request_data)["status"] == "uncertain"
    monkeypatch.setattr(broker, "_connect", real_connect)
    assert broker.handle(1234, request_data)["status"] == "uncertain"
    assert len(calls) == 1


def test_journal_reservation_is_durable_before_the_command_runs(policy, request_data, tmp_path):
    import sqlite3

    seen = []

    def runner(argv):
        with sqlite3.connect(tmp_path / "actions.db") as conn:
            seen.append(conn.execute("SELECT request_key, result FROM action_request").fetchall())
        return CliResult(0, "ok")

    ActionBroker(policy, tmp_path / "actions.db", ("/trusted/founder-radar",), runner=runner).handle(1234, request_data)
    assert seen == [[("99:100", None)]]


def test_journal_and_cli_path_preconditions(tmp_path, policy):
    with pytest.raises(ValueError):
        ActionBroker(policy, tmp_path / "missing" / "db", ("/trusted/founder-radar",))
    with pytest.raises(ValueError):
        ActionBroker(policy, Path("relative.db"), ("/trusted/founder-radar",))
    for cli in (("founder-radar",), ("/a", "/b"), ()):
        with pytest.raises(ValueError):
            ActionBroker(policy, tmp_path / "db", cli)
    loose = tmp_path / "loose.db"
    loose.touch(mode=0o644)
    loose.chmod(0o644)
    with pytest.raises(ValueError):
        ActionBroker(policy, loose, ("/trusted/founder-radar",))
    (tmp_path / "dir.db").mkdir()
    with pytest.raises(ValueError):
        ActionBroker(policy, tmp_path / "dir.db", ("/trusted/founder-radar",))


def test_journal_refuses_symlinked_parent(tmp_path, policy):
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    (tmp_path / "link").symlink_to(real)
    with pytest.raises(ValueError):
        ActionBroker(policy, tmp_path / "link" / "db", ("/trusted/founder-radar",))


def test_cli_runner_reports_exit_code_and_does_not_use_shell(tmp_path):
    marker = tmp_path / "pwned"
    result = run_cli([sys.executable, "-c", "import sys;print(sys.argv[1]);sys.exit(3)", f"; touch {marker}"])
    assert result.returncode == 3 and result.stdout.strip() == f"; touch {marker}"
    assert not marker.exists()


def test_cli_runner_kills_same_session_leftovers_after_success(tmp_path):
    pid_file = tmp_path / "pid"
    code = ("import subprocess,sys;"
            "p=subprocess.Popen(['sleep','30'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL);"
            f"open({str(pid_file)!r},'w').write(str(p.pid));print('ok')")
    assert run_cli([sys.executable, "-c", code], timeout=10).stdout.strip() == "ok"
    assert _wait_dead(int(pid_file.read_text()))


def test_cli_runner_spares_detached_background_session(tmp_path):
    pid_file = tmp_path / "pid"
    code = ("import subprocess,sys;"
            "p=subprocess.Popen(['sleep','30'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,"
            f"start_new_session=True);open({str(pid_file)!r},'w').write(str(p.pid))")
    run_cli([sys.executable, "-c", code], timeout=10)
    pid = int(pid_file.read_text())
    try:
        assert _proc_alive(pid)
    finally:
        os.kill(pid, 9)


def test_cli_runner_timeout_kills_child_holding_stdout(tmp_path):
    import time

    pid_file = tmp_path / "pid"
    code = ("import subprocess;p=subprocess.Popen(['sleep','30']);"
            f"open({str(pid_file)!r},'w').write(str(p.pid));print('started',flush=True)")
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        run_cli([sys.executable, "-c", code], timeout=1)
    assert time.monotonic() - started < 5
    assert _wait_dead(int(pid_file.read_text()))


def test_cli_runner_timeout_after_stdout_closed():
    code = "import os,time;os.close(1);time.sleep(30)"
    with pytest.raises(TimeoutError):
        run_cli([sys.executable, "-c", code], timeout=.5)


def test_read_frame_enforces_deadline_size_and_eof():
    import time
    from radar.notify.action_broker import read_frame

    left, right = socket.socketpair()
    try:
        right.sendall(b'{"partial":')
        started = time.monotonic()
        with pytest.raises(OSError):
            read_frame(left, 100, .3)
        assert time.monotonic() - started < 2
        right.sendall(b"x" * 200)
        with pytest.raises(ValueError):
            read_frame(left, 100, 1)
    finally:
        left.close()
        right.close()
    left, right = socket.socketpair()
    try:
        right.sendall(b"abc")
        right.close()
        with pytest.raises(ValueError):
            read_frame(left, 100, 1)
    finally:
        left.close()


def test_read_frame_stops_at_first_newline():
    from radar.notify.action_broker import read_frame

    left, right = socket.socketpair()
    try:
        right.sendall(b'{"a":1}\n{"b":2}\n')
        assert read_frame(left, 100, 1) == b'{"a":1}\n'
    finally:
        left.close()
        right.close()


def _exchange(broker, payload, monkeypatch, uid=1234):
    from radar.notify import action_broker

    monkeypatch.setattr(action_broker, "peer_uid", lambda conn: uid)
    left, right = socket.socketpair()
    try:
        right.sendall(payload)
        handle_connection(left, broker)
        right.settimeout(2)
        return json.loads(right.makefile("rb").readline())
    finally:
        left.close()
        right.close()


def test_socket_handler_runs_valid_frame(harness, request_data, monkeypatch):
    broker, calls = harness
    assert _exchange(broker, json.dumps(request_data).encode() + b"\n", monkeypatch)["status"] == "done"
    assert calls == [["/trusted/founder-radar", "status"]]


def test_socket_handler_rejects_wrong_peer_without_reading(harness, request_data, monkeypatch):
    broker, calls = harness
    assert _exchange(broker, json.dumps(request_data).encode() + b"\n", monkeypatch, uid=4321)["status"] == "denied"
    assert calls == []


@pytest.mark.parametrize("payload", [b"[" * 4000 + b"]" * 4000 + b"\n", b"\xff\n", b"not json\n", b'{"version":1}'])
def test_socket_handler_hostile_frames_are_generic_invalid(harness, monkeypatch, payload):
    broker, calls = harness
    assert _exchange(broker, payload, monkeypatch)["status"] == "invalid"
    assert calls == []


def test_socket_handler_parser_recursion_is_invalid(harness, request_data, monkeypatch):
    from radar.notify import action_broker

    broker, calls = harness

    def deep(raw):
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(action_broker, "peer_uid", lambda conn: 1234)
    left, right = socket.socketpair()
    try:
        right.sendall(json.dumps(request_data).encode() + b"\n")
        with monkeypatch.context() as patch:
            patch.setattr(action_broker.json, "loads", deep)
            handle_connection(left, broker)
        right.settimeout(2)
        result = json.loads(right.makefile("rb").readline())
    finally:
        left.close()
        right.close()
    assert result == {"status": "invalid", "message": "Request could not be processed"}
    assert calls == []


def test_socket_handler_unexpected_error_is_uncertain(harness, request_data, monkeypatch):
    broker, calls = harness
    monkeypatch.setattr(broker, "handle", lambda uid, request: (_ for _ in ()).throw(LookupError("SECRET")))
    result = _exchange(broker, json.dumps(request_data).encode() + b"\n", monkeypatch)
    assert result["status"] == "uncertain" and "SECRET" not in json.dumps(result)


def test_client_and_broker_round_trip_over_real_unix_socket(harness, request_data, monkeypatch, tmp_path):
    import socketserver
    import threading
    from radar.notify import action_broker, broker_client

    broker, calls = harness
    monkeypatch.setattr(action_broker, "peer_uid", lambda conn: 1234)
    monkeypatch.setattr(broker_client, "peer_uid", lambda conn: 2345)

    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            handle_connection(self.request, broker)

    path = tmp_path / "actions.sock"
    real_socket = next(cls for cls in socket.socket.__mro__ if cls.__module__ == "socket")

    class LocalUnixSocket(real_socket):
        def connect(self, address):
            assert self.family == socket.AF_UNIX and address == str(path)
            return super().connect(address)

    monkeypatch.setattr(broker_client.socket, "socket", LocalUnixSocket)
    with socketserver.UnixStreamServer(str(path), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .05}, daemon=True)
        thread.start()
        try:
            update = {"update_id": 100, "message": {"from": {"id": 42, "is_bot": False},
                                                    "chat": {"id": 42, "type": "private"}, "text": "/keep Acme"}}
            context = broker_client.TelegramContext.from_update(99, update)
            client = broker_client.BrokerClient(path, 2345, timeout=5)
            action = {"name": "decide", "company": "Acme", "verdict": "worth contacting"}
            assert client.request(context, action) == {"status": "done", "message": "Completed"}
            assert client.request(context, action) == {"status": "done", "message": "Completed"}
            assert client.request(context, {"name": "today"})["status"] == "conflict"
        finally:
            server.shutdown()
            thread.join(2)
    assert calls == [["/trusted/founder-radar", "decide", "--verdict", "worth contacting", "--", "Acme"]]


# --- Startup singleton: one live broker per socket, fail closed -------------


FAKE_UID, BRIDGE_UID, BRIDGE_GID = 1000, 2000, 2000


@pytest.fixture
def startup(tmp_path, monkeypatch):
    """A socket/journal layout owned by a fake service uid; euid is patched.

    Runs as root so files can be chowned to the fake uid; skipped elsewhere.
    """
    if os.geteuid() != 0:
        pytest.skip("startup layout requires chown (root-only test environment)")
    from radar.notify import action_broker

    sock_dir = tmp_path / "broker"
    journal_dir = tmp_path / "journal"
    sock_dir.mkdir()
    journal_dir.mkdir()
    os.chown(sock_dir, FAKE_UID, BRIDGE_GID)
    sock_dir.chmod(0o710)
    os.chown(journal_dir, FAKE_UID, FAKE_UID)
    journal_dir.chmod(0o700)
    journal = journal_dir / "actions.db"
    journal.touch(mode=0o600)
    os.chown(journal, FAKE_UID, FAKE_UID)
    lock = sock_dir / "actions.sock.lock"
    lock.touch(mode=0o600)
    os.chown(lock, FAKE_UID, FAKE_UID)
    sock = sock_dir / "actions.sock"
    monkeypatch.setattr(action_broker.os, "geteuid", lambda: FAKE_UID)
    monkeypatch.setattr(socketserver.UnixStreamServer, "serve_forever", lambda self, poll_interval=0.5: None)
    argv = ["action_broker", "--socket", str(sock), "--journal", str(journal),
            "--bridge-uid", str(BRIDGE_UID), "--bridge-gid", str(BRIDGE_GID),
            "--owner-id", "42", "--bot-id", "99", "--radar-bin", "/trusted/founder-radar"]
    monkeypatch.setattr(sys, "argv", argv)
    return sock, journal, lock


def _bound_socket(path):
    server = socket.socket(socket.AF_UNIX)
    server.bind(str(path))
    server.listen(1)
    return server


def test_main_acquires_lock_and_cleans_stale_socket(startup):
    from radar.notify import action_broker

    sock, journal, lock = startup
    stale = _bound_socket(sock)
    stale.close()
    os.chown(sock, FAKE_UID, FAKE_UID)
    action_broker.main()
    assert not sock.exists()
    assert lock.exists()
    os.close(action_broker._acquire_instance_lock(lock))


def test_main_second_instance_never_touches_live_socket(startup):
    from radar.notify import action_broker

    sock, journal, lock = startup
    live = _bound_socket(sock)
    os.chown(sock, FAKE_UID, FAKE_UID)
    held = action_broker._acquire_instance_lock(lock)
    try:
        with pytest.raises(SystemExit):
            action_broker.main()
        assert sock.exists()
        assert live.getsockname() == str(sock)
    finally:
        live.close()
        os.close(held)


def test_main_refuses_non_socket_occupant_and_preserves_it(startup):
    from radar.notify import action_broker

    sock, journal, lock = startup
    sock.write_text("not a socket")
    os.chown(sock, FAKE_UID, FAKE_UID)
    with pytest.raises(SystemExit):
        action_broker.main()
    assert sock.read_text() == "not a socket"


def test_main_refuses_foreign_owned_socket(startup):
    from radar.notify import action_broker

    sock, journal, lock = startup
    foreign = _bound_socket(sock)
    foreign.close()
    os.chown(sock, 9999, FAKE_UID)
    with pytest.raises(SystemExit):
        action_broker.main()
    assert sock.exists()


@pytest.mark.parametrize("bad", ["symlink", "permissive", "foreign"])
def test_instance_lock_fails_closed_on_unsafe_file(startup, bad):
    from radar.notify import action_broker

    sock, journal, lock = startup
    target = lock
    if bad == "symlink":
        real = startup[0].parent / "real.lock"
        real.touch()
        target.unlink()
        target.symlink_to(real)
    elif bad == "permissive":
        target.chmod(0o644)
    else:
        os.chown(target, 9999, 9999)
    with pytest.raises(ValueError):
        action_broker._acquire_instance_lock(target)


def test_instance_lock_is_exclusive_and_fail_closed(startup):
    from radar.notify import action_broker

    sock, journal, lock = startup
    first = action_broker._acquire_instance_lock(lock)
    try:
        with pytest.raises(ValueError):
            action_broker._acquire_instance_lock(lock)
    finally:
        os.close(first)
    second = action_broker._acquire_instance_lock(lock)
    os.close(second)
