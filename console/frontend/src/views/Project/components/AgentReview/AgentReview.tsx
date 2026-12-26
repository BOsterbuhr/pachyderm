import React, {useState} from 'react';
import {Link} from 'react-router-dom';

import {AgentReviewSnapshot, ReviewAgent} from '@dash-frontend/api/agentReview';
import removeStartingSlash from '@dash-frontend/lib/removeStartingSlash';
import {
  fileBrowserRoute,
  logsViewerJobRoute,
} from '@dash-frontend/views/Project/utils/routes';
import {Button, RotateSVG, Search} from '@pachyderm/components';

import styles from './AgentReview.module.css';
import useAgentReview from './useAgentReview';

const messages = {
  loading: 'Loading agent review…',
  denied: 'Access denied. Sign in with an authorized account and refresh.',
  missing: 'No review is available for this project.',
  error: 'Unable to load the review. Refresh to try again.',
};

const Status = ({value}: {value: string}) => (
  <span className={styles.status} data-status={value}>
    {value}
  </span>
);

const StatedReasons = ({
  events,
  agentId,
}: {
  events: AgentReviewSnapshot['events'];
  agentId: string;
}) => {
  // Tool-less decision rows describe manager stops and budget failures.
  // A spawn records the actor's reason for delegating, not a child's intent.
  const reasons = events.filter(
    ({agent_id, detail, tool, kind}) =>
      agent_id === agentId &&
      detail?.trim() &&
      (tool?.trim() ||
        ['action', 'spawn', 'pfs', 'pps', 'complete'].includes(kind)),
  );
  const renderReason = (event: AgentReviewSnapshot['events'][number]) => (
    <div key={event.seq}>
      <div className={styles.metadata}>
        <span>
          #{event.seq} · {event.tool?.trim() || event.kind}
        </span>
        {(event.kind === 'spawn' || event.tool === 'spawn_agent') && (
          <strong>Delegation</strong>
        )}
      </div>
      <p>{event.detail}</p>
    </div>
  );
  return (
    <section aria-label="Stated reasons">
      <h3>Stated reasons</h3>
      {reasons.length ? (
        renderReason(reasons[reasons.length - 1])
      ) : (
        <p>No stated reasons recorded</p>
      )}
      {reasons.length > 1 && (
        <details key={agentId}>
          <summary>Earlier reasons ({reasons.length - 1})</summary>
          {reasons.slice(0, -1).map(renderReason)}
        </details>
      )}
    </section>
  );
};

const Related = ({
  view,
  agent,
}: {
  view: AgentReviewSnapshot;
  agent: ReviewAgent;
}) => {
  const projectId = view.project;
  const jobs = view.jobs.filter((job) => job.agent_id === agent.id);
  const files = view.artifacts.filter((file) => file.agent_id === agent.id);

  return (
    <div className={styles.related}>
      <section>
        <h3>Related jobs</h3>
        {jobs.length === 0 && <span>No jobs recorded</span>}
        {jobs.map((job) => (
          <div key={job.id}>
            <Link
              to={logsViewerJobRoute(
                {projectId, jobId: job.id, pipelineId: job.pipeline},
                false,
              )}
            >
              {job.pipeline} · {job.id.slice(0, 8)}
            </Link>{' '}
            <Status value={job.status} />
          </div>
        ))}
      </section>
      <section>
        <h3>Pinned artifacts</h3>
        {files.length === 0 && <span>No artifacts recorded</span>}
        {files.map((file) => (
          <div key={file.id}>
            <Link
              to={fileBrowserRoute(
                {
                  projectId,
                  repoId: file.repo,
                  commitId: file.commit,
                  filePath: removeStartingSlash(file.path),
                },
                false,
              )}
            >
              {file.repo}
              {file.path} · {file.commit.slice(0, 8)}
            </Link>
            <details>
              <summary>SHA-256</summary>
              <code>{file.digest}</code>
            </details>
          </div>
        ))}
      </section>
    </div>
  );
};

