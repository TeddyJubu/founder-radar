from __future__ import annotations

import threading
import time
from typing import Callable

_ACTIVE = {'starting', 'pending', 'checking', 'testing', 'cancelling'}


class CodexConnections:
    def __init__(self, pipeline, telegram, *, activate: Callable[[], None], providers: Callable[[], dict],
                 interval: float = .2):
        self.pipeline, self.telegram = pipeline, telegram
        self._activate, self._providers = activate, providers
        self._interval = interval
        self._lock = threading.RLock()
        self._generation = 0
        self._busy = False
        self._state = 'disconnected'
        self._target = 'pipeline'
        self._verified = False
        self._activation_failed = False
        self._cooldown = 0.0

    @property
    def busy(self):
        with self._lock:
            return self._busy

    def status(self):
        with self._lock:
            pipeline, telegram = self.pipeline.status(), self.telegram.status()
            active = telegram if self._target == 'telegram' else pipeline
            state = self._state
            if not self._busy and state == 'connected' and any(
                    item.get('status') != 'connected' for item in (pipeline, telegram)):
                state = 'disconnected'
            if self._busy and self._state != 'disconnected' and active.get('status') in _ACTIVE:
                state = active['status']
                if state == 'cancelling':
                    state = 'starting'
            providers = self._providers()
            label = 'Telegram AI' if self._target == 'telegram' else 'Pipeline'
            message = f'{label}: connecting Codex.' if self._busy else {
                'connected': 'Pipeline and Telegram AI are signed in. Telegram polling is unchanged.',
                'disconnected': 'Connect Codex to sign in the pipeline and Telegram AI.',
                'error': f'{label} connection failed. Click Connect again to renew that sign-in. Provider selection was not changed.',
            }.get(state, f'{label}: connection requires attention.')
            if state == 'error' and self._activation_failed:
                message = 'Both Codex connections verified, but provider activation failed. Provider selection was not changed.'
            if state == 'pending':
                message = f'{label}: complete this OpenAI sign-in. Both connections use this same button.'
            view = {'status': state, 'message': message, 'target': self._target, 'busy': self._busy,
                    'connection_test': 'running' if self._busy else 'passed' if self._verified and state == 'connected' else 'failed' if state == 'error' else 'untested',
                    'providers': providers,
                    'activation': 'active' if all(providers.get(k) == 'codex' for k in ('extraction', 'qa')) else 'inactive',
                    'connections': {key: {'status': value.get('status', 'unavailable'),
                                         'connection_test': value.get('connection_test', 'untested')}
                                    for key, value in (('pipeline', pipeline), ('telegram', telegram))},
                    'expires_at': active.get('expires_at') if state == 'pending' else None}
            if state == 'pending':
                for key in ('user_code', 'verification_uri'):
                    if key in active:
                        view[key] = active[key]
            return view

    def _start(self, action):
        with self._lock:
            if self._busy or time.monotonic() < self._cooldown:
                return self.status()
            renew = self._target if self._state == 'error' and not self._activation_failed and action == 'connect' else None
            self._generation += 1
            self._busy, self._verified, self._activation_failed = True, False, False
            self._target = 'pipeline'
            self._state = 'starting' if action == 'connect' else 'checking' if action == 'check' else 'testing'
            token = self._generation
            threading.Thread(target=self._work, args=(action, token, renew), daemon=True).start()
        return self.status()

    def connect(self):
        return self._start('connect')

    def check(self):
        return self._start('check')

    def test(self):
        return self._start('test')

    def _current(self, token):
        with self._lock:
            return self._generation == token

    def _settle(self, manager, token, deadline):
        while self._current(token) and time.monotonic() < deadline:
            view = manager.status()
            if view.get('status') not in _ACTIVE:
                return view
            time.sleep(self._interval)
        raise RuntimeError('Connection cancelled or timed out')

    def _work(self, action, token, renew):
        result = 'error'
        activation_attempted = False
        deadline = time.monotonic() + 1980
        try:
            for target, manager in (('pipeline', self.pipeline), ('telegram', self.telegram)):
                with self._lock:
                    if not self._current(token):
                        return
                    self._target = target
                    self._state = 'checking' if action != 'test' else 'testing'
                if action != 'test':
                    if target == renew:
                        view = {'status': 'disconnected'}
                    else:
                        manager.check()
                        view = self._settle(manager, token, deadline)
                    if view.get('status') != 'connected':
                        if action != 'connect' or view.get('status') == 'unavailable':
                            result = 'disconnected' if action == 'check' else 'error'
                            return
                        manager.connect()
                        view = self._settle(manager, token, deadline)
                        if view.get('status') != 'connected' or view.get('connection_test') != 'passed':
                            return
                if action != 'check':
                    if action == 'test' or view.get('connection_test') != 'passed':
                        manager.test()
                        view = self._settle(manager, token, deadline)
                    if view.get('status') != 'connected' or view.get('connection_test') != 'passed':
                        return
            with self._lock:
                if not self._current(token):
                    return
                if action != 'check':
                    activation_attempted = True
                    self._activate()
                    self._verified = True
                result = 'connected'
        except Exception:
            with self._lock:
                self._activation_failed = activation_attempted
            result = 'error'
        finally:
            with self._lock:
                if self._current(token):
                    self._state = result
                else:
                    self._state = 'disconnected'
                self._busy = False
                self._cooldown = time.monotonic() + 3

    def cancel(self):
        with self._lock:
            self._generation += 1
            self._state, self._verified = 'disconnected', False
        self.pipeline.cancel()
        self.telegram.cancel()
        return self.status()

    def close(self):
        self.cancel()
        self.pipeline.close()
