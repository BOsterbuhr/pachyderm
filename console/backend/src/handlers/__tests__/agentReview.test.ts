import {execFileSync} from 'child_process';
import {createHash} from 'crypto';
import {mkdtempSync, readFileSync, rmSync, writeFileSync} from 'fs';
import http from 'http';
import https from 'https';
import {AddressInfo} from 'net';
import {tmpdir} from 'os';
import {join} from 'path';

import express from 'express';

import {agentReview} from '../handleAgentReview';

const project = 'pam-tree-1234abcdef';
const route = '/agent-manager/v1/reviews/' + project;
const token = 'a'.repeat(32);
const fixture = {
  project,
  run_id: 'test',
  target_effect: 'unknown',
  version: 1,
  agents: [
    {
      id: 'a1',
      parent_id: null,
      name: 'Coordinator',
      task: 'Review',
      depth: 0,
      status: 'completed',
    },
  ],
  events: [{seq: 1, agent_id: 'a1', summary: 'Reviewed', kind: 'complete'}],
  jobs: [],
  artifacts: [],
};

const cursorHeader = 'X-Pach-Review-Cursor';
const afterHeader = 'X-Pach-Review-After';
const firstCursor =
  'v1.1.4711e836d474cdf0b6216e64b1288a01f2dd17efdda5bdb48addf20250e798ec';
const cursorFor = ({project, run_id, events}: typeof fixture) =>
  'v1.' +
  events.length +
  '.' +
  createHash('sha256')
    .update(JSON.stringify([project, run_id, events]))
    .digest('hex');

const listen = (server: http.Server | https.Server) =>
  new Promise<number>((resolve) =>
    server.listen(0, '127.0.0.1', () =>
      resolve((server.address() as AddressInfo).port),
    ),
  );

