// Exercise active-turn polling and saved configuration against a synthetic same-origin API.
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const {randomUUID} = require('node:crypto');
const {JSDOM} = require('jsdom');
const asset = file => readFileSync(join(__dirname, '../../harness/pach_harness/platform_web', file), 'utf8');
const dom = new JSDOM(asset('index.html'), {
  url:'https://console.example.org/manager/#chat', runScripts:'outside-only', pretendToBeVisual:true,
});
const {window:w} = dom, {document:doc} = w;
const $ = s => doc.querySelector(s);
const click = action => {
  const el = $('[data-action="' + action + '"]');
  assert(el && !el.disabled, 'Expected enabled ' + action);
  el.click();
};
const submit = s => $(s).dispatchEvent(new w.Event('submit', {bubbles:true, cancelable:true}));
const flush = () => new Promise(resolve => setTimeout(resolve, 25));
const fields = () => $('dialog form').elements;
const id = () => randomUUID().replaceAll('-', '');
const token = 'fixture-only', secret = 'placeholder-key';
const requests = [], timers = {}, errors = [];
const base = {endpoint:'https://inference.example.org/v1/chat/completions', name:'Text', model:'example',
  ready:true, stream:true, max_agents:4, steps:6, depth:1, autonomous:true, code:true, budget:12};
const connections = [{...base, revision:id()}, {...base, revision:id(), name:'Alternate'}];
const agents = [
  {name:'author', revision:id(), builtin:true, tool:'write_file', instructions:'Save one file.'},
  {name:'reader', revision:id(), builtin:true, tool:'read_file', instructions:'Read <img src=x>.'},
];
let connection = connections[0], deny = false, loseSend = true, delayed;
const loseOnce = new Set(['chat_branch', 'chat_replay', 'chat_retry']);
const conversations = new Map();
const fixture = {origin:w.location.origin, reviewer:'user:example@example.org', project:'sample', driver:'kubernetes'};
w.PAM_CONFIG = fixture;
w.localStorage.setItem('auth-token', token);
w.AbortController = AbortController;
if (!w.crypto) w.crypto = {};
w.crypto.randomUUID = randomUUID;
w.scrollTo = w.Element.prototype.scrollTo = w.Element.prototype.scrollIntoView = () => {};
w.Element.prototype.replaceChildren ??= function () { this.textContent = ''; };
w.setInterval = (callback, ms) => { timers[ms] = callback; };
w.addEventListener('error', event => errors.push(event.message));
$('dialog').showModal = function () { this.open = true; };
$('dialog').close = function () { this.open = false; this.dispatchEvent(new w.Event('close')); };
const sent = action => requests.filter(q => q.action === action).map(q => q.args);
const last = action => sent(action).at(-1);

function api(action, args) {
  const chat = conversations.get(args.conversation);
  const turn = chat?.turns.at(-1);
  switch (action) {
    case 'state': return {user:'example', runs:[], broker:{online:false}};
    case 'chat_state': return {connection, connections, sandbox:true, agents,
      conversations:Array.from(conversations.values(), c => ({id:c.id, title:c.title, status:c.turns.at(-1).status})),
      conversation:chat};
    case 'chat_connect': {
      const {api_key, ...profile} = args;
      const index = connections.findIndex(c => c.name === profile.name);
      assert.equal(profile.revision, index >= 0 ? connections[index].revision : null);
      connection = {...profile, revision:id(), ready:true, authenticated:Boolean(api_key)};
      connections[index < 0 ? connections.length : index] = connection;
      return {connection};
    }
    case 'chat_use_connection':
      connection = connections.find(c => c.revision === args.revision);
      return {connection};
    case 'chat_delete_connection':
      connections.splice(connections.findIndex(c => c.revision === args.revision), 1);
      return {};
    case 'chat_disconnect':
      connection = null;
      return {};
    case 'chat_save_agent': {
      const agent = {...args, revision:id(), builtin:false};
      const index = agents.findIndex(a => a.name === args.name);
      if (index >= 0) assert.equal(args.revision, agents[index].revision);
      agents[index < 0 ? agents.length : index] = agent;
      return {agent};
    }
    case 'chat_delete_agent':
      agents.splice(agents.findIndex(a => a.revision === args.revision), 1);
      return {};
    case 'chat_send':
    case 'chat_replay':
    case 'chat_branch': {
      const cid = id(), tid = id();
      const c = {id:cid, title:args.message || turn.message,
        source:turn ? {conversation:args.conversation, id:args.id, mode:action.slice(5)} : null,
        turns:[{id:tid, status:'running', nodes:[{name:'author', needs:[], status:'executing', started_at:10}],
          message:args.message || turn.message, calls:2, budget:10, round:1, agents:args.agents,
          created_at:10, deadline:Date.now()/1000 + 200}]};
      conversations.set(cid, c);
      return {conversation:cid, id:tid};
    }
    case 'chat_pause':
    case 'chat_resume':
      turn.paused = action === 'chat_pause';
      return {};
    case 'chat_retry':
      turn.status = 'running';
      return {conversation:args.conversation, id:turn.id};
    case 'chat_progress': return turn;
    default: throw Error('Unexpected action ' + action);
  }
}
w.fetch = async (url, req) => {
  const {action, args} = JSON.parse(req.body);
  requests.push({action, args});
  if (url !== './api' || req.headers['authn-token'] !== token || req.redirect !== 'error' ||
      req.mode !== 'same-origin') errors.push('API boundary');
  if (deny) return {status:403, ok:false, json:async () => ({code:'reviewer_required'})};
  if (loseSend && action === 'chat_send') { loseSend = false; throw new w.TypeError('Connection lost'); }
  if (loseOnce.delete(action)) throw new w.TypeError('Connection lost');
  const data = JSON.stringify(api(action, args));
  if (delayed && action === 'chat_progress') await delayed;
  return {status:200, ok:true, json:async () => JSON.parse(data)};
};

