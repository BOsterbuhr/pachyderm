import {
  AGENTS_PROJECT,
  CHAT_PROJECT,
} from '@dash-frontend/views/Project/constants/projectPaths';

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
    repo: string;
    pipeline: string;
    verified?: boolean;
    commit?: string;
    job?: string;
    path: string;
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

export type Harness = {
  online: boolean;
  model: string;
  conversations: string[];
};

export type TurnRequest = {
  conversation_id: string | null;
  prompt: string;
  mode: 'auto' | 'team' | 'direct' | 'code';
  key: string;
};

export type TurnReceipt = {id: string; turn_id: string};

export const chatCommand = async (
  body: TurnRequest | {conversation_id: string; turn_id: string},
  signal: AbortSignal,
) => {
  const stop = 'turn_id' in body;
  const result = await request<TurnReceipt>(
    stop ? '/conversations/stop' : '/conversations/turns',
    signal,
    JSON.stringify(body),
  );
  if (
    !validId(result?.id) ||
    !validId(result?.turn_id) ||
    (body.conversation_id && result.id !== body.conversation_id) ||
    (stop && body.turn_id !== result.turn_id)
  )
    throw new StudioError('Unconfirmed chat command.', false, true);
  return result;
};

export const getConversations = async (signal: AbortSignal) => {
  const {conversations, harness} = await request<{
    conversations: ConversationSummary[];
    harness?: Harness;
  }>('/conversations', signal);
  if (
    !Array.isArray(conversations) ||
    conversations.some(
      (row) => !validId(row.id) || typeof row.title !== 'string',
    )
  )
    throw new StudioError('Could not verify conversation list.');
  const connected =
    harness?.online === true &&
    typeof harness.model === 'string' &&
    !!harness.model.trim() &&
    Array.isArray(harness.conversations) &&
    harness.conversations.every(validId);
  return {list: conversations, harness: connected ? harness : undefined};
};

const pipelineRole = (node: ConversationNode) => {
  switch (node.id.slice(node.id.indexOf(':') + 1)) {
    case 'plan':
      return 'coordinator';
    case 'coder':
      return 'python';
    case 'sandbox':
      return 'sandbox';
    case 'answer':
      return 'assistant';
    case 's1':
    case 's2':
    case 's3':
      if (
        /^(Analyst|Reviewer|Planner|Designer|Engineer|Tester|Writer|Editor|Teacher)$/.test(
          node.label,
        )
      )
        return node.label.toLowerCase();
  }
};

// Each commit set fans out across multiple PPS jobs. Bind links to this
// conversation, topology and agent before exposing the underlying resources.
const validPipelines = (turn: ConversationTurn, id: string) => {
  let topology: string | undefined;
  let commit: string | undefined;
  const pipelines = new Set<string>();
  for (const node of turn.nodes) {
    const ref = node.native;
    if (!ref) continue;
    if (
      ref.project !== CHAT_PROJECT ||
      typeof ref.pipeline !== 'string' ||
      [ref.job, ref.commit].some(
        (value) =>
          value !== undefined && (typeof value !== 'string' || !validId(value)),
      )
    )
      return false;
    if (node.id === turn.id + ':pipeline') {
      // A backfilled turn can also retain the original turn-level publication.
      if (
        ref.pipeline !== 'run-' + id.slice(0, 16) ||
        ref.repo !== 'in-' + id.slice(0, 16) ||
        ref.path !== '/turn.json'
      )
        return false;
    } else {
      const role = pipelineRole(node);
      // Historical DAGs used a ten-digit topology hash. Persistent DAGs
      // use the next twelve digits of this conversation's identifier.
      const suffix = ref.pipeline.split('-').pop();
      if (
        !role ||
        !suffix ||
        (suffix !== id.slice(8, 20) && !/^[a-f0-9]{10}$/.test(suffix)) ||
        ref.pipeline !== [role, id.slice(0, 8), suffix].join('-') ||
        ref.repo !== ref.pipeline ||
        ref.path !== '/agent.json' ||
        (topology && topology !== suffix) ||
        pipelines.has(ref.pipeline) ||
        (ref.verified !== undefined && typeof ref.verified !== 'boolean') ||
        (ref.verified && (!ref.job || !ref.commit))
      )
        return false;
      topology = suffix;
      commit ??= ref.commit ?? ref.job;
      if (
        (ref.job && ref.job !== commit) ||
        (ref.commit && ref.commit !== commit)
      )
        return false;
    }
    pipelines.add(ref.pipeline);
  }
  return true;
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
    if (!validPipelines(turn, id)) {
      // Keep the recorded chat available if its publication cannot be linked.
      for (const node of turn.nodes) delete node.native;
    }
  }
  return result;
};
