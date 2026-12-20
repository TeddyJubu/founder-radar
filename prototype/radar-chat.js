import '/radar-ui-sdk.js';

(() => {
  const dialog = document.getElementById('radar-dialog');
  const panel = document.getElementById('radar-panel');
  const launch = document.querySelector('.radar-launch');
  const log = panel.querySelector('.radar-log');
  const scroll = panel.querySelector('.radar-scroll');
  const start = panel.querySelector('.radar-start');
  const form = panel.querySelector('form');
  const input = panel.querySelector('textarea');
  const composer = panel.querySelector('ui-textarea');
  if (matchMedia('(pointer: coarse)').matches) composer.removeAttribute('submit-shortcut');
  const send = form.querySelector('button');
  const clear = panel.querySelector('.radar-clear');
  const verdictBar = document.querySelector('[data-testid="verdict-bar"]');
  if (verdictBar) {
    const positionLauncher = () => {
      launch.style.setProperty('--radar-verdict-height', verdictBar.offsetHeight + 'px');
    };
    new ResizeObserver(positionLauncher).observe(verdictBar);
    positionLauncher();
  }

  let history = [];
  let pending = false;
  let proposalActions;

  function scrollToLatest() {
    scroll.scrollTop = scroll.scrollHeight;
  }

  function element(tag, text, className) {
    const node = document.createElement(tag);
    node.textContent = text;
    if (className) node.className = className;
    return node;
  }

  function message(text, role) {
    const item = element('div', '', 'radar-message radar-' + role);
    if (role === 'assistant' || role === 'user') {
      item.append(element('span', role === 'user' ? 'You' : 'Radar', 'radar-author'));
    }
    item.append(element('div', text));
    log.append(item);
    scrollToLatest();
    return item;
  }

  function updateComposer() {
    send.disabled = pending || !input.value.trim();
    clear.disabled = pending || !log.childElementCount;

  }

  function reset() {
    history = [];
    proposalActions = null;
    log.replaceChildren();
    start.hidden = false;
    composer.value = '';
    scroll.scrollTop = 0;
    updateComposer();
  }

  async function request(path, body) {
    let response;
    try {
      response = await fetch(path, {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        cache: 'no-store',
        body: JSON.stringify(body)
      });
    } catch {
      throw new Error('Connection interrupted. Check your connection and try again.');
    }
    if (response.redirected || response.status === 401 || response.status === 403) {
      throw new Error('Sign in again or check your account permissions.');
    }
    const data = await response.json().catch(() => ({}));
    if (!response.ok || !data.reply) throw new Error(data.error || 'Radar is temporarily unavailable.');
    return data;
  }

  function setPending(value) {
    pending = value;
    form.setAttribute('aria-busy', String(value));
    proposalActions?.querySelectorAll('button').forEach(button => { button.disabled = value; });
    updateComposer();
  }

  function closeProposal(status) {
    if (!proposalActions) return;
    proposalActions.replaceChildren(element('span', status, 'radar-status'));
    proposalActions = null;
  }

  function addProposal(proposal) {
    closeProposal('Replaced by a newer proposal');
    const box = element('div', '', 'radar-proposal');
    const label = element('p', proposal.label);
    const actions = element('div', '', 'radar-actions');
    const apply = element('button', 'Apply change', 'radar-apply');
    const dismiss = element('button', 'Dismiss');
    apply.type = dismiss.type = 'button';
    proposalActions = actions;
    dismiss.onclick = () => { closeProposal('Dismissed'); input.focus(); };
    apply.onclick = async () => {
      if (pending) return;
      setPending(true);
      apply.textContent = 'Applying…';
      try {
        const result = await request('/api/radar-chat/apply', {token: proposal.token});
        closeProposal('Applied');
        history.push({role: 'assistant', text: result.reply});
      } catch (error) {
        closeProposal('Could not confirm the change');
        message(error.message + ' Check Control room before trying again.', 'error');
      } finally {
        setPending(false);
        if (dialog.open) input.focus();
      }
    };
    apply.dataset.agentConfirm = proposal.label;
    for (const button of [apply, dismiss]) {
      const wrapper = document.createElement('ui-button');
      wrapper.append(button);
      actions.append(wrapper);
    }
    box.append(label, actions);
    log.append(box);
    scrollToLatest();
  }

  function addViewShortcut(view) {
    const target = new URL(view.href, location.origin);
    if (target.origin !== location.origin) return;
    const link = element('a', 'Open ' + view.label, 'radar-view-link');
    link.href = target.href;
    if (target.pathname === location.pathname) {
      link.addEventListener('click', () => { dialog.open = false; });
    } else {
      link.target = '_blank';
      link.rel = 'noopener';
      link.setAttribute('aria-label', 'Open ' + view.label + ' in a new tab');
    }
    const control = document.createElement('ui-button');
    control.append(link);
    log.append(control);
    scrollToLatest();
  }

  dialog.addEventListener('openchange', updateComposer);
  clear.onclick = () => { reset(); input.focus(); };
  panel.querySelectorAll('.radar-suggestions button').forEach(button => {
    button.onclick = () => sendMessage(button.textContent);
  });
  composer.addEventListener('valuechange', updateComposer);
  form.onsubmit = event => {
    event.preventDefault();
    sendMessage(input.value.trim());
  };

  async function sendMessage(text) {
    if (!text || pending) return;
    start.hidden = true;
    composer.value = '';
    const turn = message(text, 'user');
    setPending(true);
    const placeholder = message('Radar is thinking…', 'status');
    try {
      const result = await request('/api/radar-chat', {message: text, history: history.slice(-8)});
      placeholder.remove();
      message(result.reply, 'assistant');
      history.push({role: 'user', text}, {role: 'assistant', text: result.reply});
      history = history.slice(-8);
      if (result.proposal) addProposal(result.proposal);
      if (result.view) addViewShortcut(result.view);
    } catch (error) {
      turn.remove();
      placeholder.remove();
      message(error.message, 'error');
      if (!input.value) composer.value = text;
    } finally {
      setPending(false);
    }
  }
  reset();
})();
