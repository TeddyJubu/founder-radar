"""The Codex auth card in the Control room (`prototype/admin.html`).

Two layers are checked. The markup is asserted statically: the card, the
device-flow elements and the safe-surface rules (code and URL set through
``textContent``/``href``, the sign-in link opened in a new tab with
``noopener noreferrer``). The behaviour is asserted by slicing the real
``codex*`` functions out of the page script and running them in Node against
a stub DOM — the poll bound, the GET-only status poll, the POST actions and
the error element all run the same code the browser does.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
HTML = (ROOT / "prototype" / "admin.html").read_text()
SCRIPT = re.search(r"<script>(.*?)</script>", HTML, re.S).group(1)


def _codex_block() -> str:
    """The contiguous codex section of the page script, verbatim."""
    start = SCRIPT.index("var CODEX_POLL_MS")
    end = SCRIPT.index("var ROBOTS_OVERRIDE_CONFIRM")
    return SCRIPT[start:end]


PRELUDE = r"""
var els = {};
function $(id) {
  if (!els[id]) els[id] = { id: id, hidden: false, disabled: false,
    textContent: '', className: '', href: '',
    removeAttribute: function (n) { if (n === 'href') this.href = ''; } };
  return els[id];
}
function cap(s) { return String(s || '').replace(/^./, function (c) { return c.toUpperCase(); }); }
function fmtDuration(s) { return s + ' s'; }
var state = { tab: 'settings', codex: null };
var apiCalls = [];
var apiQueue = [];
var apiShouldThrow = null;
async function api(path, opts) {
  apiCalls.push({ path: path, method: (opts && opts.method) || 'GET' });
  if (apiShouldThrow) { var e = new Error(apiShouldThrow); apiShouldThrow = null; throw e; }
  return apiQueue.shift() || { status: 'disconnected' };
}
var timers = [];
var intervals = [];
setTimeout = function (fn, ms) { timers.push({ fn: fn, ms: ms }); return timers.length; };
clearTimeout = function (id) {};
setInterval = function (fn, ms) { intervals.push({ fn: fn, ms: ms }); return intervals.length; };
clearInterval = function (id) {};
"""

SCENARIOS = r"""
(async function () {
  var out = {};
  var soon = Math.floor(Date.now() / 1000) + 600;
  var pending = { status: 'pending', message: 'Finish sign-in in the browser.',
    user_code: 'ABCD-1234', verification_uri: 'https://auth.openai.com/codex/device',
    expires_at: soon, connection_test: 'untested',
    providers: { extraction: 'openai', qa: 'openai' } };

  renderCodex(pending);
  out.pending = {
    status: els['codex-status'].textContent,
    message: els['codex-message'].textContent,
    providers: els['codex-providers'].textContent,
    deviceHidden: els['codex-device'].hidden,
    linkHref: els['codex-link'].href,
    linkText: els['codex-link'].textContent,
    code: els['codex-code'].textContent,
    connectDisabled: els['codex-connect'].disabled,
    testDisabled: els['codex-test'].disabled,
    cancelHidden: els['codex-cancel'].hidden,
    pollTimers: timers.length,
    intervals: intervals.length
  };

  var seen = JSON.stringify(out.pending);
  state.tab = 'flow';
  renderCodex(pending);
  out.noPollOffSettings = timers.length === out.pending.pollTimers;
  state.tab = 'settings';

  var beforeConnected = timers.length;
  renderCodex({ status: 'connected', message: 'Signed in.', connection_test: 'untested',
    providers: { extraction: 'openai', qa: 'openai' } });
  out.connected = {
    connectLabel: els['codex-connect'].textContent,
    connectDisabled: els['codex-connect'].disabled,
    testDisabled: els['codex-test'].disabled,
    cancelHidden: els['codex-cancel'].hidden,
    deviceHidden: els['codex-device'].hidden,
    pollTimers: timers.length - beforeConnected
  };

  timers.length = 0;
  apiQueue.push(pending);
  await codexPost('/api/admin/codex/connect');
  out.connectCall = apiCalls[apiCalls.length - 1];
  out.codeAfterConnect = els['codex-code'].textContent;

  var timerCount = timers.length;
  apiQueue.push({ status: 'connected', message: 'Signed in.', providers: {} });
  await timers[0].fn();
  out.pollCall = apiCalls[apiCalls.length - 1];

  timers.length = 0;
  apiShouldThrow = 'Auth service unreachable.';
  await codexPost('/api/admin/codex/test');
  out.error = { text: els['codex-error'].textContent, hidden: els['codex-error'].hidden };

  intervals.length = 0;
  renderCodex(pending);
  out.countdown = els['codex-countdown'].textContent;
  codexStop();
  out.stopped = { timers: timers.length, intervals: intervals.length };

  renderCodex({ status: 'starting', connection_test: 'untested', providers: {} });
  out.startingConnectDisabled = els['codex-connect'].disabled;
  out.startingCancelHidden = els['codex-cancel'].hidden;

  renderCodex({ status: 'connected', message: 'Signed in.', providers: {} });
  apiQueue.push(pending);
  var stalePromise = loadCodex();
  codexStop();
  await stalePromise;
  out.staleGet = { status: els['codex-status'].textContent,
    deviceHidden: els['codex-device'].hidden, code: els['codex-code'].textContent };

  state.tab = 'flow';
  var callsBefore = apiCalls.length;
  await loadCodex();
  out.offTabGetSkipped = apiCalls.length === callsBefore;
  state.tab = 'settings';

  apiQueue.push(pending);
  var postPromise = codexPost('/api/admin/codex/connect');
  var callsAtPost = apiCalls.length;
  var dupPromise = codexPost('/api/admin/codex/test');
  var getPromise = loadCodex();
  await dupPromise;
  await getPromise;
  out.duplicatePostSkipped = apiCalls.length === callsAtPost;
  out.getDuringPostSkipped = apiCalls.length === callsAtPost;
  await postPromise;

  renderCodex({ status: 'pending', message: 'Sign in.',
    user_code: 'WXYZ-9999', verification_uri: 'https://evil.example.com/x',
    expires_at: soon, connection_test: 'untested', providers: {} });
  out.badUrl = { deviceHidden: els['codex-device'].hidden, code: els['codex-code'].textContent };

  renderCodex({ status: 'unavailable', message: 'Codex CLI not found.', providers: {} });
  out.unavailable = { connect: els['codex-connect'].disabled,
    refresh: els['codex-refresh'].disabled, test: els['codex-test'].disabled };

  renderCodex(pending);
  renderCodex({ status: 'disconnected', message: 'Not signed in.', providers: {} });
  out.cleared = { href: els['codex-link'].href, linkText: els['codex-link'].textContent,
    code: els['codex-code'].textContent, deviceHidden: els['codex-device'].hidden };

  codexPolls = CODEX_POLL_MAX;
  var timersBeforePaused = timers.length;
  renderCodex(pending);
  out.paused = { shown: !els['codex-paused'].hidden, newTimers: timers.length - timersBeforePaused };
  codexPolls = 0;

  renderCodex(Object.assign({}, pending, { target: 'telegram', message: 'Telegram AI: complete sign-in.',
    connections: { pipeline: { status: 'connected' }, telegram: { status: 'pending' } } }));
  out.telegram = { connections: els['codex-connections'].textContent,
    message: els['codex-message'].textContent, code: els['codex-code'].textContent };
  renderCodex({ status: 'disconnected', activation: 'active', providers: {},
    connections: { pipeline: { status: 'connected' }, telegram: { status: 'disconnected' } } });
  out.partialPill = els['codex-status'].textContent;

  console.log(JSON.stringify(out));
})().then(function () {}, function (e) { console.error(String(e && e.stack || e)); process.exit(1); });
"""


@pytest.fixture(scope="module")
def codex_run(tmp_path_factory):
    if not shutil.which("node"):
        pytest.skip("node is not available")
    tmp = tmp_path_factory.mktemp("codex")
    harness = tmp / "harness.js"
    harness.write_text(PRELUDE + _codex_block() + SCENARIOS)
    result = subprocess.run(["node", str(harness)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_script_parses(tmp_path):
    if not shutil.which("node"):
        pytest.skip("node is not available")
    js = tmp_path / "admin.js"
    js.write_text(SCRIPT)
    assert subprocess.run(["node", "--check", str(js)]).returncode == 0


def test_card_markup_is_static_and_safe():
    for tid in ("codex-card", "codex-status", "codex-message", "codex-providers",
                "codex-paused", "codex-device", "codex-link", "codex-code", "codex-countdown",
                "codex-connect", "codex-refresh", "codex-test", "codex-cancel",
                "codex-error"):
        assert f'data-testid="{tid}"' in HTML
    link = re.search(r'<a[^>]*id="codex-link"[^>]*>', HTML).group(0)
    assert 'target="_blank"' in link
    assert 'rel="noopener noreferrer"' in link


def test_copy_explains_verified_connect_activates_both_providers():
    assert "automatically switches extraction and Today QA to Codex" in HTML
    assert "If sign-in or verification fails, your current providers stay unchanged" in HTML
    assert "does not start a scan or stop Hermes" in HTML


def test_server_strings_never_reach_innerhtml():
    for line in _codex_block().splitlines():
        assert "innerHTML" not in line
    assert "codeEl.textContent = d.user_code" in SCRIPT
    assert "link.href = d.verification_uri" in SCRIPT
    assert "link.textContent = d.verification_uri" in SCRIPT


def test_actions_post_and_status_is_get():
    for action in ("connect", "check", "test", "cancel"):
        assert f"/api/admin/codex/{action}" in SCRIPT
    block = _codex_block()
    assert "api(path, { method: 'POST', body: {} })" in block
    assert "api('/api/admin/codex')" in block
    assert "method: 'POST', body: {} })" in block
    assert "api('/api/admin/codex'," not in block


def test_poll_is_get_only_bounded_and_scoped_to_settings():
    block = _codex_block()
    assert "CODEX_POLL_MAX" in block and "codexPolls < CODEX_POLL_MAX" in block
    assert "state.tab === 'settings'" in block
    assert "setTimeout(loadCodex, CODEX_POLL_MS)" in block
    assert "codexInFlight" in block


def test_pending_shows_code_url_countdown_and_polls(codex_run):
    p = codex_run["pending"]
    assert p["status"] == "Pending"
    assert p["deviceHidden"] is False
    assert p["linkHref"] == "https://auth.openai.com/codex/device"
    assert p["code"] == "ABCD-1234"
    assert p["connectDisabled"] is True
    assert p["testDisabled"] is True
    assert p["cancelHidden"] is False
    assert p["pollTimers"] >= 1
    assert p["intervals"] >= 1
    assert "extraction — openai" in p["providers"]


def test_connected_reconnect_test_enabled_no_poll(codex_run):
    c = codex_run["connected"]
    assert c["connectLabel"] == "Reconnect"
    assert c["connectDisabled"] is False
    assert c["testDisabled"] is False
    assert c["cancelHidden"] is True
    assert c["deviceHidden"] is True
    assert c["pollTimers"] == 0


def test_no_polling_when_settings_tab_not_active(codex_run):
    assert codex_run["noPollOffSettings"] is True


def test_connect_posts_and_poll_gets(codex_run):
    assert codex_run["connectCall"] == {"path": "/api/admin/codex/connect", "method": "POST"}
    assert codex_run["pollCall"] == {"path": "/api/admin/codex", "method": "GET"}
    assert codex_run["codeAfterConnect"] == "ABCD-1234"


def test_failed_fetch_lands_on_the_error_element(codex_run):
    assert codex_run["error"] == {"text": "Auth service unreachable.", "hidden": False}


def test_countdown_and_teardown(codex_run):
    assert codex_run["countdown"].endswith(" s")
    before = codex_run["stopped"]["intervals"]
    assert codex_run["stopped"]["timers"] >= 1 and before >= 1


def test_starting_disables_duplicates_but_allows_cancel(codex_run):
    assert codex_run["startingConnectDisabled"] is True
    assert codex_run["startingCancelHidden"] is False


def test_stale_get_after_tab_exit_is_discarded(codex_run):
    assert codex_run["staleGet"] == {
        "status": "Connected", "deviceHidden": True, "code": ""}


def test_status_get_is_not_issued_off_settings_tab(codex_run):
    assert codex_run["offTabGetSkipped"] is True


def test_post_blocks_duplicate_posts_and_gets(codex_run):
    assert codex_run["duplicatePostSkipped"] is True
    assert codex_run["getDuringPostSkipped"] is True


def test_unofficial_device_url_is_never_shown(codex_run):
    assert codex_run["badUrl"] == {"deviceHidden": True, "code": ""}


def test_unavailable_disables_every_action(codex_run):
    assert codex_run["unavailable"] == {"connect": True, "refresh": True, "test": True}


def test_leaving_pending_clears_code_and_url(codex_run):
    assert codex_run["cleared"] == {
        "href": "", "linkText": "", "code": "", "deviceHidden": True}


def test_poll_budget_exhaustion_shows_paused_copy(codex_run):
    assert codex_run["paused"] == {"shown": True, "newTimers": 0}
    assert "Refresh status to keep checking" in HTML


def test_same_card_shows_telegram_flow_and_both_connection_states(codex_run):
    assert codex_run['telegram']['connections'] == 'Pipeline — Connected · Telegram AI — Pending'
    assert codex_run['telegram']['message'].startswith('Telegram AI:')
    assert codex_run['telegram']['code'] == 'ABCD-1234'
    assert len(re.findall(r'<button\b[^>]*\sid="codex-connect"', HTML)) == 1
    assert 'credentials are never copied' in HTML
    assert 'does not start the Telegram bot' in HTML


def test_partial_connection_is_not_labelled_active(codex_run):
    assert codex_run['partialPill'] == 'Disconnected'
