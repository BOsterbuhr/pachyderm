// All traffic is intercepted. Real policy transitions, synthetic PPS pins and outputs.
const assert = require('node:assert/strict');
const {execFileSync} = require('node:child_process');
const {join} = require('node:path');
const {chromium} = require('playwright-core');

const harness = join(__dirname, '../../harness');
const assets = join(harness, 'pach_harness/platform_web');
const portable = process.argv.includes('--portable');
const origin = portable ? 'https://console.example.org' : 'http://localhost:4000';
const project = portable ? 'analytics-team' : 'pam-chat';
const reviewer = portable ? 'operator@example.org' : 'reviewer@pam.local';
const login = `${origin}/project/${project}?login_hint=${encodeURIComponent(reviewer)}`;
const csp = "default-src 'self'; frame-ancestors 'none'; form-action 'none'; base-uri 'none'; object-src 'none'";
const command = `
import json, sys
from pach_harness import platform_model as model
state, action, args = json.load(sys.stdin)
if not state:
    state = model.seed()
    for a in state['agents']:
        a.update(status='deployed', pin=dict(pipeline='pipeline-'+a['name']))
try:
    result = model.apply(state, model.HUMAN, action, args)
except model.Rejected as exc:
    result = dict(error=str(exc))
print(json.dumps([state, result]))
`;

