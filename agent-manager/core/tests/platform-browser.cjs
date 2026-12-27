// All traffic is intercepted. Real policy transitions, synthetic PPS pins and outputs.
const assert = require('node:assert/strict');
const {execFileSync} = require('node:child_process');
const {join} = require('node:path');
const {chromium} = require('playwright-core');

const harness = join(__dirname, '../../harness');
const assets = join(harness, 'pach_harness/platform_web');
const origin = 'http://127.0.0.1:4917';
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
  let state, denied = false;
  const errors = [];
  page.on('pageerror', e => errors.push(e.message));
  page.on('console', e => {
    if (e.type() === 'error' && !e.text().includes('403')) errors.push(e.text());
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

  await page.route('**/*', route => {
    const req = route.request(), url = new URL(req.url());
    assert.equal(url.origin, origin);
    if (url.pathname === '/manager/session.js') return route.fulfill({
      contentType:'text/javascript', body:`window.managerToken = () => 'fixture-only';`,
    });
    if (url.pathname !== '/manager/api') {
      if (!['/manager/', '/manager/app.js', '/manager/style.css'].includes(url.pathname)) return route.abort();
      return route.fulfill({path:join(assets, url.pathname.slice(9) || 'index.html'),
        headers:{'content-security-policy':csp}});
    }
    assert.equal(req.method(), 'POST');
    assert.equal(req.headers()['authn-token'], 'fixture-only');
    if (denied) return route.fulfill({status:403, json:{error:'No access'}});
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

  await page.goto(`${origin}/manager/#runs/${initial.id}/result`);
  await heading('Step · result');
  assert.ok((await find('main').innerText()).includes('Synthetic result <a'));
  assert.equal(await find('main img, main a[href="#malformed"]').count(), 0);
  assert.equal(await page.getByText('output.txt ↗').getAttribute('href'),
    `/project/pam-chat/repos/pipeline-report/commit/${artifact}/output.txt`);
  assert.equal(await page.getByText('Job logs ↗').getAttribute('href'),
    `/project/pam-chat/pipelines/pipeline-report/jobs/${artifact}/logs`);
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
      assert.equal(values['Local API spend'], '$0.0000');
    }
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), 390, view);
  }
  await button('New run');
  await field('message').fill('Unsaved private fixture');
  denied = true;
  await heading('Connect to Console');
  assert.equal(await find('dialog *').count(), 0);
  assert.doesNotMatch(await page.content(), /Synthetic result|private fixture|fixture-only|Check these synthetic/);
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
