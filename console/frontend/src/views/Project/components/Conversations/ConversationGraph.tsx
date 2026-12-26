import React, {useLayoutEffect, useRef, useState} from 'react';
import {Link} from 'react-router-dom';

import {
  Conversation,
  ConversationNode,
  ConversationTurn,
} from '@dash-frontend/api/agentStudio';
import {CHAT_PROJECT} from '@dash-frontend/views/Project/constants/projectPaths';
import {
  fileBrowserRoute,
  jobRoute,
  pipelineRoute,
} from '@dash-frontend/views/Project/utils/routes';
import {PipelineSVG} from '@pachyderm/components';

import {dateTime} from '../Agents/RunDetails';

import styles from './Conversations.module.css';

export const Status = ({status}: {status: ConversationNode['status']}) => (
  <span className={styles.status} data-status={status}>
    {status}
  </span>
);

const NativeLinks = ({
  turn,
  node,
}: {
  turn: ConversationTurn;
  node: ConversationNode;
}) => {
  const projectId = CHAT_PROJECT;
  const all =
    node.id.endsWith(':input') ||
    node.id.endsWith(':pipeline') ||
    !turn.nodes.some((item) => item.native?.path === '/agent.json');
  const linked = (all ? turn.nodes : [node]).flatMap((item) =>
    item.native ? [{id: item.id, label: item.label, native: item.native}] : [],
  );
  if (!linked.length) return null;
  return (
    <section aria-label="Native pipelines">
      <h4>
        {linked.length === 1 ? 'Pachyderm pipeline' : 'Pachyderm pipelines'}
      </h4>
      {linked.map((item) => {
        const {
          pipeline: pipelineId,
          repo,
          job,
          commit,
          path,
          verified,
        } = item.native;
        const files =
          verified && path === '/agent.json'
            ? ['output.txt', 'agent.json']
            : [path.slice(1)];
        return (
          <div
            key={item.id}
            className={styles.links}
            role="group"
            aria-label={item.label + ' pipeline'}
          >
            <Link to={pipelineRoute({projectId, pipelineId}, false)}>
              {pipelineId}
            </Link>
            {verified && <span className={styles.verified}>Verified</span>}
            {job && (
              // Completed jobs survive scale-down even when the worker logs do not.
              <Link
                to={
                  jobRoute({projectId}, false) +
                  new URLSearchParams({
                    selectedJobs: job,
                    pipelineStep: pipelineId,
                  })
                }
              >
                Job {job.slice(0, 8)} · Subjobs
              </Link>
            )}
            {commit &&
              verified !== false &&
              files.map((filePath) => (
                <Link
                  key={filePath}
                  to={fileBrowserRoute(
                    {projectId, repoId: repo, commitId: commit, filePath},
                    false,
                  )}
                >
                  {filePath} · {commit.slice(0, 8)}
                </Link>
              ))}
          </div>
        );
      })}
    </section>
  );
};

const Y_STEP = 98;
const BOX_HEIGHT = 64;
type Cell = {
  node: ConversationNode;
  turn: ConversationTurn;
  index: number;
  row: number;
  x: number;
  width: number;
};

// Preserve the recorded turn order. Only siblings with the same parent share a row.
const arrange = (turns: ConversationTurn[]) => {
  const cells = new Map<string, Cell>();
  let row = 0;
  const edges: string[] = [];
  turns.forEach((turn, index) => {
    const levels: ConversationNode[][] = [];
    turn.nodes.forEach((node) => {
      const last = levels[levels.length - 1];
      if (
        last &&
        node.parents.length === 1 &&
        last[0].parents.length === 1 &&
        last[0].parents[0] === node.parents[0]
      )
        last.push(node);
      else levels.push([node]);
    });
    levels.forEach((level) => {
      level.forEach((node, i) => {
        const x =
          200 + (i - (level.length - 1) / 2) * (level.length === 2 ? 170 : 126);
        const y = row * Y_STEP;
        for (const parent of node.parents) {
          const source = cells.get(parent);
          if (!source) continue;
          const top = source.row * Y_STEP + BOX_HEIGHT;
          const mid = (top + y) / 2;
          // Follow-ups depend on the answer. Route around publication and interrupted turns.
          const line =
            source.row + 1 < row
              ? `M${source.x} ${top}v6q0 8 -8 8H6V${y - 18}H${x - 8}q8 0 8 8V${y}`
              : `M${source.x} ${top}C${source.x} ${mid} ${x} ${mid} ${x} ${y}`;
          edges.push(line + ` M${x - 4} ${y - 6}l4 5 4 -5`);
        }
        cells.set(node.id, {
          node,
          turn,
          index,
          row,
          x,
          width: level.length === 1 ? 190 : level.length === 2 ? 152 : 111,
        });
      });
      row++;
    });
  });
  return {cells, edges, height: row * Y_STEP};
};

