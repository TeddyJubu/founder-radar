import time

from radar.admin.codex_connections import CodexConnections


class Manager:
    def __init__(self, signed=True, pending=False, failed=False):
        self.view = {'status': 'disconnected', 'connection_test': 'untested'}
        self.signed, self.pending, self.failed = signed, pending, failed
        self.calls = []

    def status(self):
        return dict(self.view)

    def check(self):
        self.calls.append('check')
        self.view['status'] = 'connected' if self.signed else 'disconnected'
        return self.status()

    def connect(self):
        self.calls.append('connect')
        self.view.update(status='pending', user_code='AAAA-BBBBB', expires_at=time.time()+900,
                         verification_uri='https://auth.openai.com/codex/device')
        return self.status()

    def test(self):
        self.calls.append('test')
        self.view.update(status='error' if self.failed else 'connected',
                         connection_test='failed' if self.failed else 'passed')
        return self.status()

    def cancel(self):
        self.calls.append('cancel')
        self.view['status'] = 'disconnected'
        return self.status()

    def close(self):
        pass


def settled(manager, state=None):
    end = time.monotonic()+3
    while time.monotonic() < end:
        view = manager.status()
        if (view['status'] == state if state else not view['busy']):
            return view
        time.sleep(.005)
    raise AssertionError('connection flow did not settle')


def make(local=None, remote=None):
    activations = []
    local, remote = local or Manager(), remote or Manager()
    manager = CodexConnections(local, remote, activate=lambda: activations.append(True),
                               providers=lambda: {'extraction': 'hermes', 'qa': 'hermes'}, interval=.005)
    return manager, local, remote, activations


def test_status_never_starts_authentication():
    manager, local, remote, activated = make()
    assert manager.status()['status'] == 'disconnected'
    assert local.calls == remote.calls == activated == []


def test_connect_reuses_saved_signins_and_verifies_both_before_activation():
    manager, local, remote, activated = make()
    manager.connect()
    assert settled(manager)['status'] == 'connected'
    assert local.calls == remote.calls == ['check', 'test']
    assert activated == [True]


def test_missing_telegram_signin_is_shown_in_same_flow_without_relogging_pipeline():
    manager, local, remote, activated = make(remote=Manager(signed=False))
    manager.connect()
    view = settled(manager, 'pending')
    assert view['target'] == 'telegram'
    assert view['user_code'] == 'AAAA-BBBBB'
    assert local.calls == ['check', 'test']
    assert remote.calls == ['check', 'connect']
    assert activated == []
    remote.view.update(status='connected', connection_test='passed')
    assert settled(manager)['status'] == 'connected'
    assert activated == [True]


def test_pipeline_failure_does_not_start_remote_or_change_providers():
    manager, _, remote, activated = make(local=Manager(failed=True))
    manager.connect()
    assert settled(manager)['status'] == 'error'
    assert remote.calls == activated == []


def test_telegram_failure_keeps_prior_provider_selection():
    manager, _, _, activated = make(remote=Manager(failed=True))
    manager.connect()
    assert settled(manager)['status'] == 'error'
    assert activated == []


def test_cancel_pending_telegram_clears_code_and_prevents_activation():
    manager, _, remote, activated = make(remote=Manager(signed=False))
    manager.connect()
    settled(manager, 'pending')
    manager.cancel()
    view = settled(manager)
    assert 'user_code' not in view
    assert activated == []
    assert 'cancel' in remote.calls


def test_duplicate_connect_does_not_start_another_login():
    manager, _, remote, _ = make(remote=Manager(signed=False))
    manager.connect()
    settled(manager, 'pending')
    manager.connect()
    assert remote.calls.count('connect') == 1
    manager.cancel()
    settled(manager)


def test_refresh_only_checks_saved_signins_never_activates():
    manager, local, remote, activated = make()
    manager.check()
    assert settled(manager)['status'] == 'connected'
    assert local.calls == remote.calls == ['check']
    assert activated == []


def test_two_missing_signins_are_sequential_and_do_not_activate_halfway():
    manager, local, remote, activated = make(Manager(signed=False), Manager(signed=False))
    manager.connect()
    assert settled(manager, 'pending')['target'] == 'pipeline'
    assert remote.calls == []
    local.view.update(status='connected', connection_test='passed')
    end = time.monotonic()+3
    while time.monotonic() < end and manager.status()['target'] != 'telegram':
        time.sleep(.005)
    assert settled(manager, 'pending')['target'] == 'telegram'
    assert activated == []
    remote.view.update(status='connected', connection_test='passed')
    assert settled(manager)['status'] == 'connected'
    assert activated == [True]


def test_next_connect_renews_a_signin_whose_saved_authentication_failed_verification():
    manager, _, remote, activated = make(remote=Manager(failed=True))
    manager.connect()
    assert settled(manager)['status'] == 'error'
    manager._cooldown = 0
    manager.connect()
    assert settled(manager, 'pending')['target'] == 'telegram'
    assert remote.calls == ['check', 'test', 'connect']
    assert activated == []
    manager.cancel()
    settled(manager)


def test_authentication_service_loss_cannot_remain_connected():
    manager, _, remote, _ = make()
    manager.connect()
    assert settled(manager)['status'] == 'connected'
    remote.view['status'] = 'unavailable'
    assert manager.status()['status'] == 'disconnected'


def test_activation_failure_is_reported_without_claiming_joint_success():
    manager, _, _, _ = make()
    manager._activate = lambda: (_ for _ in ()).throw(RuntimeError('private details'))
    manager.connect()
    view = settled(manager)
    assert view['status'] == 'error'
    assert 'private details' not in str(view)


def test_existing_manager_factory_uses_both_identities_and_defers_activation(monkeypatch):
    from radar.admin import codex_auth, codex_auth_control
    local, remote = Manager(), Manager()
    activations, noops = [], []
    monkeypatch.setenv('RADAR_CODEX_CONVERSATION_AUTH_SOCKET', '/run/test/control.sock')
    monkeypatch.setenv('RADAR_CODEX_CONVERSATION_AUTH_UID', '42')
    monkeypatch.setattr(codex_auth, '_manager', None)
    monkeypatch.setattr(codex_auth, 'CodexAuthManager', lambda **kw: noops.append(kw['activate']) or local)
    monkeypatch.setattr(codex_auth_control, 'AuthControlClient', lambda path, uid: remote)
    monkeypatch.setattr(codex_auth, 'activate_codex', lambda env: activations.append(True))
    monkeypatch.setattr(codex_auth, 'selected_provider', lambda kind: 'hermes')
    monkeypatch.setattr(codex_auth.atexit, 'register', lambda cb: None)
    manager = codex_auth.get_manager()
    assert isinstance(manager, CodexConnections)
    noops[0]()
    assert activations == []
    manager.connect()
    assert settled(manager)['status'] == 'connected'
    assert activations == [True]
