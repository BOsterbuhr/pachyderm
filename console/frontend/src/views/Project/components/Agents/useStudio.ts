import {useEffect, useRef, useState} from 'react';

import {
  StudioState,
  Run,
  StudioError,
  getStudio,
  getRun,
  mutate,
  commandKey,
} from '@dash-frontend/api/agentStudio';

export const isActive = (run: Run) =>
  ['queued', 'running', 'paused', 'waiting_approval', 'publishing'].includes(
    run.status,
  );

const useStudio = (runId: string, compareId: string) => {
  const [data, setData] = useState<StudioState>();
  const [runs, setRuns] = useState<Run[]>([]);
  const [alert, setAlert] = useState('');
  const [issue, setIssue] = useState('');
  const [busy, setBusy] = useState(false);
  const [generation, refresh] = useState(0);
  const [hidden, hide] = useState(document.hidden);
  const retry = useRef(new Map<string, string>());
  const sending = useRef<AbortController>();
  const reload = () => refresh((n) => n + 1);

  useEffect(() => {
    const clear = () => {
      sending.current?.abort();
      retry.current.clear();
      setData(undefined);
      setRuns([]);
      setIssue('');
      setAlert('');
      setBusy(false);
      reload();
    };
    const storage = (event: StorageEvent) => {
      if (!event.key || event.key === 'auth-token') clear();
    };
    const visibility = () => {
      hide(document.hidden);
      if (!document.hidden) reload();
    };
    window.addEventListener('storage', storage);
    window.addEventListener('pagehide', clear);
    document.addEventListener('visibilitychange', visibility);
    return () => {
      sending.current?.abort();
      window.removeEventListener('storage', storage);
      window.removeEventListener('pagehide', clear);
      document.removeEventListener('visibilitychange', visibility);
    };
  }, []);

  useEffect(() => {
    if (hidden) return;
    let stopped = false;
    let timer: number;
    let controller: AbortController;
    let lastState = 0;
    let active = false;
    const load = async () => {
      controller = new AbortController();
      const {signal} = controller;
      const timeout = window.setTimeout(() => controller.abort(), 10000);
      try {
        if (!lastState || Date.now() - lastState >= 4000) {
          const state = await getStudio(signal);
          if (stopped) return;
          lastState = Date.now();
          active = state.runs.some(isActive);
          setData(state);
        }
        const details = await Promise.all(
          [runId, compareId].filter(Boolean).map((id) => getRun(id, signal)),
        );
        if (stopped) return;
        setRuns(details);
        setIssue('');
        const live = details.some(isActive);
        timer = window.setTimeout(load, live ? 1000 : active ? 4000 : 8000);
      } catch (error) {
        if (stopped) return;
        setRuns([]);
        if (error instanceof StudioError && error.denied) {
          setData(undefined);
          setAlert('');
          setIssue(error.message);
          return;
        }
        if (!lastState) setData(undefined);
        setIssue(
          error instanceof StudioError
            ? error.message
            : 'Connection lost. Reconnecting…',
        );
        timer = window.setTimeout(load, 5000);
      } finally {
        window.clearTimeout(timeout);
      }
    };
    load();
    return () => {
      stopped = true;
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [runId, compareId, generation, hidden]);

  const command = async <T>(route: string, body: object) => {
    if (sending.current) return;
    const controller = new AbortController();
    sending.current = controller;
    setBusy(true);
    setAlert('');
    const intent = route + JSON.stringify(body);
    const key = retry.current.get(intent) || commandKey();
    let expired = false;
    const timeout = window.setTimeout(() => {
      expired = true;
      controller.abort();
    }, 15000);
    try {
      const response = await mutate<T>(route, body, key, controller.signal);
      if (controller.signal.aborted) return;
      retry.current.delete(intent);
      reload();
      return response;
    } catch (error) {
      if (controller.signal.aborted && !expired) return;
      if (error instanceof StudioError && error.denied) {
        setData(undefined);
        setRuns([]);
        setIssue(error.message);
        reload();
      } else if (error instanceof StudioError && !error.uncertain) {
        retry.current.delete(intent);
        setAlert(error.message);
      } else {
        retry.current.set(intent, key);
        setAlert(
          'The response was interrupted. Check history or retry the same action here to reuse its request ID.',
        );
      }
    } finally {
      window.clearTimeout(timeout);
      sending.current = undefined;
      setBusy(false);
    }
  };
  return {
    data: data && {
      ...data,
      runs: data.runs.map(
        (summary) => runs.find((r) => r.id === summary.id) || summary,
      ),
    },
    hidden,
    run: runs.find((r) => r.id === runId),
    comparison: runs.find((r) => r.id === compareId),
    busy,
    command,
    alert,
    setAlert,
    issue,
    reload,
  };
};
export default useStudio;
