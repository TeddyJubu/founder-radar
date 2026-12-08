from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import socket
import socketserver
import stat

from radar.admin.codex_auth import CodexAuthManager, _CODE, _URL
from radar.notify.action_broker import _acquire_instance_lock, _clear_stale_socket, peer_uid, read_frame

_ACTIONS = {'status', 'connect', 'check', 'test', 'cancel'}
_STATES = {'unavailable', 'disconnected', 'starting', 'pending', 'connected', 'checking', 'testing', 'error', 'expired'}
_KEYS = {'status', 'connection_test', 'expires_at', 'user_code', 'verification_uri'}
_UNAVAILABLE = {'status': 'unavailable', 'connection_test': 'untested', 'expires_at': None}


def public_status(view):
    if not isinstance(view, dict) or view.get('status') not in _STATES:
        raise ValueError('Invalid authentication status')
    state, test = view['status'], view.get('connection_test', 'untested')
    if test not in {'untested', 'running', 'passed', 'failed'}:
        raise ValueError('Invalid test state')
    result = {'status': state, 'connection_test': test, 'expires_at': None}
    if state == 'pending':
        code, expires = view.get('user_code'), view.get('expires_at')
        if (not isinstance(code, str) or not _CODE.fullmatch(code) or view.get('verification_uri') != _URL
                or type(expires) not in (float, int) or not math.isfinite(expires) or not 0 < expires < 1e12):
            raise ValueError('Invalid device flow')
        result.update(user_code=code, expires_at=expires, verification_uri=_URL)
    return result


def handle(conn, caller_uid, manager):
    response = dict(_UNAVAILABLE)
    try:
        if peer_uid(conn) != caller_uid:
            raise ValueError('Unauthorized peer')
        payload = json.loads(read_frame(conn, 512, 2))
        if not isinstance(payload, dict) or set(payload) != {'action'} or payload['action'] not in _ACTIONS:
            raise ValueError('Invalid authentication action')
        response = public_status(getattr(manager, payload['action'])())
    except Exception:
        pass
    try:
        conn.settimeout(2)
        conn.sendall(json.dumps(response).encode() + b'\n')
    except OSError:
        pass


class AuthControlClient:
    def __init__(self, path, uid):
        if not os.path.isabs(path) or type(uid) is not int or uid <= 0 or uid == os.geteuid():
            raise ValueError('Separate nonroot authentication service required')
        self.path, self.uid = path, uid

    def _call(self, action):
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                conn.settimeout(1)
                conn.connect(self.path)
                if peer_uid(conn) != self.uid:
                    raise ValueError('Unexpected authentication service')
                conn.sendall(json.dumps({'action': action}).encode() + b'\n')
                raw = read_frame(conn, 2048, 1)
            view = json.loads(raw)
            if not isinstance(view, dict) or not set(view) <= _KEYS:
                raise ValueError('Unexpected response fields')
            return public_status(view)
        except (OSError, ValueError, TypeError):
            return dict(_UNAVAILABLE)

    def status(self):
        return self._call('status')

    def connect(self):
        return self._call('connect')

    def check(self):
        return self._call('check')

    def test(self):
        return self._call('test')

    def cancel(self):
        return self._call('cancel')


def serve(path, caller_uid, caller_gid, manager):
    meta = path.parent.lstat()
    if (os.geteuid() == 0 or caller_uid <= 0 or caller_uid == os.geteuid() or caller_gid <= 0
            or not path.is_absolute() or path.parent.resolve() != path.parent
            or not stat.S_ISDIR(meta.st_mode) or meta.st_uid != os.geteuid()
            or meta.st_gid != caller_gid or stat.S_IMODE(meta.st_mode) != 0o710):
        raise ValueError('Private service-owned socket directory and separate caller required')
    lock = _acquire_instance_lock(path.with_name(path.name + '.lock'))
    try:
        _clear_stale_socket(path)
        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                handle(self.request, caller_uid, manager)
        os.umask(0o077)
        with socketserver.UnixStreamServer(str(path), Handler) as server:
            try:
                os.chown(path, -1, caller_gid)
                os.chmod(path, 0o660)
                server.serve_forever(poll_interval=.25)
            finally:
                path.unlink(missing_ok=True)
    finally:
        manager.close()
        os.close(lock)


def main():
    parser = argparse.ArgumentParser(description='Private fixed-action Codex authentication control')
    parser.add_argument('--socket', type=Path, required=True)
    parser.add_argument('--caller-uid', type=int, required=True)
    parser.add_argument('--caller-gid', type=int, required=True)
    args = parser.parse_args()
    try:
        serve(args.socket, args.caller_uid, args.caller_gid, CodexAuthManager(activate=lambda: None))
    except (ValueError, OSError):
        parser.exit(1, 'Authentication control could not start safely\n')


if __name__ == '__main__':
    main()
