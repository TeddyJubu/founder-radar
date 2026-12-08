import json
import socket
import threading

import pytest

from radar.admin import codex_auth_control as control


class Manager:
    def __init__(self):
        self.calls = []

    def status(self):
        self.calls.append('status')
        return {'status': 'connected', 'connection_test': 'passed', 'internal_secret': 'hidden'}


def exchange(monkeypatch, raw, uid=42):
    monkeypatch.setattr(control, 'peer_uid', lambda conn: uid)
    left, right = socket.socketpair()
    manager = Manager()
    worker = threading.Thread(target=control.handle, args=(left, 42, manager))
    worker.start()
    try:
        right.sendall(raw + b'\n')
        result = json.loads(right.recv(4096))
        worker.join(3)
        assert not worker.is_alive()
        return result, manager.calls
    finally:
        left.close()
        right.close()


def test_only_authorized_peer_and_sanitized_status(monkeypatch):
    view, calls = exchange(monkeypatch, b'{"action":"status"}')
    assert view['status'] == 'connected'
    assert calls == ['status']
    assert 'hidden' not in json.dumps(view)


def test_wrong_uid_cannot_dispatch_or_receive_codes(monkeypatch):
    view, calls = exchange(monkeypatch, b'{"action":"status"}', uid=99)
    assert view['status'] == 'unavailable'
    assert calls == []


@pytest.mark.parametrize('payload', [b'{}', b'null', b'[]', b'{"action":"shell"}',
    b'{"action":"status","home":"/tmp"}', b'{"action":[]}', b'x'*513])
def test_bad_frames_fail_closed(monkeypatch, payload):
    view, calls = exchange(monkeypatch, payload)
    assert view['status'] == 'unavailable'
    assert calls == []


@pytest.mark.parametrize('changes', [{'verification_uri': 'https://evil.example/'},
    {'user_code': 'bad-code'}, {'expires_at': float('nan')}, {'expires_at': True}])
def test_invalid_device_data_is_rejected(changes):
    view = {'status': 'pending', 'connection_test': 'untested', 'user_code': 'ABCD-EFGHI',
            'expires_at': 1900000000, 'verification_uri': control._URL, **changes}
    with pytest.raises(ValueError):
        control.public_status(view)


def test_client_rejects_relative_paths_and_root_identity():
    for path, uid in [('relative', 42), ('/tmp/control', 0)]:
        with pytest.raises(ValueError):
            control.AuthControlClient(path, uid)


def test_auth_service_is_separate_and_cannot_access_radar_or_bot_secrets():
    from pathlib import Path
    unit = (Path(__file__).resolve().parents[2] / 'deploy/founder-radar-codex-auth-control.service').read_text()
    for setting in ('User=radarconversation', 'Group=radar', 'ProtectSystem=strict',
                    'ProtectHome=true', 'NoNewPrivileges=true', 'RuntimeDirectoryMode=0710',
                    'CODEX_HOME=/var/lib/founder-radar-conversation/codex',
                    '/var/lib/founder-radar-broker', '/var/lib/founder-radar-codex',
                    '/etc/founder-radar/telegram-bridge.conf'):
        assert setting in unit
    assert 'TELEGRAM_BOT_TOKEN' not in unit
    assert 'telegram-bridge.enabled' not in unit