describe('Agent review gateway', () => {
  const env = process.env;
  const dir = mkdtempSync(join(tmpdir(), 'pam-client-'));
  let upstream: https.Server;
  let backend: http.Server;
  let url: string;
  let status: number;
  let body: string;
  const requests: http.IncomingMessage[] = [];

  beforeAll(async () => {
    // Test-only loopback certs. No private credentials in the source tree.
    writeFileSync(
      join(dir, 'test.cnf'),
      [
        '[req]',
        'distinguished_name=dn',
        'x509_extensions=ext',
        'prompt=no',
        '[dn]',
        'CN=review-test',
        '[ext]',
        'basicConstraints=critical,CA:TRUE',
        'subjectAltName=IP:127.0.0.1',
        'extendedKeyUsage=serverAuth,clientAuth',
      ].join('\n'),
    );
    execFileSync(
      'openssl',
      [
        'req',
        '-newkey',
        'ec',
        '-pkeyopt',
        'ec_paramgen_curve:P-256',
        '-nodes',
        '-x509',
        '-days',
        '1',
        '-config',
        'test.cnf',
        '-keyout',
        'tls.key',
        '-out',
        'tls.crt',
      ],
      {cwd: dir, stdio: 'ignore'},
    );
    const cert = readFileSync(join(dir, 'tls.crt'));
    writeFileSync(join(dir, 'ca.crt'), cert);
    upstream = https.createServer(
      {
        key: readFileSync(join(dir, 'tls.key')),
        cert,
        ca: cert,
        requestCert: true,
        rejectUnauthorized: true,
      },
      (req, res) => {
        requests.push(req);
        res.writeHead(status, {
          'content-type': 'application/json',
          location: '/secret',
        });
        res.end(body);
      },
    );
    const app = express();
    app.use('/agent-manager', agentReview);
    app.get('*', (_, res) => res.send('SPA'));
    backend = http.createServer(app);
    url = 'http://127.0.0.1:' + (await listen(backend));
    process.env = {
      ...env,
      REACT_APP_RUNTIME_AGENT_REVIEW: 'true',
      PAM_REVIEW_PROJECT: project,
      PAM_REVIEW_TLS_DIR: dir,
      PAM_REVIEW_PORT: String(await listen(upstream)),
    };
  });

  beforeEach(() => {
    requests.length = 0;
    status = 200;
    body = JSON.stringify(fixture);
  });

  afterAll(() => {
    process.env = env;
    backend?.close();
    upstream?.close();
    rmSync(dir, {recursive: true, force: true});
  });

  const get = (
    method = 'GET',
    path = route,
    credential = token,
    cursor?: string,
  ) =>
    fetch(url + path, {
      method,
      headers: {
        'authn-token': credential,
        ...(cursor === undefined ? {} : {[cursorHeader]: cursor}),
        cookie: 'dashAuthToken=private',
        authorization: 'unrelated',
      },
    });

  const resume = (cursor: string) => get('GET', route, token, cursor);
  const expectEmpty = async (response: Response, code: number) => {
    expect(response.status).toBe(code);
    expect(response.headers.get('cache-control')).toBe('private, no-store');
    expect(response.headers.has(cursorHeader)).toBe(false);
    expect(response.headers.has(afterHeader)).toBe(false);
    expect(await response.text()).toBe('');
  };

  it('returns a fresh JSON view and withholds cookies and unrelated headers', async () => {
    const response = await get();
    expect(response.status).toBe(200);
    expect(response.headers.get('cache-control')).toContain('no-store');
    expect(response.headers.get(cursorHeader)).toBe(firstCursor);
    expect(response.headers.get(afterHeader)).toBe('0');
    expect(response.headers.has('etag')).toBe(false);
    expect(response.headers.has('location')).toBe(false);
    expect(await response.json()).toEqual(fixture);
    expect(requests[0].url).toBe('/snapshot');
    expect(requests[0].method).toBe('GET');
    expect(requests[0].headers['authn-token']).toBe(token);
    expect(requests[0].headers.cookie).toBeUndefined();
    expect(requests[0].headers.authorization).toBeUndefined();
    status = 403;
    body = 'private';
    const denied = await get();
    await expectEmpty(denied, 403);
    expect(requests).toHaveLength(2);
  });

  it('sends only new events and always refreshes authorized metadata', async () => {
    const second = {...fixture.events[0], seq: 2, summary: 'Résumé · 東京'};
    const changed = {
      ...fixture,
      version: 2,
      events: [...fixture.events, second],
      agents: [{...fixture.agents[0], result: 'Checked'}],
    };
    body = JSON.stringify(changed);
    const resumed = await resume(firstCursor);
    expect(resumed.status).toBe(200);
    expect(resumed.headers.get(afterHeader)).toBe('1');
    expect(resumed.headers.get(cursorHeader)).toBe(cursorFor(changed));
    expect(await resumed.json()).toEqual({...changed, events: [second]});

    const updated = {...changed, agents: fixture.agents};
    body = JSON.stringify(updated);
    const current = await resume(cursorFor(changed));
    expect(current.headers.get(afterHeader)).toBe('2');
    expect(current.headers.get(cursorHeader)).toBe(cursorFor(changed));
    expect(await current.json()).toEqual({...updated, events: []});
    expect(requests).toHaveLength(2);
    for (const req of requests) {
      expect(req.url).toBe('/snapshot');
      expect(req.headers['authn-token']).toBe(token);
      expect(req.headers['x-pach-review-cursor']).toBeUndefined();
    }
  });

  it.each([
    cursorFor({...fixture, project: 'pam-tree-0000000000'}),
    cursorFor({...fixture, run_id: 'other'}),
    cursorFor({
      ...fixture,
      events: [{...fixture.events[0], summary: 'Changed'}],
    }),
    'v1.210.' + '0'.repeat(64),
    cursorFor({...fixture, events: []}),
  ])(
    'resets a stale or empty prefix to the full current view %#',
    async (cursor) => {
      const result = await resume(cursor);
      expect(result.status).toBe(200);
      expect(result.headers.get(cursorHeader)).toBe(firstCursor);
      expect(result.headers.get(afterHeader)).toBe('0');
      expect(await result.json()).toEqual(fixture);
    },
  );

  it.each([0, 210])(
    'accepts a fully matching %d-event prefix',
    async (version) => {
      const view = {
        ...fixture,
        version,
        events: Array.from({length: version}, (_, i) => ({
          ...fixture.events[0],
          seq: i + 1,
        })),
      };
      body = JSON.stringify(view);
      const result = await resume(cursorFor(view));
      expect(result.status).toBe(200);
      expect(result.headers.get(afterHeader)).toBe(String(version));
      expect(result.headers.get(cursorHeader)).toBe(cursorFor(view));
      expect(await result.json()).toEqual({...view, events: []});
    },
  );

  it('rejects duplicate cursor headers on the wire', async () => {
    const response = await new Promise<http.IncomingMessage>(
      (resolve, reject) =>
        http
          .get(
            url + route,
            {
              headers: {
                'authn-token': token,
                [cursorHeader]: [firstCursor, firstCursor],
              },
            },
            resolve,
          )
          .on('error', reject),
    );
    const chunks = [];
    for await (const chunk of response) chunks.push(chunk);
    expect(response.statusCode).toBe(404);
    expect(response.headers['cache-control']).toBe('private, no-store');
    expect(response.headers['x-pach-review-cursor']).toBeUndefined();
    expect(response.headers['x-pach-review-after']).toBeUndefined();
    expect(chunks).toHaveLength(0);
    expect(requests).toHaveLength(0);
  });

  it.each([
    '',
    firstCursor.toUpperCase(),
    firstCursor.slice(0, -1),
    firstCursor + 'a',
    firstCursor.replace('v1.', 'v2.'),
    firstCursor.replace('.1.', '.01.'),
    firstCursor.replace('.1.', '.211.'),
    firstCursor.replace('.1.', '.-1.'),
    firstCursor + ', ' + firstCursor,
  ])('rejects a malformed cursor before relay access %#', async (cursor) => {
    await expectEmpty(await resume(cursor), 404);
    expect(requests).toHaveLength(0);
  });

  it('checks the full prefix for credentials before returning an empty suffix', async () => {
    const leaked = {
      ...fixture,
      events: [{...fixture.events[0], summary: token}],
    };
    body = JSON.stringify(leaked);
    await expectEmpty(await resume(cursorFor(leaked)), 403);
  });

  it('reauthorizes an unchanged view even with the correct cursor', async () => {
    const first = await get();
    const cursor = first.headers.get(cursorHeader);
    expect(cursor).toBe(firstCursor);
    await first.text();
    await expectEmpty(await get('GET', route, '', firstCursor), 403);
    for (status of [401, 403, 500]) {
      body = 'private';
      await expectEmpty(await resume(firstCursor), status === 500 ? 503 : 403);
    }
    expect(requests).toHaveLength(4);
  });

  it.each([
    ['HEAD', route, token],
    ['POST', route, token],
    ['GET', route + '/', token],
    ['GET', route + '?q=test', token],
    ['GET', route.toUpperCase(), token],
    ['GET', route.replace('1234', 'aaaa'), token],
    ['GET', route, ''],
    ['GET', route, token.toUpperCase()],
  ])(
    'rejects invalid %s requests to %s before contacting the listener',
    async (method, path, key) => {
      const res = await get(method, path, key);
      await expectEmpty(res, key === token ? 404 : 403);
      expect(requests).toHaveLength(0);
    },
  );

  it('requires explicit enablement and a dedicated local port', async () => {
    const saved = process.env;
    try {
      process.env = {...saved, REACT_APP_RUNTIME_AGENT_REVIEW: 'false'};
      expect((await get()).status).toBe(404);
      process.env = {...saved, PAM_REVIEW_PORT: '1234/path'};
      expect((await get()).status).toBe(403);
      expect(requests).toHaveLength(0);
    } finally {
      process.env = saved;
    }
  });

  it.each([
    {project: 'other'},
    {target_effect: 'verified'},
    {secret: 'private'},
    {run_id: token},
    {version: 2},
    {events: [{...fixture.events[0], seq: 2}]},
    {jobs: [{id: '1', agent_id: 'a1', project: 'other'}]},
    {artifacts: [{id: '1', agent_id: 'a1', project, content: 'private'}]},
    {agents: [{...fixture.agents[0], sandbox_id: 'private'}]},
    {events: [{...fixture.events[0], agent_id: 'foreign'}]},
  ])('suppresses an inconsistent or sensitive snapshot %#', async (change) => {
    body = JSON.stringify({...fixture, ...change});
    await expectEmpty(await resume(firstCursor), 403);
  });

  it.each([
    [302, 'private'],
    [500, 'private'],
    [200, 'invalid'],
    [200, 'x'.repeat((1 << 20) + 1)],
  ] as const)(
    'handles malformed, oversized and unavailable responses %#',
    async (code, data) => {
      status = code;
      body = data;
      await expectEmpty(await resume(firstCursor), 503);
      expect(requests).toHaveLength(1);
    },
  );
});
