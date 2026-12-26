import React, {useState} from 'react';
import {Link} from 'react-router-dom';

import {Activity, Run, StudioState} from '@dash-frontend/api/agentStudio';
import removeStartingSlash from '@dash-frontend/lib/removeStartingSlash';
import {AGENTS_PROJECT} from '@dash-frontend/views/Project/constants/projectPaths';
import {
  fileBrowserRoute,
  logsViewerJobRoute,
} from '@dash-frontend/views/Project/utils/routes';

import styles from './Agents.module.css';
import {isActive} from './useStudio';

export const dateTime = (timestamp: number) =>
  new Date(timestamp * 1000).toLocaleString(undefined, {
    month: 'short',
    day: 'numeric',
    hour: 'numeric',
    minute: '2-digit',
    second: '2-digit',
  });
const statusText: Record<Run['status'], string> = {
  queued: 'Queued',
  running: 'Running',
  paused: 'Paused',
  waiting_approval: 'Needs approval',
  publishing: 'Publishing',
  completed: 'Completed',
  cancelled: 'Cancelled',
  rejected: 'Rejected',
  failed: 'Failed',
};
export const Status = ({run}: {run: Run}) => (
  <span className={styles.status} data-status={run.status}>
    {statusText[run.status]}
  </span>
);
const elapsed = (seconds: number) =>
  seconds < 60
    ? Math.floor(seconds) + 's'
    : Math.floor(seconds / 60) + 'm ' + Math.floor(seconds % 60) + 's';
const Metrics = ({run}: {run: Run}) => (
  <dl className={styles.metrics}>
    <div>
      <dt>Elapsed</dt>
      <dd>{elapsed(run.elapsed_s)}</dd>
    </div>
    <div>
      <dt>Input tokens</dt>
      <dd>{run.input_tokens.toLocaleString()}</dd>
    </div>
    <div>
      <dt>Output tokens</dt>
      <dd>
        {run.output_tokens.toLocaleString()}{' '}
        <small>/ {run.definition.max_tokens.toLocaleString()}</small>
      </dd>
    </div>
    <div>
      <dt>API cost</dt>
      <dd>
        {run.cost_usd == null
          ? 'Unavailable'
          : run.cost_usd.toLocaleString('en-US', {
              style: 'currency',
              currency: 'USD',
              maximumFractionDigits: 6,
            })}
      </dd>
    </div>
  </dl>
);

const EventLink = ({event}: {event: Activity}) => {
  const {repo, path, commit, pipeline, job} = event.data || {};
  if (event.kind === 'pfs' && repo && path && commit)
    return (
      <Link
        to={fileBrowserRoute(
          {
            projectId: AGENTS_PROJECT,
            repoId: repo,
            commitId: commit,
            filePath: removeStartingSlash(path),
          },
          false,
        )}
      >
        {repo}
        {path} · {commit.slice(0, 8)}
      </Link>
    );
  if (event.kind === 'pps' && pipeline && job)
    return (
      <Link
        to={logsViewerJobRoute(
          {projectId: AGENTS_PROJECT, pipelineId: pipeline, jobId: job},
          false,
        )}
      >
        {pipeline} · {job.slice(0, 8)}
      </Link>
    );
  return null;
};

const Trace = ({run}: {run: Run}) => {
  const [selected, select] = useState<Activity['actor']>();
  const events = run.events || [];
  const child = events.filter((e) => e.actor === 'specialist');
  const result = child.find((e) => e.kind === 'result');
  const actor =
    selected ||
    (child.length && !run.output && !result && isActive(run)
      ? 'specialist'
      : 'root');
  const text =
    actor === 'root'
      ? run.output
      : result?.message ??
        child
          .filter((e) => e.kind === 'output')
          .map((e) => e.message)
          .join('');
  const activity = events
    .filter((e) => !['result', 'usage', 'output'].includes(e.kind))
    .reverse();
  return (
    <div className={styles.trace}>
      <aside>
        <h3>Agent hierarchy</h3>
        <div className={styles.hierarchy}>
          <button
            aria-pressed={actor === 'root'}
            onClick={() => select('root')}
          >
            {run.definition.name}
          </button>
          {!!child.length && (
            <button
              aria-pressed={actor === 'specialist'}
              onClick={() => select('specialist')}
            >
              Specialist{' '}
              <small>
                {result
                  ? 'Finished'
                  : !isActive(run)
                    ? 'Stopped'
                    : run.status === 'paused'
                      ? 'Paused'
                      : 'Working'}
              </small>
            </button>
          )}
        </div>
      </aside>
      <section>
        <h3>{actor === 'root' ? 'Agent output' : 'Specialist output'}</h3>
        <div className={styles.output} aria-label="Generated text">
          {text || (
            <small>
              {isActive(run)
                ? child.length && !result
                  ? 'Waiting for the specialist…'
                  : 'Waiting for output…'
                : 'No output recorded.'}
            </small>
          )}
          {text &&
            run.status === 'running' &&
            (actor === 'root' || !result) && <span className={styles.cursor} />}
        </div>
        <h3>Activity</h3>
        {activity.length === 0 ? (
          <small>Waiting for the first event…</small>
        ) : (
          <ol className={styles.timeline}>
            {activity.map((event) => (
              <li key={event.seq}>
                <time>{new Date(event.at * 1000).toLocaleTimeString()}</time>
                <div>
                  <strong>
                    {event.actor === 'specialist'
                      ? 'Specialist'
                      : run.definition.name}
                  </strong>{' '}
                  · {event.kind}
                  <p>{event.message}</p>
                  <EventLink event={event} />
                </div>
              </li>
            ))}
          </ol>
        )}
      </section>
    </div>
  );
};

