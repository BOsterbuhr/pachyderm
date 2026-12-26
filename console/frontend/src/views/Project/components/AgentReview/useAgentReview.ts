import {useEffect, useState} from 'react';

import {
  AgentReviewSnapshot,
  getAgentReview,
} from '@dash-frontend/api/agentReview';

const POLL_INTERVAL = 15000;
const REQUEST_TIMEOUT = 15000;

type State = AgentReviewSnapshot | 'loading' | 'denied' | 'missing' | 'error';

const useAgentReview = (projectId: string) => {
  const [review, setReview] = useState<State>('loading');
  const [refreshId, setRefreshId] = useState(0);

  useEffect(() => {
    let request: AbortController | undefined;
    let timer: number;
    const stop = () => {
      window.clearTimeout(timer);
      request?.abort();
    };
    const hide = () => {
      stop();
      setReview('loading');
    };

    const load = async () => {
      if (document.hidden) return hide();
      stop();
      request = new AbortController();
      const {signal} = request;
      // A hung response cannot leave the last authorized view up indefinitely.
      timer = window.setTimeout(() => {
        stop();
        setReview('error');
        timer = window.setTimeout(load, POLL_INTERVAL);
      }, REQUEST_TIMEOUT);
      try {
        const next = await getAgentReview(projectId, signal);
        if (!signal.aborted) setReview(next);
      } catch {
        if (!signal.aborted) setReview('error');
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

    load();
    document.addEventListener('visibilitychange', load);
    window.addEventListener('pagehide', hide);
    window.addEventListener('pageshow', load);
    window.addEventListener('storage', onStorage);
    return () => {
      stop();
      document.removeEventListener('visibilitychange', load);
      window.removeEventListener('pagehide', hide);
      window.removeEventListener('pageshow', load);
      window.removeEventListener('storage', onStorage);
    };
  }, [projectId, refreshId]);

  return {review, refresh: () => setRefreshId((id) => id + 1)};
};

export default useAgentReview;
