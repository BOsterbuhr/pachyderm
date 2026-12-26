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

import {dateTime} from '../Agents/RunDetails';

import styles from './Conversations.module.css';

export const Status = ({status}: {status: ConversationNode['status']}) => (
  <span className={styles.status} data-status={status}>
    {status}
  </span>
);

const NativeLinks = ({turn, id}: {turn: ConversationTurn; id: string}) => {
  const native = turn.nodes.find((n) => n.native?.pipeline)?.native;
  if (
    !native ||
    native.project !== CHAT_PROJECT ||
    native.pipeline !== 'run-' + id.slice(0, 16)
  )
    return null;
  const projectId = CHAT_PROJECT;
  const pipelineId = native.pipeline;
  return (
    <div className={styles.links}>
      <Link to={pipelineRoute({projectId, pipelineId}, false)}>
        {pipelineId}
      </Link>
      {native.job && /^[0-9a-f]{32}$/.test(native.job) && (
        // Completed jobs survive scale-down even when the worker logs do not.
        <Link
          to={
            jobRoute({projectId}, false) +
            new URLSearchParams({
              selectedJobs: native.job,
              pipelineStep: pipelineId,
            })
          }
        >
          Job {native.job.slice(0, 8)} · Subjobs
        </Link>
      )}
      {native.repo === 'in-' + id.slice(0, 16) &&
        native.path === '/turn.json' &&
        native.commit &&
        /^[0-9a-f]{32}$/.test(native.commit) && (
          <Link
            to={fileBrowserRoute(
              {
                projectId,
                repoId: native.repo,
                commitId: native.commit,
                filePath: 'turn.json',
              },
              false,
            )}
          >
            turn.json · {native.commit.slice(0, 8)}
          </Link>
        )}
    </div>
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

const ConversationGraph = ({conversation}: {conversation: Conversation}) => {
  const {cells, edges, height} = arrange(conversation.turns);
  const nodes = Array.from(cells.values());
  const [pinned, pin] = useState('');
  const target = useRef<HTMLButtonElement>(null);
  const canvas = useRef<HTMLDivElement>(null);
  const selected = cells.get(pinned) || nodes[nodes.length - 1];
  const turn = selected?.turn;
  const node = selected?.node;
  const auto = !cells.has(pinned);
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
                    onClick={() => pin(item.id)}
                  >
                    <strong>
                      {input ? 'Turn ' + (cell.index + 1) : item.label}
                    </strong>
                    <Status status={item.status} />
                  </button>
                );
              })}
            </div>
          </div>
        </section>
        {node && turn && (
          <section className={styles.inspector} aria-label="Node details">
            <div className={styles.bar}>
              <h3>{node.label}</h3>
              <Status status={node.status} />
            </div>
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
                      {Math.max(0, node.finished_at - node.started_at).toFixed(
                        1,
                      )}{' '}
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
              <NativeLinks turn={turn} id={conversation.id} />
              <h4>Message</h4>
              <p>{turn.prompt}</p>
              {!node.id.endsWith(':input') && (
                <>
                  <h4>Task</h4>
                  <p>{node.task}</p>
                  <h4>{inspectLabel(node)}</h4>
                  <pre>
                    {node.text ||
                      (['running', 'publishing', 'queued'].includes(node.status)
                        ? 'Waiting for output…'
                        : 'No output recorded.')}
                  </pre>
                </>
              )}
            </div>
          </section>
        )}
      </div>
    </section>
  );
};
export default ConversationGraph;
