import {getHeaders} from './utils/requestHeaders';

export type ReviewAgent = {
  id: string;
  name: string;
  parent_id: string | null;
  depth: number;
  status: string;
  task: string;
  result?: string | null;
};

export type AgentReviewSnapshot = {
  project: string;
  run_id: string;
  version: number;
  target_effect: 'unknown';
  agents: ReviewAgent[];
  events: {
    seq: number;
    agent_id: string;
    at?: string;
    kind: string;
    summary: string;
    detail?: string;
    tool?: string;
  }[];
  jobs: {
    id: string;
    project: string;
    agent_id: string;
    pipeline: string;
    status: string;
  }[];
  artifacts: {
    id: string;
    project: string;
    agent_id: string;
    repo: string;
    path: string;
    commit: string;
    digest: string;
  }[];
};

// The proxy allowlists public fields. Check the scope and references used to
// build the hierarchy and native links again before rendering a snapshot.
const validName = (value: string) =>
  typeof value === 'string' && /^[a-zA-Z0-9_-]+$/.test(value);
const pinned = (value: string) =>
  typeof value === 'string' && /^[a-f0-9]{32}$/.test(value);

const matchesProject = (view: AgentReviewSnapshot, project: string) => {
  const {agents, events, jobs, artifacts} = view;
  if (
    view.project !== project ||
    view.target_effect !== 'unknown' ||
    typeof view.run_id !== 'string' ||
    !view.run_id ||
    !Array.isArray(agents) ||
    agents.length > 10 ||
    !Array.isArray(events) ||
    events.length > 210 ||
    events.length !== view.version ||
    !Array.isArray(jobs) ||
    jobs.length > 210 ||
    !Array.isArray(artifacts) ||
    artifacts.length > 210
  )
    return false;

  const byId = new Map(agents.map((agent) => [agent.id, agent]));
  return (
    byId.size === agents.length &&
    agents.every(
      (agent) =>
        agent.id &&
        Number.isSafeInteger(agent.depth) &&
        [
          agent.id,
          agent.name,
          agent.task,
          agent.status,
          agent.result ?? '',
        ].every((s) => typeof s === 'string') &&
        (agent.parent_id === null
          ? agent.depth === 0
          : agent.depth > 0 &&
            byId.get(agent.parent_id)?.depth === agent.depth - 1),
    ) &&
    events.every(
      (event, index) =>
        event.seq === index + 1 &&
        byId.has(event.agent_id) &&
        [
          event.kind,
          event.summary,
          event.at ?? '',
          event.tool ?? '',
          event.detail ?? '',
        ].every((s) => typeof s === 'string'),
    ) &&
    jobs.every(
      (job) =>
        job.project === project &&
        byId.has(job.agent_id) &&
        validName(job.pipeline) &&
        pinned(job.id) &&
        typeof job.status === 'string',
    ) &&
    artifacts.every(
      (file) =>
        file.project === project &&
        byId.has(file.agent_id) &&
        validName(file.repo) &&
        pinned(file.commit) &&
        typeof file.digest === 'string' &&
        /^[a-f0-9]{64}$/.test(file.digest) &&
        typeof file.path === 'string' &&
        file.path.startsWith('/') &&
        file.path
          .slice(1)
          .split('/')
          .every((part) => part && part !== '.' && part !== '..'),
    )
  );
};

const CURSOR = 'X-Pach-Review-Cursor';
const AFTER = 'X-Pach-Review-After';
const decimal = /^(0|[1-9]\d{0,2})$/;
const cursorVersion = (cursor: string) =>
  /^v1\.(0|[1-9]\d{0,2})\.[a-f0-9]{64}$/.exec(cursor)?.[1];

export type ReviewPage = {
  view: AgentReviewSnapshot;
  cursor: string | null;
  isCurrent: () => boolean;
};

// Bind a page to its in-memory session without putting credentials into React
// state or keeping references to earlier pages.
const sameSession = (token: string) => () =>
  getHeaders()['authn-token'] === token;

export const getAgentReview = async (
  project: string,
  signal: AbortSignal,
  previous?: ReviewPage,
): Promise<ReviewPage | 'denied' | 'missing'> => {
  const headers = getHeaders();
  if (!headers['authn-token'] || !validName(project)) return 'denied';
  const isCurrent = sameSession(headers['authn-token']);
  const prior =
    previous?.view.project === project && previous.isCurrent()
      ? previous
      : undefined;
  const resume = prior?.cursor;
  if (
    prior &&
    resume !== null &&
    (!resume ||
      cursorVersion(resume) !== String(prior.view.version) ||
      prior.view.version > 210)
  )
    return 'denied';
  const response = await fetch(
    `/agent-manager/v1/reviews/${encodeURIComponent(project)}`,
    {
      method: 'GET',
      headers: resume ? {...headers, [CURSOR]: resume} : headers,
      signal,
      cache: 'no-store',
      credentials: 'omit',
      redirect: 'error',
    },
  );
  if (response.status === 401 || response.status === 403) return 'denied';
  if (response.status === 404) return 'missing';
  if (response.status !== 200) throw new Error('Review unavailable');

  const view: AgentReviewSnapshot = await response.json();
  const cursor = response.headers.get(CURSOR);
  const after = response.headers.get(AFTER);
  if (
    signal.aborted ||
    !isCurrent() ||
    !view ||
    !Array.isArray(view.events) ||
    view.events.length > 210 ||
    !Number.isSafeInteger(view.version) ||
    view.version < 0 ||
    view.version > 210 ||
    (prior &&
      prior.view.run_id === view.run_id &&
      view.version < prior.view.version)
  )
    return 'denied';

  // Older relays send neither header and always return the whole snapshot.
  if (cursor !== null || after !== null) {
    if (
      cursor === null ||
      cursorVersion(cursor) !== String(view.version) ||
      after === null ||
      !decimal.test(after) ||
      Number(after) > view.version
    )
      return 'denied';
    if (after !== '0') {
      if (
        !prior?.cursor ||
        prior.view.run_id !== view.run_id ||
        prior.view.version !== Number(after)
      )
        return 'denied';
      view.events = [...prior.view.events, ...view.events];
    }
  }

  // Recheck every retained event against the fresh agent list and sequence.
  if (!matchesProject(view, project)) return 'denied';
  return {view, cursor, isCurrent};
};
