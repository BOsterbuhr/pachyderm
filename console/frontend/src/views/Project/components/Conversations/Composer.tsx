import React, {useEffect, useRef, useState} from 'react';

import {
  chatCommand,
  commandKey,
  Conversation,
  Harness,
  StudioError,
  TurnReceipt,
  TurnRequest,
} from '@dash-frontend/api/agentStudio';

import styles from './Conversations.module.css';

const tips = {
  auto: 'The model chooses specialists. Start with “Run Python” to execute code.',
  team: 'Two specialists review each request. Start with “Run Python” to include the coding steps.',
  direct: 'Only the assistant replies. No code runs.',
  code: 'Generate and run Python in an offline sandbox, or send a fenced Python block.',
};

type Props = {
  conversation?: Conversation;
  harness?: Harness;
  waiting: boolean;
  onAccepted: (receipt: TurnReceipt) => void;
  onDenied: () => void;
};

const Composer = ({
  conversation,
  harness,
  waiting,
  onAccepted,
  onDenied,
}: Props) => {
  const last = conversation?.turns[conversation.turns.length - 1];
  const [mode, setMode] = useState<TurnRequest['mode']>('auto');
  const [prompt, setPrompt] = useState('');
  const [issue, setIssue] = useState('');
  const [busy, setBusy] = useState(false);
  const [stopping, setStopping] = useState('');
  const sending = useRef<AbortController>();
  const retry = useRef(new Map<string, string>());
  useEffect(
    () => () => {
      sending.current?.abort();
    },
    [],
  );

  if (!harness)
    return (
      <p className={styles.notice}>
        Run <code>pam chat</code> on your Mac to connect.
      </p>
    );
  if (
    conversation &&
    (!harness.conversations.includes(conversation.id) ||
      harness.model !== conversation.model)
  )
    return (
      <p className={styles.notice}>
        This conversation is read-only. Choose New chat to use {harness.model}.
      </p>
    );

  const active = last && ['running', 'queued'].includes(last.status);
  const publishing = last?.status === 'publishing';
  const stoppingNow = active && stopping === last.id;
  const disabled = busy || waiting || active || publishing;
  const send = async (stop: boolean) => {
    if (
      sending.current ||
      waiting ||
      (stop ? !active : disabled || !prompt.trim())
    )
      return;
    const controller = new AbortController();
    sending.current = controller;
    setBusy(true);
    setIssue('');
    let timedOut = false;
    const timer = window.setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, 20000);
    const request = {prompt, mode, conversation_id: conversation?.id ?? null};
    const intent = JSON.stringify(request);
    try {
      const body =
        stop && conversation && last
          ? {conversation_id: conversation.id, turn_id: last.id}
          : {...request, key: retry.current.get(intent) || commandKey()};
      if ('key' in body) retry.current.set(intent, body.key);
      const receipt = await chatCommand(body, controller.signal);
      if (controller.signal.aborted) return;
      if (stop) setStopping(receipt.turn_id);
      else {
        retry.current.delete(intent);
        setPrompt('');
        onAccepted(receipt);
      }
    } catch (error) {
      if (controller.signal.aborted && !timedOut) return;
      if (error instanceof StudioError && error.denied) {
        onDenied();
      } else if (error instanceof StudioError && !error.uncertain) {
        if (!stop) retry.current.delete(intent);
        setIssue(error.message);
      } else {
        setIssue(
          stop
            ? 'Stop was unconfirmed. Check the turn status before trying again.'
            : 'Delivery was unconfirmed. Check history. Retrying the same message here reuses its request ID.',
        );
      }
    } finally {
      window.clearTimeout(timer);
      sending.current = undefined;
      setBusy(false);
    }
  };

  return (
    <form
      className={styles.composer}
      aria-label="Chat"
      onSubmit={(event) => {
        event.preventDefault();
        send(false);
      }}
    >
      {issue && <p role="alert">{issue}</p>}
      <textarea
        aria-label="Message"
        aria-describedby="modeHint"
        maxLength={4000}
        rows={3}
        value={prompt}
        disabled={busy}
        placeholder={
          conversation ? 'Send a follow-up…' : 'Message ' + harness.model + '…'
        }
        onChange={(event) => setPrompt(event.target.value)}
        onKeyDown={(event) => {
          if (
            event.key === 'Enter' &&
            !event.shiftKey &&
            !event.nativeEvent.isComposing
          ) {
            event.preventDefault();
            if (!event.repeat) send(false);
          }
        }}
      />
      <div className={styles.controls}>
        <select
          aria-label="Chat mode"
          value={mode}
          disabled={busy}
          onChange={(event) =>
            setMode(event.target.value as TurnRequest['mode'])
          }
        >
          <option value="auto">Auto</option>
          <option value="team">Team</option>
          <option value="direct">Direct</option>
          <option value="code">Code</option>
        </select>
        <small>{harness.model}</small>
        {active && !waiting ? (
          <button
            type="button"
            className={styles.stop}
            disabled={busy || stoppingNow}
            onClick={() => send(true)}
          >
            {stoppingNow ? 'Stopping…' : 'Stop'}
          </button>
        ) : (
          <button
            type="submit"
            className={styles.primary}
            disabled={disabled || !prompt.trim()}
          >
            {waiting
              ? 'Syncing…'
              : publishing
                ? 'Verifying…'
                : busy
                  ? 'Sending…'
                  : 'Send'}
          </button>
        )}
      </div>
      <small id="modeHint">
        {tips[mode]} Shared with project readers. Shift+Enter for a new line.
      </small>
    </form>
  );
};

export default Composer;