const inspectLabel = (node: ConversationNode) => {
  if (node.id.endsWith(':coder')) return 'Code';
  if (node.id.endsWith(':sandbox')) return 'Sandbox output';
  if (node.id.endsWith(':pipeline')) return 'Pipeline activity';
  return 'Output';
};

const Messages = ({
  conversation,
  node,
}: {
  conversation: Conversation;
  node: ConversationNode;
}) => {
  const panel = useRef<HTMLDivElement>(null);
  const response = useRef<HTMLParagraphElement>(null);
  const stick = useRef(true);
  const latest = conversation.turns[conversation.turns.length - 1];
  useLayoutEffect(() => {
    const body = panel.current;
    if (!body || !stick.current) return;
    // A completed turn may have several dozen links. Land on the assistant's
    // reply rather than scrolling past it to the last file in the job set.
    const answer = response.current;
    body.scrollTop =
      answer && node.id.endsWith(':pipeline')
        ? answer.offsetTop - 38
        : body.scrollHeight;
  }, [node.id, node.text, node.status]);

  return (
    <div
      className={styles.body}
      ref={panel}
      onScroll={({currentTarget: body}) => {
        stick.current =
          body.scrollHeight - body.clientHeight - body.scrollTop < 50;
      }}
    >
      {conversation.turns.map((turn, index) => {
        const answer = turn.nodes.find((step) => step.id.endsWith(':answer'));
        const step =
          turn === latest && !answer && !node.id.endsWith(':input')
            ? node
            : undefined;
        return (
          <article key={turn.id} className={styles.message}>
            <small>
              You · {index + 1} · {turn.mode} · {dateTime(turn.created_at)}
            </small>
            <p>{turn.prompt}</p>
            {answer && (
              <>
                <strong>Assistant</strong>
                <p ref={turn === latest ? response : undefined}>
                  {answer.text || 'Waiting for the assistant…'}
                </p>
              </>
            )}
            {step && (
              <>
                <strong>{step.label}</strong>
                <pre>{step.text || 'Waiting for output…'}</pre>
              </>
            )}
            {turn.error && <p role="alert">{turn.error}</p>}
            {turn === latest && (
              <>
                {node.id.endsWith(':pipeline') && <pre>{node.text}</pre>}
                <NativeLinks turn={turn} node={node} />
              </>
            )}
          </article>
        );
      })}
    </div>
  );
};

