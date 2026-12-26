import {act, fireEvent, render, screen, within} from '@testing-library/react';
import React from 'react';
import {MemoryRouter} from 'react-router-dom';

import {Conversation, ConversationNode} from '@dash-frontend/api/agentStudio';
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

const id = 'a'.repeat(32);
const turn = 'b'.repeat(32);
const native = {
  project: 'pam-chat',
  repo: 'in-' + id.slice(0, 16),
  pipeline: 'run-' + id.slice(0, 16),
  job: 'c'.repeat(32),
  commit: 'd'.repeat(32),
  path: '/turn.json',
};
const summary = {
  id,
  title: 'Cube numbers',
  updated_at: 105,
  model: 'local',
  status: 'completed' as const,
};
const newer = {...summary, id: 'e'.repeat(32), title: 'Triangles'};
const list = {conversations: [newer, summary]};
const node = (
  name: string,
  label: string,
  text: string,
  ...parents: string[]
): ConversationNode => ({
  id: turn + ':' + name,
  label,
  text,
  parents: parents.map((p) => turn + ':' + p),
  task: 'Perform step ' + name,
  status: 'completed',
  input_tokens: 10,
  output_tokens: 8,
  started_at: 101,
  finished_at: 102,
});
const nodes = [
  node('input', 'Request', 'Cube three'),
  node('coder', 'Coder', 'print(3**3)', 'input'),
  node('sandbox', 'Sandbox', '27', 'coder'),
  node('answer', 'Assistant', 'Three cubed is 27.', 'sandbox'),
  {...node('pipeline', 'PPS', 'Verified job', 'answer'), native},
];
const agentResource = (role: string) => {
  const pipeline = role + '-' + id.slice(0, 8) + '-0123456789';
  return {
    project: 'pam-chat',
    repo: pipeline,
    pipeline,
    path: '/agent.json',
    job: native.job,
    commit: native.job,
    verified: true,
  };
};
const agents = [
  nodes[0],
  {
    ...node('plan', 'Coordinator', 'Choose', 'input'),
    native: agentResource('coordinator'),
  },
  {
    ...node('s1', 'Analyst', 'Compare', 'plan'),
    native: agentResource('analyst'),
  },
  {
    ...node('s2', 'Reviewer', 'Review', 'plan'),
    native: agentResource('reviewer'),
  },
  {
    ...nodes[1],
    parents: [turn + ':s1', turn + ':s2'],
    native: agentResource('python'),
  },
  {...nodes[2], native: agentResource('sandbox')},
  {...nodes[3], native: agentResource('assistant')},
  node('pipeline', 'Verify pipelines', 'Checked all steps', 'answer'),
];
const conversation = (items = nodes): Conversation => ({
  ...summary,
  turns: [
    {
      id: turn,
      prompt: 'Cube three',
      status: 'completed',
      mode: 'code',
      created_at: 100,
      finished_at: 105,
      error: '',
      nodes: items,
    },
  ],
});
const reply = (value: unknown, status = 200) =>
  new Response(JSON.stringify(value), {status});
const open = (search = '?conversation=' + id, project = 'pam-chat') =>
  render(
    <MemoryRouter
      initialEntries={['/project/' + project + '/conversations' + search]}
    >
      <Project />
    </MemoryRouter>,
  );
const base = '/agent-studio/v1/conversations';

