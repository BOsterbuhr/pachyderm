// Offline DOM test. Run with jsdom on NODE_PATH. No external connections or model requests.
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const {randomUUID} = require('node:crypto');
const {JSDOM} = require('jsdom');

const asset = file => readFileSync(join(__dirname, '../../harness/pach_harness/platform_web', file), 'utf8');
const dom = new JSDOM(asset('index.html'), {url:'http://localhost:4000/manager/#chat', runScripts:'outside-only'});
const {window:w} = dom, {document:doc} = w;
const $ = s => doc.querySelector(s);
const session = 'synthetic-reviewer', key = 'fixture-key';
const cid = 'c'.repeat(32), tid = 'b'.repeat(32), commit = 'a'.repeat(32);
const conversation = {id:cid, title:'<img src=x> Synthetic task', turns:[]};
const config = {endpoint:'https://example.org/v1/chat/completions', name:'Sample provider',
  model:'sample-id', max_agents:3};
let connection, refresh, deny = false, sends = 0, loseReply = true;
let sandbox = false, loseRetry = true;
const advanced = {autonomous:true, code:true, budget:18, steps:5, depth:3, timeout:3400, sandbox_timeout:50,
  retries:2, models:{planner:'plan-model', analyst:'analysis-model', assistant:'summary-model'}};
const change = element => element.dispatchEvent(new w.Event('change', {bubbles:true}));
const requests = [], errors = [];
const flush = () => new Promise(resolve => setTimeout(resolve, 10));
const submit = el => el.dispatchEvent(new w.Event('submit', {bubbles:true, cancelable:true}));

// Emulate the browser APIs missing in some jsdom versions. Drive the actual polling loop on demand.
w.PAM_CONFIG = {origin:w.location.origin, reviewer:'user:reviewer@example.org', project:'sample', driver:'vm'};
w.localStorage.setItem('auth-token', session);
w.AbortController = AbortController;
if (!w.crypto) w.crypto = {};
w.crypto.randomUUID = randomUUID;
w.scrollTo = w.Element.prototype.scrollTo = w.Element.prototype.scrollIntoView = () => {};
w.Element.prototype.replaceChildren ??= function () { this.textContent = ''; };
w.setInterval = callback => { refresh = callback; };
w.addEventListener('error', e => errors.push(e.message));
$('dialog').showModal = function () { this.open = true; };
$('dialog').close = function () { this.open = false; this.dispatchEvent(new w.Event('close')); };
w.fetch = async (url, req) => {
  const {action, args} = JSON.parse(req.body);
  requests.push({action, args});
  if (url !== './api' || req.method !== 'POST' || req.headers['authn-token'] !== session ||
      req.redirect !== 'error' || req.mode !== 'same-origin') errors.push('Unexpected request');
  if (deny) return {status:403, ok:false, json:async () => ({code:'reviewer_required'})};
  let payload;
  if (action === 'state') {
    payload = {user:'reviewer', runs:[], broker:{online:false}};
  } else if (action === 'chat_state') {
    payload = {connection, sandbox, conversations:!conversation.turns.length ? [] :
      [{id:cid, title:conversation.title, status:conversation.turns.at(-1).status}],
      conversation:args.conversation === cid ? conversation : null};
  } else if (action === 'chat_connect') {
    const {api_key, ...saved} = args;
    connection = {...saved, ready:true, authenticated:Boolean(api_key || saved.mounted), revision:randomUUID().replaceAll('-', '')};
    payload = {connection};
  } else if (action === 'chat_send') {
    sends++;
    if (loseReply) { loseReply = false; throw new w.TypeError('Interrupted'); }
    const turn = {id:conversation.turns.length ? 'd'.repeat(32) : tid, message:args.message,
      status:'planning', nodes:[{name:'planner', pipeline:'plan-1', needs:[], status:'executing'}]};
    conversation.turns.push(turn);
    payload = {conversation:cid, id:turn.id};
  } else if (action === 'chat_cancel') {
    conversation.turns.at(-1).status = 'cancelling';
    payload = {conversation:cid, id:args.id};
  } else if (action === 'chat_retry') {
    if (loseRetry) { loseRetry = false; throw new w.TypeError('Interrupted'); }
    const turn = {id:'e'.repeat(32), message:conversation.turns.at(-1).message, status:'queued', nodes:[]};
    conversation.turns.push(turn);
    payload = {conversation:cid, id:turn.id};
  } else errors.push('Unexpected action');
  return {status:200, ok:true, json:async () => JSON.parse(JSON.stringify(payload))};
};

