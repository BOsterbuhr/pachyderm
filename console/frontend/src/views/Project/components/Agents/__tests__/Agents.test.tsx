import {act, fireEvent, render, screen} from '@testing-library/react';
import React from 'react';
import {MemoryRouter} from 'react-router-dom';

import {Agent, Run, StudioState} from '@dash-frontend/api/agentStudio';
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
const agent: Agent = {
  id: '1'.repeat(32),
  name: 'Release reviewer',
  description: '',
  revision: 1,
  model: 'local',
  instructions: 'Review the release notes.',
  objective: 'Summarize risks.',
  tools: ['delegate', 'read', 'publish'],
  repo: 'agent-inputs',
  path: '/brief.txt',
  sandbox: 'isolated',
  max_tokens: 512,
  timeout_s: 300,
  approval: true,
  interval_min: 60,
  next_at: 10000,
};
const run: Run = {
  id: 'a'.repeat(32),
  agent_id: agent.id,
  revision: 1,
  definition: agent,
  status: 'running',
  created_at: 200,
  elapsed_s: 3,
  trigger: 'manual',
  output: '',
  input_tokens: 100,
  output_tokens: 20,
  cost_usd: 0,
  error: '',
  events: [
    {
      seq: 1,
      at: 201,
      actor: 'specialist',
      kind: 'output',
      message: 'Checking the text',
      data: {},
    },
  ],
};
const state: StudioState = {
  project: 'pam-agents',
  agents: [agent],
  runs: [run],
  repos: ['agent-inputs', 'agent-reports'],
  models: [
    {id: 'local', name: 'Local', available: true, detail: 'Local generation'},
    {id: 'astra', name: 'Astra', available: false, detail: 'No credits'},
  ],
};
const reply = (value: unknown, status = 200) =>
  new Response(JSON.stringify(value), {status});
const open = (search = '', project = state.project) =>
  render(
    <MemoryRouter initialEntries={['/project/' + project + '/agents' + search]}>
      <Project />
    </MemoryRouter>,
  );
const base = '/agent-studio/v1';
const detail = base + '/runs/' + run.id;