const Snapshot = ({view}: {view: AgentReviewSnapshot}) => {
  const [selectedId, select] = useState('');
  const [search, setSearch] = useState('');
  const {agents, events} = view;
  const byId = new Map(agents.map((agent) => [agent.id, agent]));
  const selected = byId.get(selectedId) ?? agents.find((a) => !a.parent_id);
  if (!selected)
    return <p role="status">No agents have been recorded for this run.</p>;

  // Children may arrive out of order as work runs concurrently.
  const branch = (parent: string | null): React.ReactNode => {
    const children = agents.filter((agent) => agent.parent_id === parent);
    if (!children.length) return null;
    return (
      <ul>
        {children.map((agent) => (
          <li key={agent.id}>
            <button
              type="button"
              aria-pressed={selected.id === agent.id}
              onClick={() => select(agent.id)}
            >
              <strong>{agent.name}</strong>
              <Status value={agent.status} />
            </button>
            {branch(agent.id)}
          </li>
        ))}
      </ul>
    );
  };

  const query = search.trim().toLowerCase();
  const matches = events.filter((event) =>
    [
      byId.get(event.agent_id)?.name,
      event.kind,
      event.tool,
      event.summary,
      event.detail,
    ]
      .join(' ')
      .toLowerCase()
      .includes(query),
  );

  return (
    <>
      <div className={styles.run}>
        <span>
          Run <code>{view.run_id}</code>
        </span>
        <span>Version {view.version}</span>
        <span>Target effect unknown</span>
      </div>
      <div className={styles.workspace}>
        <nav aria-label="Agent hierarchy" className={styles.tree}>
          <h2>Agents ({agents.length})</h2>
          {branch(null)}
        </nav>
        <div className={styles.inspector}>
          <section className={styles.panel} aria-label="Agent details">
            <div className={styles.row}>
              <h2>{selected.name}</h2>
              <Status value={selected.status} />
            </div>
            {selected.parent_id && (
              <span>Delegated by {byId.get(selected.parent_id)?.name}</span>
            )}
            <h3>Task</h3>
            <p>{selected.task}</p>
            <StatedReasons events={events} agentId={selected.id} />
            <h3>Result</h3>
            <p className={styles.result}>
              {selected.result || 'No result recorded'}
            </p>
            <Related view={view} agent={selected} />
          </section>
          <section className={styles.panel} aria-label="Run timeline">
            <div className={styles.row}>
              <h2>Run timeline ({matches.length})</h2>
              <Search
                className={styles.search}
                aria-label="Search run timeline"
                placeholder="Search agents, tools or events"
                onSearch={setSearch}
                value={search}
              />
            </div>
            {!matches.length && (
              <p role="status">
                {query ? 'No matching events' : 'No events recorded'}
              </p>
            )}
            <ol className={styles.timeline}>
              {matches.map((event) => (
                <li key={event.seq}>
                  <div className={styles.metadata}>
                    <span>#{event.seq}</span>
                    <strong>{byId.get(event.agent_id)?.name}</strong>
                    <span>{event.tool || event.kind}</span>
                    {event.at && (
                      <time dateTime={event.at}>
                        {new Date(event.at).toLocaleString()}
                      </time>
                    )}
                  </div>
                  {event.detail ? (
                    <details>
                      <summary>{event.summary}</summary>
                      <p>{event.detail}</p>
                    </details>
                  ) : (
                    event.summary
                  )}
                </li>
              ))}
            </ol>
          </section>
        </div>
      </div>
    </>
  );
};

const AgentReview = ({projectId}: {projectId: string}) => {
  const {review, refresh} = useAgentReview(projectId);
  return (
    <main className={styles.base}>
      <div className={styles.row}>
        <h1>Agent Review</h1>
        <Button buttonType="secondary" IconSVG={RotateSVG} onClick={refresh}>
          Refresh
        </Button>
      </div>
      {typeof review === 'string' ? (
        <p role={review === 'loading' ? 'status' : 'alert'}>
          {messages[review]}
        </p>
      ) : (
        <Snapshot key={review.run_id} view={review} />
      )}
    </main>
  );
};

export default AgentReview;
