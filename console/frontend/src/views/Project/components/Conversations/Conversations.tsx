import React, {useEffect, useRef, useState} from 'react';
import {Link, useHistory, useLocation} from 'react-router-dom';

import {
  Conversation,
  ConversationSummary,
  Harness,
  getConversations,
  getConversation,
  StudioError,
  TurnReceipt,
  validId,
} from '@dash-frontend/api/agentStudio';
import {CHAT_PROJECT} from '@dash-frontend/views/Project/constants/projectPaths';
import {lineageRoute} from '@dash-frontend/views/Project/utils/routes';
import {RotateSVG} from '@pachyderm/components';

import {dateTime} from '../Agents/RunDetails';

import Composer from './Composer';
import ConversationGraph, {Status} from './ConversationGraph';
import styles from './Conversations.module.css';

type Snapshot = {
  list: ConversationSummary[];
  conversation?: Conversation;
  harness?: Harness;
};

const useConversations = (selected: string | null, creating: boolean) => {
  const [data, setData] = useState<Snapshot>();
  const [issue, setIssue] = useState('');
  const [generation, refresh] = useState(0);
  const [waiting, setWaiting] = useState<TurnReceipt>();
  const cancelPoll = useRef<() => void>();
  const denied = () => {
    cancelPoll.current?.();
    setData(undefined);
    setWaiting(undefined);
    setIssue(
      'Access unavailable. Check the conversation link and project permissions.',
    );
  };
  useEffect(() => {
    let stopped = false;
    let timer: number;
    let current: AbortController | undefined;
    let first = selected;
    const load = async () => {
      if (document.hidden || stopped) return;
      const controller = new AbortController();
      current = controller;
      const {signal} = controller;
      const deadline = window.setTimeout(() => controller.abort(), 10000);
      try {
        if (first !== null && !validId(first))
          throw new StudioError('Invalid conversation ID.', true);
        const {list, harness} = await getConversations(signal);
        if (current !== controller) return;
        if (!first && !creating) first = list[0]?.id;
        // A newly accepted turn may arrive before its first mirrored snapshot.
        const pending = waiting?.id === first ? waiting : undefined;
        const conversation =
          first && (!pending || list.some((row) => row.id === first))
            ? await getConversation(first, signal)
            : undefined;
        if (current !== controller) return;
        if (
          pending &&
          conversation?.turns.some((turn) => turn.id === pending.turn_id)
        )
          setWaiting(undefined);
        setData({list, conversation, harness});
        setIssue('');
        timer = window.setTimeout(load, 1000);
      } catch (error) {
        if (current !== controller) return;
        setData(undefined);
        if (error instanceof StudioError && error.denied) {
          denied();
          return;
        }
        setIssue('Unable to load conversations. Reconnecting…');
        timer = window.setTimeout(load, 4000);
      } finally {
        window.clearTimeout(deadline);
      }
    };
    const cancel = () => {
      current?.abort();
      current = undefined;
      window.clearTimeout(timer);
    };
    cancelPoll.current = cancel;
    const clear = () => {
      cancel();
      setWaiting(undefined);
      setData(undefined);
      setIssue('');
    };
    const refreshPage = () => {
      cancel();
      load();
    };
    const storage = (event: StorageEvent) => {
      if (!event.key || event.key === 'auth-token') {
        clear();
        load();
      }
    };
    window.addEventListener('storage', storage);
    window.addEventListener('pagehide', clear);
    document.addEventListener('visibilitychange', refreshPage);
    load();
    return () => {
      stopped = true;
      cancel();
      cancelPoll.current = undefined;
      window.removeEventListener('storage', storage);
      window.removeEventListener('pagehide', clear);
      document.removeEventListener('visibilitychange', refreshPage);
    };
  }, [selected, creating, generation, waiting]);
  return {
    data,
    issue,
    waiting,
    setWaiting,
    denied,
    reload: () => refresh((n) => n + 1),
  };
};

const Conversations = () => {
  const history = useHistory();
  const params = new URLSearchParams(useLocation().search);
  const selected = params.get('conversation');
  const creating = selected === null && params.has('new');
  const {data, issue, waiting, setWaiting, denied, reload} = useConversations(
    selected,
    creating,
  );
  const conversation = creating ? undefined : data?.conversation;
  const pending = !!waiting && waiting.id === selected;
  const opening = selected !== null && selected !== conversation?.id;
  const harness = data?.harness;
  const open = (id: string) => history.push({search: '?conversation=' + id});
  const composer = (
    <Composer
      key={conversation?.id || 'new'}
      conversation={conversation}
      harness={harness}
      waiting={pending}
      onDenied={denied}
      onAccepted={(receipt) => {
        setWaiting(receipt);
        if (receipt.id !== selected) open(receipt.id);
      }}
    />
  );
  const [query, setQuery] = useState('');
  const list = data?.list.filter((row) =>
    [row.title, row.model, row.id]
      .join(' ')
      .toLowerCase()
      .includes(query.trim().toLowerCase()),
  );
  return (
    <main className={styles.page}>
      <header className={styles.heading}>
        <h1>Conversations</h1>
        <button
          className={styles.primary}
          onClick={() => history.push({search: '?new'})}
        >
          New chat
        </button>
        <Link to={lineageRoute({projectId: CHAT_PROJECT}, false)}>
          Project DAG
        </Link>
        <button aria-label="Refresh conversations" onClick={reload}>
          <RotateSVG />
        </button>
      </header>
      {issue ? (
        <p role="alert">
          {issue}{' '}
          {selected !== null && (
            <Link to={{search: ''}}>View all conversations</Link>
          )}
        </p>
      ) : !data ? (
        <p role="status">Loading conversations…</p>
      ) : (
        <div className={styles.workspace}>
          <aside className={styles.list}>
            <input
              type="search"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Search conversations"
              aria-label="Search conversations"
            />
            <nav aria-label="Conversation history">
              {!list?.length && (
                <p>{query ? 'No matches.' : 'No conversations yet.'}</p>
              )}
              {list?.map((item) => (
                <button
                  key={item.id}
                  aria-pressed={conversation?.id === item.id}
                  onClick={() => open(item.id)}
                >
                  <strong>{item.title}</strong>
                  <Status status={item.status} />
                  <small>{dateTime(item.updated_at)}</small>
                </button>
              ))}
            </nav>
          </aside>
          {opening ? (
            <p role="status">
              {pending
                ? 'Message accepted. Waiting for the first step…'
                : 'Opening conversation…'}
            </p>
          ) : conversation ? (
            <ConversationGraph
              key={conversation.id}
              conversation={conversation}
              composer={composer}
            />
          ) : (
            <section className={styles.empty}>
              <h2>Start a conversation</h2>
              <p>
                Send a message to start a DAG. Follow-ups reuse the same
                pipelines and add a commit for each message.
              </p>
              {composer}
            </section>
          )}
        </div>
      )}
    </main>
  );
};
export default Conversations;
