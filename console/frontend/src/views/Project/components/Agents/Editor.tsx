import React, {useState} from 'react';

import {Agent, Definition, StudioState} from '@dash-frontend/api/agentStudio';

import styles from './Agents.module.css';

type Props = {
  agent?: Agent;
  state: StudioState;
  busy: boolean;
  save: (definition: Definition, launch: boolean, revision?: number) => void;
  cancel: () => void;
};

const initial = (state: StudioState, agent?: Agent): Definition => ({
  name: agent?.name || '',
  description: agent?.description || '',
  instructions:
    agent?.instructions ??
    'Give a clear, concise answer. Cite the supplied evidence and point out anything you could not verify.',
  objective: agent?.objective || '',
  model:
    agent?.model ??
    state.models.find((m) => m.id === 'local' && m.available)?.id ??
    state.models.find((m) => m.id === 'demo' && m.available)?.id ??
    '',
  tools: agent?.tools || [],
  repo: agent?.repo || '',
  path: agent?.path || '',
  max_tokens: agent?.max_tokens ?? 512,
  timeout_s: agent?.timeout_s ?? 300,
  sandbox: agent?.sandbox ?? 'isolated',
  approval: agent?.approval ?? false,
  interval_min: agent?.interval_min ?? 0,
});

const Editor = ({agent, state, busy, save, cancel}: Props) => {
  const [revision] = useState(agent?.revision);
  const [draft, setDraft] = useState(() => initial(state, agent));
  const [scheduled, setScheduled] = useState(draft.interval_min > 0);
  const patch = (changes: Partial<Definition>) =>
    setDraft((prev) => ({...prev, ...changes}));
  const model = state.models.find((m) => m.id === draft.model);
  const read = draft.tools.includes('read');
  const isolated = draft.sandbox === 'isolated';
  const allowed =
    model?.available &&
    draft.name.trim() &&
    draft.objective.trim() &&
    draft.instructions.trim();
  const option = (
    tool: Definition['tools'][number],
    label: string,
    text: string,
  ) => (
    <label className={styles.option}>
      <input
        type="checkbox"
        checked={draft.tools.includes(tool)}
        onChange={(e) => {
          const checked = e.target.checked;
          patch({
            tools: checked
              ? [...draft.tools, tool]
              : draft.tools.filter((t) => t !== tool),
            ...(tool === 'read'
              ? {
                  repo: checked
                    ? state.repos.includes('agent-inputs')
                      ? 'agent-inputs'
                      : state.repos[0] || ''
                    : '',
                  path: checked ? '/brief.txt' : '',
                }
              : {}),
            ...(tool === 'delegate' && checked
              ? {max_tokens: Math.max(256, draft.max_tokens)}
              : {}),
          });
        }}
      />
      <span>
        {label}
        <small>{text}</small>
      </span>
    </label>
  );

  const submit = (launch: boolean) => {
    if (!allowed || busy) return;
    save(
      {
        ...draft,
        name: draft.name.trim(),
        interval_min: scheduled ? draft.interval_min : 0,
      },
      launch,
      revision,
    );
  };

  return (
    <form
      className={styles.panel}
      onSubmit={(e) => {
        e.preventDefault();
        submit(false);
      }}
    >
      <div className={styles.bar}>
        <h2>{agent ? 'Edit agent' : 'Create agent'}</h2>
        {agent && <small>Revision {revision}</small>}
      </div>
      <div className={styles.editor}>
        <section className={styles.section}>
          <label>
            Agent name
            <input
              required
              maxLength={64}
              placeholder="Release reviewer"
              value={draft.name}
              onChange={(e) => patch({name: e.target.value})}
            />
          </label>
          <label>
            Description <small>Optional</small>
            <input
              maxLength={500}
              value={draft.description}
              onChange={(e) => patch({description: e.target.value})}
            />
          </label>
          <label>
            Model
            <select
              aria-label="Model"
              value={draft.model}
              required
              onChange={(e) => patch({model: e.target.value})}
            >
              {!draft.model && (
                <option value="" disabled>
                  Choose a model
                </option>
              )}
              {state.models.map((m) => (
                <option key={m.id} disabled={!m.available} value={m.id}>
                  {m.name}
                  {!m.available ? ' · Unavailable' : ''}
                </option>
              ))}
            </select>
          </label>
          <small>{model?.detail}</small>
          {state.models
            .filter((m) => !m.available && m !== model)
            .map((m) => (
              <details key={m.id}>
                <summary>{m.name} unavailable</summary>
                <small>{m.detail}</small>
              </details>
            ))}
          <label>
            System instructions
            <textarea
              rows={4}
              maxLength={4000}
              required
              value={draft.instructions}
              onChange={(e) => patch({instructions: e.target.value})}
            />
          </label>
          <label>
            Objective
            <textarea
              rows={5}
              maxLength={4000}
              required
              value={draft.objective}
              onChange={(e) => patch({objective: e.target.value})}
              placeholder="Summarize the key risks and recommend what to check before release."
            />
          </label>
          <small>
            This is the default task for each run. Keep credentials out of
            prompts and files.
          </small>
        </section>
        <section className={styles.section}>
          <label>
            Sandbox
            <select
              value={draft.sandbox}
              onChange={(e) =>
                patch(
                  e.target.value === 'restricted'
                    ? {
                        sandbox: 'restricted',
                        tools: draft.tools.filter((t) => t === 'delegate'),
                        repo: '',
                        path: '',
                      }
                    : {sandbox: 'isolated'},
                )
              }
            >
              <option value="isolated">Isolated · selected tools only</option>
              <option value="restricted">
                Restricted · no repository access
              </option>
            </select>
          </label>
          <small>
            Text generation only. Agents cannot execute arbitrary code.
          </small>
          <fieldset className={styles.tools}>
            <legend>Tools and permissions</legend>
            {option(
              'delegate',
              'Delegate to a specialist',
              'Ask a second agent to analyze the task before the final answer.',
            )}
            {isolated &&
              option(
                'read',
                'Read a PFS file',
                'Send the selected text file to the model as context.',
              )}
            {isolated && read && (
              <div className={styles.pair}>
                <label>
                  Repository
                  <select
                    required
                    value={draft.repo}
                    onChange={(e) => patch({repo: e.target.value})}
                  >
                    {state.repos.map((name) => (
                      <option key={name}>{name}</option>
                    ))}
                  </select>
                </label>
                <label>
                  File path
                  <input
                    value={draft.path}
                    required
                    maxLength={512}
                    pattern="/[A-Za-z0-9_.\x2f\x2d]+"
                    title="Use an absolute file path such as /brief.txt"
                    onChange={(e) => patch({path: e.target.value})}
                  />
                </label>
              </div>
            )}
            {isolated &&
              option(
                'publish',
                'Publish to PFS and run PPS',
                'Write to agent-reports and start the agent-review pipeline.',
              )}
            <label className={styles.option}>
              <input
                type="checkbox"
                checked={draft.approval}
                onChange={(e) => patch({approval: e.target.checked})}
              />
              <span>
                Require approval
                <small>
                  Review the draft before completion or publication.
                </small>
              </span>
            </label>
          </fieldset>
          <div className={styles.pair}>
            <label>
              Output token limit
              <input
                type="number"
                required
                min={draft.tools.includes('delegate') ? 256 : 128}
                max={4096}
                value={draft.max_tokens || ''}
                onChange={(e) => patch({max_tokens: Number(e.target.value)})}
              />
            </label>
            <label>
              Timeout (seconds)
              <input
                type="number"
                required
                min={30}
                max={1800}
                value={draft.timeout_s || ''}
                onChange={(e) => patch({timeout_s: Number(e.target.value)})}
              />
            </label>
          </div>
          <small>
            The timeout excludes pauses, time awaiting approval and publication.
          </small>
          <label className={styles.option}>
            <input
              type="checkbox"
              checked={scheduled}
              onChange={(e) => {
                setScheduled(e.target.checked);
                patch({interval_min: e.target.checked ? 60 : 0});
              }}
            />
            <span>
              Run on a schedule
              <small>Repeat the saved objective automatically.</small>
            </span>
          </label>
          {scheduled && (
            <label>
              Interval (minutes)
              <input
                type="number"
                min={1}
                max={43200}
                required
                value={draft.interval_min || ''}
                onChange={(e) => patch({interval_min: Number(e.target.value)})}
              />
              <small>
                {agent?.interval_min && agent.next_at === null
                  ? 'This schedule is suspended. Saving with scheduling enabled restarts it after one interval.'
                  : 'The first scheduled run starts one interval after saving.'}
              </small>
            </label>
          )}
        </section>
      </div>
      <div className={styles.footer}>
        <button type="button" disabled={busy} onClick={cancel}>
          Cancel
        </button>
        <button type="submit" disabled={!allowed || busy}>
          {agent ? 'Save changes' : 'Save agent'}
        </button>
        <button
          type="button"
          onClick={(e) => {
            if (e.currentTarget.form?.reportValidity()) submit(true);
          }}
          className={styles.primary}
          disabled={!allowed || busy}
        >
          Save &amp; run
        </button>
      </div>
    </form>
  );
};
export default Editor;
