import {createHash} from 'crypto';
import {readFile} from 'fs/promises';
import https from 'https';
import {isAbsolute, join} from 'path';
import {TextDecoder} from 'util';

import {Request, Response} from 'express';

const MAX_BYTES = 1 << 20;
const MAX_ROWS = 210;
const CURSOR = /^v1\.(0|[1-9]\d{0,2})\.[0-9a-f]{64}$/;
const PROJECT = /^pam-tree-[a-f0-9]{10}$/;
const TOKEN = /^[a-f0-9]{32}$/;
const DENIED = new Error('Review denied');

type Row = Record<string, unknown>;
type Review = {
  project: string;
  run_id: string;
  version: number;
  events: Row[];
};
const record = (value: unknown): value is Row =>
  !!value && typeof value === 'object' && !Array.isArray(value);
const text = (value: unknown): value is string =>
  typeof value === 'string' && value.length <= 4096;
const count = (value: unknown): value is number =>
  typeof value === 'number' && Number.isSafeInteger(value) && value >= 0;
const only = (row: Row, keys: string[]) =>
  Object.keys(row).every((key) => keys.includes(key));

const fields = {
  agents: [
    'id',
    'parent_id',
    'name',
    'task',
    'depth',
    'status',
    'result',
    'sandbox_deleted',
  ],
  events: ['seq', 'at', 'agent_id', 'kind', 'tool', 'summary', 'detail'],
  jobs: [
    'agent_id',
    'id',
    'project',
    'pipeline',
    'pipeline_version',
    'status',
    'source_commit',
    'spec_commit',
    'input_commit',
    'output_commit',
    'sha256',
    'data_processed',
    'data_total',
  ],
  artifacts: ['agent_id', 'id', 'project', 'repo', 'commit', 'path', 'digest'],
};

// Reject schema drift at the public boundary, including file bodies, raw tool
// arguments, and entries from another project. Never relay the original bytes.
const validSnapshot = (value: unknown, project: string): value is Review => {
  if (
    !record(value) ||
    !only(value, [
      'project',
      'run_id',
      'version',
      'target_effect',
      ...Object.keys(fields),
    ]) ||
    value.project !== project ||
    value.target_effect !== 'unknown' ||
    !text(value.run_id) ||
    !value.run_id ||
    !count(value.version)
  ) {
    return false;
  }
  const ids = new Set<string>();
  for (const [table, keys] of Object.entries(fields)) {
    const rows = value[table];
    if (
      !Array.isArray(rows) ||
      rows.length > (table === 'agents' ? 10 : MAX_ROWS) ||
      (table === 'events' && rows.length !== value.version)
    ) {
      return false;
    }
    for (const [i, row] of rows.entries()) {
      if (!record(row) || !only(row, keys)) return false;
      for (const [key, field] of Object.entries(row)) {
        if (key === 'sandbox_deleted') {
          if (typeof field !== 'boolean') return false;
        } else if (
          [
            'seq',
            'depth',
            'pipeline_version',
            'data_processed',
            'data_total',
          ].includes(key)
        ) {
          if (!count(field)) return false;
        } else if (field !== null && !text(field)) {
          return false;
        }
      }
      if (table === 'agents') {
        if (
          !text(row.id) ||
          !row.id ||
          ids.has(row.id) ||
          !text(row.name) ||
          !text(row.task) ||
          !text(row.status) ||
          !count(row.depth) ||
          (row.parent_id !== null && !text(row.parent_id))
        )
          return false;
        ids.add(row.id);
      } else {
        if (!text(row.agent_id) || !ids.has(row.agent_id)) return false;
        if (table === 'events') {
          if (row.seq !== i + 1 || !text(row.summary) || !text(row.kind))
            return false;
        } else if (row.project !== project || !text(row.id)) {
          return false;
        }
      }
    }
  }
  return true;
};

