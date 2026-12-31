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
    payload = {connection, conversations:!conversation.turns.length ? [] :
      [{id:cid, title:conversation.title, status:conversation.turns.at(-1).status}],
      conversation:args.conversation === cid ? conversation : null};
  } else if (action === 'chat_connect') {
    connection = {...config, ready:true, authenticated:true, revision:'f'.repeat(32)};
    payload = {connection};
  } else if (action === 'chat_send') {
    sends++;
    if (loseReply) { loseReply = false; throw new w.TypeError('Interrupted'); }
    const turn = {id:conversation.turns.length ? 'd'.repeat(32) : tid, message:args.message,
      status:'planning', nodes:[{name:'planner', pipeline:'plan-1', needs:[], status:'executing'}]};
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
  deny = true;
  await refresh();
  assert.equal($('dialog *'), null);
  assert.doesNotMatch(doc.body.innerHTML, /Sample provider|fixture-key|Plan the task|Review your answer/);
  assert.deepEqual(errors, []);
}
check().then(() => console.log('Model chat UI checks passed')).catch(err => {
  console.error(err);
  process.exitCode = 1;
}).finally(() => w.close());
