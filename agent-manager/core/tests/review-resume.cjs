// Only public review data crosses the pipe. Browser requests never leave Playwright.
const assert = require('node:assert/strict');
const {createInterface} = require('node:readline');
const {createRequire} = require('node:module');
const path = require('node:path');
const fs = require('node:fs');

const origin = 'https://review.invalid';
const project = 'pam-tree-59958b9891';
const endpoint = origin + '/agent-manager/v1/reviews/' + project;
const demo = 'synthetic-browser-only';

async function component(frontend) {
  const {build} = createRequire(path.join(frontend, 'package.json'))('esbuild');
  // Bundle the actual review page, hooks, transport, search and router. Omit
  // unrelated app entry points and the SVG transform for the refresh icon.
  const {outputFiles} = await build({
    absWorkingDir: frontend,
    tsconfig: path.join(frontend, 'tsconfig.json'),
    stdin: {
      resolveDir: frontend, loader: 'tsx',
      contents: [
        'import React from "react";',
        'import {createRoot} from "react-dom/client";',
        'import {BrowserRouter} from "react-router-dom";',
        'import Review from "./src/views/Project/components/AgentReview/AgentReview";',
        'createRoot(document.querySelector("#app")).render(',
        '<BrowserRouter><Review projectId="' + project + '"/></BrowserRouter>);',
      ].join('\n'),
    },
    bundle: true, write: false, outfile: 'review.js', logLevel: 'silent',
    define: {'process.env.NODE_ENV': '"production"'},
    plugins: [{
      name: 'review-only',
      setup(b) {
        b.onResolve({filter: /^@pachyderm\/components$/}, () => ({path: 'index', namespace: 'controls'}));
        b.onLoad({filter: /.*/, namespace: 'controls'}, () => ({
          resolveDir: frontend,
          contents: [
            'export {Button} from "./components/src/Button";',
            'export {Search} from "./components/src/Search";',
            'export {default as generatePathWithSearch} from "./components/src/lib/generatePathWithSearch";',
            'export const RotateSVG = () => null;',
          ].join('\n'),
        }));
      },
    }],
    loader: {'.css': 'local-css', '.svg': 'dataurl'},
  });
  return outputFiles.find(file => file.path.endsWith('.js')).text;
}

