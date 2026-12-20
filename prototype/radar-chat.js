(() => {
  const panel = document.getElementById('radar-panel');
  const launch = document.querySelector('.radar-launch');
  const log = panel.querySelector('.radar-log');
  const form = panel.querySelector('form');
  const input = panel.querySelector('textarea');
  const send = form.querySelector('button');
  const clear = panel.querySelector('.radar-clear');
  let history = [];
  let pending = false;

  function message(text, role) {
    const item = document.createElement('p');
    item.className = 'radar-message' + (role === 'user' ? ' radar-user' : '');
    item.textContent = text;
    log.append(item);
    log.scrollTop = log.scrollHeight;
    return item;
  }

  function reset() {
    history = [];
    log.replaceChildren();
    message('Ask about today’s shortlist, sources or settings. Administrators can request changes.');
  }

  async function request(path, body) {
    const response = await fetch(path, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      cache: 'no-store',
      body: JSON.stringify(body)
    });
    if (response.redirected || response.status === 401 || response.status === 403) {
      throw new Error('Sign in again or check your account permissions.');
    }
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || 'Radar is unavailable.');
    return data;
  }

  function setPending(value) {
    pending = value;
    send.disabled = clear.disabled = value;
  }

  function addProposal(proposal) {
    log.querySelectorAll('.radar-proposal button').forEach(button => { button.disabled = true; });
    const box = document.createElement('div');
    box.className = 'radar-proposal';
    const label = document.createElement('p');
    label.textContent = proposal.label;
    const apply = document.createElement('button');
    apply.type = 'button';
    apply.textContent = 'Apply change';
    apply.onclick = async () => {
      if (pending) return;
      setPending(true);
      apply.disabled = true;
      try {
        const result = await request('/api/radar-chat/apply', {token: proposal.token});
        apply.textContent = 'Applied';
        message(result.reply + ' Reload the page to see the latest state.');
        history.push({role: 'assistant', text: result.reply});
      } catch (error) {
        apply.textContent = 'Check change status';
        message(error.message);
      } finally {
        setPending(false);
      }
    };
    box.append(label, apply);
    log.append(box);
    log.scrollTop = log.scrollHeight;
  }

  launch.onclick = () => { panel.showModal(); input.focus(); };
  panel.querySelector('.radar-close').onclick = () => panel.close();
  clear.onclick = () => { reset(); input.focus(); };
  form.onsubmit = async event => {
    event.preventDefault();
    const text = input.value.trim();
    if (!text || pending) return;
    input.value = '';
    message(text, 'user');
    setPending(true);
    const placeholder = message('Radar is working…');
    try {
      const result = await request('/api/radar-chat', {message: text, history: history.slice(-8)});
      placeholder.remove();
      message(result.reply);
      history.push({role: 'user', text}, {role: 'assistant', text: result.reply});
      history = history.slice(-8);
      if (result.proposal) addProposal(result.proposal);
    } catch (error) {
      placeholder.textContent = error.message;
      if (!input.value) input.value = text;
    } finally {
      setPending(false);
    }
  };
  reset();
})();
