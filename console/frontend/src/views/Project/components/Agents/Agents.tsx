import React, {useEffect, useRef, useState} from 'react';
import {useHistory, useLocation} from 'react-router-dom';

import {
  Agent,
  Definition,
  Run,
  StudioState,
  validId,
} from '@dash-frontend/api/agentStudio';
import {AddCircleSVG, RotateSVG, TerminalSVG} from '@pachyderm/components';

import styles from './Agents.module.css';
import Editor from './Editor';
import RunDetails, {dateTime, Status} from './RunDetails';
import useStudio, {isActive} from './useStudio';

type Open = (id: string) => void;
const RunList = ({
  runs,
  selected,
  open,
}: {
  runs: Run[];
  selected?: string;
  open: Open;
}) => (
  <div className={styles.list}>
    {runs.map((r) => (
      <button
        key={r.id}
        onClick={() => open(r.id)}
        aria-pressed={selected === r.id}
      >
        <span className={styles.spread}>
          <strong>{r.definition.name}</strong>
          <Status run={r} />
        </span>
        <small>
          {dateTime(r.created_at)} · {r.trigger} · {r.id.slice(0, 6)}
        </small>
      </button>
    ))}
  </div>
);

const AgentInfo = ({
  agent,
  state,
  busy,
  edit,
  remove,
  run,
  open,
}: {
  agent: Agent;
  state: StudioState;
  busy: boolean;
  edit: () => void;
  remove: () => void;
  run: Open;
  open: Open;
}) => {
  const [confirm, setConfirm] = useState(false);
  const [objective, setObjective] = useState(agent.objective);
  const model = state.models.find((m) => m.id === agent.model);
  const recent = state.runs.filter((r) => r.agent_id === agent.id).slice(0, 5);
  return (
    <article className={styles.panel}>
      <div className={styles.bar}>
        <div>
          <h2>{agent.name}</h2>
          <small>
            Revision {agent.revision} · {model?.name || agent.model}
          </small>
        </div>
        <div className={styles.actions}>
          <button disabled={busy} onClick={edit}>
            Edit
          </button>
          <button
            disabled={busy}
            className={styles.danger}
            onClick={() => setConfirm(true)}
          >
            Delete
          </button>
        </div>
      </div>
      {confirm && (
        <div className={styles.approval}>
          <div>
            <strong>Delete {agent.name}?</strong>
            <small>
              This stops future schedules. Run history stays available.
            </small>
          </div>
          <div className={styles.actions}>
            <button onClick={() => setConfirm(false)}>Keep agent</button>
            <button disabled={busy} onClick={remove} className={styles.danger}>
              Confirm deletion
            </button>
          </div>
        </div>
      )}
      <div className={styles.section}>
        {agent.description && <p>{agent.description}</p>}
        <details>
          <summary>System instructions and permissions</summary>
          <p>{agent.instructions}</p>
          <small>Sandbox · {agent.sandbox}</small>
          <small>
            Tools · {agent.tools.join(', ') || 'Disabled'}{' '}
            {agent.repo && ' · ' + agent.repo + agent.path}
          </small>
          <small>Approval · {agent.approval ? 'Required' : 'Off'}</small>
        </details>
        <dl className={styles.metrics}>
          <div>
            <dt>Token limit</dt>
            <dd>{agent.max_tokens}</dd>
          </div>
          <div>
            <dt>Timeout</dt>
            <dd>{agent.timeout_s}s</dd>
          </div>
          <div>
            <dt>Schedule</dt>
            <dd>
              {agent.interval_min
                ? 'Every ' + agent.interval_min + ' min'
                : 'Manual'}
            </dd>
          </div>
          {agent.next_at && (
            <div>
              <dt>Next run</dt>
              <dd>{dateTime(agent.next_at)}</dd>
            </div>
          )}
        </dl>
        <label>
          Objective
          <textarea
            value={objective}
            rows={4}
            maxLength={4000}
            onChange={(e) => setObjective(e.target.value)}
          />
        </label>
        <div className={styles.spread}>
          <small>
            {model?.available
              ? 'Edits here apply to this run only.'
              : 'The model is unavailable. Edit the agent to change models.'}
          </small>
          <button
            className={styles.primary}
            disabled={busy || !objective.trim() || !model?.available}
            onClick={() => run(objective)}
          >
            Run
          </button>
        </div>
      </div>
      <div className={styles.bar}>
        <h3>Recent runs</h3>
      </div>
      {recent.length ? (
        <RunList runs={recent} open={open} />
      ) : (
        <div className={styles.section}>
          <small>No runs yet. Start one above to follow its progress.</small>
        </div>
      )}
    </article>
  );
};