describe('agent management', () => {
  const config = window.pachDashConfig;
  let request: jest.SpyInstance<
    ReturnType<typeof fetch>,
    Parameters<typeof fetch>
  >;
  beforeEach(() => {
    window.pachDashConfig = {
      REACT_APP_RUNTIME_ISSUER_URI: '',
      REACT_APP_RUNTIME_AGENTS: 'true',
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
  it.each([
    ['pam-agents', 'false'],
    ['other', 'true'],
  ])('gates the direct route for %s with flag %s', (project, flag) => {
    window.pachDashConfig = {
      REACT_APP_RUNTIME_ISSUER_URI: '',
      REACT_APP_RUNTIME_AGENTS: flag,
    };
    open('', project);
    expect(screen.getByText('Repositories')).toBeInTheDocument();
    expect(request).not.toHaveBeenCalled();
  });
  it.each([
    [true, 'local'],
    [false, 'demo'],
  ] as const)(
    'requires explicit Astra selection when local availability is %s',
    async (available, expected) => {
      request.mockResolvedValueOnce(
        reply({
          ...state,
          models: [
            {...state.models[1], available: true},
            {...state.models[0], available},
            {id: 'demo', name: 'Demo', available: true, detail: 'Scripted'},
          ],
        }),
      );
      open('?new=1');
      const model = await screen.findByRole('combobox', {name: 'Model'});
      expect(model).toHaveValue(expected);
      fireEvent.change(model, {target: {value: 'astra'}});
      expect(model).toHaveValue('astra');
    },
  );
  it('shows a suspended schedule in the agent list, details and editor', async () => {
    request.mockResolvedValueOnce(
      reply({...state, agents: [{...agent, next_at: null}]}),
    );
    open('?agent=' + agent.id);
    expect(await screen.findAllByText(/Schedule suspended/)).toHaveLength(2);
    expect(screen.queryByText(/Every 60/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', {name: 'Edit'}));
    expect(
      screen.getByText(/Saving with scheduling enabled restarts/),
    ).toBeInTheDocument();
  });
  it('creates a scheduled agent with selected tools and opens its first run', async () => {
    const create = base + '/agents';
    const start = create + '/' + agent.id + '/run';
    request
      .mockResolvedValueOnce(reply({...state, agents: [], runs: []}))
      .mockImplementation(async (url) => {
        if (url === create) return reply(agent);
        if (url === start || url === detail) return reply(run);
        return reply(state);
      });
    open();
    fireEvent.click(await screen.findByText('Create agent'));
    expect(screen.getByText('Save & run')).toBeDisabled();
    expect(screen.getByRole('option', {name: /Astra/})).toBeDisabled();
    fireEvent.change(screen.getByLabelText('Agent name'), {
      target: {value: agent.name},
    });
    fireEvent.change(screen.getByLabelText('Objective'), {
      target: {value: agent.objective},
    });
    for (const label of [
      /Delegate to a specialist/,
      /Read a PFS file/,
      /Publish to PFS/,
      /Require approval/,
      /Run on a schedule/,
    ]) {
      fireEvent.click(screen.getByLabelText(label));
    }
    fireEvent.click(screen.getByText('Save & run'));
    expect(await screen.findByText('Checking the text')).toBeInTheDocument();
    const sent = (url: string) =>
      JSON.parse(
        request.mock.calls.find(([path]) => path === url)?.[1]?.body as string,
      );
    const key = expect.stringMatching(/^[a-f0-9]{32}$/);
    expect(sent(create)).toEqual({
      key,
      definition: expect.objectContaining({
        model: 'local',
        name: agent.name,
        objective: agent.objective,
        approval: true,
        tools: agent.tools,
        repo: agent.repo,
        path: agent.path,
        interval_min: 60,
        max_tokens: 512,
        timeout_s: 300,
      }),
    });
    expect(sent(start)).toEqual({revision: 1, key});
    expect(request).toHaveBeenCalledWith(
      detail,
      expect.objectContaining({
        method: 'GET',
        cache: 'no-store',
        credentials: 'omit',
        redirect: 'error',
        headers: {
          'authn-token': 'synthetic',
          'Content-Type': 'application/json',
        },
      }),
    );
  });
  it('polls the selected run and clears results on access denial', async () => {
    jest.useFakeTimers();
    request
      .mockResolvedValueOnce(reply(state))
      .mockResolvedValueOnce(reply(run))
      .mockResolvedValueOnce(reply({...run, output: 'New text'}))
      .mockResolvedValueOnce(reply(null, 403));
    open('?run=' + run.id);
    expect(await screen.findByText('Checking the text')).toBeInTheDocument();
    await act(async () => {
      jest.advanceTimersByTime(1000);
    });
    expect(await screen.findByText('New text')).toBeInTheDocument();
    await act(async () => {
      jest.advanceTimersByTime(1000);
    });
    expect(await screen.findByRole('alert')).toHaveTextContent('Sign in');
    expect(screen.queryByText('New text')).not.toBeInTheDocument();
  });
  it('sends the original revision on edit and drops PFS access under restricted mode', async () => {
    request
      .mockResolvedValueOnce(reply(state))
      .mockResolvedValueOnce(
        reply({...state, agents: [{...agent, revision: 2}]}),
      )
      .mockResolvedValueOnce(reply({error: 'Revision conflict'}, 409));
    open('?edit=' + agent.id);
    fireEvent.change(await screen.findByLabelText('Sandbox'), {
      target: {value: 'restricted'},
    });
    expect(screen.queryByLabelText('File path')).not.toBeInTheDocument();
    await act(async () => {
      fireEvent.click(screen.getByRole('button', {name: 'Refresh'}));
    });
    fireEvent.click(screen.getByText('Save changes'));
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Revision conflict',
    );
    expect(JSON.parse(request.mock.calls[2][1]?.body as string)).toMatchObject({
      id: agent.id,
      revision: 1,
      definition: {
        sandbox: 'restricted',
        repo: '',
        path: '',
        tools: ['delegate'],
      },
    });
  });
  it('reuses the approval key on an interrupted reply and locks publication', async () => {
    const draft = {...run, status: 'waiting_approval', output: 'Draft result'};
    const published = {...draft, status: 'publishing'};
    request
      .mockResolvedValueOnce(reply(state))
      .mockResolvedValueOnce(reply(draft))
      .mockRejectedValueOnce(new Error('Interrupted'))
      .mockResolvedValueOnce(reply(published))
      .mockResolvedValueOnce(reply(state))
      .mockResolvedValueOnce(reply(published));
    open('?run=' + run.id);
    fireEvent.click(await screen.findByText('Approve'));
    expect(await screen.findByRole('alert')).toHaveTextContent(/interrupted/);
    fireEvent.click(screen.getByText('Approve'));
    expect(
      await screen.findByText(/Publication has started/),
    ).toBeInTheDocument();
    expect(screen.queryByText('Cancel run')).not.toBeInTheDocument();
    const sent = request.mock.calls.filter(
      ([url]) => url === detail + '/approve',
    );
    expect(sent).toHaveLength(2);
    expect(sent[0][1]?.method).toBe('POST');
    expect(sent[0][1]?.body).toEqual(sent[1][1]?.body);
  });
  it.each([
    ['running', 'Pause', 'pause'],
    ['paused', 'Resume', 'resume'],
    ['waiting_approval', 'Reject', 'reject'],
    ['queued', 'Cancel run', 'cancel'],
    ['failed', 'Run again', 'rerun'],
  ])('supports the %s run action %s', async (status, label, action) => {
    request
      .mockResolvedValueOnce(reply(state))
      .mockResolvedValueOnce(reply({...run, status}))
      .mockResolvedValueOnce(reply(run))
      .mockResolvedValueOnce(reply(state))
      .mockResolvedValueOnce(reply(run));
    open('?run=' + run.id);
    fireEvent.click(await screen.findByText(label));
    expect(await screen.findByText('Pause')).toBeInTheDocument();
    expect(request).toHaveBeenCalledWith(
      detail + '/' + action,
      expect.objectContaining({method: 'POST'}),
    );
  });
  it('includes pinned file and job links and compares saved outputs', async () => {
    const other = {
      ...run,
      id: 'b'.repeat(32),
      status: 'completed',
      output: 'Other result',
    };
    const completed = {
      ...run,
      status: 'completed',
      output: 'Current result',
      events: [
        {
          seq: 1,
          at: 202,
          actor: 'root',
          kind: 'pfs',
          message: 'Published',
          data: {repo: 'agent-reports', path: '/report.md', commit: run.id},
        },
        {
          seq: 2,
          at: 203,
          actor: 'root',
          kind: 'pps',
          message: 'Job',
          data: {pipeline: 'agent-review', job: run.id},
        },
      ],
    };
    request.mockImplementation(async (url) => {
      if (url === base + '/state')
        return reply({...state, runs: [completed, other]});
      return reply(url === detail ? completed : other);
    });
    open('?run=' + run.id);
    expect(
      await screen.findByRole('link', {name: /agent-reports/}),
    ).toHaveAttribute('href', expect.stringContaining(run.id));
    expect(screen.getByRole('link', {name: /agent-review/})).toHaveAttribute(
      'href',
      expect.stringContaining(run.id),
    );
    fireEvent.change(screen.getByLabelText('Compare with'), {
      target: {value: other.id},
    });
    expect(await screen.findByText('Other result')).toBeInTheDocument();
    expect(screen.getByText('Current result')).toBeInTheDocument();
  });
});
