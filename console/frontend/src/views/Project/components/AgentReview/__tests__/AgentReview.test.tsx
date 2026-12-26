import {act, fireEvent, render, screen, within} from '@testing-library/react';
import React from 'react';
import {Link, MemoryRouter} from 'react-router-dom';

import {AgentReviewSnapshot} from '@dash-frontend/api/agentReview';
import Project from '@dash-frontend/views/Project';

jest.mock(
  '@dash-frontend/views/Project/components/ProjectHeader',
  () => () => null,
);
jest.mock(
  '@dash-frontend/views/Project/components/ProjectSideNav',
  () => () => null,
);
jest.mock(
  '@dash-frontend/views/Project/components/RepoList',
  () => () => 'Repositories',
);

const project = 'pam-tree-1234567890';
const root = {
  id: 'a1',
  name: 'Coordinator',
  parent_id: null,
  depth: 0,
  task: 'Review the staging change',
  result: 'Hold for review',
  status: 'completed',
};
const child = {
  id: 'a2',
  name: 'Capacity',
  parent_id: 'a1',
  depth: 1,
  task: 'Check two replicas',
  status: 'failed',
};
const job = {
  project,
  id: 'b'.repeat(32),
  agent_id: 'a2',
  pipeline: 'review-notes',
  status: 'success',
};
const file = {
  project,
  agent_id: 'a2',
  id: 'c'.repeat(32),
  commit: 'd'.repeat(32),
  digest: 'e'.repeat(64),
  repo: 'evidence-a2',
  path: '/report.md',
};
const snapshot: AgentReviewSnapshot = {
  project,
  version: 2,
  run_id: 'run-example',
  target_effect: 'unknown',
  agents: [
    root,
    {
      id: 'a3',
      name: 'Ticket',
      parent_id: 'a2',
      depth: 2,
      task: 'Check scope',
      status: 'cancelled',
    },
    child,
  ],
  events: [
    {
      seq: 1,
      agent_id: 'a1',
      kind: 'spawn',
      tool: 'spawn_agent',
      summary: 'Delegated review',
      detail: child.task,
    },
    {seq: 2, agent_id: 'a2', kind: 'result', summary: 'Insufficient capacity'},
  ],
  jobs: [job],
  artifacts: [file],
};
const reply = (value: unknown, status = 200) =>
  new Response(JSON.stringify(value), {status});

const cursorHeader = 'X-Pach-Review-Cursor';
const afterHeader = 'X-Pach-Review-After';
const cursor = (version: number) => `v1.${version}.${'a'.repeat(64)}`;
const page = (view: AgentReviewSnapshot, after = 0) =>
  new Response(JSON.stringify(view), {
    headers: {
      [cursorHeader]: cursor(view.version),
      [afterHeader]: String(after),
    },
  });
const extra = {seq: 3, agent_id: 'a1', kind: 'result', summary: 'New event'};
const suffix = {...snapshot, version: 3, events: [extra]};
const refresh = () =>
  act(async () => {
    fireEvent.click(screen.getByRole('button', {name: 'Refresh'}));
  });

const openReview = () =>
  render(
    <MemoryRouter initialEntries={[`/project/${project}/agent-review?tab=old`]}>
      <Project />
      <Link to="/project/other/agent-review">Switch project</Link>
    </MemoryRouter>,
  );