const ConversationGraph = ({
  conversation,
  composer,
}: {
  conversation: Conversation;
  composer: React.ReactNode;
}) => {
  const {cells, edges, height} = arrange(conversation.turns);
  const nodes = Array.from(cells.values());
  const [pinned, pin] = useState('');
  const target = useRef<HTMLButtonElement>(null);
  const canvas = useRef<HTMLDivElement>(null);
  const selected = cells.get(pinned) || nodes[nodes.length - 1];
  const turn = selected?.turn;
  const node = selected?.node;
  const auto = !cells.has(pinned);
  const lastId = conversation.turns[conversation.turns.length - 1]?.id;
  useLayoutEffect(() => pin(''), [lastId]);
  useLayoutEffect(() => {
    const panel = canvas.current;
    const button = target.current;
    if (panel && button && auto)
      panel.scrollTop =
        button.offsetTop + button.offsetHeight - panel.clientHeight + 36;
  }, [auto, node?.id]);

  return (
    <section className={styles.detail}>
      <div className={styles.summary}>
        <div>
          <h2>{conversation.title}</h2>
          <small>
            {conversation.model} · {conversation.turns.length}{' '}
            {conversation.turns.length === 1 ? 'turn' : 'turns'} · {cells.size}{' '}
            nodes
          </small>
        </div>
        <Status status={conversation.status} />
      </div>
      <div className={styles.panes}>
        <section className={styles.graph}>
          <div className={styles.bar}>
            <h3>Agent DAG</h3>
            {!auto && <button onClick={() => pin('')}>Follow latest</button>}
          </div>
          <div
            ref={canvas}
            className={styles.canvas}
            role="group"
            aria-label="Agent graph"
          >
            <div className={styles.nodes} style={{height}}>
              <svg
                aria-hidden="true"
                preserveAspectRatio="none"
                viewBox={`0 0 400 ${height || 1}`}
                width="100%"
                height={height}
              >
                {edges.map((path) => (
                  <path key={path} d={path} />
                ))}
              </svg>
              {nodes.map((cell) => {
                const item = cell.node;
                const active = item.id === node?.id;
                const input = item.id.endsWith(':input');
                return (
                  <button
                    className={styles.node}
                    key={item.id}
                    ref={active ? target : null}
                    aria-pressed={active}
                    style={{
                      top: cell.row * Y_STEP,
                      left: cell.x / 4 + '%',
                      width: cell.width / 4 + '%',
                      height: BOX_HEIGHT,
                    }}
                    title={item.native?.pipeline}
                    onClick={() => pin(item.id)}
                  >
                    <strong>
                      {input ? 'Turn ' + (cell.index + 1) : item.label}
                    </strong>
                    <span className={styles.stepState}>
                      <Status status={item.status} />
                      {item.native && (
                        <PipelineSVG
                          aria-label="Pachyderm pipeline"
                          role="img"
                        />
                      )}
                    </span>
                  </button>
                );
              })}
            </div>
          </div>
        </section>
        {node && turn && (
          <section className={styles.inspector} aria-label="Node details">
            <div className={styles.bar}>
              <h3>{auto ? 'Messages' : node.label}</h3>
              <Status status={auto ? turn.status : node.status} />
            </div>
            {auto ? (
              <Messages key={lastId} conversation={conversation} node={node} />
            ) : (
              <div className={styles.body} key={node.id}>
                <small>
                  Turn {selected.index + 1} · {turn.mode} ·{' '}
                  {dateTime(node.started_at ?? turn.created_at)}
                </small>
                {((node.started_at != null && node.finished_at != null) ||
                  node.input_tokens != null) && (
                  <div className={styles.metrics}>
                    {node.started_at != null && node.finished_at != null && (
                      <span>
                        {Math.max(
                          0,
                          node.finished_at - node.started_at,
                        ).toFixed(1)}{' '}
                        s
                      </span>
                    )}
                    {node.input_tokens != null && (
                      <span>{node.input_tokens} tokens in</span>
                    )}
                    {node.output_tokens != null && (
                      <span>{node.output_tokens} out</span>
                    )}
                  </div>
                )}
                {turn.error && <p role="alert">{turn.error}</p>}
                <NativeLinks turn={turn} node={node} />
                <h4>Message</h4>
                <p>{turn.prompt}</p>
                {!node.id.endsWith(':input') && (
                  <>
                    <h4>Task</h4>
                    <p>{node.task}</p>
                    <h4>{inspectLabel(node)}</h4>
                    <pre>
                      {node.text ||
                        (['running', 'publishing', 'queued'].includes(
                          node.status,
                        )
                          ? 'Waiting for output…'
                          : 'No output recorded.')}
                    </pre>
                  </>
                )}
              </div>
            )}
            {composer}
          </section>
        )}
      </div>
    </section>
  );
};
export default ConversationGraph;
