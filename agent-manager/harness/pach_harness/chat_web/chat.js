'use strict';

const $ = id => document.getElementById(id);
function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined) node.textContent = text;
  return node;
}
function put(node, text) {
  if (node.textContent !== text) node.textContent = text;
}
const active = item => ['queued', 'running', 'publishing'].includes(item?.status);
const statusText = {queued: 'Queued', running: 'Running', publishing: 'Publishing', completed: 'Complete', failed: 'Failed', cancelled: 'Stopped'};
const isInput = n => n.id.endsWith(':input');
const atEnd = node => node.scrollHeight - node.scrollTop - node.clientHeight < 48;
const narrow = matchMedia('(max-width: 820px)');
const drawer = matchMedia('(max-width: 1080px)');
const tokenKey = 'pam-chat-access';
const chatKey = 'pam-chat-selection';
if (location.hash.length > 1) {
  const access = location.hash.slice(1);
  history.replaceState(null, '', '/');
  if (sessionStorage.getItem(tokenKey) !== access) sessionStorage.removeItem(chatKey);
  sessionStorage.setItem(tokenKey, access);
}
let token = sessionStorage.getItem(tokenKey);
let state, chat, selected = sessionStorage.getItem(chatKey);
let operation = 0, timer, submitting = false, retry = null;
let pinned, inspecting, collapsed = false;
const drafts = new Map(), cards = new Map(), messages = new Map();
const modeHint = {
  auto: 'Choose agents or ask to run Python', team: 'Ask two specialists before answering',
  code: 'Run Python in a fresh offline sandbox', direct: 'One answer, no delegation'
};

function notice(text = '') {
  $('notice').textContent = text;
  $('notice').hidden = !text;
}
function expire() {
  token = null;
  sessionStorage.removeItem(tokenKey);
  sessionStorage.removeItem(chatKey);
  state = null;
  selected = null;
  drafts.clear();
  resetChat();
  $('conversations').replaceChildren();
  $('model').textContent = 'Disconnected';
  $('provider').textContent = '';
  $('privacy').textContent = '';
  notice('Open the chat link printed in your terminal to reconnect.');
}
async function api(path, body) {
  const headers = {'X-Pam-Chat': token};
  const options = {headers, cache: 'no-store', redirect: 'error', signal: AbortSignal.timeout(12000)};
  if (body) {
    headers['Content-Type'] = 'application/json';
    options.method = 'POST';
    options.body = JSON.stringify(body);
  }
  let response, value;
  try {
    response = await fetch('/api/' + path, options);
    value = await response.json();
  } catch {
    throw new Error('Connection interrupted. Check the harness terminal.');
  }
  if (response.status === 403) {
    expire();
    throw new Error($('notice').textContent);
  }
  if (!response.ok) throw new Error(value.error || 'Request failed.');
  return value;
}

