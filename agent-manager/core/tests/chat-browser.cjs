// Browser regression for the standalone harness. Playwright intercepts all HTTP traffic.
const assert = require('node:assert/strict');
const {join} = require('node:path');
const {chromium} = require('playwright-core');

const assets = join(__dirname, '../../harness/pach_harness/chat_web');
const origin = 'http://127.0.0.1:4902';
const csp = "default-src 'none'; script-src 'self'; style-src 'self'; " +
  "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'";

async function check(browser) {
  const page = await browser.newPage({viewport: {width: 1366, height: 850}});
  page.setDefaultTimeout(5000);
  const errors = [];
  page.on('pageerror', e => errors.push(e.name));
  const turns = [];
  const id = 'a'.repeat(32);
  const state = {model: 'local', provider: 'Test fixture', remote: false, native: true, conversations: []};
  const detail = () => ({...state.conversations[0], turns});
  let reject = false;
  await page.route('**/*', route => {
    const req = route.request();
    const url = new URL(req.url());
    assert.equal(url.origin, origin);
    const path = url.pathname;
    if (!path.startsWith('/api/')) {
      if (!['/', '/chat.css', '/chat.js'].includes(path)) return route.abort();
      return route.fulfill({path: join(assets, path === '/' ? 'index.html' : path),
        headers: {'content-security-policy': csp}});
    }
    assert.equal(req.headers()['x-pam-chat'], 'synthetic');
    if (reject) return route.fulfill({status: 403, json: {error: 'Expired'}});
    if (path === '/api/state') return route.fulfill({json: state});
    if (path === '/api/conversations/' + id) return route.fulfill({json: detail()});
    if (path === '/api/conversations/' + id + '/stop') {
      assert.deepEqual(req.postDataJSON(), {turn_id: turns.at(-1).id});
      state.conversations[0].status = turns.at(-1).status = turns.at(-1).nodes.at(-1).status = 'cancelled';
      return route.fulfill({json: detail()});
    }
    assert.equal(path, '/api/turns');
    const {conversation_id, prompt, mode, key} = req.postDataJSON();
    const num = turns.length;
    assert.equal(conversation_id, num ? id : null);
    assert.match(key, /^[0-9a-f]{32}$/);
    const status = num === 2 ? 'running' : mode === 'code' ? 'publishing' : 'completed';
    state.conversations = [{id, title: 'My first chat', updated_at: num + 1, status}];
    const node = (n, label, parents) => ({
      id: num + ':' + n, label, parents, text: 'Result <a href="#">JS</a>',
      task: 'Check facts', status: 'completed', input_tokens: 20, output_tokens: 20,
      started_at: 0, finished_at: 1,
    });
    const nodes = [
      node('input', 'You', num ? [(num - 1) + ':answer'] : []),
      node('plan', 'Coordinator', [num + ':input']),
      node('s1', 'Generalist', [num + ':plan']),
      node('s2', 'Critic', [num + ':plan']),
      node('answer', 'Assistant', [num + ':s1', num + ':s2']),
    ];
    if (mode === 'code') {
      nodes.splice(1, 3, {...node('sandbox', 'Python sandbox', [num + ':input']), text: 'stdout\n55 <img src=x>'});
      nodes.at(-1).parents = [num + ':sandbox'];
      nodes.push({...node('pipeline', 'Native pipeline', [num + ':answer']), status: 'running'});
    } else nodes.at(-1).status = status;
    turns.push({id: String(num), mode, prompt, status, nodes});
    return route.fulfill({json: detail()});
  });
  const find = selector => page.locator(selector);
  await page.goto(origin + '/#synthetic');
  await find('[data-mode="code"]').click();
  assert.equal(await find('#mode').inputValue(), 'code');
  await find('.example').first().click();
  assert.equal(page.url(), origin + '/');
  assert.equal(await find('#mode').inputValue(), 'team');
  await find('#send').click();
  await page.waitForSelector('.answer');
  assert.equal(await find('.node').count(), 5);
  assert.equal(await find('#console').getAttribute('href'),
    'http://localhost:4000/project/pam-chat/conversations?conversation=' + id);
  await find('#prompt').fill('Follow-up <img src=x>');
  await page.keyboard.press('Enter');
  await page.waitForSelector('article:nth-child(2) .answer');
  assert.equal(await find('article a, article img').count(), 0);
  assert.equal(await find('#edges path').count(), 11);
  await find('.node').nth(3).click();
  assert.equal(await find('#nodeName').textContent(), 'Critic');
  await page.reload();
  await page.waitForSelector('article:nth-child(2)');
  await find('#prompt').fill('Stop this turn');
  await find('#send').click();
  await find('#stop').click();
  await page.waitForSelector('#stop', {state: 'hidden'});
  assert.match(await find('article').last().innerText(), /Stopped/);
  await find('#mode').selectOption('code');
  await find('#prompt').fill('Run Python');
  await find('#send').click();
  await page.waitForSelector('article:last-child .receipt:visible');
  assert.equal(await find('article img').count(), 0);
  assert.equal(await find('#stop').isVisible(), false);
  assert.match(await find('#progress').innerText(), /Publishing/);
  const pipeline = turns.at(-1).nodes.at(-1);
  state.conversations[0].status = turns.at(-1).status = pipeline.status = 'completed';
  pipeline.native = {pipeline: 'run-' + id.slice(0, 16), job: 'b'.repeat(32)};
  await page.waitForSelector('.job:visible');
  assert.match(await find('.job:visible').innerText(), /Job bbbbbbbb · Complete/);
  delete pipeline.native;
  const agent = turns.at(-1).nodes.at(-2);
  agent.native = {path: '/agent.json', pipeline: 'assistant-test', commit: 'e'.repeat(32), verified: true};
  state.conversations[0].updated_at++;
  await page.waitForSelector('.job:text("1/1 agent pipelines verified")');
  assert.match(await find('.job:visible').innerText(), /Commit set eeeeeeee/);
  await find('.node').nth(-2).click();
  assert.match(await find('#nodeBody').innerText(), /Verified output.txt at eeeeeeee/);
  await page.setViewportSize({width: 390, height: 750});
  await page.waitForSelector('#graph', {state: 'hidden'});
  await find('#toggleGraph').click();
  await find('.node').nth(2).click();
  assert.equal(await find('#nodeName').textContent(), 'Generalist');
  await find('#closeGraph').click();
  await find('#openHistory').click();
  await find('#newChat').click();
  await page.waitForSelector('#welcome');
  await find('#openHistory').click();
  await find('#conversations button').click();
  await page.waitForSelector('article');
  // Revocation on the next poll must clear an already visible transcript.
  reject = true;
  await page.waitForSelector('#notice', {timeout: 9000});
  assert.equal(await find('article').count(), 0);
  assert.deepEqual(errors, []);
}

(async () => {
  const browser = await chromium.launch();
  try {
    await check(browser);
    console.log('Conversation graph browser checks passed');
  } finally {
    await browser.close();
  }
})().catch(err => {
  console.error(err);
  process.exitCode = 1;
});