const snapshot = async (
  token: string,
  project: string,
  signal: AbortSignal,
) => {
  const {PAM_REVIEW_PORT: port = '', PAM_REVIEW_TLS_DIR: dir = ''} =
    process.env;
  if (!isAbsolute(dir) || !/^[1-9]\d{0,4}$/.test(port) || Number(port) > 65535)
    throw DENIED;

  // A fresh connection and credentials on each poll let revocation take effect.
  const [ca, cert, key] = await Promise.all(
    ['ca.crt', 'tls.crt', 'tls.key'].map((name) =>
      readFile(join(dir, name), {signal}),
    ),
  );
  const bytes = await new Promise<Buffer>((resolve, reject) => {
    const request = https.get(
      {
        hostname: '127.0.0.1',
        port: Number(port),
        path: '/snapshot',
        headers: {'authn-token': token},
        ca,
        cert,
        key,
        minVersion: 'TLSv1.2',
        rejectUnauthorized: true,
        agent: false,
        signal,
      },
      (reply) => {
        reply.on('error', reject);
        if (
          reply.statusCode !== 200 ||
          reply.headers['content-encoding'] ||
          reply.headers['content-type']?.split(';')[0] !== 'application/json' ||
          Number(reply.headers['content-length']) > MAX_BYTES
        ) {
          reject(
            reply.statusCode === 401 || reply.statusCode === 403
              ? DENIED
              : new Error(),
          );
          reply.destroy();
          return;
        }
        const chunks: Buffer[] = [];
        let size = 0;
        reply.on('data', (chunk: Buffer) => {
          size += chunk.length;
          if (size > MAX_BYTES) {
            reject(new Error());
            reply.destroy();
          } else {
            chunks.push(chunk);
          }
        });
        reply.on('end', () => resolve(Buffer.concat(chunks)));
      },
    );
    request.on('error', reject);
  });
  const view: unknown = JSON.parse(
    new TextDecoder('utf-8', {fatal: true}).decode(bytes),
  );
  if (!validSnapshot(view, project)) throw DENIED;
  if (JSON.stringify(view).includes(token)) throw DENIED;
  return view;
};

// A cursor identifies an event prefix. Every request still requires a fresh
// authorized snapshot, including the prefix the browser already has.
const cursorFor = (view: Review, count: number) => {
  const digest = createHash('sha256')
    .update(
      JSON.stringify([view.project, view.run_id, view.events.slice(0, count)]),
    )
    .digest('hex');
  return `v1.${count}.${digest}`;
};

export const agentReview = async (req: Request, res: Response) => {
  res.set('Cache-Control', 'private, no-store');
  res.set('X-Content-Type-Options', 'nosniff');
  const project = process.env.PAM_REVIEW_PROJECT || '';
  const cursors = req.headersDistinct['x-pach-review-cursor'] ?? [];
  const [cursor] = cursors;
  const prefix = cursor === undefined ? 0 : Number(CURSOR.exec(cursor)?.[1]);
  if (
    cursors.length > 1 ||
    !count(prefix) ||
    prefix > MAX_ROWS ||
    process.env.REACT_APP_RUNTIME_AGENT_REVIEW !== 'true' ||
    !PROJECT.test(project) ||
    req.method !== 'GET' ||
    req.originalUrl !== '/agent-manager/v1/reviews/' + project ||
    req.headers['transfer-encoding'] ||
    Number(req.headers['content-length'] || 0) !== 0
  ) {
    return res.status(404).end();
  }
  const token = req.get('authn-token');
  if (!token || !TOKEN.test(token)) return res.status(403).end();

  const controller = new AbortController();
  const abort = () => controller.abort();
  res.once('close', abort);
  const timeout = setTimeout(abort, 12000);
  try {
    const view = await snapshot(token, project, controller.signal);
    if (controller.signal.aborted) return res.status(503).end();
    const current = cursorFor(view, view.version);
    const after =
      prefix > 0 &&
      prefix <= view.version &&
      cursor === (prefix === view.version ? current : cursorFor(view, prefix))
        ? prefix
        : 0;
    const body = JSON.stringify({...view, events: view.events.slice(after)});
    res.set('X-Pach-Review-Cursor', current);
    res.set('X-Pach-Review-After', String(after));
    return res.type('application/json').end(body);
  } catch (error) {
    return res.status(error === DENIED ? 403 : 503).end();
  } finally {
    clearTimeout(timeout);
    res.removeListener('close', abort);
  }
};