async function check() {
  w.eval(asset('session.js'));
  w.eval(asset('app.js'));
  await flush();
  assert.equal($('nav [aria-current]').textContent.trim(), 'Model chat');
  assert.equal($('#chat-compose'), null);
  $('[data-action=connect-model]').click();
  for (const [name, value] of Object.entries({...config, api_key:key})) {
    $('dialog form').elements.namedItem(name).value = value;
  }
  submit($('dialog form'));
  await flush();
  assert.deepEqual(requests.find(r => r.action === 'chat_connect').args, {...config, api_key:key});
  assert.ok(!doc.body.innerHTML.includes(key) && !JSON.stringify(w.localStorage).includes(key));
  assert.match($('main').textContent, /Sample provider/);

  const send = () => submit($('#chat-compose'));
  $('textarea').value = 'Plan the task';
  send();
  send();
  await flush();
  assert.equal(sends, 1);
  assert.match($('#notice').textContent, /interrupted/);
  assert.equal($('textarea').value, 'Plan the task');
  send();
  await flush();
  const deliveries = requests.filter(r => r.action === 'chat_send');
  assert.equal(deliveries.length, 2);
  assert.equal(deliveries[0].args.revision, connection.revision);
  assert.deepEqual(deliveries[0].args, deliveries[1].args);
  assert.match(deliveries[0].args.request_id, /^[0-9a-f]{32}$/);
  assert.equal(w.location.hash, '#chat/' + cid);
  assert.equal($('#chat-compose button').disabled, true);
  assert.equal($('.graph a').getAttribute('href'), '#chat/' + cid + '/' + tid + '/planner');
  assert.equal($('main img'), null);
  $('textarea').value = 'Review your answer';
  $('textarea').focus();
  const turn = conversation.turns[0];
  Object.assign(turn.nodes[0], {status:'completed', text:'Plan for <img src=x>', commit});
  turn.nodes.push({name:'analyst', needs:['planner'], status:'completed', pipeline:'analysis', commit, text:'Done'});
  turn.status = 'completed';
  turn.answer = '<b>Response</b>';
  await refresh();
  assert.equal($('.chat-answer b'), null);
  assert.match($('.chat-answer').textContent, /<b>Response<\/b>/);
  assert.equal($('.edge') !== null, true);
  assert.equal($('textarea').value, 'Review your answer');
  assert.equal(doc.activeElement, $('textarea'));
  w.location.hash = $('.graph a').getAttribute('href');
  await flush();
  assert.match($('.chat-step').textContent, /Plan for <img src=x>/);
  assert.equal($('main img'), null);
  assert.equal($('.chat-step a[href$="output.txt"]').getAttribute('href'),
    '/project/sample/repos/plan-1/commit/' + commit + '/output.txt');
  send();
  await flush();
  assert.equal(w.location.hash, '#chat/' + cid);
  assert.equal($('#chat-turn').options.length, 2);
  assert.match($('.chat-prompt').textContent, /Review your answer/);
  const followup = requests.filter(r => r.action === 'chat_send').at(-1).args;
  assert.equal(followup.conversation, cid);
  assert.notEqual(followup.request_id, deliveries[0].args.request_id);
  assert.ok(requests.filter(r => r.action !== 'chat_connect').every(r => !JSON.stringify(r).includes(key)));
  $('#chat-turn').value = tid;
  $('#chat-turn').dispatchEvent(new w.Event('change'));
  await flush();
  assert.match($('.chat-prompt').textContent, /Plan the task/);
  assert.equal($('#chat-compose'), null);
  $('[data-action=connect-model]').click();
  assert.equal($('dialog input[name=api_key]').value, '');
  let fields = $('dialog form').elements;
  assert.equal(fields.autonomous.checked, false);
  fields.autonomous.click();
  assert.ok(fields.code.disabled && fields.sandbox_timeout.disabled);
  assert.match($('#code-help').textContent, /unavailable/);
  assert.ok(!fields.models.disabled);
  $('dialog [data-action=close]').click();
  sandbox = true;
  await refresh();
  $('[data-action=connect-model]').click();
  fields = $('dialog form').elements;
  fields.autonomous.click();
  assert.equal(fields.code.disabled, false);
  fields.code.click();
  assert.equal(fields.sandbox_timeout.disabled, false);
  fields.api_key.value = key;
  fields.mounted.click();
  assert.ok(fields.api_key.disabled && fields.models.disabled);
  assert.equal(fields.api_key.value, '');
  fields.mounted.click();
  assert.ok(!fields.api_key.disabled && !fields.models.disabled);
  fields.models.value = '{"analyst":5}';
  submit($('dialog form'));
  await flush();
  assert.match($('#problem').textContent, /model ID/);
  assert.equal(requests.filter(r => r.action === 'chat_connect').length, 1);
  for (const [name,value] of Object.entries(advanced)) {
    if (typeof value !== 'boolean') fields[name].value = JSON.stringify(value);
  }
  fields.api_key.value = key;
  submit($('dialog form'));
  await flush();
  assert.deepEqual(requests.filter(r => r.action === 'chat_connect').at(-1).args, {...config, ...advanced, api_key:key});
  assert.match($('.chat-mode').textContent, /Autonomous agents/);
  assert.match($('.chat-model').textContent, /Python and shell enabled/);
  assert.ok(!doc.body.innerHTML.includes(key));
  assert.equal($('[data-action=chat-cancel]'), null); // This is the earlier, completed turn.
  w.location.hash = '#chat';
  await flush();
  const sample = $('[data-action=chat-example]');
  sample.click();
  assert.match($('#chat-compose textarea').value, /4, 7 and 9.*report.txt.*reviewer/);
  assert.equal(sends, 3); // Loading a sample never submits a billable request.
  $('#chat-compose textarea').value = 'Draft';
  sample.click();
  assert.equal($('#chat-compose textarea').value, 'Draft');
  w.location.hash = '#chat/' + cid;
  await flush();
  const current = conversation.turns.at(-1);
  conversation.memory = {analyst:'<script>foreign()</script> Trial design'};
  Object.assign(current, {round:2, calls:7, budget:18, events:['Plan ready','Running <img src=x>'],
    rounds:[{round:1, nodes:[{...turn.nodes[0], text:'Earlier plan'}]}]});
  Object.assign(current.nodes[0], {model:'plan-model', activity:['Asked parent', 'Received <img src=x>']});
  $('#chat-turn').value = current.id;
  change($('#chat-turn'));
  await flush();
  assert.match($('.chat-progress').textContent, /7 \/ 18 model calls/);
  assert.match($('#chat-memory').textContent, /Trial design/);
  assert.equal($('#chat-memory script'), null);
  assert.match($('.chat-role').textContent, /plan-model/);
  assert.match($('.chat-step .chat-events').textContent, /Asked parent/);
  assert.equal($('main img'), null);
  assert.equal($('#chat-round').options.length, 2);
  $('#chat-round').value = '1';
  change($('#chat-round'));
  await flush();
  assert.match($('.chat-step').textContent, /Earlier plan/);
  assert.match($('.graph a').getAttribute('href'), /planner\/1$/);
  $('#chat-round').value = '';
  change($('#chat-round'));
  await flush();
  assert.doesNotMatch($('.chat-step').textContent, /Earlier plan/);
  current.nodes[0].status = 'completed';
  const fileNode = {name:'analyst', pipeline:'analysis', needs:['planner'], commit, status:'verifying',
    files:['report.csv','../invalid'], model:'analysis-model'};
  current.nodes.push(fileNode);
  await refresh();
  assert.equal($('.chat-files'), null); // Outputs remain private until verified.
  fileNode.status = 'completed';
  await refresh();
  assert.equal($('.chat-files').children.length, 1);
  assert.equal($('.chat-files a').getAttribute('href'), '/project/sample/repos/analysis/commit/' + commit + '/artifacts%2Freport.csv');
  $('[data-action=chat-cancel]').click();
  assert.match($('#dialog-title').textContent, /Cancel turn/);
  submit($('dialog form'));
  await flush();
  assert.deepEqual(requests.find(r => r.action === 'chat_cancel').args, {conversation:cid,id:current.id});
  assert.match($('main').textContent, /Stopping work/);
  assert.equal($('[data-action=chat-cancel]'), null);
  assert.equal($('[data-action=chat-retry]'), null);
  current.status = 'cancelled';
  await refresh();
  $('[data-action=chat-retry]').click();
  submit($('dialog form'));
  await flush();
  assert.match($('#problem').textContent, /interrupted/);
  submit($('dialog form'));
  await flush();
  const retries = requests.filter(r => r.action === 'chat_retry').map(r => r.args);
  assert.equal(retries.length, 2);
  assert.deepEqual(retries[0], retries[1]);
  assert.deepEqual(retries[0], {conversation:cid, id:current.id, request_id:retries[0].request_id, revision:connection.revision});
  assert.match(retries[0].request_id, /^[0-9a-f]{32}$/);
  assert.notEqual(retries[0].request_id, followup.request_id);
  assert.equal(w.location.hash, '#chat/' + cid);
  assert.equal($('#chat-turn').options.length, 3);
  assert.equal($('#chat-compose button').disabled, true);
  assert.ok(requests.filter(r => r.action !== 'chat_connect').every(r => !JSON.stringify(r).includes(key)));
  $('[data-action=connect-model]').click();
  fields = $('dialog form').elements;
  assert.deepEqual(JSON.parse(fields.models.value), advanced.models);
  assert.ok(fields.autonomous.checked && fields.code.checked);
  assert.equal(fields.api_key.value, '');
  fields.mounted.click();
  submit($('dialog form'));
  await flush();
  assert.deepEqual(requests.filter(r => r.action === 'chat_connect').at(-1).args,
    {...config, ...advanced, mounted:true, models:{}});
  $('[data-action=connect-model]').click();
  fields = $('dialog form').elements;
  assert.ok(fields.mounted.checked && fields.api_key.disabled && fields.models.disabled);
  fields.autonomous.click();
  assert.ok(fields.code.disabled && !fields.code.checked);
  submit($('dialog form'));
  await flush();
  assert.deepEqual(requests.filter(r => r.action === 'chat_connect').at(-1).args, {...config, mounted:true});
  $('[data-action=connect-model]').click();
  deny = true;
  await refresh();
  assert.equal($('dialog *'), null);
  assert.doesNotMatch(doc.body.innerHTML, /Sample provider|fixture-key|Plan the task|Review your answer|Trial design|analysis-model/);
  assert.deepEqual(errors, []);
}
check().then(() => console.log('Model chat UI checks passed')).catch(err => {
  console.error(err);
  process.exitCode = 1;
}).finally(() => w.close());