describe('conversation DAG', () => {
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
    ['pam-chat', 'false'],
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

  it('follows the deep link, inspects code and opens pinned Pachyderm resources', async () => {
    request
      .mockResolvedValueOnce(reply(list))
      .mockResolvedValueOnce(reply(conversation()));
    open();
    expect(await screen.findByText('Verified job')).toBeInTheDocument();
    expect(request).toHaveBeenCalledWith(
      base + '/' + id,
      expect.objectContaining({
        cache: 'no-store',
        method: 'GET',
        headers: expect.objectContaining({'authn-token': 'synthetic'}),
      }),
    );
    const link = (name: RegExp) => screen.getByRole('link', {name});
    expect(link(/Project DAG/)).toHaveAttribute('href', '/lineage/pam-chat');
    expect(link(/run-/)).toHaveAttribute(
      'href',
      '/lineage/pam-chat/pipelines/' + native.pipeline,
    );
    expect(link(/Job cccccccc · Subjobs/)).toHaveAttribute(
      'href',
      '/project/pam-chat/jobs/subjobs?selectedJobs=' +
        native.job +
        '&pipelineStep=' +
        native.pipeline,
    );
    expect(link(/turn.json/)).toHaveAttribute(
      'href',
      '/project/pam-chat/repos/' +
        native.repo +
        '/commit/' +
        native.commit +
        '/turn.json/',
    );
    expect(
      screen.queryByRole('link', {name: /output.txt/}),
    ).not.toBeInTheDocument();
    const inspect = (name: RegExp) =>
      fireEvent.click(screen.getByRole('button', {name}));
    inspect(/Coder/);
    expect(screen.getByText('print(3**3)')).toBeInTheDocument();
    expect(screen.getByText('Perform step coder')).toBeInTheDocument();
    expect(screen.getByText('10 tokens in')).toBeInTheDocument();
    expect(screen.getByText('1.0 s')).toBeInTheDocument();
    inspect(/Sandbox/);
    expect(screen.getByText('Sandbox output')).toBeInTheDocument();
    expect(screen.getByText('27')).toBeInTheDocument();
    inspect(/Follow latest/);
    expect(screen.getByText('Verified job')).toBeInTheDocument();
  });

  it('matches each agent to its own pipeline, filtered subjob and output in a shared commit set', async () => {
    request
      .mockResolvedValueOnce(reply(list))
      .mockResolvedValueOnce(reply(conversation(agents)));
    open();
    const inspector = within(await screen.findByLabelText('Node details'));
    expect(inspector.getAllByText('Verified')).toHaveLength(6);
    for (const step of agents.slice(1, -1)) {
      const pipeline = step.native?.pipeline;
      const button = screen.getByRole('button', {name: new RegExp(step.label)});
      expect(button).toHaveAttribute('title', pipeline);
      fireEvent.click(button);
      expect(inspector.getAllByRole('link')).toHaveLength(4);
      expect(inspector.getByRole('link', {name: pipeline})).toHaveAttribute(
        'href',
        '/lineage/pam-chat/pipelines/' + pipeline,
      );
      expect(inspector.getByRole('link', {name: /Subjobs/})).toHaveAttribute(
        'href',
        '/project/pam-chat/jobs/subjobs?selectedJobs=' +
          native.job +
          '&pipelineStep=' +
          pipeline,
      );
      for (const file of ['output.txt', 'agent.json']) {
        expect(
          inspector.getByRole('link', {
            name: file + ' · ' + native.job.slice(0, 8),
          }),
        ).toHaveAttribute(
          'href',
          '/project/pam-chat/repos/' +
            pipeline +
            '/commit/' +
            native.job +
            '/' +
            file +
            '/',
        );
      }
    }
    fireEvent.click(screen.getByRole('button', {name: /Turn 1/}));
    expect(inspector.getAllByRole('link', {name: /Subjobs/})).toHaveLength(6);
  });

  it('retains the original aggregate on backfilled turns without confusing it with an agent pipeline', async () => {
    request
      .mockResolvedValueOnce(reply(list))
      .mockResolvedValueOnce(
        reply(conversation([...agents.slice(0, -1), nodes[4]])),
      );
    open();
    expect(
      await screen.findByRole('link', {name: native.pipeline}),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', {name: /Reviewer/}));
    expect(
      screen.queryByRole('link', {name: /run-|turn.json/}),
    ).not.toBeInTheDocument();
    expect(screen.getByRole('link', {name: /reviewer-/})).toBeInTheDocument();
  });

  it('updates the selected agent as its job starts and verification finishes', async () => {
    jest.useFakeTimers();
    const coder = agentResource('python');
    const pending = {
      ...coder,
      commit: undefined,
      job: undefined,
      verified: false,
    };
    for (const resource of [pending, {...coder, verified: false}, coder]) {
      request
        .mockResolvedValueOnce(reply(list))
        .mockResolvedValueOnce(
          reply(conversation([nodes[0], {...nodes[1], native: resource}])),
        );
    }
    open();
    expect(
      await screen.findByRole('link', {name: coder.pipeline}),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole('link', {name: /Subjobs/}),
    ).not.toBeInTheDocument();
    await act(async () => {
      jest.advanceTimersByTime(1000);
    });
    expect(
      await screen.findByRole('link', {name: /Subjobs/}),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole('link', {name: /agent.json|output.txt/}),
    ).not.toBeInTheDocument();
    await act(async () => {
      jest.advanceTimersByTime(1000);
    });
    expect(
      await screen.findByRole('link', {name: /agent.json/}),
    ).toBeInTheDocument();
    expect(screen.getByRole('link', {name: /output.txt/})).toBeInTheDocument();
    expect(screen.getByText('Verified')).toBeInTheDocument();
  });

  it.each([
    {project: 'other'},
    {path: '/turn.json'},
    {repo: 'in-' + id.slice(0, 16)},
    {job: 'bad'},
    {commit: 'f'.repeat(32)},
    {job: 'f'.repeat(32), commit: 'f'.repeat(32)},
    agentResource('editor'),
    agentResource('../analyst'),
    {
      pipeline: 'analyst-bbbbbbbb-0123456789',
      repo: 'analyst-bbbbbbbb-0123456789',
    },
    {
      pipeline: 'analyst-aaaaaaaa-bbbbbbbbbb',
      repo: 'analyst-aaaaaaaa-bbbbbbbbbb',
    },
  ])('withholds inconsistent or foreign resources %j', async (fields) => {
    const items = agents.map((step, i) =>
      i === 2
        ? {...step, native: {...agentResource('analyst'), ...fields}}
        : step,
    );
    request
      .mockResolvedValueOnce(reply(list))
      .mockResolvedValueOnce(reply(conversation(items)));
    open();
    expect(await screen.findByText('Checked all steps')).toBeInTheDocument();
    expect(screen.queryByLabelText('Native pipelines')).not.toBeInTheDocument();
  });

  it('renders fan-out, join and follow-up edges across turns', async () => {
    const value = conversation([
      nodes[0],
      node('s1', 'First', 'A', 'input'),
      node('s2', 'Second', 'B', 'input'),
      node('answer', 'Answer', 'Summary', 's1', 's2'),
      nodes[4],
    ]);
    const next = 'f'.repeat(32);
    value.turns.push({
      ...value.turns[0],
      id: next,
      prompt: 'Again',
      nodes: [{...nodes[0], id: next + ':input', parents: [turn + ':answer']}],
    });
    request
      .mockResolvedValueOnce(reply(list))
      .mockResolvedValueOnce(reply(value));
    open();
    const graph = await screen.findByRole('group', {name: 'Agent graph'});
    expect(within(graph).getAllByRole('button')).toHaveLength(6);
    expect(graph.querySelectorAll('svg path')).toHaveLength(6);
    expect(screen.getByRole('button', {name: /Turn 2/})).toHaveAttribute(
      'aria-pressed',
      'true',
    );
    expect(screen.getByText('Again')).toBeInTheDocument();
  });

  it('updates running output and clears list and details on denied access', async () => {
    jest.useFakeTimers();
    const running = conversation([
      nodes[0],
      {...nodes[1], status: 'running', text: 'print('},
    ]);
    request
      .mockResolvedValueOnce(reply(list))
      .mockResolvedValueOnce(reply(running))
      .mockResolvedValueOnce(reply(list))
      .mockResolvedValueOnce(reply(conversation()))
      .mockResolvedValueOnce(reply(list))
      .mockResolvedValueOnce(reply({}, 403));
    open();
    expect(await screen.findByText('print(')).toBeInTheDocument();
    const poll = async () =>
      act(async () => {
        jest.advanceTimersByTime(1000);
      });
    await poll();
    expect(await screen.findByText('Verified job')).toBeInTheDocument();
    await poll();
    expect(await screen.findByText(/Access unavailable/)).toBeInTheDocument();
    expect(screen.queryByText('Verified job')).not.toBeInTheDocument();
    expect(screen.queryByText('Triangles')).not.toBeInTheDocument();
    await poll();
    expect(request).toHaveBeenCalledTimes(6);
  });

  it('switches conversations in history and rejects mismatched native references', async () => {
    const other = {...conversation(), ...newer};
    request
      .mockResolvedValueOnce(reply(list))
      .mockResolvedValueOnce(reply(conversation()))
      .mockResolvedValueOnce(reply(list))
      .mockResolvedValueOnce(reply(other));
    open();
    fireEvent.click(await screen.findByRole('button', {name: /Triangles/}));
    expect(
      await screen.findByRole('heading', {name: 'Triangles'}),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole('link', {name: /Job|turn.json|run-/}),
    ).not.toBeInTheDocument();
  });

  it('rejects invalid links and does not send them to the server', async () => {
    open('?conversation=../other');
    expect(await screen.findByText(/Access unavailable/)).toBeInTheDocument();
    expect(request).not.toHaveBeenCalled();
  });

  it('withholds ill-formed graphs with a forward dependency', async () => {
    request
      .mockResolvedValueOnce(reply(list))
      .mockResolvedValueOnce(reply(conversation([nodes[1], nodes[0]])));
    open();
    expect(await screen.findByText(/Reconnecting/)).toBeInTheDocument();
    expect(screen.queryByText('Cube three')).not.toBeInTheDocument();
  });

  const harness = {online: true, model: 'local', conversations: [id]};
  const connected = {...list, harness};
  const message = () => screen.getByRole('textbox', {name: 'Message'});
  const submit = () =>
    fireEvent.click(screen.getByRole('button', {name: 'Send'}));
  const poll = async () =>
    act(async () => {
      jest.advanceTimersByTime(1000);
    });
  const enter = (text: string) =>
    fireEvent.change(message(), {target: {value: text}});

  it('starts a team chat, waiting for its mirror without opening a different thread', async () => {
    jest.useFakeTimers();
    let received = false;
    const before = {
      conversations: [newer],
      harness: {...harness, conversations: []},
    };
    request.mockImplementation(async (url) => {
      if (url === base) return reply(received ? connected : before);
      if (url === base + '/turns') return reply({id, turn_id: turn});
      if (url === base + '/' + id && received) return reply(conversation());
      throw new Error('Unexpected route');
    });
    open('?new');
    expect(
      await screen.findByRole('heading', {name: 'Start a conversation'}),
    ).toBeInTheDocument();
    expect(screen.getByRole('button', {name: 'Send'})).toBeDisabled();
    fireEvent.change(screen.getByRole('combobox', {name: 'Chat mode'}), {
      target: {value: 'team'},
    });
    enter('Cube three');
    fireEvent.keyDown(message(), {key: 'Enter', shiftKey: true});
    expect(request).toHaveBeenCalledTimes(1);
    fireEvent.keyDown(message(), {key: 'Enter'});
    expect(await screen.findByText(/Message accepted/)).toBeInTheDocument();
    const posts = request.mock.calls.filter(
      ([, options]) => options?.method === 'POST',
    );
    expect(posts).toHaveLength(1);
    expect(posts[0][0]).toBe(base + '/turns');
    expect(posts[0][1]).toMatchObject({
      headers: {'authn-token': 'synthetic', 'Content-Type': 'application/json'},
      credentials: 'omit',
    });
    expect(JSON.parse(String(posts[0][1]?.body))).toEqual({
      key: expect.stringMatching(/^[0-9a-f]{32}$/),
      mode: 'team',
      prompt: 'Cube three',
      conversation_id: null,
    });
    expect(
      request.mock.calls.every(
        ([url]) => url === base || url === base + '/turns',
      ),
    ).toBe(true);
    received = true;
    await poll();
    expect(await screen.findByText('Three cubed is 27.')).toBeInTheDocument();
    expect(message()).toHaveValue('');
    await act(async () => {
      fireEvent.click(screen.getByRole('button', {name: 'New chat'}));
    });
    expect(
      await screen.findByRole('heading', {name: 'Start a conversation'}),
    ).toBeInTheDocument();
    expect(screen.queryByText('Three cubed is 27.')).not.toBeInTheDocument();
  });

  it('waits for an accepted follow-up and stops only the active turn', async () => {
    jest.useFakeTimers();
    const next = 'f'.repeat(32);
    const detail = conversation();
    request.mockImplementation(async (url) => {
      if (url === base) return reply(connected);
      if (url === base + '/' + id) return reply(detail);
      return reply({id, turn_id: next});
    });
    open();
    await screen.findByRole('textbox', {name: 'Message'});
    enter('Add one');
    submit();
    await screen.findByText('Syncing…');
    enter('Other');
    expect(screen.getByRole('button', {name: 'Syncing…'})).toBeDisabled();
    const post = request.mock.calls.find(([url]) => url === base + '/turns');
    expect(JSON.parse(String(post?.[1]?.body))).toMatchObject({
      conversation_id: id,
      prompt: 'Add one',
      mode: 'auto',
    });
    detail.turns.push({
      ...detail.turns[0],
      id: next,
      prompt: 'Add one',
      status: 'running',
      nodes: [{...nodes[0], id: next + ':input', parents: [turn + ':answer']}],
    });
    await poll();
    fireEvent.click(await screen.findByRole('button', {name: 'Stop'}));
    expect(await screen.findByText('Stopping…')).toBeDisabled();
    expect(request).toHaveBeenCalledWith(
      base + '/stop',
      expect.objectContaining({
        method: 'POST',
        body: JSON.stringify({conversation_id: id, turn_id: next}),
      }),
    );
    expect(screen.getByText('Three cubed is 27.')).toBeInTheDocument();
    expect(screen.getByText('Add one')).toBeInTheDocument();
  });

  it('reuses an uncertain request ID and clears the page if a retry is denied', async () => {
    jest.useFakeTimers();
    request
      .mockResolvedValueOnce(reply(connected))
      .mockResolvedValueOnce(reply(conversation()))
      .mockResolvedValueOnce(reply({}, 503))
      .mockResolvedValueOnce(reply({}, 403));
    open();
    await screen.findByRole('textbox', {name: 'Message'});
    enter('Add one');
    submit();
    expect(
      await screen.findByText(/Delivery was unconfirmed/),
    ).toBeInTheDocument();
    submit();
    expect(await screen.findByText(/Access unavailable/)).toBeInTheDocument();
    expect(request.mock.calls[2][1]?.body).toEqual(
      request.mock.calls[3][1]?.body,
    );
    await poll();
    expect(request).toHaveBeenCalledTimes(4);
    expect(
      screen.queryByRole('textbox', {name: 'Message'}),
    ).not.toBeInTheDocument();
    expect(screen.queryByText('Three cubed is 27.')).not.toBeInTheDocument();
  });

  it('keeps archived conversations readable while the harness is disconnected', async () => {
    request
      .mockResolvedValueOnce(reply(list))
      .mockResolvedValueOnce(reply(conversation()));
    open();
    expect(await screen.findByText('pam chat')).toBeInTheDocument();
    expect(
      screen.queryByRole('textbox', {name: 'Message'}),
    ).not.toBeInTheDocument();
  });

  it('binds persistent pipeline links to this chat and disables replies to other histories', async () => {
    const ref = agentResource('assistant');
    const name = 'assistant-' + id.slice(0, 8) + '-' + id.slice(8, 20);
    const item = {
      ...node('answer', 'Assistant', '27', 'input'),
      native: {...ref, repo: name, pipeline: name},
    };
    request
      .mockResolvedValueOnce(
        reply({...list, harness: {...harness, conversations: []}}),
      )
      .mockResolvedValueOnce(reply(conversation([nodes[0], item])));
    open();
    expect(await screen.findByRole('link', {name})).toHaveAttribute(
      'href',
      '/lineage/pam-chat/pipelines/' + name,
    );
    expect(screen.getByText(/conversation is read-only/)).toBeInTheDocument();
    expect(
      screen.queryByRole('textbox', {name: 'Message'}),
    ).not.toBeInTheDocument();
  });
});
