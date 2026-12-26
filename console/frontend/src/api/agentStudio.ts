import {AGENTS_PROJECT} from '@dash-frontend/views/Project/constants/projectPaths';

import {getHeaders} from './utils/requestHeaders';

export type Definition = {
  name: string;
  description: string;
  instructions: string;
  objective: string;
  model: string;
  tools: ('read' | 'publish' | 'delegate')[];
  repo: string;
  path: string;
  max_tokens: number;
  timeout_s: number;
  sandbox: 'isolated' | 'restricted';
  approval: boolean;
  interval_min: number;
};

export type Agent = Definition & {
  id: string;
  revision: number;
  next_at: number | null;
};

export type Model = {
  id: string;
  name: string;
  detail: string;
  available: boolean;
};

export type Activity = {
  seq: number;
  at: number;
  actor: 'root' | 'specialist';
  kind: string;
  message: string;
  data: Record<string, string>;
};

export type Run = {
  id: string;
  agent_id: string;
  revision: number;
  definition: Definition;
  status:
    | 'queued'
    | 'running'
    | 'paused'
    | 'waiting_approval'
    | 'publishing'
    | 'completed'
    | 'cancelled'
    | 'rejected'
    | 'failed';
  created_at: number;
  elapsed_s: number;
  trigger: 'manual' | 'schedule' | 'rerun';
  output: string;
  input_tokens: number;
  output_tokens: number;
  cost_usd: number | null;
  error: string;
  events?: Activity[];
};

export type StudioState = {
  project: string;
  models: Model[];
  agents: Agent[];
  repos: string[];
  runs: Run[];
};

export class StudioError extends Error {
  constructor(
    message: string,
    readonly denied = false,
    readonly uncertain = false,
  ) {
    super(message);
  }
}

const denied = () =>
  new StudioError('Sign in with an authorized account to manage agents.', true);
export const validId = (id: string) => /^[0-9a-f]{32}$/.test(id);

const request = async <T>(
  route: string,
  signal: AbortSignal,
  body?: string,
): Promise<T> => {
  const headers = getHeaders();
  const token = headers['authn-token'];
  if (!token) throw denied();
  const response = await fetch('/agent-studio/v1' + route, {
    headers,
    method: body ? 'POST' : 'GET',
    body,
    credentials: 'omit',
    signal,
    cache: 'no-store',
    redirect: 'error',
  });
  if ([401, 403].includes(response.status)) throw denied();
  const value = await response.json();
  if (token !== getHeaders()['authn-token']) throw denied();
  if (!response.ok)
    throw new StudioError(
      typeof value?.error === 'string'
        ? value.error
        : 'Request failed. Refresh and try again.',
      false,
      response.status >= 500,
    );
  return value;
};

export const getStudio = async (signal: AbortSignal) => {
  const state = await request<StudioState>('/state', signal);
  if (
    state.project !== AGENTS_PROJECT ||
    ![state.runs, state.agents, state.models, state.repos].every(
      Array.isArray,
    ) ||
    ![...state.agents, ...state.runs].every((row) => validId(row.id))
  )
    throw denied();
  return state;
};

export const getRun = async (id: string, signal: AbortSignal) => {
  if (!validId(id)) throw new StudioError('Invalid run ID.');
  const run = await request<Run>('/runs/' + id, signal);
  if (run.id !== id || !Array.isArray(run.events))
    throw new StudioError('Could not verify run details.');
  return run;
};

// A fresh key for each deliberate action. Repeat the exact envelope after an ambiguous reply.
export const commandKey = () =>
  Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) =>
    b.toString(16).padStart(2, '0'),
  ).join('');

export const mutate = <T>(
  route: string,
  body: object,
  key: string,
  signal: AbortSignal,
) => request<T>(route, signal, JSON.stringify({...body, key}));

type ConversationStatus =
  | 'queued'
  | 'running'
  | 'publishing'
  | 'completed'
  | 'cancelled'
  | 'failed'
  | 'interrupted';

export type ConversationNode = {
  id: string;
  label: string;
  task: string;
  parents: string[];
  status: ConversationStatus;
  text: string;
  input_tokens: number | null;
  output_tokens: number | null;
  started_at: number | null;
  finished_at: number | null;
  native?: {
    project: string;
    repo?: string;
    pipeline?: string;
    commit?: string;
    job?: string;
    path?: string;
  };
};

export type ConversationTurn = {
  id: string;
  prompt: string;
  status: ConversationStatus;
  mode: string;
  created_at: number;
  finished_at: number | null;
  error: string;
  nodes: ConversationNode[];
};

export type ConversationSummary = {
  id: string;
  title: string;
  status: ConversationStatus;
  model: string;
  updated_at: number;
};
export type Conversation = ConversationSummary & {turns: ConversationTurn[]};

export const getConversations = async (signal: AbortSignal) => {
  const {conversations} = await request<{conversations: ConversationSummary[]}>(
    '/conversations',
    signal,
  );
  if (
    !Array.isArray(conversations) ||
    conversations.some(
      (row) => !validId(row.id) || typeof row.title !== 'string',
    )
  )
    throw new StudioError('Could not verify conversation list.');
  return conversations;
};

export const getConversation = async (id: string, signal: AbortSignal) => {
  if (!validId(id)) throw new StudioError('Invalid conversation ID.');
  const result = await request<Conversation>('/conversations/' + id, signal);
  if (
    result.id !== id ||
    typeof result.title !== 'string' ||
    !Array.isArray(result.turns)
  )
    throw new StudioError('Could not verify this conversation.');
  const seen = new Set<string>();
  for (const turn of result.turns) {
    if (!validId(turn.id) || !Array.isArray(turn.nodes))
      throw new StudioError('Could not verify this turn.');
    for (const node of turn.nodes) {
      if (
        !node.id.startsWith(turn.id + ':') ||
        seen.has(node.id) ||
        !Array.isArray(node.parents) ||
        !node.parents.every((parent) => seen.has(parent)) ||
        [node.label, node.task, node.text].some(
          (field) => typeof field !== 'string',
        )
      )
        throw new StudioError('Could not verify graph dependencies.');
      seen.add(node.id);
    }
  }
  return result;
};