const Agents = () => {
  const history = useHistory();
  const {search} = useLocation();
  const params = new URLSearchParams(search);
  const id = params.get('run') || '';
  const compareId = params.get('compare') || '';
  const showRuns = !!id || params.has('history');
  const editing = params.has('edit') || params.has('new');
  const [query, setQuery] = useState('');
  const {
    data,
    run,
    comparison,
    command,
    issue,
    alert,
    setAlert,
    busy,
    hidden,
    reload,
  } = useStudio(id, id ? compareId : '');
  const main = useRef<HTMLElement>(null);
  useEffect(() => {
    if (main.current) main.current.scrollTop = 0;
  }, [search, alert]);
  const go = (value: string) => {
    setAlert('');
    setQuery('');
    history.push({search: value});
  };
  const open = (rid: string) => go('?run=' + rid);
  const launch = async (agent: Agent, objective?: string) => {
    const created = await command<Run>('/agents/' + agent.id + '/run', {
      revision: agent.revision,
      objective,
    });
    if (created) open(created.id);
  };
  const edit = data?.agents.find((a) => a.id === params.get('edit'));
  const save = async (
    definition: Definition,
    start: boolean,
    revision?: number,
  ) => {
    const saved = await command<Agent>('/agents', {
      definition,
      id: edit?.id,
      revision,
    });
    if (!saved) return;
    go('?agent=' + saved.id);
    if (start) await launch(saved);
  };
  const remove = async (agent: Agent) => {
    const deleted = await command('/agents/' + agent.id + '/delete', {
      revision: agent.revision,
    });
    if (deleted) go('');
  };
  const action = async (name: string) => {
    const result = await command<Run>('/runs/' + id + '/' + name, {});
    if (result && name === 'rerun') open(result.id);
  };

  if (!data)
    return (
      <main className={styles.base}>
        <h1>Agents</h1>
        {issue ? (
          <div className={styles.warning} role="alert">
            {issue} <button onClick={reload}>Retry</button>
          </div>
        ) : (
          <p role="status">Loading agents…</p>
        )}
      </main>
    );

  const term = query.toLowerCase().trim();
  const runs = data.runs.filter((r) =>
    [r.definition.name, r.status, r.id, r.trigger].some((s) =>
      s.toLowerCase().includes(term),
    ),
  );
  const agents = data.agents.filter((a) =>
    [a.name, a.description].some((s) => s.toLowerCase().includes(term)),
  );
  const selected =
    agents.find((a) => a.id === params.get('agent')) || agents[0];
  const active = data.runs.filter(isActive);
  const latest = active[0] || runs[0];
  const list = showRuns ? runs : agents;

  return (
    <main className={styles.base} hidden={hidden} ref={main}>
      <div className={styles.page}>
        <header className={styles.spread}>
          <h1>Agents</h1>
          <div className={styles.actions}>
            <button onClick={reload} disabled={busy} aria-label="Refresh">
              <RotateSVG />
            </button>
            {!editing && (
              <button
                className={styles.primary}
                disabled={busy}
                onClick={() => go('?new=1')}
              >
                <AddCircleSVG />
                Create agent
              </button>
            )}
          </div>
        </header>
        <nav aria-label="Agents" className={styles.tabs}>
          <button
            aria-current={!showRuns ? 'page' : undefined}
            disabled={busy}
            onClick={() => go('')}
          >
            Saved agents <span>{data.agents.length}</span>
          </button>
          <button
            aria-current={showRuns ? 'page' : undefined}
            disabled={busy}
            onClick={() => (latest ? open(latest.id) : go('?history=1'))}
          >
            Run history <span>{data.runs.length}</span>
          </button>
          {!!active.length && (
            <button
              className={styles.active}
              onClick={() => open(active[0].id)}
            >
              {active.length} active
            </button>
          )}
        </nav>
        {(alert || issue) && (
          <div className={styles.warning} role="alert">
            {alert || issue}{' '}
            <button
              onClick={() => {
                setAlert('');
                reload();
              }}
            >
              Refresh
            </button>
          </div>
        )}
        {editing ? (
          params.has('edit') && !edit ? (
            <p>Agent unavailable.</p>
          ) : (
            <Editor
              key={edit?.id || 'new'}
              agent={edit}
              state={data}
              busy={busy}
              save={save}
              cancel={() => go(edit ? '?agent=' + edit.id : '')}
            />
          )
        ) : !(showRuns ? data.runs.length || id : data.agents.length) ? (
          <section className={styles.empty}>
            <TerminalSVG />
            <h2>{showRuns ? 'No runs yet' : 'Create your first agent'}</h2>
            <p>
              {showRuns
                ? 'Run a saved agent to see its output, activity and usage.'
                : 'Choose a model, describe its task and follow each step as it runs.'}
            </p>
            <button
              className={styles.primary}
              onClick={() => go(showRuns ? '' : '?new=1')}
            >
              {showRuns ? 'View agents' : 'Get started'}
            </button>
          </section>
        ) : (
          <div className={styles.workspace}>
            <aside className={styles.panel}>
              <div className={styles.filter}>
                <input
                  type="search"
                  aria-label={showRuns ? 'Search runs' : 'Search agents'}
                  value={query}
                  onChange={(e) => setQuery(e.target.value)}
                  placeholder={showRuns ? 'Search runs' : 'Search agents'}
                />
              </div>
              {!list.length && <p className={styles.notice}>No matches.</p>}
              {showRuns ? (
                <RunList runs={runs} selected={id} open={open} />
              ) : (
                <div className={styles.list}>
                  {agents.map((a) => (
                    <button
                      key={a.id}
                      aria-pressed={a.id === selected?.id}
                      onClick={() => go('?agent=' + a.id)}
                    >
                      <strong>{a.name}</strong>
                      <small>
                        {data.models.find((m) => m.id === a.model)?.name ||
                          a.model}
                      </small>
                      <small>
                        {a.interval_min
                          ? 'Every ' + a.interval_min + ' minutes'
                          : 'Manual'}{' '}
                        · Revision {a.revision}
                      </small>
                    </button>
                  ))}
                </div>
              )}
            </aside>
            {showRuns ? (
              run ? (
                <RunDetails
                  key={run.id}
                  run={run}
                  state={data}
                  busy={busy}
                  compareId={compareId}
                  comparison={comparison}
                  compare={(other) =>
                    validId(other)
                      ? go('?run=' + run.id + '&compare=' + other)
                      : open(run.id)
                  }
                  action={action}
                />
              ) : (
                !issue && (
                  <p role="status">{id ? 'Loading run…' : 'Select a run.'}</p>
                )
              )
            ) : (
              selected && (
                <AgentInfo
                  key={selected.id + ':' + selected.revision}
                  state={data}
                  agent={selected}
                  busy={busy}
                  edit={() => go('?edit=' + selected.id)}
                  remove={() => remove(selected)}
                  run={(objective) => launch(selected, objective)}
                  open={open}
                />
              )
            )}
          </div>
        )}
      </div>
    </main>
  );
};
export default Agents;
