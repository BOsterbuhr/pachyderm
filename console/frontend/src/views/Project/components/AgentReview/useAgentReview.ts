import {useEffect, useRef, useState} from 'react';

import {
  AgentReviewSnapshot,
  getAgentReview,
  ReviewPage,
} from '@dash-frontend/api/agentReview';

const POLL_INTERVAL = 15000;
const REQUEST_TIMEOUT = 15000;

type State = AgentReviewSnapshot | 'loading' | 'denied' | 'missing' | 'error';

const useAgentReview = (projectId: string) => {
  const [review, setReview] = useState<State>('loading');
  const refresh = useRef<() => void>();

  useEffect(() => {
    let page: ReviewPage | undefined;
    let request: AbortController | undefined;
    const clear = (status: Exclude<State, AgentReviewSnapshot>) => {
      page = undefined;
      setReview(status);
    };
    let timer: number;
    const stop = () => {
      window.clearTimeout(timer);
      request?.abort();
    };
    const hide = () => {
      stop();
      clear('loading');
    };

    const load = async () => {
      if (document.hidden) return hide();
      stop();
      request = new AbortController();
      const {signal} = request;
      // A hung response cannot leave the last authorized view up indefinitely.
      timer = window.setTimeout(() => {
        if (signal.aborted) return;
        stop();
        clear('error');
        timer = window.setTimeout(load, POLL_INTERVAL);
      }, REQUEST_TIMEOUT);
      try {
        if (page && !page.isCurrent()) clear('loading');
        const next = await getAgentReview(projectId, signal, page);
        if (signal.aborted) return;
        if (typeof next === 'string') return clear(next);
        if (!next.isCurrent()) return clear('denied');
        page = next;
        setReview(next.view);
      } catch {
        if (!signal.aborted) clear('error');
      } finally {
        if (!signal.aborted) {
          window.clearTimeout(timer);
          timer = window.setTimeout(load, POLL_INTERVAL);
        }
      }
    };
    const onStorage = (event: StorageEvent) => {
      if (!event.key || event.key === 'auth-token') {
        hide();
        load();
      }
    };

    refresh.current = load;
    clear('loading');
    load();
    document.addEventListener('visibilitychange', load);
    window.addEventListener('pagehide', hide);
    window.addEventListener('pageshow', load);
    window.addEventListener('storage', onStorage);
    return () => {
      refresh.current = undefined;
      page = undefined;
      stop();
      document.removeEventListener('visibilitychange', load);
      window.removeEventListener('pagehide', hide);
      window.removeEventListener('pageshow', load);
      window.removeEventListener('storage', onStorage);
    };
  }, [projectId]);

  return {
    review:
      typeof review === 'string' || review.project === projectId
        ? review
        : ('loading' as const),
    refresh: () => refresh.current?.(),
  };
};

export default useAgentReview;
