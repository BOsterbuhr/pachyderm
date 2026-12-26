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

  it('drops the entire snapshot and search on revocation at the next poll', async () => {
    jest.useFakeTimers();
    request
      .mockResolvedValueOnce(reply(snapshot))
      .mockResolvedValueOnce(reply('private error', 403));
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
  });

  it('aborts an in-flight refresh and ignores its late result on project change', async () => {
    let resolve!: (response: Response) => void;
    request
      .mockResolvedValueOnce(reply(snapshot))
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
      .mockResolvedValueOnce(reply(snapshot))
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
