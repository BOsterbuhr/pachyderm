// Exercise generated public examples and simulated branch failures. All HTTP is intercepted here.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const {chromium} = require('playwright-core');

async function check(browser, html, width, hits) {
  const page = await browser.newPage({viewport: {width, height: 860}});
  page.setDefaultTimeout(4000);
  const errors = [];
  page.on('pageerror', e => errors.push(e.name));
  const origin = 'https://review.invalid';
  let polls = 0;
  await page.route('**/*', async route => {
    const url = route.request().url();
    if (url === origin + '/') return route.fulfill({contentType: 'text/html', body: html});
    if (url !== origin + '/events?after=8') return route.abort();
    ++polls;
    return route.fulfill({status: 403, json: {error: 'review unavailable'}});
  });
  await page.goto(origin);
  const rows = page.locator('#records > article, #records > details');
  const query = page.getByRole('searchbox');
  const views = page.locator('#views button');
  assert.deepEqual(errors, []);
  assert.equal(await rows.count(), 8);
  await query.fill('Capacity');
  assert.equal(await rows.count(), hits);
  await query.fill('No such event');
  assert.equal(await rows.count(), 0);
  await page.locator('#decisions').check();
  for (let i = 0; i < 3; ++i) {
    for (const index of [1, 2, 0]) {
      await views.nth(index).click();
      assert.equal(await query.isVisible(), index === 0);
      if (index) assert.equal(await rows.count(), index === 1 ? 2 : 1);
    }
  }
  assert.match(await page.locator('#records').innerText(), /No matches/);
  await page.getByRole('button', {name: 'Clear filters.'}).click();
  assert.equal(await query.evaluate(input => input === document.activeElement), true);
  assert.equal(await page.locator('#decisions').isChecked(), false);
  assert.equal(await rows.count(), 8);
  await page.locator('#tree button').filter({hasText: 'Capacity'}).click();
  assert.match(await page.locator('#agent').innerText(), /Parent/i);
  assert.equal(await rows.count(), 1);
  await page.locator('#tree button').first().click();
  assert.equal(await rows.count(), 8);

  // Simulate a tab change, returning before the first fetch resolves.
  // A late success for that first cursor must not undo the second denial.
  await page.evaluate(() => {
    const realFetch = window.fetch;
    const {run_id, version} = JSON.parse(document.getElementById('snapshot').textContent);
    let resolveFirst;
    window.fetch = () => {
      window.fetch = realFetch;
      return new Promise(resolve => {resolveFirst = resolve;});
    };
    window.finishFirst = () => resolveFirst(Response.json({
      run_id, version, after: version, next: version, events: [], target_effect: 'unknown'
    }));
    for (const hidden of [true, false, true, false]) {
      Object.defineProperty(document, 'hidden', {value: hidden, configurable: true});
      document.dispatchEvent(new Event('visibilitychange'));
      if (!document.body.hidden) throw Error('view exposed before authorization');
    }
  });
  await page.getByText('Review unavailable. Reload to check access.').waitFor();
  await page.evaluate(async () => {
    window.finishFirst();
    await new Promise(resolve => setTimeout(resolve, 0));
  });
  assert.equal(await page.locator('#snapshot, #agent, #records').count(), 0);
  assert.equal(await page.locator('body').innerText(), 'Review unavailable. Reload to check access.');
  assert.equal(polls, 1);
  assert.deepEqual(errors, []);
  await page.close();
}

async function checkStopped(browser, html, width) {
  const page = await browser.newPage({viewport: {width, height: 860}});
  page.setDefaultTimeout(4000);
  await page.route('**/*', route => route.request().url() === 'https://review.invalid/' ?
    route.fulfill({contentType: 'text/html', body: html}) : route.abort());
  await page.goto('https://review.invalid');
  assert.match(await page.locator('#progress').innerText(), /0 \/ 3/);
  for (const [name, status, text] of [['Inventory', 'failed', 'Inventory unavailable'],
                                       ['Capacity', 'cancelled', 'Stopped after failure']]) {
    await page.locator('#tree button').filter({hasText: name}).click();
    assert.equal((await page.locator('#agent .kind').innerText()).toLowerCase(), status);
    assert.equal(await page.locator('#records h3').innerText(), text);
    assert.match(await page.locator('#agent').innerText(), /Parent/);
  }
  await page.close();
}

async function main() {
  const pages = JSON.parse(fs.readFileSync(0, 'utf8'));
  const browser = await chromium.launch();
  try {
    for (const width of [390, 1360]) {
      await check(browser, pages.HOLD, width, 4);
      await check(browser, pages.PASS, width, 3);
      await checkStopped(browser, pages.STOPPED, width);
    }
    console.log('Review verified on Chromium ' + browser.version() + ' at 390 and 1360 pixels');
  } finally {
    await browser.close();
  }
}

main().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