let phase = 'build';
async function check() {
  if (process.argv[2]) {
    const source = await component(process.argv[2]);
    fs.writeFileSync('review.js', source, {flag: 'wx'});
    process.stdout.write(path.dirname(require.resolve('playwright-core/package.json')));
    return;
  }
  const {chromium} = require('playwright-core');
  const bundle = fs.readFileSync('review.js', 'utf8');
  phase = 'launch';
  const browser = await chromium.launch({headless: true});
  const pipe = createInterface({input: process.stdin});
  const responses = pipe[Symbol.asyncIterator]();
  try {
    const page = await browser.newPage({serviceWorkers: 'block'});
    page.setDefaultTimeout(8000);
    const errors = [];
    page.on('pageerror', () => errors.push('page'));
    let polls = 0;
    let reference;
    const observed = [];
    page.on('response', response => {
      if (response.url() === endpoint) observed.push(response);
    });
    // Register before navigation so slow interactions cannot hide a response.
    const poll = async (index, status) => {
      if (observed.length < index) {
        await page.waitForResponse(r => r.url() === endpoint && observed.length >= index,
          {timeout: 32000});
      }
      const response = observed[index - 1];
      assert.equal(response.status(), status);
      if (status === 200) assert.equal(await response.finished(), null);
    };
    await page.route('**/*', async route => {
      const req = route.request();
      if (req.url() === origin + '/') {
        return route.fulfill({contentType: 'text/html', body: '<div id="app"></div>'});
      }
      if (req.url() !== endpoint || req.method() !== 'GET' || req.headers()['authn-token'] !== demo) {
        errors.push('unexpected_request');
        return route.abort();
      }
      try {
        const cursor = req.headers()['x-pach-review-cursor'] ?? '';
        process.stdout.write(JSON.stringify({poll: ++polls, cursor}) + '\n');
        const reply = JSON.parse((await responses.next()).value);
        if (polls === 2) reference = reply.json;
        await route.fulfill(reply);
      } catch {
        errors.push('transport');
        await route.abort();
      }
    });
    phase = 'initial';
    await page.goto(origin);
    await page.evaluate(token => localStorage.setItem('auth-token', token), demo);
    await page.addScriptTag({content: bundle});
    const tree = page.getByRole('navigation', {name: 'Agent hierarchy'});
    const timeline = page.getByRole('region', {name: 'Run timeline'});
    const details = page.getByRole('region', {name: 'Agent details'});
    const search = page.getByLabel('Search run timeline');
    await page.getByText('Version 12', {exact: true}).waitFor();
    assert.equal(await tree.getByRole('button').count(), 6);
    assert.equal(await timeline.locator('li').count(), 12);
    phase = 'selection';
    const child = tree.getByRole('button').filter({hasText: 'Capacity'}).first();
    await child.click();
    await details.getByText(/Delegated by/).waitFor();
    await search.fill('Capacity');
    const checkRows = async expected => {
      await timeline.getByRole('heading', {name: 'Run timeline (' + expected.length + ')'}).waitFor();
      assert.deepEqual(await timeline.locator('li').evaluateAll(items =>
        items.map(row => row.querySelector('span').textContent)), expected.map(seq => '#' + seq));
    };
    await checkRows([4, 6, 10]);
    phase = 'suffix';
    await poll(2, 200);
    await page.getByText('Version 26', {exact: true}).waitFor();
    assert.equal(await child.getAttribute('aria-pressed'), 'true');
    assert.equal(await search.inputValue(), 'Capacity');
    await checkRows([4, 6, 10, 14, 19, 21]);
    await search.fill('');
    const all = Array.from({length: 26}, (_, i) => i + 1);
    await checkRows(all);
    phase = 'unchanged';
    await poll(3, 200);
    await checkRows(all);
    assert.equal(await child.getAttribute('aria-pressed'), 'true');
    phase = 'details';
    const buttons = tree.getByRole('button');
    const reasons = details.getByRole('region', {name: 'Stated reasons'});
    const base = origin + '/project/' + project;
    const checked = new Set();
    for (let i = 0; i < 6; ++i) {
      const button = buttons.nth(i);
      const name = await button.locator('strong').innerText();
      await button.click();
      await details.getByRole('heading', {name, exact: true}).waitFor();
      const latest = await reasons.locator('p').first().innerText();
      assert.ok(latest.length > 0 && latest !== 'No stated reasons recorded');
      const label = await reasons.locator('span').first().innerText();
      const seq = Number(/^#(\d+) · /.exec(label)[1]);
      const row = timeline.locator('li').nth(seq - 1);
      assert.equal(await row.locator('strong').innerText(), name);
      assert.equal(await row.locator('details p').textContent(), latest);
      if (name === 'Capacity') {
        await reasons.getByText('Earlier reasons (2)', {exact: true}).click();
        assert.equal(await reasons.locator('p:visible').count(), 3);
      }
      const agent = reference.agents.find(a => a.name === name);
      checked.add(agent.id);
      const mine = item => item.agent_id === agent.id;
      const expected = [
        ...reference.jobs.filter(mine).map(j =>
          base + '/jobs/' + j.id + '/pipeline/' + j.pipeline + '/logs'),
        ...reference.artifacts.filter(mine).map(f =>
          base + '/repos/' + f.repo + '/commit/' + f.commit + f.path + '/'),
      ];
      const actual = await details.locator('a').evaluateAll(nodes => nodes.map(a => a.href));
      assert.deepEqual(actual.sort(), expected.sort());
    }
    assert.equal(checked.size, 6);
    phase = 'revocation';
    await poll(4, 403);
    phase = 'denial';
    await page.getByRole('alert').filter({hasText: 'Access denied'}).waitFor();
    phase = 'clearing';
    assert.equal(await page.locator('nav, section, li, code, a, input').count(), 0);
    assert.doesNotMatch(await page.locator('main').innerText(), /Capacity|Version 26|Delegated by/);
    assert.deepEqual(await page.evaluate(() => [Object.keys(localStorage), Object.keys(sessionStorage)]),
      [['auth-token'], []]);
    phase = 'network';
    assert.deepEqual(errors, []);
    assert.equal(polls, 4);
    process.stdout.write('verified\n');
  } finally {
    pipe.close();
    await browser.close();
  }
}
check().catch(() => {
  // Never include response data, stack traces or page text in the report.
  process.stdout.write('failed-' + phase + '\n');
  process.exitCode = 1;
});