function showHistory(open) {
  document.body.classList.toggle('history-open', open);
  $('scrim').hidden = !open;
  $('chat').inert = open || (narrow.matches && !document.body.classList.contains('graph-hidden'));
  $('graph').inert = open;
  if (open) $('closeHistory').focus();
}
function showGraph(open) {
  document.body.classList.toggle('graph-hidden', !open);
  $('toggleGraph').setAttribute('aria-expanded', String(open));
  $('chat').inert = narrow.matches && open;
  if (open) {
    layout();
    if (narrow.matches) $('closeGraph').focus();
  }
}
function resetChat() {
  chat = pinned = inspecting = null;
  collapsed = false;
  cards.clear();
  messages.clear();
  $('title').textContent = selected ? 'Loading…' : 'New chat';
  for (const id of ['messages', 'edges', 'nodes', 'nodeBody', 'nodeName', 'progress']) $(id).replaceChildren();
  $('inspector').hidden = $('latest').hidden = true;
  $('welcome').hidden = Boolean(selected);
  $('placeholder').hidden = false;
  const draft = drafts.get(selected);
  $('prompt').value = draft?.text || '';
  $('mode').value = draft?.mode || 'auto';
  controls();
}
function controls() {
  const ready = token && state && (!selected || chat);
  $('prompt').disabled = $('mode').disabled = !ready || submitting;
  $('send').disabled = !ready || submitting || !$('prompt').value.trim();
  $('send').hidden = active(chat);
  $('stop').disabled = submitting || chat?.status === 'publishing';
  $('stop').hidden = !active(chat) || chat.status === 'publishing';
  $('console').hidden = !state?.native;
  $('console').href = 'http://localhost:4000/project/pam-chat/conversations' +
    (selected ? '?conversation=' + encodeURIComponent(selected) : '');
  $('newChat').disabled = submitting || !state;
  for (const b of document.querySelectorAll('.example')) b.disabled = !ready || submitting;
  put($('modeHint'), modeHint[$('mode').value]);
}
function renderState() {
  put($('model'), state.model);
  put($('provider'), state.provider);
  const provider = state.remote ? 'Messages go to ' + state.provider + '. API charges may apply.' : 'Local model';
  const storage = state.native ? 'Messages, code and results shared with pam-chat readers' : 'Chats saved on this device';
  put($('privacy'), provider + ' · ' + storage);
  const nav = $('conversations');
  if (!state.conversations.length) {
    nav.replaceChildren(el('p', '', 'Your chats will appear here.'));
    return;
  }
  const items = new Map([...nav.children].map(item => [item.dataset.id, item]));
  state.conversations.forEach((summary, i) => {
    let item = items.get(summary.id);
    if (!item) {
      item = el('button');
      item.dataset.id = summary.id;
      item.append(el('span', '', summary.title), el('i'));
      item.title = summary.title;
      item.onclick = () => choose(summary.id);
    }
    item.lastChild.className = 'dot ' + summary.status;
    item.lastChild.hidden = !active(summary);
    item.setAttribute('aria-current', String(summary.id === selected));
    if (nav.children[i] !== item) nav.insertBefore(item, nav.children[i] || null);
  });
  while (nav.children.length > state.conversations.length) nav.lastChild.remove();
}
function renderTranscript() {
  const panel = $('timeline');
  const stick = atEnd(panel) || !messages.size;
  for (const turn of chat.turns) {
    let msg = messages.get(turn.id);
    if (!msg) {
      const article = el('article'), head = el('div', 'responseHead');
      msg = {answer: el('div', 'answer'), step: el('button', 'viewStep'), error: el('p', 'error')};
      head.append(el('strong', '', 'Assistant'), msg.step);
      msg.output = el('pre', 'receipt');
      msg.output.setAttribute('aria-label', 'Python sandbox output');
      msg.job = el('small', 'job');
      article.append(el('div', 'question', turn.prompt), head, msg.output, msg.answer, msg.job, msg.error);
      $('messages').append(article);
      messages.set(turn.id, msg);
    }
    const last = turn.nodes.at(-1);
    const answer = turn.nodes.find(n => n.id.endsWith(':answer'));
    const sandbox = turn.nodes.find(n => n.id.endsWith(':sandbox'));
    msg.output.hidden = !sandbox?.text;
    msg.output.classList.toggle('failed', sandbox?.status === 'failed');
    if (sandbox?.text) put(msg.output, 'Python sandbox · ' + sandbox.text);
    put(msg.answer, answer?.text || '');
    const job = last?.native?.job;
    const agents = turn.nodes.filter(n => n.native?.path === '/agent.json');
    msg.job.hidden = !job && !agents.length;
    if (agents.length) {
      const verified = agents.filter(n => n.native.verified).length;
      const commit = agents[0].native.commit;
      put(msg.job, verified + '/' + agents.length + ' agent pipelines verified' +
        (commit ? ' · Commit set ' + commit.slice(0, 8) : ''));
    } else if (job) {
      put(msg.job, last.native.pipeline + ' · Job ' + job.slice(0, 8) + ' · ' + statusText[last.status]);
    }
    put(msg.error, turn.error || '');
    msg.error.hidden = !turn.error;
    const detail = active(turn) && last && !isInput(last) ? last.label + '…' : statusText[turn.status];
    put(msg.step, detail + ' ↗');
    msg.step.title = 'Inspect this turn in the agent graph';
    msg.step.onclick = () => {
      showGraph(true);
      selectNode(last.id);
      reveal(cards.get(last.id).button);
    };
  }
  if (stick) panel.scrollTop = panel.scrollHeight;
  $('latest').hidden = atEnd(panel);
}

