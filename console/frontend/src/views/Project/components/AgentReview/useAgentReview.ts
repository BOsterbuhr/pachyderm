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
    // Keep the last accepted version across retries without retaining any
    // protected rows or cursor from the discarded page.
    let floor:
      | {run: string; version: number; isCurrent: () => boolean}
      | undefined;
    let request: AbortController | undefined;
    let timer: number;
    const clear = (status: Exclude<State, AgentReviewSnapshot>) => {
      page = undefined;
      if (floor && !floor.isCurrent()) floor = undefined;
      setReview(status);
    };
    const stop = () => {
      window.clearTimeout(timer);
      request?.abort();
      request = undefined;
    };
    const hide = () => {
      stop();
      clear('loading');
    };

    const load = async () => {
      if (document.hidden) return hide();
      if (floor && !floor.isCurrent()) hide();
      // Repeated clicks cannot extend the lifetime of a stale visible review.
      if (request) return;
      window.clearTimeout(timer);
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
        const next = await getAgentReview(projectId, signal, page);
        if (signal.aborted) return;
        if (typeof next === 'string') return clear(next);
        const {run_id: run, version} = next.view;
        if (
          !next.isCurrent() ||
          (floor?.run === run && version < floor.version)
        )
          return clear('denied');
        floor = {run, version, isCurrent: next.isCurrent};
        page = next;
        setReview(next.view);
      } catch {
        if (!signal.aborted) clear('error');
      } finally {
        if (!signal.aborted) {
          request = undefined;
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
      floor = undefined;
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