async function check(browser) {
  const page = await browser.newPage({viewport:{width:1366, height:850}});
  page.setDefaultTimeout(5500);
  let state, denial, session;
  let signins = 0, apiCalls = 0;
  const errors = [];
  page.on('pageerror', e => errors.push(e.message));
  page.on('console', e => {
    if (e.type() === 'error' && !/Failed to load resource:.*\b(401|403|503)\b/.test(e.text())) errors.push(e.text());
  });
  function apply(action, args) {
    const output = execFileSync('python3', ['-B', '-S', '-c', command], {
      input:JSON.stringify([state, action, args]), cwd:harness, encoding:'utf8',
    });
    const [latest, result] = JSON.parse(output);
    state = latest;
    if (action === 'state') Object.assign(result, {user:'fixture', broker:{online:true, active:0},
      models:[{id:'builtin', name:'Test tools', available:true}]});
    return result;
  }
  const initial = apply('run', {conversation:'test', message:'<img src="x">Fixture text', request_id:'initial',
    steps:[{name:'source', agent:'record'}, {name:'result', agent:'report', needs:['source']}]});
  const first = state.runs[0];
  const artifact = 'a'.repeat(32);
  first.status = 'completed';
  first.nodes.source.reused_from = 'b'.repeat(32);
  for (const node of Object.values(first.nodes)) {
    Object.assign(node, {status:'completed', verified:true, commit:artifact, started_at:10, finished_at:17, input_tokens:12, output_tokens:13, tokens:25, cost:0,
      text:'Synthetic result <a href="#malformed">test</a>', sandbox:{deleted:true, sandbox_id:'fixture-vm'}});
  }

  await page.route('**/*', async route => {
    const req = route.request(), url = new URL(req.url());
    assert.equal(url.origin, origin);
    if (url.pathname === '/manager/config.js') {
      const settings = {origin, project, reviewer:'user:' + reviewer, driver:portable ? 'kubernetes' : 'vm'};
      return route.fulfill({contentType:'application/javascript', body:'window.PAM_CONFIG=' + JSON.stringify(settings)});
    }
    if (url.pathname === `/project/${project}`) {
      assert.equal(url.href, login);
      return route.fulfill({contentType:'text/html', body:
        '<!doctype html><title>Fixture Console</title><main id="console">Fixture Console</main>' +
        '<script defer src="/manager/launch.js"></script>'});
    }
    if (url.pathname !== '/manager/api') {
      if (!['/manager/', '/manager/session.js', '/manager/launch.js', '/manager/app.js', '/manager/style.css']
        .includes(url.pathname)) return route.abort();
      return route.fulfill({path:join(assets, url.pathname.slice(9) || 'index.html'),
        headers:{'content-security-policy':csp, 'referrer-policy':'same-origin'}});
    }
    apiCalls++;
    assert.equal(req.method(), 'POST');
    const headers = await req.allHeaders();
    assert.equal(headers.origin, origin);
    assert.ok(session && headers['authn-token'] === session, 'Expected only the active fixture session');
    if (denial) return route.fulfill(denial);
    const {action, args} = req.postDataJSON();
    if (action === 'recover') {
      assert.deepEqual(args, {id:state.runs[0].id});
      const run = state.runs[0];
      assert.equal(run.recoverable, true);
      run.status = 'paused';
      run.recoverable = false;
      return route.fulfill({json:run});
    }
    return route.fulfill({json:apply(action, args)});
  });
  const find = selector => page.locator(selector);
  const button = name => page.getByRole('button', {name, exact:true}).click();
  const visit = name => find(`nav a[href="#${name}"]`).click();
  const field = name => find(`dialog [name="${name}"]`);
  const heading = name => page.getByRole('heading', {name, exact:true}).first().waitFor();
  const waitFor = text => page.getByText(text, {exact:true}).first().waitFor();

  const deepLink = `${origin}/manager/#runs/${initial.id}/result`;
  const stored = () => page.evaluate(() => ({
    auth:localStorage.getItem('auth-token'), id:localStorage.getItem('id-token'),
    preference:localStorage.getItem('fixture-preference'),
    cookies:document.cookie.split('; ').map(entry => entry.split('=')[0]).sort(),
  }));
  async function assertSession() {
    assert.deepEqual(await stored(), {auth:session, id:'fixture-id-' + signins, preference:'keep',
      cookies:['dashAddress', 'dashAuthToken', 'fixturePreference']});
  }
  async function signIn(label) {
    const action = page.getByRole('button', {name:label, exact:true});
    assert.equal(await action.getAttribute('data-action'), 'signin');
    await action.click();
    await page.waitForURL(login);
    await find('#console').waitFor();
    assert.deepEqual(await stored(), {auth:null, id:null, preference:'keep', cookies:['fixturePreference']});
    denial = undefined;
    session = String(++signins).repeat(32);
    // Emulate the two keys written by Console's OAuth callback, in the original tab.
    await page.evaluate(({auth, id}) => {
      localStorage.setItem('auth-token', auth);
      localStorage.setItem('id-token', id);
      document.cookie = 'dashAuthToken=synthetic; path=/';
      document.cookie = 'dashAddress=synthetic; path=/';
    }, {auth:session, id:'fixture-id-' + signins});
    await page.waitForURL(deepLink);
    await heading('Step · result');
    await assertSession();
    assert.ok(!(await page.content()).includes(session), 'Session must stay out of HTML');
  }
  async function reject(status, code) {
    denial = {status, json:{error:'Fixture denial', code}};
    const response = page.waitForResponse(r => r.url() === origin + '/manager/api' && r.status() === status);
    await page.reload();
    await response;
    await heading('Connect to Console');
    await assertSession();
    assert.doesNotMatch(await page.content(), /Synthetic result|Fixture text/);
  }

  await page.goto(deepLink);
  await heading('Connect to Console');
  assert.equal(apiCalls, 0);
  await page.evaluate(() => {
    localStorage.setItem('fixture-preference', 'keep');
    document.cookie = 'fixturePreference=preserve; path=/';
  });
  await signIn('Sign in to Console');
  await reject(401, 'session_expired');
  await signIn('Sign in again');
  await reject(403, 'reviewer_required');
  await signIn('Switch Console account');
  for (const [status, code] of [[503, 'verification_unavailable'], [403, 'origin_mismatch']]) {
    await reject(status, code);
    assert.equal(await find('[data-action=signin]').count(), 0);
    denial = undefined;
    await button('Reconnect');
    await heading('Step · result');
  }
  assert.ok((await find('main').innerText()).includes('Synthetic result <a'));
  assert.equal(await find('main img, main a[href="#malformed"]').count(), 0);
  assert.equal(await page.getByText('output.txt ↗').getAttribute('href'),
    `/project/${project}/repos/pipeline-report/commit/${artifact}/output.txt`);
  assert.equal(await page.getByText('Job logs ↗').getAttribute('href'),
    `/project/${project}/pipelines/pipeline-report/jobs/${artifact}/logs`);
  await find('.graph a').first().click();
  await heading('Step · source');
  await button('Evaluate output');
  await field('expected').fill('Synthetic');
  await button('Evaluate');
  await heading('Evaluations');
  await waitFor('passed');
  await visit('memory');
  await button('Add memory');
  await field('conversation').fill('test');
  await field('key').fill('tone');
  await field('value').fill('concise');
  await button('Save revision');
  await heading('test');
  await waitFor('concise');
  await button('Follow up');
  assert.equal(await field('target').inputValue(), 'reuse');
  await field('message').fill('Same graph, next message');
  await button('Start run');
  await heading('Execution DAG');
  assert.equal(state.runs[0].memory, 'tone: concise');
  assert.equal(Object.keys(state.runs[0].nodes).length, 2);
  await button('Compare');
  await find('dialog button[type=submit]').click();
  await heading('Compare runs');
  assert.match(await find('dialog').innerText(), /tone: concise/);
  await button('Close');
  await button('Pause');
  await button('Resume');
  await button('Cancel run');
  await button('Confirm cancellation');
  await button('Retry run');
  await button('Start retry');
  await button('Pause');

  await visit('agents');
  await button('Create agent');
  await field('name').fill('triage');
  await field('instructions').fill('Check these synthetic results.');
  await field('approval').check();
  await button('Save draft');
  await heading('triage · v1');
  await button('Deploy');
  await waitFor('deploying');
  state.agents[0].status = 'deployed';
  state.agents[0].pin = {pipeline:'pipeline-triage'};
  await button('Run');
  await field('message').fill('Approve this exact input');
  await button('Start run');
  await heading('Review before dispatch');
  await visit('approvals');
  await page.getByText('Review →').click();
  await waitFor('Check these synthetic results.');
  await button('Approve step');
  await waitFor('waiting');
  assert.equal(state.runs[0].nodes.triage.approved_by, 'user:reviewer@pam.local');
  await visit('workflows');
  await button('Build from example');
  await field('name').fill('test-flow');
  await field('condition').last().selectOption('contains');
  await field('match').last().fill('mean');
  await button('Save workflow');
  await heading('Workflow DAG');
  await waitFor('Contains “mean”');
  await button('New run');
  await field('message').fill('[1, 2, 3]');
  await button('Start run');
  await heading('Execution DAG');
  await find('.graph a').last().click();
  await heading('Step · summary');
  assert.equal(await find('[data-action=recover]').count(), 0);
  state.runs[0].status = 'interrupted';
  state.runs[0].recoverable = true;
  await page.reload();
  await button('Recheck commits');
  await waitFor('paused');
  assert.equal(state.runs[0].status, 'paused');
  await button('Resume');
  await waitFor('queued');
  await page.setViewportSize({width:390, height:844});
  for (const view of ['overview', 'agents', 'models', 'governance', 'metrics', 'activity', 'sandboxes', 'conversations', 'runs']) {
    await visit(view);
    await find(`nav a[href="#${view}"][aria-current]`).waitFor();
    if (view === 'governance') {
      await waitFor('Shared MCP client');
      await waitFor('Required');
    }
    if (view === 'metrics') {
      const values = await find('dl div').evaluateAll(items => Object.fromEntries(items.map(row =>
        [row.querySelector('dt').textContent, row.querySelector('dd').textContent])));
      assert.equal(values['Input tokens'], '12');
      assert.equal(values['Output tokens'], '13');
      assert.equal(values['Mean step duration'], '7.0 s');
      assert.equal(values.Retries, '1');
      assert.equal(values[portable ? 'Reported spend' : 'Local API spend'], portable ? '—' : '$0.0000');
    }
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), 390, view);
  }
  await button('New run');
  await field('message').fill('Unsaved private fixture');
  denial = {status:403, json:{error:'No access'}};
  await heading('Connect to Console');
  assert.equal(await find('dialog *').count(), 0);
  assert.doesNotMatch(await page.content(), /Synthetic result|private fixture|Check these synthetic/);
  assert.ok(!(await page.content()).includes(session));
  assert.deepEqual(errors, []);
}

(async () => {
  const browser = await chromium.launch();
  try {
    await check(browser);
    console.log('Agent Manager browser checks passed');
  } finally {
    await browser.close();
  }
})().catch(err => {
  console.error(err);
  process.exitCode = 1;
});
