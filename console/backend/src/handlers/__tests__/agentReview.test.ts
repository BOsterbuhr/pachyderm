import {execFileSync} from 'child_process';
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

  const get = (method = 'GET', path = route, credential = token) =>
    fetch(url + path, {
      method,
      headers: {
        'authn-token': credential,
        cookie: 'dashAuthToken=private',
        authorization: 'unrelated',
      },
    });

  it('returns a fresh JSON view and withholds cookies and unrelated headers', async () => {
    const response = await get();
    expect(response.status).toBe(200);
    expect(response.headers.get('cache-control')).toContain('no-store');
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
    expect(denied.status).toBe(403);
    expect(await denied.text()).toBe('');
    expect(requests).toHaveLength(2);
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
      expect(res.status).toBe(key === token ? 404 : 403);
      expect(await res.text()).toBe('');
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
    const res = await get();
    expect(res.status).toBe(403);
    expect(await res.text()).toBe('');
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
      const res = await get();
      expect(res.status).toBe(503);
      expect(await res.text()).toBe('');
      expect(requests).toHaveLength(1);
    },
  );
});