const Summary = ({run, state}: {run: Run; state: StudioState}) => {
  const d = run.definition;
  return (
    <div>
      <div className={styles.bar}>
        <h2>{d.name}</h2>
        <Status run={run} />
      </div>
      <small>
        Revision {run.revision} ·{' '}
        {state.models.find((m) => m.id === d.model)?.name || d.model} ·{' '}
        {d.sandbox} · {run.trigger} · {dateTime(run.created_at)}
      </small>
      <Metrics run={run} />
      <h3>Objective</h3>
      <p>{d.objective}</p>
      <details>
        <summary>Run configuration</summary>
        <p>{d.instructions}</p>
        <small>
          Tools {d.tools.join(', ') || 'disabled'} · {d.timeout_s}s timeout ·
          Approval {d.approval ? 'required' : 'off'}
          {d.repo && ' · ' + d.repo + d.path}
        </small>
        <small>Run {run.id}</small>
      </details>
      {run.error && (
        <p className={styles.warning} role="alert">
          {run.error}
        </p>
      )}
    </div>
  );
};

type Props = {
  run: Run;
  state: StudioState;
  compareId: string;
  comparison?: Run;
  busy: boolean;
  compare: (id: string) => void;
  action: (name: string) => void;
};
const RunDetails = ({
  run,
  state,
  compareId,
  comparison,
  busy,
  compare,
  action,
}: Props) => {
  const available = state.models.some(
    (model) => model.id === run.definition.model && model.available,
  );
  return (
    <div className={styles.panel}>
      <div className={styles.bar}>
        <label className={styles.compare}>
          Compare with
          <select value={compareId} onChange={(e) => compare(e.target.value)}>
            <option value="">Select a run</option>
            {state.runs
              .filter((r) => r.id !== run.id)
              .map((r) => (
                <option key={r.id} value={r.id}>
                  {r.definition.name} · {dateTime(r.created_at)} ·{' '}
                  {r.id.slice(0, 6)}
                </option>
              ))}
          </select>
        </label>
        <div className={styles.actions}>
          {['queued', 'running'].includes(run.status) && (
            <button disabled={busy} onClick={() => action('pause')}>
              Pause
            </button>
          )}
          {run.status === 'paused' && (
            <button
              className={styles.primary}
              disabled={busy}
              onClick={() => action('resume')}
            >
              Resume
            </button>
          )}
          {isActive(run) && run.status !== 'publishing' && (
            <button
              className={styles.danger}
              disabled={busy}
              onClick={() => action('cancel')}
            >
              Cancel run
            </button>
          )}
          {!isActive(run) && (
            <button
              className={styles.primary}
              disabled={busy || !available}
              onClick={() => action('rerun')}
            >
              Run again
            </button>
          )}
        </div>
      </div>
      {run.status === 'waiting_approval' && (
        <div className={styles.approval}>
          <div>
            <strong>Review the draft below</strong>
            <small>
              {run.definition.tools.includes('publish')
                ? 'Approval publishes to agent-reports and starts agent-review.'
                : 'Approval marks this run complete.'}
            </small>
          </div>
          <div className={styles.actions}>
            <button
              className={styles.danger}
              disabled={busy}
              onClick={() => action('reject')}
            >
              Reject
            </button>
            <button
              className={styles.primary}
              disabled={busy}
              onClick={() => action('approve')}
            >
              Approve
            </button>
          </div>
        </div>
      )}
      {run.status === 'publishing' && (
        <p className={styles.notice}>
          Publication has started. Cancellation is unavailable during this step.
        </p>
      )}
      {run.status === 'paused' && (
        <p className={styles.notice}>
          The local worker is paused. A model request already in progress may
          continue generating. Resume or cancel to release the worker.
        </p>
      )}
      {!isActive(run) && !available && (
        <p className={styles.notice}>
          The original model is unavailable. Edit the agent to select another
          model.
        </p>
      )}
      {compareId ? (
        <div className={styles.pair}>
          {[run, comparison].map((r, i) =>
            r ? (
              <article key={r.id} className={styles.section}>
                <Summary run={r} state={state} />
                <h3>Agent output</h3>
                <div className={styles.output}>
                  {r.output || 'No output recorded.'}
                </div>
              </article>
            ) : (
              <p key={i}>Loading comparison…</p>
            ),
          )}
        </div>
      ) : (
        <>
          <div className={styles.section}>
            <Summary run={run} state={state} />
          </div>
          <Trace run={run} />
        </>
      )}
    </div>
  );
};
export default RunDetails;