function drawEdges() {
  if (!$('network').offsetWidth) return;
  const origin = $('network').getBoundingClientRect();
  const edges = document.createDocumentFragment();
  for (const {node, button} of cards.values()) {
    const target = button.getBoundingClientRect();
    for (const id of node.parents) {
      const parent = cards.get(id);
      if (!parent) continue;
      const source = parent.button.getBoundingClientRect();
      const x = source.left - origin.left + source.width / 2, y = source.bottom - origin.top;
      const u = target.left - origin.left + target.width / 2, v = target.top - origin.top;
      const mid = (y + v) / 2;
      // A stopped or failed turn is not context. Route edges that skip it around its nodes.
      const line = v - y > 54 ?
        `M${x} ${y}v6Q${x} ${y+14} ${x-8} ${y+14}H8V${v-14}H${u-8}Q${u} ${v-14} ${u} ${v-6}V${v}` :
        `M${x} ${y}C${x} ${mid} ${u} ${mid} ${u} ${v}`;
      const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
      path.setAttribute('d', line + `M${u-3} ${v-5}l3 4 3-4`);
      edges.append(path);
    }
  }
  $('edges').replaceChildren(edges);
}
function reveal(button) {
  const panel = $('canvas'), inner = button.getBoundingClientRect(), outer = panel.getBoundingClientRect();
  if (inner.top < outer.top || inner.bottom > outer.bottom)
    panel.scrollTop += inner.top - outer.top - (outer.height - inner.height) / 2;
}
function layout() {
  drawEdges();
  if (inspecting && cards.has(inspecting)) reveal(cards.get(inspecting).button);
}
function selectNode(id) {
  pinned = id;
  collapsed = false;
  renderGraph();
}
function inspect(node) {
  const body = $('nodeBody');
  const changed = inspecting !== node.id;
  const follow = !changed && atEnd(body);
  inspecting = node.id;
  $('inspector').hidden = false;
  $('follow').hidden = !pinned;
  put($('nodeName'), node.label);
  if (changed) {
    body.replaceChildren(el('small'), el('h4', '', isInput(node) ? 'Message' : 'Task'), el('p', '', node.task));
    if (!isInput(node)) body.append(el('h4', '', 'Output'), el('p'));
  }
  const metrics = [statusText[node.status]];
  if (node.native?.path === '/agent.json') {
    metrics.push(node.native.pipeline);
    if (node.native.verified) metrics.push('Verified output.txt at ' + node.native.commit.slice(0, 8));
  }
  if (node.input_tokens != null) metrics.push(node.input_tokens + ' tokens in', node.output_tokens + ' out');
  if (!isInput(node) && node.finished_at) metrics.push(Math.max(0, node.finished_at - node.started_at).toFixed(1) + 's');
  put(body.firstChild, metrics.join(' · '));
  if (!isInput(node)) put(body.lastChild, node.text || (active(node) ? 'Waiting for output…' : 'No output recorded.'));
  if (changed) body.scrollTop = 0;
  else if (follow) body.scrollTop = body.scrollHeight;
}
function renderGraph() {
  $('placeholder').hidden = true;
  const canvas = $('canvas');
  const stick = !pinned && (atEnd(canvas) || !cards.size);
  let added = false;
  for (const [index, turn] of chat.turns.entries()) {
    for (const node of turn.nodes) {
      let card = cards.get(node.id);
      if (!card) {
        added = true;
        const button = el('button');
        const layer = el('div', 'layer');
        const sibling = turn.nodes.find(other => other.id !== node.id && cards.has(other.id) &&
          other.parents.length === 1 && node.parents.length === 1 && other.parents[0] === node.parents[0]);
        const row = sibling ? cards.get(sibling.id).button.parentNode : layer;
        if (!sibling) $('nodes').append(row);
        const label = isInput(node) ? 'You · Turn ' + (index + 1) : node.label;
        const marker = el('i'), status = el('small');
        status.append(marker, el('span'));
        button.append(el('span', '', label), status);
        button.title = label + ' — ' + node.task;
        button.onclick = () => selectNode(node.id);
        row.append(button);
        card = {button, marker, status};
        cards.set(node.id, card);
      }
      card.node = node;
      card.button.className = 'node ' + node.status;
      card.marker.className = 'dot ' + node.status;
      put(card.status.lastChild, statusText[node.status]);
    }
  }
  const current = collapsed ? null : pinned || chat.turns.at(-1)?.nodes.at(-1)?.id;
  const changed = inspecting !== current;
  for (const [id, card] of cards) card.button.setAttribute('aria-pressed', String(id === current));
  if (current) inspect(cards.get(current).node);
  else {
    inspecting = null;
    $('inspector').hidden = true;
  }
  put($('progress'), statusText[chat.status] + ' · ' + cards.size + (cards.size === 1 ? ' node' : ' nodes'));
  if (added || changed) drawEdges();
  if (stick) canvas.scrollTop = canvas.scrollHeight;
  else if (changed && current) reveal(cards.get(current).button);
}
function renderChat(value) {
  chat = value;
  selected = value.id;
  sessionStorage.setItem(chatKey, selected);
  put($('title'), value.title);
  $('welcome').hidden = true;
  renderTranscript();
  renderGraph();
  controls();
}
function schedule(delay) {
  clearTimeout(timer);
  timer = setTimeout(poll, delay);
}
async function poll() {
  if (!token || submitting) return;
  const version = ++operation;
  try {
    const fresh = await api('state');
    if (version !== operation || !token) return;
    state = fresh;
    const summary = state.conversations.find(c => c.id === selected);
    if (selected && !summary) {
      selected = null;
      sessionStorage.removeItem(chatKey);
      resetChat();
    }
    renderState();
    if (summary && (!chat || active(chat) || summary.updated_at !== chat.updated_at)) {
      const value = await api('conversations/' + selected);
      if (version !== operation || !token) return;
      renderChat(value);
    } else controls();
    if (!retry) notice(state.sync_issue ? 'Console updates delayed. The harness will retry.' : '');
    schedule(active(chat) ? 400 : 3000);
  } catch (err) {
    if (version !== operation || !token) return;
    notice(err.message);
    schedule(2000);
  }
}
function choose(id) {
  if (submitting || !token) return;
  showHistory(false);
  if (id !== selected || !id) {
    if (selected || id) drafts.set(selected, {text: $('prompt').value, mode: $('mode').value});
    else drafts.delete(null);
    selected = id;
    if (id) sessionStorage.setItem(chatKey, id);
    else sessionStorage.removeItem(chatKey);
    retry = null;
    notice();
    resetChat();
    renderState();
    poll();
  }
  if (!id) $('prompt').focus();
}
async function submit(stop) {
  if (!token || submitting) return;
  const prompt = $('prompt').value.trim(), mode = $('mode').value;
  if (stop ? !active(chat) : (active(chat) || !prompt)) return;
  submitting = true;
  ++operation;
  controls();
  clearTimeout(timer);
  notice();
  try {
    let result;
    if (stop) {
      result = await api('conversations/' + selected + '/stop', {turn_id: chat.turns.at(-1).id});
    } else {
      if (!retry || retry.prompt !== prompt || retry.mode !== mode || retry.conversation_id !== selected) {
        retry = {conversation_id: selected, prompt, mode, key: crypto.randomUUID().replaceAll('-', '')};
      }
      result = await api('turns', retry);
      drafts.delete(selected);
      retry = null;
      $('prompt').value = '';
      pinned = null;
      collapsed = false;
    }
    if (!token) return;
    renderChat(result);
    $('timeline').scrollTop = $('timeline').scrollHeight;
    if (!stop) $('canvas').scrollTop = $('canvas').scrollHeight;
  } catch (err) {
    notice(err.message);
  } finally {
    submitting = false;
    controls();
    if (token) schedule(350);
    if (!stop) $('prompt').focus();
  }
}