describe('project agent review', () => {
  const config = window.pachDashConfig;
  let request: jest.SpyInstance<
    ReturnType<typeof fetch>,
    Parameters<typeof fetch>
  >;

  beforeEach(() => {
    window.pachDashConfig = {
      REACT_APP_RUNTIME_ISSUER_URI: '',
      REACT_APP_RUNTIME_AGENT_REVIEW: 'true',
    };
    window.localStorage.setItem('auth-token', 'synthetic');
    request = jest.spyOn(window, 'fetch');
  });

  afterEach(() => {
    window.pachDashConfig = config;
    window.localStorage.removeItem('auth-token');
    jest.restoreAllMocks();
    jest.useRealTimers();
  });

  it('redirects a disabled deep link before requesting a review', () => {
    window.pachDashConfig = {REACT_APP_RUNTIME_ISSUER_URI: ''};
    openReview();
    expect(screen.getByText('Repositories')).toBeInTheDocument();
    expect(request).not.toHaveBeenCalled();
  });

  it('loads a project deep link, groups descendants and links only the selected agent’s evidence', async () => {
    request.mockResolvedValueOnce(reply(snapshot));
    openReview();
    expect(await screen.findByText(root.result)).toBeInTheDocument();
    expect(request).toHaveBeenCalledWith(
      `/agent-manager/v1/reviews/${project}`,
      expect.objectContaining({
        method: 'GET',
        cache: 'no-store',
        credentials: 'omit',
        redirect: 'error',
        headers: expect.objectContaining({'authn-token': 'synthetic'}),
      }),
    );
    expect(screen.getByText('Target effect unknown')).toBeInTheDocument();
    expect(screen.queryByText(/review-notes/)).not.toBeInTheDocument();

    const tree = within(
      screen.getByRole('navigation', {name: 'Agent hierarchy'}),
    );
    expect(
      tree.getByRole('button', {name: /ticket cancelled/i}),
    ).toBeInTheDocument();
    fireEvent.click(tree.getByRole('button', {name: /capacity failed/i}));
    const details = within(screen.getByRole('region', {name: 'Agent details'}));
    expect(details.getByText('Delegated by Coordinator')).toBeInTheDocument();
    expect(details.getByText(child.task)).toBeInTheDocument();
    expect(details.getByText('No result recorded')).toBeInTheDocument();
    expect(details.getByRole('link', {name: /review-notes/})).toHaveAttribute(
      'href',
      `/project/${project}/jobs/${job.id}/pipeline/review-notes/logs`,
    );
    expect(details.getByRole('link', {name: /report.md/})).toHaveAttribute(
      'href',
      `/project/${project}/repos/${file.repo}/commit/${file.commit}/report.md/`,
    );
    expect(details.getByText(file.digest)).toBeInTheDocument();

    fireEvent.change(screen.getByRole('searchbox'), {target: {value: 'SPAWN'}});
    expect(screen.queryByText('Insufficient capacity')).not.toBeInTheDocument();
    expect(screen.getByText('Delegated review')).toBeInTheDocument();
    fireEvent.change(screen.getByRole('searchbox'), {
      target: {value: 'unmatched'},
    });
    expect(screen.getByText('No matching events')).toBeInTheDocument();
  });

  it('shows public reasons only for the selected actor, independent of timeline search', async () => {
    const delegated = 'Ask Capacity to check the available budget.';
    const checked = 'The requested replicas exceed the recorded quota.';
    const stop = 'Manager stopped work on Capacity.';
    request.mockResolvedValueOnce(
      page({
        ...snapshot,
        version: 4,
        events: [
          {...snapshot.events[0], summary: 'Capacity', detail: delegated},
          {...snapshot.events[1], kind: 'complete', detail: checked},
          {...extra, agent_id: 'a3', kind: 'decision', detail: stop},
          {
            ...extra,
            seq: 4,
            agent_id: 'a3',
            tool: 'inspect_agent',
            detail: '   ',
          },
        ],
      }),
    );
    openReview();
    const reasons = within(
      await screen.findByRole('region', {name: 'Stated reasons'}),
    );
    expect(reasons.getByText('#1 · spawn_agent')).toBeVisible();
    expect(reasons.getByText('Delegation')).toBeVisible();
    expect(reasons.getByText(delegated)).toBeVisible();
    expect(reasons.queryByText(checked)).not.toBeInTheDocument();

    fireEvent.change(screen.getByRole('searchbox'), {
      target: {value: 'unmatched'},
    });
    fireEvent.click(screen.getByRole('button', {name: /capacity failed/i}));
    expect(reasons.getByText('#2 · complete')).toBeVisible();
    expect(reasons.getByText(checked)).toBeVisible();
    expect(reasons.queryByText(delegated)).not.toBeInTheDocument();
    expect(
      reasons.queryByText('Insufficient capacity'),
    ).not.toBeInTheDocument();
    expect(screen.getByText('No matching events')).toBeVisible();

    fireEvent.click(screen.getByRole('button', {name: /ticket cancelled/i}));
    expect(reasons.getByText('No stated reasons recorded')).toBeVisible();
    expect(reasons.queryByText(stop)).not.toBeInTheDocument();
    expect(reasons.queryByText(checked)).not.toBeInTheDocument();
  });

  it('updates the selected actor’s reasons from a suffix and clears them on denial', async () => {
    const first = 'Inspect the recorded quota.';
    const latest = 'Confirm the two-replica shortfall.';
    request
      .mockResolvedValueOnce(
        page({
          ...snapshot,
          events: [
            snapshot.events[0],
            {...snapshot.events[1], tool: 'pfs_get', detail: first},
          ],
        }),
      )
      .mockResolvedValueOnce(
        page(
          {
            ...suffix,
            events: [
              {...extra, agent_id: child.id, tool: 'complete', detail: latest},
            ],
          },
          2,
        ),
      )
      .mockResolvedValueOnce(reply(null, 403));
    openReview();
    fireEvent.click(
      await screen.findByRole('button', {name: /capacity failed/i}),
    );
    const reasons = within(
      screen.getByRole('region', {name: 'Stated reasons'}),
    );
    expect(reasons.getByText(first)).toBeVisible();
    await refresh();
    expect(reasons.getByText('#3 · complete')).toBeVisible();
    expect(reasons.getByText(latest)).toBeVisible();
    expect(reasons.getByText(first)).not.toBeVisible();
    fireEvent.click(reasons.getByText('Earlier reasons (1)'));
    expect(reasons.getByText('#2 · pfs_get')).toBeVisible();
    expect(reasons.getByText(first)).toBeVisible();
    expect(reasons.queryByText(child.task)).not.toBeInTheDocument();
    await refresh();
    expect(
      screen.queryByRole('region', {name: 'Stated reasons'}),
    ).not.toBeInTheDocument();
    expect(screen.queryByText(first)).not.toBeInTheDocument();
    expect(screen.queryByText(latest)).not.toBeInTheDocument();
  });

  it('resumes polls, retains earlier events and replaces all metadata', async () => {
    jest.useFakeTimers();
    const persist = jest.spyOn(Storage.prototype, 'setItem');
    request
      .mockResolvedValueOnce(page(snapshot))
      .mockResolvedValueOnce(page(suffix, 2))
      .mockResolvedValueOnce(
        page(
          {
            ...suffix,
            events: [],
            agents: [{...root, result: 'Updated'}, child],
          },
          3,
        ),
      );
    openReview();
    expect(await screen.findByText(root.result)).toBeInTheDocument();
    expect(request.mock.calls[0][1]?.headers).not.toHaveProperty(cursorHeader);
    await act(async () => {
      jest.advanceTimersByTime(15000);
    });
    expect(request.mock.calls[1][1]?.headers).toMatchObject({
      [cursorHeader]: cursor(2),
    });
    expect(screen.getByText('Version 3')).toBeInTheDocument();
    await refresh();
    expect(request.mock.calls[2][1]?.headers).toMatchObject({
      [cursorHeader]: cursor(3),
    });
    expect(screen.getByText('Updated')).toBeInTheDocument();
    expect(screen.getByText('Insufficient capacity')).toBeInTheDocument();
    expect(screen.getByText(extra.summary)).toBeInTheDocument();
    expect(screen.queryByText('Ticket')).not.toBeInTheDocument();
    expect(persist).not.toHaveBeenCalled();
  });

  it('replaces stale prefixes and switched runs, then forgets cursors on legacy replies', async () => {
    const reset = {...snapshot, run_id: 'next', version: 0, events: []};
    request
      .mockResolvedValueOnce(page(snapshot))
      .mockResolvedValueOnce(
        page({
          ...snapshot,
          events: [
            snapshot.events[0],
            {...snapshot.events[1], summary: 'Corrected'},
          ],
        }),
      )
      .mockResolvedValueOnce(page(reset))
      .mockResolvedValueOnce(reply(snapshot))
      .mockResolvedValueOnce(reply(snapshot));
    openReview();
    expect(await screen.findByText(root.result)).toBeInTheDocument();
    await refresh();
    expect(screen.getByText('Corrected')).toBeInTheDocument();
    expect(screen.queryByText('Insufficient capacity')).not.toBeInTheDocument();
    await refresh();
    expect(screen.getByText('next')).toBeInTheDocument();
    expect(screen.queryByText('Corrected')).not.toBeInTheDocument();
    await refresh();
    expect(request.mock.calls[3][1]?.headers).toMatchObject({
      [cursorHeader]: cursor(0),
    });
    await refresh();
    expect(request.mock.calls[4][1]?.headers).not.toHaveProperty(cursorHeader);
  });

  it.each([
    page({...suffix, run_id: 'foreign'}, 2),
    page({...suffix, project: 'foreign'}, 2),
    page({...suffix, events: [{...extra, seq: 4}]}, 2),
    page({...suffix, events: []}, 2),
    page(suffix, 1),
    page({...snapshot, version: 1, events: [snapshot.events[0]]}),
    page({...suffix, agents: [root], jobs: [], artifacts: []}, 2),
  ])(
    'drops the prefix and cursor on an invalid continuation %#',
    async (invalid) => {
      request
        .mockResolvedValueOnce(page(snapshot))
        .mockResolvedValueOnce(invalid)
        .mockResolvedValueOnce(page(snapshot));
      openReview();
      expect(await screen.findByText(root.result)).toBeInTheDocument();
      await refresh();
      expect(screen.getByRole('alert')).toHaveTextContent('Access denied');
      expect(screen.queryByText(root.result)).not.toBeInTheDocument();
      await refresh();
      expect(request.mock.calls[2][1]?.headers).not.toHaveProperty(
        cursorHeader,
      );
    },
  );

  it.each([
    [cursor(2), null],
    [null, '0'],
    [cursor(1), '0'],
    [cursor(2), '00'],
    [cursor(2), '1'],
    [cursor(2).replace('v1.2', 'v1.02'), '0'],
    [cursor(2).toUpperCase(), '0'],
    [cursor(2) + 'a', '0'],
    [cursor(211), '0'],
  ])('rejects invalid resume headers %#', async (next, after) => {
    const headers = new Headers();
    if (next !== null) headers.set(cursorHeader, next);
    if (after !== null) headers.set(afterHeader, after);
    request.mockResolvedValueOnce(
      new Response(JSON.stringify(snapshot), {headers}),
    );
    openReview();
    expect(await screen.findByRole('alert')).toHaveTextContent('Access denied');
  });

  it('blocks repeated rollbacks after discarding a cursor and recovers at the last version', async () => {
    const older = {...snapshot, version: 1, events: [snapshot.events[0]]};
    request
      .mockResolvedValueOnce(page(snapshot))
      .mockResolvedValueOnce(page(older))
      .mockResolvedValueOnce(page(older))
      .mockResolvedValueOnce(page(snapshot));
    openReview();
    expect(await screen.findByText(root.result)).toBeInTheDocument();
    await refresh();
    expect(screen.getByRole('alert')).toHaveTextContent('Access denied');
    await refresh();
    expect(request.mock.calls[2][1]?.headers).not.toHaveProperty(cursorHeader);
    expect(screen.getByRole('alert')).toHaveTextContent('Access denied');
    expect(screen.queryByText(root.result)).not.toBeInTheDocument();
    await refresh();
    expect(screen.getByText('Version 2')).toBeInTheDocument();
  });

  it.each([403, 503])(
    'retains only the version check after HTTP %i and resets it for another account',
    async (status) => {
      const older = {...snapshot, version: 1, events: [snapshot.events[0]]};
      request
        .mockResolvedValueOnce(page(snapshot))
        .mockResolvedValueOnce(reply(null, status))
        .mockResolvedValueOnce(reply(older))
        .mockResolvedValueOnce(page(older));
      openReview();
      expect(await screen.findByText(root.result)).toBeInTheDocument();
      await refresh();
      expect(screen.queryByText(root.result)).not.toBeInTheDocument();
      await refresh();
      expect(request.mock.calls[2][1]?.headers).not.toHaveProperty(
        cursorHeader,
      );
      expect(screen.getByRole('alert')).toHaveTextContent('Access denied');
      window.localStorage.setItem('auth-token', 'replacement');
      await refresh();
      expect(request.mock.calls[3][1]?.headers).not.toHaveProperty(
        cursorHeader,
      );
      expect(screen.getByText('Version 1')).toBeInTheDocument();
    },
  );

  it('keeps the original deadline when refresh is clicked during a hung request', async () => {
    jest.useFakeTimers();
    request
      .mockResolvedValueOnce(page(snapshot))
      .mockImplementation(() => new Promise<Response>(() => undefined));
    openReview();
    expect(await screen.findByText(root.result)).toBeInTheDocument();
    await refresh();
    act(() => {
      jest.advanceTimersByTime(10000);
    });
    await refresh();
    act(() => {
      jest.advanceTimersByTime(5000);
    });
    expect(screen.queryByText(root.result)).not.toBeInTheDocument();
    expect(screen.getByRole('alert')).toHaveTextContent('Unable to load');
    expect(request).toHaveBeenCalledTimes(2);
    expect(request.mock.calls[1][1]?.signal?.aborted).toBe(true);
  });

  it('starts a fresh request when this tab changes accounts without a storage event', async () => {
    request
      .mockResolvedValueOnce(page(snapshot))
      .mockResolvedValueOnce(page(suffix, 2));
    openReview();
    expect(await screen.findByText(root.result)).toBeInTheDocument();
    window.localStorage.setItem('auth-token', 'replacement');
    await refresh();
    expect(request.mock.calls[1][1]?.headers).not.toHaveProperty(cursorHeader);
    expect(screen.getByRole('alert')).toHaveTextContent('Access denied');
    expect(screen.queryByText(root.result)).not.toBeInTheDocument();
  });

  it('discards a late continuation after the page is hidden and restored', async () => {
    let resolve!: (response: Response) => void;
    request
      .mockResolvedValueOnce(page(snapshot))
      .mockImplementationOnce(
        () =>
          new Promise<Response>((done) => {
            resolve = done;
          }),
      )
      .mockResolvedValueOnce(page({...snapshot, run_id: 'restored'}));
    openReview();
    expect(await screen.findByText(root.result)).toBeInTheDocument();
    await refresh();
    fireEvent(window, new Event('pagehide'));
    expect(screen.queryByText(root.result)).not.toBeInTheDocument();
    fireEvent(window, new Event('pageshow'));
    expect(await screen.findByText('restored')).toBeInTheDocument();
    expect(request.mock.calls[2][1]?.headers).not.toHaveProperty(cursorHeader);
    await act(async () => {
      resolve(page(suffix, 2));
    });
    expect(screen.getByText('restored')).toBeInTheDocument();
    expect(screen.queryByText(extra.summary)).not.toBeInTheDocument();
  });

  it('discards an in-flight update when the current session changes', async () => {
    let resolve!: (response: Response) => void;
    request.mockResolvedValueOnce(page(snapshot)).mockImplementationOnce(
      () =>
        new Promise<Response>((done) => {
          resolve = done;
        }),
    );
    openReview();
    expect(await screen.findByText(root.result)).toBeInTheDocument();
    await refresh();
    window.localStorage.setItem('auth-token', 'replacement');
    await act(async () => {
      resolve(page(suffix, 2));
    });
    expect(screen.getByRole('alert')).toHaveTextContent('Access denied');
    expect(screen.queryByText(root.result)).not.toBeInTheDocument();
  });

  it('drops the entire snapshot and search on revocation at the next poll', async () => {
    jest.useFakeTimers();
    request
      .mockResolvedValueOnce(page(snapshot))
      .mockResolvedValueOnce(reply('private error', 403))
      .mockResolvedValueOnce(page(snapshot));
    openReview();
    expect(await screen.findByText(root.result)).toBeInTheDocument();
    fireEvent.change(screen.getByRole('searchbox'), {
      target: {value: 'private query'},
    });
    await act(async () => {
      jest.advanceTimersByTime(15000);
    });
    expect(screen.getByRole('alert')).toHaveTextContent('Access denied');
    expect(screen.queryByText(root.result)).not.toBeInTheDocument();
    expect(screen.queryByText('private error')).not.toBeInTheDocument();
    expect(screen.queryByRole('searchbox')).not.toBeInTheDocument();
    await refresh();
    expect(request.mock.calls[2][1]?.headers).not.toHaveProperty(cursorHeader);
  });

  it('aborts an in-flight refresh and ignores its late result on project change', async () => {
    let resolve!: (response: Response) => void;
    request
      .mockResolvedValueOnce(page(snapshot))
      .mockImplementationOnce(
        () =>
          new Promise<Response>((done) => {
            resolve = done;
          }),
      )
      .mockResolvedValueOnce(reply(null, 404));
    openReview();
    expect(await screen.findByText(root.result)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', {name: 'Refresh'}));
    fireEvent.click(screen.getByText('Switch project'));
    expect(request.mock.calls[1][1]?.signal?.aborted).toBe(true);
    expect(request.mock.calls[2][1]?.headers).not.toHaveProperty(cursorHeader);
    expect(screen.queryByText(root.result)).not.toBeInTheDocument();
    await act(async () => {
      resolve(reply(snapshot));
    });
    expect(screen.getByRole('alert')).toHaveTextContent(
      'No review is available',
    );
    expect(screen.queryByText(root.result)).not.toBeInTheDocument();
  });

  it('stops background work and rechecks credentials when the page becomes visible', async () => {
    const hidden = jest.spyOn(document, 'hidden', 'get').mockReturnValue(false);
    request.mockResolvedValueOnce(reply(snapshot));
    openReview();
    expect(await screen.findByText(root.result)).toBeInTheDocument();
    hidden.mockReturnValue(true);
    fireEvent(document, new Event('visibilitychange'));
    expect(screen.queryByText(root.result)).not.toBeInTheDocument();
    window.localStorage.removeItem('auth-token');
    hidden.mockReturnValue(false);
    fireEvent(document, new Event('visibilitychange'));
    expect(await screen.findByRole('alert')).toHaveTextContent('Access denied');
    expect(request).toHaveBeenCalledTimes(1);
  });

  it('clears data immediately when the active account changes in another tab', async () => {
    request
      .mockResolvedValueOnce(reply(snapshot))
      .mockResolvedValueOnce(reply(null, 403));
    openReview();
    expect(await screen.findByText(root.result)).toBeInTheDocument();
    window.localStorage.setItem('auth-token', 'replacement');
    fireEvent(window, new StorageEvent('storage', {key: 'auth-token'}));
    expect(screen.queryByText(root.result)).not.toBeInTheDocument();
    expect(await screen.findByRole('alert')).toHaveTextContent('Access denied');
    expect(request.mock.calls[1][1]?.headers).toMatchObject({
      'authn-token': 'replacement',
    });
  });

  it('aborts a hung poll, clears the prior review and retries', async () => {
    jest.useFakeTimers();
    request
      .mockResolvedValueOnce(page(snapshot))
      .mockImplementationOnce(() => new Promise<Response>(() => undefined))
      .mockResolvedValueOnce(reply(snapshot));
    openReview();
    expect(await screen.findByText(root.result)).toBeInTheDocument();
    await act(async () => {
      jest.advanceTimersByTime(30000);
    });
    expect(request.mock.calls[1][1]?.signal?.aborted).toBe(true);
    expect(screen.getByRole('alert')).toHaveTextContent('Unable to load');
    expect(screen.queryByText(root.result)).not.toBeInTheDocument();
    await act(async () => {
      jest.advanceTimersByTime(15000);
    });
    expect(await screen.findByText(root.result)).toBeInTheDocument();
    expect(request.mock.calls[2][1]?.headers).not.toHaveProperty(cursorHeader);
  });

  it('handles an empty run and a failed refresh', async () => {
    request
      .mockResolvedValueOnce(
        reply({
          ...snapshot,
          agents: [],
          events: [],
          version: 0,
          jobs: [],
          artifacts: [],
        }),
      )
      .mockResolvedValueOnce(reply(null, 503));
    openReview();
    expect(await screen.findByText(/no agents/i)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', {name: 'Refresh'}));
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Unable to load',
    );
  });

  it.each([
    {project: 'other'},
    {jobs: [{...job, project: 'other'}]},
    {artifacts: [{...file, project: 'other'}]},
    {artifacts: [{...file, commit: 'latest'}]},
    {agents: [{...root, parent_id: 'a1'}]},
    {version: 0},
  ])(
    'rejects inconsistent references and unpinned links %#',
    async (change) => {
      request.mockResolvedValueOnce(reply({...snapshot, ...change}));
      openReview();
      expect(await screen.findByRole('alert')).toHaveTextContent(
        'Access denied',
      );
      expect(screen.queryByText(root.result)).not.toBeInTheDocument();
    },
  );
});
