import React, {useEffect, useState} from 'react';
import {Link, useHistory, useLocation} from 'react-router-dom';

import {
  Conversation,
  ConversationSummary,
  getConversations,
  getConversation,
  StudioError,
  validId,
} from '@dash-frontend/api/agentStudio';
import {CHAT_PROJECT} from '@dash-frontend/views/Project/constants/projectPaths';
import {lineageRoute} from '@dash-frontend/views/Project/utils/routes';
import {RotateSVG} from '@pachyderm/components';

import {dateTime} from '../Agents/RunDetails';

import ConversationGraph, {Status} from './ConversationGraph';
import styles from './Conversations.module.css';

type Snapshot = {
  list: ConversationSummary[];
  conversation?: Conversation;
};

const useConversations = (selected: string | null) => {
  const [data, setData] = useState<Snapshot>();
  const [issue, setIssue] = useState('');
  const [generation, refresh] = useState(0);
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
        const list = await getConversations(signal);
        if (current !== controller) return;
        if (!first) first = list[0]?.id;
        const conversation = first
          ? await getConversation(first, signal)
          : undefined;
        if (current !== controller) return;
        setData({list, conversation});
        setIssue('');
        timer = window.setTimeout(load, 1000);
      } catch (error) {
        if (current !== controller) return;
        setData(undefined);
        if (error instanceof StudioError && error.denied) {
          setIssue(
            'Access unavailable. Check the conversation link and project permissions.',
          );
          return;
        }
        setIssue('Unable to load conversations. Reconnecting…');
        timer = window.setTimeout(load, 4000);
      } finally {
        window.clearTimeout(deadline);
      }
    };
    const clear = () => {
      current?.abort();
      current = undefined;
      window.clearTimeout(timer);
      setData(undefined);
      setIssue('');
    };
    const refreshPage = () => {
      clear();
      load();
    };
    const storage = (event: StorageEvent) => {
      if (!event.key || event.key === 'auth-token') refreshPage();
    };
    window.addEventListener('storage', storage);
    window.addEventListener('pagehide', clear);
    document.addEventListener('visibilitychange', refreshPage);
    load();
    return () => {
      stopped = true;
      current?.abort();
      current = undefined;
      window.clearTimeout(timer);
      window.removeEventListener('storage', storage);
      window.removeEventListener('pagehide', clear);
      document.removeEventListener('visibilitychange', refreshPage);
    };
  }, [selected, generation]);
  return {data, issue, reload: () => refresh((n) => n + 1)};
};

const Conversations = () => {
  const history = useHistory();
  const selected = new URLSearchParams(useLocation().search).get(
    'conversation',
  );
  const {data, issue, reload} = useConversations(selected);
  const conversation = data?.conversation;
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
      ) : !conversation ? (
        <section className={styles.empty}>
          <h2>No conversations yet</h2>
          <p>
            Run <code>./pam chat</code> from Agent Manager and send a message to
            see its live graph.
          </p>
        </section>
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
              {!list?.length && <p>No matches.</p>}
              {list?.map((item) => (
                <button
                  key={item.id}
                  aria-pressed={conversation.id === item.id}
                  onClick={() =>
                    history.push({search: '?conversation=' + item.id})
                  }
                >
                  <strong>{item.title}</strong>
                  <Status status={item.status} />
                  <small>{dateTime(item.updated_at)}</small>
                </button>
              ))}
            </nav>
          </aside>
          {(selected === null || selected === conversation.id) && (
            <ConversationGraph
              key={conversation.id}
              conversation={conversation}
            />
          )}
        </div>
      )}
    </main>
  );
};
export default Conversations;