async function check() {
  w.eval(asset('session.js'));
  w.eval(asset('app.js'));
  await flush();
  const refresh = timers[3000], progress = timers[500];
  click('chat-connections');
  click('chat-activate');
  submit('dialog form');
  await flush();
  assert.equal(last('chat_use_connection').revision, connections[1].revision);
  assert.match($('.chat-model').textContent, /Alternate/);
  click('chat-connections');
  click('chat-delete-profile');
  submit('dialog form');
  await flush();
  assert.equal(connections.length, 1);
  const editing = connection.revision;
  click('connect-model');
  assert(fields().stream.checked);
  fields().input_price.value = '0';
  submit('dialog form');
  await flush();
  assert.match($('#problem').textContent, /both rates/);
  assert.equal(sent('chat_connect').length, 0);
  fields().output_price.value = '1.50';
  fields().api_key.value = secret;
  submit('dialog form');
  await flush();
  assert.equal(last('chat_connect').input_price, 0);
  assert.equal(last('chat_connect').revision, editing);
  assert.equal(last('chat_connect').output_price, 1.5);
  assert(last('chat_connect').stream);
  assert(!doc.body.innerHTML.includes(secret));

  // A renamed copy and a new connection must both reject stale name collisions.
  click('connect-model');
  fields().name.value = 'Copy';
  fields().api_key.value = secret;
  submit('dialog form');
  await flush();
  assert.equal(last('chat_connect').revision, null);
  assert.equal(connection.name, 'Copy');
  click('chat-connections');
  click('chat-new-profile');
  fields().name.value = 'New';
  fields().model.value = 'example';
  fields().endpoint.value = base.endpoint;
  fields().autonomous.click();
  submit('dialog form');
  await flush();
  assert.equal(last('chat_connect').revision, null);
  assert.equal(connection.name, 'New');

  click('chat-agents');
  assert.equal($('dialog img'), null);
  click('chat-edit-agent');
  assert.equal(fields().instructions.value, agents[0].instructions);
  assert.equal(fields().name.value, '');
  fields().name.value = 'writer';
  submit('dialog form');
  await flush();
  assert.equal(last('chat_save_agent').tool, 'write_file');
  assert(!last('chat_save_agent').revision);
  click('chat-pick');
  $('[data-action="chat-pick"][data-name="reader"]').click();
  click('close');
  click('chat-earlier');
  assert.match($('.team-editor').textContent, /1\. reader/);
  click('chat-earlier');
  const team = [agents[2], agents[1]].map(({name, revision}) => ({name, revision}));
  $('#chat-compose textarea').value = 'Write one note';
  submit('#chat-compose');
  await flush();
  assert.deepEqual(last('chat_send').agents, team);
  // A different reviewer switched models before we learned if the first send was admitted.
  const pendingSend = last('chat_send');
  assert.equal(conversations.size, 0);
  connection.revision = id();
  connection.model = 'new-model';
  await refresh();
  let notice;
  w.confirm = text => { notice = text; return false; };
  submit('#chat-compose');
  await flush();
  assert.match(notice, /new-model/);
  assert.equal(sent('chat_send').length, 1);
  assert.equal($('#chat-compose textarea').value, pendingSend.message);
  w.confirm = () => true;
  submit('#chat-compose');
  await flush();
  assert.deepEqual(last('chat_send'), {...pendingSend, revision:connection.revision});
  assert.notEqual(last('chat_send').revision, pendingSend.revision);
  const chat = Array.from(conversations.values())[0], turn = chat.turns[0];
  const ref = {conversation:chat.id, id:turn.id};
  const input = $('#chat-compose textarea');
  input.value = 'A draft';
  input.focus();
  input.dispatchEvent(new w.Event('input'));
  const usage = {calls:2, reported:1, input_tokens:20, output_tokens:2, cost_usd:null};
  turn.usage = usage;
  turn.preview = 'Hello <img src=x>';
  Object.assign(turn.nodes[0], {usage, finished_at:27, logs:['<b>output</b>']});
  await progress();
  assert.deepEqual(last('chat_progress'), ref);
  assert.match($('#chat-preview').textContent, /Hello <img/);
  assert.equal($('#chat-preview img'), null);
  assert.equal($('.chat-logs b'), null);
  assert.match($('.chat-progress').textContent, /Partial usage/);
  assert.match($('.chat-progress').textContent, /Cost unavailable/);
  assert.equal($('.node-duration').textContent, '17s');
  assert.equal($('#chat-compose textarea').value, 'A draft');
  assert.equal(doc.activeElement, $('#chat-compose textarea'));
  const draft = doc.activeElement;
  turn.preview += ' more';
  await progress();
  assert.match($('#chat-preview').textContent, /more/);
  assert.equal(doc.activeElement, draft);
  click('chat-pause');
  await flush();
  assert.deepEqual(last('chat_pause'), ref);
  assert.match($('.chat-progress').textContent, /deadline still applies/);
  click('chat-resume');
  await flush();
  assert.deepEqual(last('chat_resume'), ref);
  let release;
  delayed = new Promise(resolve => { release = resolve; });
  const pending = progress();
  Object.assign(turn, {status:'completed', can_branch:true, can_replay:true, preview:'', answer:'Saved',
    usage:{...usage,reported:2,cost_usd:0.000009}, finished_at:57});
  await refresh();
  release();
  await pending;
  delayed = null;
  assert.equal($('#chat-preview'), null);
  assert.match($('.chat-progress').textContent, /\$0\.000009/);
  assert.match($('.chat-answer').textContent, /Saved/);
  click('chat-branch');
  fields().message.value = 'Alternate path';
  submit('dialog form');
  await flush();
  assert.match($('#problem').textContent, /interrupted/);
  connection.revision = id();
  connection.model = 'branch-target';
  await refresh();
  w.confirm = text => { notice = text; return false; };
  submit('dialog form');
  await flush();
  assert.match(notice, /branch-target/);
  assert.equal(sent('chat_branch').length, 1);
  w.confirm = () => true;
  submit('dialog form');
  await flush();
  assert.deepEqual(last('chat_branch'), {...sent('chat_branch')[0], revision:connection.revision});
  assert.equal(last('chat_branch').message, 'Alternate path');
  assert.match($('.chat-workspace').textContent, /Branched/);
  assert.equal($('#chat-compose textarea').value, '');
  assert.equal($('.team-editor li'), null);
  w.location.hash = '#chat/' + chat.id;
  await flush();
  assert.equal($('#chat-compose textarea').value, 'A draft');
  click('chat-replay');
  submit('dialog form');
  await flush();
  assert.match($('#problem').textContent, /interrupted/);
  click('close');
  connection.revision = id();
  connection.model = 'replay-target';
  await refresh();
  click('chat-replay');
  assert.match($('dialog').textContent, /replay-target/);
  submit('dialog form');
  await flush();
  assert.deepEqual(last('chat_replay'), {...sent('chat_replay')[0], revision:connection.revision});
  assert.equal(last('chat_replay').id, turn.id);
  assert(!Object.hasOwn(last('chat_replay'), 'message'));
  assert.match($('.chat-workspace').textContent, /Replayed/);
  Array.from(conversations.values()).at(-1).turns[0].status = 'failed';
  await refresh();
  click('chat-retry');
  submit('dialog form');
  await flush();
  assert.match($('#problem').textContent, /interrupted/);
  connection.revision = id();
  connection.model = 'retry-target';
  await refresh();
  w.confirm = text => { notice = text; return true; };
  submit('dialog form');
  await flush();
  assert.match(notice, /retry-target/);
  assert.deepEqual(last('chat_retry'), {...sent('chat_retry')[0], revision:connection.revision});
  click('chat-agents');
  click('chat-pick');
  click('chat-edit-agent');
  fields().instructions.value = 'Updated task';
  submit('dialog form');
  await flush();
  assert.equal(last('chat_save_agent').revision, team[0].revision);
  assert.match($('.team-editor').textContent, /Agent changed/);
  click('chat-delete-agent');
  submit('dialog form');
  await flush();
  assert.equal(agents.length, 2);
  assert(requests.filter(q => q.action !== 'chat_connect').every(q => !JSON.stringify(q).includes(secret)));
  deny = true;
  await progress();
  assert.equal($('dialog *'), null);
  assert.doesNotMatch(doc.body.innerHTML, /A draft|Alternate path|writer|example\.org\/v1/);
  assert.deepEqual(errors, []);
}
check().then(() => console.log('Live Model chat UI checks passed')).catch(e => {
  console.error(e);
  process.exitCode = 1;
}).finally(() => w.close());