$('composer').onsubmit = event => { event.preventDefault(); submit(false); };
$('prompt').oninput = controls;
$('prompt').onkeydown = event => {
  if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    if (!$('send').disabled && !$('send').hidden) $('composer').requestSubmit();
  }
};
$('stop').onclick = () => submit(true);
$('mode').onchange = controls;
$('newChat').onclick = () => choose(null);
$('openHistory').onclick = () => showHistory(true);
$('closeHistory').onclick = $('scrim').onclick = () => { showHistory(false); $('openHistory').focus(); };
$('toggleGraph').onclick = () => showGraph(document.body.classList.contains('graph-hidden'));
$('closeGraph').onclick = () => { showGraph(false); $('toggleGraph').focus(); };
$('follow').onclick = () => selectNode(null);
$('closeNode').onclick = () => { pinned = null; collapsed = true; renderGraph(); };
$('timeline').onscroll = () => { $('latest').hidden = atEnd($('timeline')); };
$('latest').onclick = () => { $('timeline').scrollTop = $('timeline').scrollHeight; };
for (const example of document.querySelectorAll('.example')) {
  example.onclick = () => {
    $('mode').value = example.dataset.mode;
    $('prompt').value = example.querySelector('span').lastChild.textContent;
    controls();
    $('prompt').focus();
  };
}
document.onkeydown = event => {
  if (event.key !== 'Escape') return;
  if (document.body.classList.contains('history-open')) $('closeHistory').click();
  else if (narrow.matches) $('closeGraph').click();
};
drawer.onchange = () => showHistory(false);
narrow.onchange = () => showGraph(!narrow.matches);
new ResizeObserver(drawEdges).observe($('network'));
showGraph(!narrow.matches);
controls();
if (token) poll();
else expire();
