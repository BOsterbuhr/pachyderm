'use strict';

// State is scoped to the current Console login. Only route identifiers go into the URL.
const $ = selector => document.querySelector(selector);
const main = $('#main'), nav = $('nav'), session = $('#session'), modal = $('dialog');
if (!window.PAM_CONFIG) {
  main.textContent = 'Manager settings could not be loaded. Check the Console route and reload this page.';
  throw new Error('Missing Agent Manager configuration');
}
const {project: workspace, reviewer, origin: consoleOrigin, driver} = window.PAM_CONFIG;
const reviewerEmail = reviewer.slice(5);
const project = '/project/' + encodeURIComponent(workspace);
$('.project').href = project;
$('#project-name').textContent = workspace;
$('.project').hidden = false;
const kinds = {
  planner: 'Plan the work',
  analyst: 'Analyze the input',
  reviewer: 'Review the results',
  profile: 'Profile a dataset',
  statistics: 'Calculate statistics',
  quality: 'Check data quality',
  report: 'Summarize results',
  record: 'Record an input',
};
const isModel = kind => ['planner', 'analyst', 'reviewer'].includes(kind);
const terminal = run => ['completed', 'failed', 'interrupted', 'cancelled'].includes(run.status);
const nodes = run => Object.values(run.nodes);
const reviews = () => state.runs.flatMap(run =>
  nodes(run).filter(step => step.status === 'awaiting_approval').map(step => ({run, step})));
const deployed = () => {
  const latest = new Map();
  for (const a of state.agents) {
    if (a.status === 'deployed' && a.revision > (latest.get(a.name)?.revision || 0)) latest.set(a.name, a);
  }
  return [...latest.values()];
};
const revision = (name, rev) => state.agents.find(a => a.name === name && a.revision === Number(rev));
const findRun = id => state.runs.find(run => run.id === id);
const sessions = () => [...new Set([...state.runs, ...state.memory].map(item => item.conversation))];
let state, currentToken, refreshing, busy, generation = 0, toastTimer;
const symbols = {
  chat: 'M3 4h18v13H9l-6 4z M7 9h10 M7 13h6',
  overview: 'M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z',
  agents: 'M4 8h16v12H4z M8 13v2m8-2v2M12 8V3M10 3h4M2 12v4m20-4v4',
  workflows: 'M3 9h6v6H3z M15 3h6v6h-6z M15 15h6v6h-6z M9 12h3V6h3m-3 6v6h3',
  conversations: 'M4 4h16v13H9l-5 4z M8 9h8M8 13h4',
  runs: 'M6 4l14 8-14 8z',
  approvals: 'M21 11v1a9 9 0 1 1-7-9M9 10l4 4 8-10',
  sandboxes: 'M12 2l9 5v10l-9 5-9-5V7z M3 7l9 5 9-5M12 12v10',
  memory: 'M4 6c0-5 16-5 16 0S4 11 4 6v12c0 5 16 5 16 0V6M4 12c0 5 16 5 16 0',
  models: 'M5 5h14v14H5zM9 2v3m6-3v3M9 19v3m6-3v3M2 9h3m-3 6h3M19 9h3m-3 6h3M9 9h6v6H9z',
  evaluations: 'M4 4v16h17M9 15v-4M14 15V5M19 15V8',
  governance: 'M12 2l8 3v6q0 7-8 11-8-4-8-11V5zM8 11l3 3 5-5',
  metrics: 'M4 4v16h17M8 15l4-5 3 3 5-7',
  activity: 'M2 12h5l3-8 4 16 3-8h5',
  plus: 'M4 12h16M12 4v16',
  pause: 'M6 4h4v16H6z M14 4h4v16h-4z',
  branch: 'M7 6v12M7 14q0-4 4-4h3q3 0 3-4M5 3h4v3H5z M15 3h4v3h-4z M5 18h4v3H5z',
  replay: 'M4 5v6h6 M4 11a8 8 0 1 1 2 7',
};
const routes = {
  overview: 'Overview', chat: 'Model chat', agents: 'Agents', workflows: 'Workflows', conversations: 'Conversations',
  runs: 'Runs', approvals: 'Approvals', sandboxes: 'Sandboxes', memory: 'Memory',
  models: 'Models', evaluations: 'Evaluations', governance: 'Governance', metrics: 'Metrics', activity: 'Activity',
};
const icon = name => `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor"
  stroke-width="1.8" stroke-linejoin="round" stroke-linecap="round" aria-hidden="true"><path d="${symbols[name]}"/></svg>`;
const esc = s => String(s ?? '').replace(/[&<>"']/g, c =>
  ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'}[c]));
const short = id => id?.slice(0, 8);
const stamp = value => value ? esc(new Date(value * 1000).toLocaleString([], {dateStyle:'medium', timeStyle:'short'})) : '—';
const label = s => esc(s).replaceAll('_', ' ');
const tone = s => {
  if (['completed', 'deployed', 'verified', 'online', 'passed', 'deleted', 'active', 'ready'].includes(s)) return 'good';
  if (['failed', 'interrupted', 'offline', 'unknown', 'retained'].includes(s)) return 'bad';
  if (['awaiting_approval', 'suspended', 'paused', 'cancelling'].includes(s)) return 'warn';
  if (['running', 'planning', 'provisioning', 'deploying', 'dispatching', 'executing', 'verifying', 'queued'].includes(s)) return 'live';
  return 'neutral';
};
const badge = status => `<span class="badge ${tone(status)}">${label(status)}</span>`;
const btn = (action, text, data = {}, type = '', symbol = '') =>
  `<button type="button" data-action="${action}" class="${type}" ${Object.entries(data)
    .map(([key, value]) => `data-${key}="${esc(value)}"`).join(' ')}>${symbol ? icon(symbol) : ''}${esc(text)}</button>`;
const href = (...parts) => '#' + parts.map(encodeURIComponent).join('/');
const link = (text, ...parts) => `<a href="${esc(href(...parts))}">${esc(text)}</a>`;
const go = (...parts) => { location.hash = href(...parts); };
function route() {
  try { return location.hash.slice(1).split('/').map(decodeURIComponent); }
  catch { return ['invalid']; }
}
const external = (url, name) => `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">${esc(name)} ↗</a>`;
const empty = (title, copy, actions = '') =>
  `<div class="empty"><h3>${esc(title)}</h3><p>${esc(copy)}</p>${actions}</div>`;
const panel = (heading, html, actions = '', cls = '') =>
  `<section class="panel ${cls}"><div class="heading"><h2>${esc(heading)}</h2>${actions}</div>${html}</section>`;
const title = (heading, desc, actions = '') => `<div class="title"><div><h1>${esc(heading)}</h1><p>${esc(desc)}</p></div>
  <div class="actions">${actions}</div></div>`;
const table = (headers, rows) => `<div class="scroll"><table>
  <thead><tr>${headers.map(h => `<th scope="col">${esc(h)}</th>`).join('')}</tr></thead>
  <tbody>${rows.map(row => `<tr>${row.map(cell => `<td>${cell}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`;
const facts = rows => `<dl>${rows.map(([key, html]) => `<div><dt>${esc(key)}</dt><dd>${html}</dd></div>`).join('')}</dl>`;
const message = text => `<pre>${esc(text)}</pre>`;
const error = text => text ? `<p class="error">${esc(text)}</p>` : '';
const selection = (value, text, selected) =>
  `<option value="${esc(value)}"${selected === value ? ' selected' : ''}>${esc(text)}</option>`;
const runLink = run => link(short(run.id), 'runs', run.id);
const agentLink = step => link(`${step.agent} · v${step.revision}`, 'agents', step.agent, step.revision);
const newRun = (data = {}, text = 'New run') => btn('start', text, data, 'primary', 'runs');
const newAgent = () => btn('draft', 'Create agent', {}, 'primary', 'plus');
const newWorkflow = () => btn('design', 'New workflow', {}, 'primary', 'plus');
const cost = steps => {
  if (driver === 'kubernetes') return '—';
  const known = steps.filter(n => Number.isFinite(n.cost));
  return known.length ? `$${known.reduce((n, item) => n + item.cost, 0).toFixed(4)}` : '—';
};
const tokens = steps => measured(steps, 'tokens');

function nativeLinks(step) {
  if (!step.pipeline) return '';
  const p = encodeURIComponent(step.pipeline), c = encodeURIComponent(step.commit);
  let links = external(`/lineage/${encodeURIComponent(workspace)}/pipelines/${p}`, 'Pipeline');
  if (step.commit) {
    links += external(`${project}/jobs/subjobs?selectedJobs=${c}&pipelineStep=${p}`, 'Job');
    links += external(`${project}/pipelines/${p}/jobs/${c}/logs`, 'Job logs');
    if (step.verified) {
      for (const filename of ['output.txt', 'agent.json']) {
        links += external(`${project}/repos/${p}/commit/${c}/${filename}`, filename);
      }
    }
  }
  return `<div class="actions">${links}</div>`;
}

// Lay out each layer by longest parent path. A malformed preview cannot recurse forever.
function graph(steps, run, selected, destination) {
  if (!steps.length) return '';
  const layers = [], depth = new Map(), points = new Map();
  while (depth.size < steps.length) {
    const before = depth.size;
    for (const step of steps) {
      if (!step.name || depth.has(step.name) || !step.needs.every(p => depth.has(p))) continue;
      const col = Math.max(0, ...step.needs.map(p => depth.get(p) + 1));
      depth.set(step.name, col);
      (layers[col] ||= []).push(step);
    }
    if (before === depth.size) return '<p class="error">Use unique step names and check for missing parents or cycles.</p>';
  }
  const width = layers.length * 228, height = Math.max(...layers.map(col => col.length)) * 104 + 32;
  layers.forEach((col, x) => col.forEach((s, y) => points.set(s.name, {
    x: 24 + x * 228, y: (height - col.length * 104) / 2 + y * 104 + 13,
  })));
  const edges = [], cards = [];
  for (const step of steps) {
    const {x, y} = points.get(step.name);
    for (const parent of step.needs) {
      const source = points.get(parent);
      const x1 = source.x + 180, y1 = source.y + 39, y2 = y + 39, middle = (x1 + x) / 2;
      edges.push(`<path class="edge" d="M${x1} ${y1}C${middle} ${y1} ${middle} ${y2} ${x - 6} ${y2}"/>
        <path class="arrow" d="M${x - 8} ${y2 - 4}l8 4-8 4z"/>`);
    }
    const status = step.status || step.condition || 'success';
    const meta = step.agent + (step.revision ? ` · v${step.revision}` : '');
    const truncate = text => esc(text.length > 22 ? text.slice(0, 21) + '…' : text);
    const card = `<g transform="translate(${x} ${y})" class="node ${tone(status)} ${step.name === selected ? 'selected' : ''}">
      <title>${esc(step.name)} · ${esc(meta)} · ${label(status)}</title>
      <rect width="180" height="78" rx="11"/>
      <text x="13" y="22" class="node-name">${truncate(step.name)}</text>
      <text x="13" y="40">${truncate(meta)}</text>
      <circle cx="17" cy="59" r="4"/><text x="27" y="63" class="node-status">${label(step.status || (step.needs.length ? 'on ' + status : 'input'))}</text>
      ${destination ? elapsed(step.started_at, step.finished_at, true) : ''}</g>`;
    const to = destination ? destination(step.name) : run && href('runs', run.id, step.name);
    cards.push(to ? `<a href="${esc(to)}" aria-label="${esc(step.name)}, ${label(status)}">${card}</a>` : card);
  }
  return `<div class="graph scroll"><svg aria-label="Workflow graph" role="group" width="${width}" height="${height}"
    viewBox="0 0 ${width} ${height}">${edges.join('')}${cards.join('')}</svg></div>`;
}

function runTable(runs) {
  if (!runs.length) return empty('No runs yet', 'Start with a deployed agent or workflow.', newRun());
  return table(['Run', 'Conversation', 'Message', 'Status', 'Steps', 'Started'], runs.map(run =>
    [runLink(run), link(run.conversation, 'conversations', run.conversation),
      `<span class="clip">${esc(run.message)}</span>`, badge(run.status), nodes(run).length, stamp(run.created_at)]));
}
const eventTable = events => events.length ? table(['Time', 'Action', 'Actor', 'Details', 'Run'], events.map(e =>
  [stamp(e.at), label(e.action), esc(e.actor), esc(e.detail), e.run_id ? link(short(e.run_id), 'runs', e.run_id) : '—']))
  : empty('No events', 'Manager events will appear here.');

const example = [
  {name:'input', agent:'record', needs:[]},
  {name:'profile', agent:'profile', needs:['input']},
  {name:'stats', agent:'statistics', needs:['input']},
  {name:'checks', agent:'quality', needs:['input']},
  {name:'summary', agent:'report', needs:['profile', 'stats', 'checks']},
];
function overview() {
  const active = state.runs.filter(r => !terminal(r));
  const current = active[0] || state.runs[0];
  const metrics = [
    ['agents', 'Deployed agents', deployed().length], ['workflows', 'Workflows', state.workflows.length],
    ['runs', 'Active runs', active.length], ['approvals', 'Pending reviews', reviews().length],
  ];
  return title('Overview', 'Manage agents and follow their work across Pachyderm pipelines.',
    btn('draft', 'Create agent', {}, '', 'plus') + newRun()) +
    `<div class="metrics">${metrics.map(([target, name, count]) =>
      `<a href="#${target}">${icon(target)}<span>${name}</span><strong>${count}</strong></a>`).join('')}</div>` +
    (current ? panel(active.length ? 'In progress' : 'Latest run',
      `<div class="section-row">${runLink(current)} ${badge(current.status)}<span class="clip">${esc(current.message)}</span></div>` +
      graph(nodes(current), current), link('Open run →', 'runs', current.id))
    : panel('Try a data review', `<p>Record a small dataset, run three checks in parallel and combine the results.</p>` +
      graph(example) + `<div class="actions">${btn('start', 'Try example', {example:'yes'}, 'primary', 'runs')}
      ${btn('design', 'Customize workflow', {example:'yes'})}</div>`, '<span class="muted">Example DAG</span>')) +
    panel('Recent runs', runTable(state.runs.slice(0, 5)), link('All runs →', 'runs'));
}

function agents(name, rev) {
  if (!name) return title('Agents', 'Each deployed revision has a dedicated Pachyderm pipeline.', newAgent()) +
    `<div class="cards">${state.agents.map(a => `<section class="panel">
      <div class="heading"><h2>${link(a.name, 'agents', a.name, a.revision)} <small>v${esc(a.revision)}</small></h2>${badge(a.status)}</div>
      <p>${esc(a.description || kinds[a.kind])}</p><div class="meta">${esc(a.kind)} · ${esc(a.model)}${a.approval ? ' · Approval required' : ''}</div>
      <div class="actions">${link('Details →', 'agents', a.name, a.revision)}${deployControls(a)}</div></section>`).join('')}</div>`;
  const a = revision(name, rev);
  if (!a) return missing();
  const args = {name, revision:a.revision};
  return link('← Agents', 'agents') + title(`${name} · v${rev}`, a.description || kinds[a.kind],
    btn('draft', 'New revision', args) + deployControls(a)) +
    panel('Configuration', error(a.error) + facts([
      ['Capability', esc(a.kind)], ['Model', esc(a.model)], ['Token limit', isModel(a.kind) ? esc(a.budget) : '—'],
      ['Approval', a.approval ? 'Required before dispatch' : 'Automatic'],
      ['May delegate to', a.delegates.includes('*') ? 'Any agent' : esc(a.delegates.join(', ') || 'No agents')],
      ['Owner', esc(a.owner)], ['Created', stamp(a.created_at)], ['Pipeline', esc(a.pin?.pipeline || '—')],
      ['Input repository', esc(a.pin?.repo || '—')], ['Spec commit', esc(a.pin?.spec_commit || '—')],
    ]) + (a.instructions ? `<h3>Instructions</h3>${message(a.instructions)}` : '') +
      nativeLinks(a.pin || {}) + `<div class="actions">${btn('impact', 'View impact', args)}
        ${a.status === 'deployed' ? btn('suspend_agent', 'Suspend', args) : ''}
        ${['retired','deploying'].includes(a.status) ? '' : btn('retire_agent', 'Retire', args, 'danger')}</div>`, badge(a.status)) +
    panel('Revisions', table(['Revision', 'Status', 'Capability', 'Created'], state.agents.filter(item => item.name === name)
      .map(item => [link(`v${item.revision}`, 'agents', name, item.revision), badge(item.status), esc(item.kind), stamp(item.created_at)])));
}
function deployControls(a) {
  if (a.status === 'deployed' && deployed().some(v => v.name === a.name && v.revision === a.revision)) {
    return newRun({agent:a.name}, 'Run');
  }
  if (['draft','suspended','failed'].includes(a.status)) {
    return btn('deploy_agent', a.status === 'suspended' ? 'Resume' : 'Deploy', {name:a.name, revision:a.revision}, 'primary');
  }
  return '';
}

function rule(step) {
  if (!step.needs.length) return 'Input';
  return step.condition === 'contains' ? `Contains “${esc(step.match)}”` : label(step.condition || 'success');
}
function workflows(name) {
  if (!name) return title('Workflows', 'Connect agents with dependencies and conditions.', newWorkflow()) +
    (state.workflows.length ? panel('Saved workflows', table(['Workflow', 'Steps', 'Created', 'Action'], state.workflows.map(w =>
      [link(w.name, 'workflows', w.name), w.steps.length, stamp(w.created_at), newRun({workflow:w.name}, 'Run')])))
      : panel('Example · Data review', graph(example), btn('design', 'Build from example', {example:'yes'})));
  const w = state.workflows.find(item => item.name === name);
  if (!w) return missing();
  return link('← Workflows', 'workflows') + title(w.name, 'New runs use the latest deployed revision of each agent.',
    btn('design', 'Duplicate', {workflow:w.name}) + newRun({workflow:w.name})) +
    panel('Workflow DAG', graph(w.steps)) + panel('Steps', table(['Step', 'Agent', 'After', 'Condition'], w.steps.map(s =>
      [esc(s.name), esc(s.agent), esc(s.needs.join(', ') || '—'), rule(s)])));
}

function receipt(s) {
  return facts([
    ['Runtime', esc(s.driver || driver)], ['Sandbox', esc(s.sandbox_id)], ['Cleanup', badge(s.deleted ? 'deleted' : 'retained')],
    ['Image', esc(s.image)], ['Policy SHA-256', esc(s.policy_sha256)],
  ]);
}
function inputSummary(run, step) {
  return `<h3>Message</h3>${message(run.message)}
    ${run.memory ? `<h3>Memory at submission</h3>${message(run.memory)}` : ''}
    ${step.instructions ? `<h3>Agent instructions</h3>${message(step.instructions)}` : ''}
    ${step.needs.map(name => {
      const parent = run.nodes[name];
      return `<h3>From ${link(name, 'runs', run.id, name)} ${badge(parent.status)}</h3>` +
        message(parent.verified ? parent.text : parent.error || 'No verified output');
    }).join('')}`;
}
function approval(run, step) {
  if (step.status !== 'awaiting_approval') return '';
  if (run.status === 'paused') return '<p>Resume this run to review the step.</p>';
  const args = {id:run.id, step:step.name};
  return `<div class="decision"><h3>Review before dispatch</h3>
    <p>Check the pinned agent, instructions, message and parent inputs. Denying this step cancels the run.</p>
    ${inputSummary(run, step)}<div class="actions">${btn('approve', 'Approve step', args, 'primary')}
    ${btn('deny', 'Deny and cancel run', args, 'danger')}</div></div>`;
}

function stepDetail(run, step) {
  const args = {id:run.id, step:step.name};
  const config = facts([
    ['Agent', agentLink(step)], ['Model', esc(step.model)], ['Token limit', isModel(step.kind) ? esc(step.budget) : '—'],
    ['Condition', rule(step)], ['Pipeline', esc(step.pipeline || '—')], ['Output commit', esc(step.commit || '—')],
    ['Started', stamp(step.started_at)], ['Finished', stamp(step.finished_at)],
    ['Approval', esc(step.approved_by || (step.approval ? 'Required' : 'Automatic'))],
    ['Reported tokens', tokens([step])], ['Reported cost', cost([step])], ['Attempt', esc(step.attempt_id || '—')],
  ]);
  const output = step.verified ? `<h3>Verified output</h3>${message(step.text)}` :
    (step.status === 'skipped' ? '<p>Skipped because the dependency condition was not met.</p>' : '');
  const tools = (step.verified ? btn('evaluate', 'Evaluate output', args) : '') +
    (terminal(run) ? btn('retry', 'Retry branch', args) : '');
  return panel(`Step · ${step.name}`, error(step.error) + config + approval(run, step) +
    (step.reused_from ? `<p>Reused from ${link(short(step.reused_from), 'runs', step.reused_from, step.name)}</p>` : '') +
    output + nativeLinks(step) + `<div class="actions">${tools}</div>` +
    (step.status !== 'awaiting_approval' ? `<details><summary>Step inputs</summary>${inputSummary(run, step)}</details>` : '') +
    (step.sandbox ? `<details><summary>Sandbox receipt</summary>${receipt(step.sandbox)}</details>` : ''), badge(step.status));
}
function runs(id, name) {
  if (!id) return title('Runs', 'Inspect messages, execution paths and verified output.', newRun()) + panel('Run history', runTable(state.runs));
  const run = findRun(id);
  if (!run) return missing();
  const all = nodes(run);
  const executed = all.filter(n => !n.reused_from);
  const step = name ? all.find(s => s.name === name) :
    all.find(s => s.status === 'awaiting_approval') ||
    all.find(s => ['failed', 'dispatching', 'executing', 'verifying'].includes(s.status)) ||
    (terminal(run) ? all.find(s => !all.some(n => n.needs.includes(s.name))) : all[0]);
  if (!step) return missing();
  const recheck = run.status === 'interrupted' && run.recoverable === true ?
    btn('recover', 'Recheck commits', {id}) : '';
  const control = terminal(run) ? recheck + btn('retry', 'Retry run', {id}) :
    (run.status === 'paused' ? btn('resume', 'Resume', {id}) : btn('pause', 'Pause', {id})) +
    btn('cancel', 'Cancel run', {id}, 'danger');
  return link('← Runs', 'runs') + title(`Run ${short(id)}`, `${run.owner} · ${stamp(run.created_at)}`,
    control + (state.runs.length > 1 ? btn('compare', 'Compare', {id}) : '') +
      newRun({conversation:run.conversation}, 'Follow up')) +
    error(run.error) + panel('Execution DAG',
      `<div class="section-row">${link(run.conversation, 'conversations', run.conversation)}
      ${run.retry_of ? `Retry of ${link(short(run.retry_of), 'runs', run.retry_of)}` : ''}
      <span>${all.filter(n => n.verified).length} / ${all.length} verified</span>
      <span>${tokens(executed)} tokens · ${cost(executed)}</span></div>` +
      message(run.message) + graph(all, run, step.name) +
      `<div class="actions step-list">${all.map(s => `<a ${s === step ? 'aria-current="step"' : ''}
        href="${esc(href('runs', id, s.name))}">${esc(s.name)} ${badge(s.status)}</a>`).join('')}</div>`, badge(run.status)) +
    stepDetail(run, step) + panel('Run activity', `<p class="meta">Run ID ${esc(run.id)} · Request ID ${esc(run.request_id)}</p>` +
      eventTable(state.events.filter(e => e.run_id === run.id)));
}
function approvals() {
  const pending = reviews();
  return title('Approvals', 'Check the inputs of each pending step before authorizing dispatch.') +
    panel('Review queue', pending.length ? table(['Run', 'Conversation', 'Step', 'Agent', 'Status', 'Action'],
      pending.map(({run, step}) => [runLink(run), esc(run.conversation), esc(step.name), agentLink(step),
        badge(run.status), link('Review →', 'runs', run.id, step.name)])) :
      empty('All caught up', 'Approval requests will appear when their inputs are ready.'));
}
function conversations(name) {
  if (!name) {
    const all = sessions();
    return title('Conversations', 'A follow-up message can reuse the most recent DAG.', newRun()) +
      panel('History', all.length ? table(['Conversation', 'Latest message', 'Runs', 'Status', 'Updated'], all.map(c => {
        const history = state.runs.filter(r => r.conversation === c), latest = history[0];
        return [link(c, 'conversations', c), `<span class="clip">${esc(latest?.message || '—')}</span>`,
          history.length, latest ? badge(latest.status) : '—', stamp(latest?.created_at)];
      })) : empty('No conversations', 'Start a run to create your first conversation.', newRun()));
  }
  if (!sessions().includes(name)) return missing();
  const args = {conversation:name};
  const history = state.runs.filter(r => r.conversation === name);
  return link('← Conversations', 'conversations') + title(name, 'Messages and outputs, newest first.',
    btn('remember', 'Add memory', args) + newRun(args, history.length ? 'Follow up' : 'New run')) +
    panel('Conversation memory', memoryTable(state.memory.filter(m => m.conversation === name))) +
    history.map(run => panel(`Run ${short(run.id)}`, `<div class="section-row">${badge(run.status)} ${stamp(run.created_at)}</div>` +
      message(run.message) + nodes(run).filter(s => s.verified && !nodes(run).some(n => n.needs.includes(s.name)))
        .map(s => `<h3>${esc(s.name)}</h3>${message(s.text)}`).join(''), link('Inspect DAG →', 'runs', run.id))).join('');
}
function memoryTable(items) {
  return items.length ? table(['Conversation', 'Key', 'Revision', 'Value', 'Saved', 'Action'], items.map(m => [
    link(m.conversation, 'conversations', m.conversation), esc(m.key), `v${esc(m.revision)}`, message(m.value), stamp(m.created_at),
    btn('remember', 'Revise', {conversation:m.conversation, key:m.key, revision:m.revision}),
  ])) : empty('No saved memory', 'The latest revision of each key is included in future messages.');
}
function models() {
  const steps = state.runs.flatMap(nodes).filter(n => !n.reused_from);
  return title('Models', 'Usage totals include reported values only. A dash means the value is unavailable.',
    link('Configure external model →', 'chat')) +
    panel('Model availability', table(['Model', 'Status', 'Steps started', 'Tokens', 'Cost'], state.models.map(m => {
      const entries = steps.filter(s => s.model === m.id && s.started_at);
      return [esc(m.name || m.id), badge(m.available ? 'online' : 'offline'), entries.length, tokens(entries), cost(entries)];
    }))) + panel('Sandbox broker', facts([['Status', badge(state.broker.online ? 'online' : 'offline')],
      ['Active', esc(state.broker.active ?? '—')]]));
}
function sandboxes() {
  const receipts = state.runs.flatMap(run => nodes(run).filter(step => step.sandbox && !step.reused_from)
    .map(step => ({run, step})));
  return title('Sandboxes', 'Inspect execution and cleanup receipts for each attempt.') +
    (receipts.length ? receipts.map(({run, step}) => panel(`${step.name} · ${short(run.id)}`, receipt(step.sandbox),
      link('Inspect step →', 'runs', run.id, step.name))).join('') :
      empty('No receipts yet', 'Receipts appear after sandbox execution.'));
}
function evaluations() {
  const rows = state.evaluations.map(e => [link(short(e.run_id), 'runs', e.run_id, e.step), esc(e.step),
    message(e.expected), badge(e.passed ? 'passed' : 'failed'), stamp(e.created_at)]);
  return title('Evaluations', 'Check verified output for an exact, case-sensitive phrase.') + panel('Results',
    rows.length ? table(['Run', 'Step', 'Expected text', 'Result', 'Time'], rows) :
      empty('No evaluations', 'Choose a verified step in a run and select Evaluate output.', link('Browse runs →', 'runs')));
}
function governance() {
  return title('Governance', 'Permissions and dispatch policies for this workspace.', link('Review queue →', 'approvals')) +
    panel('Access by identity', `<p>Signed in as <strong>${esc(state.user)}</strong>. MCP clients share one identity.</p>` +
      table(['Access', 'Console reviewer', 'Shared MCP client'], [
        ['Create and revise agents', 'All agents', 'Own agents with no suspended or retired revisions'],
        ['Deploy pipelines', 'All eligible revisions', 'Own active drafts and failed deployments'],
        ['Run workflows', 'Allowed', 'Allowed'],
        ['Pause, resume, cancel and retry runs', 'Allowed', 'Allowed'],
        ['Update memory and evaluate output', 'Allowed', 'Allowed'],
        ['Approve or deny steps', 'Allowed', 'Denied'],
        ['Suspend, reactivate or retire revisions', 'Allowed', 'Denied'],
      ])) +
    panel('Policy by revision', `<p>Every parent must allow its direct child. Approval applies to a specific step and its inputs.
      Token limits apply to language agents.</p>` +
      table(['Revision', 'Owner', 'Status', 'Delegates', 'Approval', 'Token limit'], state.agents.map(a => [
        link(`${a.name} · v${a.revision}`, 'agents', a.name, a.revision), esc(a.owner), badge(a.status),
        a.delegates.includes('*') ? 'Any agent' : esc(a.delegates.join(', ') || 'No agents'),
        a.approval ? 'Required' : 'Automatic', isModel(a.kind) ? esc(a.budget) : '—',
      ])));
}

function measured(rows, key) {
  const known = rows.map(row => row[key]).filter(Number.isFinite);
  return known.length ? known.reduce((sum, n) => sum + n, 0).toLocaleString() : '—';
}
function meanTime(rows, start) {
  const durations = rows.map(row => row.finished_at - row[start]).filter(n => Number.isFinite(n) && n >= 0);
  return durations.length ? `${(durations.reduce((sum, n) => sum + n, 0) / durations.length).toFixed(1)} s` : '—';
}
function metrics() {
  const runs = state.runs;
  const steps = runs.flatMap(nodes).filter(s => !s.reused_from);
  const count = (rows, status) => rows.filter(item => item.status === status).length;
  const rows = state.agents.map(a => {
    const attempts = steps.filter(s => s.agent === a.name && s.revision === a.revision && Number.isFinite(s.started_at));
    if (!attempts.length) return null;
    return [link(`${a.name} · v${a.revision}`, 'agents', a.name, a.revision),
      attempts.length, count(attempts, 'completed'), count(attempts, 'failed'), meanTime(attempts, 'started_at'),
      measured(attempts, 'input_tokens'), measured(attempts, 'output_tokens'), cost(attempts)];
  }).filter(Boolean);
  return title('Metrics', 'Run outcomes and measured usage across all conversations.', link('Run history →', 'runs')) +
    panel('Run outcomes', facts([
      ['Total runs', runs.length], ['Completed', count(runs, 'completed')], ['Failed', count(runs, 'failed')],
      ['Cancelled', count(runs, 'cancelled')], ['Interrupted', count(runs, 'interrupted')],
      ['In progress', runs.filter(r => !terminal(r)).length], ['Retries', runs.filter(r => r.retry_of).length],
      ['Mean run duration', meanTime(runs, 'created_at')],
    ]) + '<p class="meta">Run duration includes queue and approval time. Each retry counts as a separate run.</p>') +
    panel('Resource usage', facts([
      ['Input tokens', measured(steps, 'input_tokens')], ['Output tokens', measured(steps, 'output_tokens')],
      ['Mean step duration', meanTime(steps, 'started_at')], [driver === 'vm' ? 'Local API spend' : 'Reported spend', cost(steps)],
    ]) + `<p class="meta">Check provider billing for actual charges. Hardware costs are excluded.
      Totals omit reused steps. Durations include only steps or runs with both timestamps. A dash means no reported data.</p>`) +
    panel('Agent executions', rows.length ?
      table(['Revision', 'Started', 'Completed', 'Failed', 'Mean duration', 'Input tokens', 'Output tokens', 'API cost'], rows)
      : empty('No executions', 'Start a run to see measured usage.'));
}

// Model chat uses a separate, bounded snapshot. Keep drafts and authentication out of the URL.
let chatSnapshot, chatRequest = 0, sending = false, delivery, progressPending;
const chatDrafts = new Map(), chatTeams = new Map(), pendingTurns = new Map();
function clearChat() {
  chatRequest++;
  chatSnapshot = delivery = undefined;
  pendingTurns.clear();
  chatDrafts.clear();
  chatTeams.clear();
  sending = false;
}

async function refreshChat() {
  const [page, id = ''] = route();
  if (!state || page !== 'chat') return;
  const sequence = ++chatRequest;
  const current = () => sequence === chatRequest && route()[0] === 'chat' && (route()[1] || '') === id;
  try {
    const data = await call('chat_state', id ? {conversation:id} : {});
    if (!current()) return;
    if (id !== (data.conversation?.id || '')) throw Error('Conversation unavailable.');
    if (id !== chatSnapshot?.id || JSON.stringify(data) !== JSON.stringify(chatSnapshot?.data)) {
      chatSnapshot = {id, data};
      render();
    }
  } catch (err) {
    if (!current() || err === changed) return;
    chatSnapshot = {id, problem:err.message};
    render();
  }
}

// The full snapshot also catches changes to the shared connection, other chats and saved agents.
// Between full snapshots, poll only the active turn. Never apply a late reply after navigation.
async function refreshProgress() {
  if (document.hidden || !state || route()[0] !== 'chat') return;
  main.querySelectorAll('[data-elapsed]').forEach(el => { el.textContent = duration(+el.dataset.elapsed); });
  const {id, data} = chatSnapshot || {};
  const turns = data?.conversation?.turns, last = turns?.at(-1);
  if (!last || !data.connections || terminal(last) || route()[1] !== id || (route()[2] && route()[2] !== last.id) ||
      progressPending || busy || refreshing) return;
  const sequence = chatRequest;
  progressPending = true;
  try {
    const turn = await call('chat_progress', {conversation:id, id:last.id});
    if (turn.id !== last.id || data !== chatSnapshot?.data || sequence !== chatRequest ||
        route()[1] !== id || route()[0] !== 'chat') return;
    if (terminal(turn)) return await refreshChat();
    if (JSON.stringify(last) === JSON.stringify(turn)) return;
    turns[turns.length - 1] = turn;
    const preview = $('#chat-preview');
    if (preview && turn.preview && JSON.stringify({...last, preview:turn.preview}) === JSON.stringify(turn)) {
      preview.textContent = turn.preview;
    } else render();
  } catch {
    // call() clears denied sessions. The full refresh handles transient errors and older servers.
  } finally {
    progressPending = false;
  }
}

function duration(start, finish = Date.now() / 1000) {
  const seconds = Math.max(0, Math.floor(finish - start));
  if (seconds < 60) return seconds + 's';
  return Math.floor(seconds / 60) + 'm ' + (seconds % 60) + 's';
}

function elapsed(start, finish, svg = false) {
  if (!Number.isFinite(start)) return '';
  const done = Number.isFinite(finish);
  const value = duration(start, done ? finish : undefined);
  const attr = done ? '' : `data-elapsed="${start}"`;
  return svg ? `<text x="168" y="63" class="node-duration" text-anchor="end" ${attr}>${value}</text>` :
    `<span class="duration" ${attr}>${value}</span>`;
}

function chatUsage(usage) {
  if (!usage?.calls) return '';
  const partial = usage.reported < usage.calls;
  const price = Number.isFinite(usage.cost_usd) ?
    usage.cost_usd.toLocaleString('en-US', {style:'currency', currency:'USD', maximumFractionDigits:8}) : '';
  return `<div class="chat-usage">
    ${usage.reported ? `<span><b>${esc(usage.input_tokens.toLocaleString())}</b> input tokens</span>
      <span><b>${esc(usage.output_tokens.toLocaleString())}</b> output tokens</span>` : '<span>Token counts unavailable</span>'}
    ${price && usage.reported ? `<span>Estimated cost <b>${esc(price)}</b></span>` : '<span>Cost unavailable</span>'}
    ${partial ? `<span>Partial usage · ${esc(usage.reported)} of ${esc(usage.calls)} calls reported</span>` : ''}
  </div>`;
}

const exampleMessage = 'Start with one analyst. Use Python to sum 4, 7 and 9 and save the result in report.txt. ' +
  'Then have the analyst delegate to a reviewer to check the file and confirm the sum.';
const limits = {
  budget:['Model calls per turn', 3, 80, 24],
  steps:['Steps per specialist', 1, 12, 6],
  depth:['Extra rounds', 0, 3, 2],
  retries:['Correction retries', 0, 2, 1],
  timeout:['Turn timeout (seconds)', 60, 3600, 1200],
  sandbox_timeout:['Sandbox timeout (seconds)', 1, 300, 60],
};

function roleModels(text) {
  if (!text.trim()) return {};
  let models;
  try { models = JSON.parse(text); }
  catch { throw Error('Enter a JSON object mapping each role to a served model ID.'); }
  if (!models || typeof models !== 'object' || Array.isArray(models) || Object.keys(models).length > 16 ||
      Object.entries(models).some(([k,v]) => k === 'dispatch' || !/^[a-z][a-z0-9-]{0,15}$/.test(k) || k.endsWith('-') ||
        typeof v !== 'string' || !v.trim())) {
    throw Error('Use up to 16 lowercase role names and a model ID in quotes for each role.');
  }
  return models;
}

function connectionLibrary() {
  const {connection, connections} = chatSnapshot.data;
  showDialog('Saved connections', `
    <p>The active model is shared across Console and MCP. A switch affects new messages only.</p>
    <div class="library-actions">${btn('chat-new-profile', 'Add connection', {}, 'primary', 'plus')}</div>
    <div class="chat-library">${connections.map(profile => {
      const active = profile.revision === connection?.revision;
      const ref = {revision:profile.revision};
      const needsKey = !profile.ready && profile.authenticated && !profile.mounted;
      return `<section>
        <div class="heading"><h3>${esc(profile.name)}</h3>${badge(!profile.ready ? 'offline' : active ? 'active' : 'ready')}</div>
        <strong>${esc(profile.model)}</strong><p>${esc(profile.endpoint)}</p>
        <small>${profile.stream ? 'Streaming' : 'Full response'} · ${profile.autonomous ? 'Autonomous agents' : 'Text only'}</small>
        ${needsKey ? '<small>Reconnect with your API key to use this profile.</small>' : ''}
        <div class="actions">${!active && !needsKey ? btn('chat-activate', 'Use model', ref, 'primary') : ''}
          ${btn('chat-edit-profile', profile.ready ? 'Edit' : 'Reconnect', ref)}
          ${active ? btn('disconnect-model', 'Disconnect', ref) : btn('chat-delete-profile', 'Delete', ref, 'danger')}</div>
      </section>`;
    }).join('')}</div>`, '', true);
}

function changeProfile(action, revision) {
  const profile = chatSnapshot.data.connections.find(p => p.revision === revision);
  if (!profile) return toast('Saved connections changed. Reopen the list.');
  if (action === 'chat-edit-profile') return configureChat(profile);
  const removing = action === 'chat-delete-profile';
  form((removing ? 'Delete ' : 'Use ') + profile.name + '?',
    removing ? '<p>This removes the saved connection. Conversation history stays available.</p>' :
      `<p>New messages from Console and MCP will go to ${esc(profile.model)} at ${esc(profile.endpoint)}.
        Existing conversations stay bound to their original model and endpoint.</p>`,
    removing ? 'Delete connection' : 'Use model', async () => {
      await call(removing ? 'chat_delete_connection' : 'chat_use_connection', {revision});
      modal.close();
      toast(removing ? 'Connection deleted' : 'Active model changed');
      await refreshChat();
    }, false, removing);
}

function configureChat(settings) {
  const {sandbox, connections} = chatSnapshot.data;
  form(settings ? 'Model settings' : 'Connect an external model', `
    <div class="model-options">
      <section>
        <h3>Connection</h3>
        <label>Connection name<input name="name" maxlength="64" required placeholder="Team model"
          value="${esc(settings?.name)}"></label>
        ${settings && connections ? '<small>Change the name to save a separate profile.</small>' : ''}
        <label>HTTPS endpoint<input name="endpoint" type="url" required maxlength="512" pattern="https://.+"
          autocapitalize="off" spellcheck="false" placeholder="https://inference.example.org/v1/chat/completions"
          value="${esc(settings?.endpoint)}"></label>
        <small>Use a Chat Completions endpoint reachable from Agent Manager.</small>
        <label>Served model ID<input name="model" required maxlength="128" autocapitalize="off" spellcheck="false"
          placeholder="Exact model name on the server" value="${esc(settings?.model)}"></label>
        <label>API key ${settings?.authenticated && !settings?.mounted ? '(re-enter to save)' : '(optional)'}<input name="api_key" type="password" autocomplete="new-password" maxlength="4096"
          placeholder="${settings?.authenticated && !settings?.mounted ? 'Re-enter the key to authenticate' : 'Bearer token'}">
          <small>A key entered here stays in Manager memory until restart.</small></label>
        <label class="check"><input type="checkbox" name="mounted" ${settings?.mounted ? 'checked' : ''}>
          Use a mounted Kubernetes Secret</label>
        <small>Use the exact endpoint and model configured by the operator.</small>
        ${connections ? `<label class="check"><input type="checkbox" name="stream" ${settings?.stream ? 'checked' : ''}>
          Stream final responses</label>
        <small>Use a Chat Completions service that supports streaming and usage reporting.</small>
        <fieldset class="chat-pricing"><legend>USD per million tokens</legend>
          <div class="pair">${['input', 'output'].map(side =>
            `<label>${side === 'input' ? 'Input' : 'Output'} price<input type="number" min="0" max="1000000000" step="any"
              name="${side}_price" value="${esc(settings?.[side + '_price'])}" placeholder="Optional"></label>`).join('')}</div>
          <small>Enter both rates for a cost estimate across roles. Leave both blank to omit cost.</small>
        </fieldset>` : ''}
      </section>
      <section>
        <h3>Agent execution</h3>
        <label>Maximum agents per plan<input name="max_agents" type="number" required min="1" max="8"
          value="${esc(settings?.max_agents ?? 4)}"></label>
        <label class="check"><input type="checkbox" name="autonomous" ${settings?.autonomous ? 'checked' : ''}>
          Autonomous agents</label>
        <small>Recommended for multi-step tasks. Agents can use MCP tools and delegate work to new specialists.</small>
        <label class="check"><input type="checkbox" name="code" ${settings?.code && sandbox ? 'checked' : ''}>
          Allow Python and shell in sandboxes</label>
        <small id="code-help"></small>
        <fieldset class="chat-limits">
          <legend>Execution limits</legend>
          <div class="pair">${Object.entries(limits).map(([name,[title,min,max,value]]) =>
            `<label>${title}<input required type="number" name="${name}" min="${min}" max="${max}"
              value="${esc(settings?.[name] ?? value)}"></label>`).join('')}</div>
        </fieldset>
        <details class="role-models">
          <summary>Models by role</summary>
          <label>Model overrides (JSON)
            <textarea name="models" rows="3" maxlength="4096" autocapitalize="off" spellcheck="false"
              placeholder='{"reviewer":"my-review-model"}'>${esc(Object.keys(settings?.models || {}).length ?
                JSON.stringify(settings.models, null, 2) : '')}</textarea></label>
          <small>Use the same endpoint for all roles, including planner and assistant. Other roles use the default model.</small>
        </details>
        <p class="mounted-note">A mounted Secret only allows the configured model.</p>
      </section>
    </div>
    <p>Testing sends a small request and may incur charges. Saving updates the shared chat connection.</p>`,
    'Test & save', async data => {
      modal.querySelector('[name=api_key]').value = '';
      if (data.api_key && window.isSecureContext === false) {
        throw Error('Use HTTPS or open Console on localhost before entering an API key.');
      }
      const button = modal.querySelector('[type=submit]');
      button.textContent = 'Testing…';
      try {
        const payload = {...data, max_agents:Number(data.max_agents)};
        if (connections) {
          if (settings?.authenticated && !settings?.mounted && !data.mounted && !data.api_key) {
            throw Error('Re-enter the API key to save or create a new connection.');
          }
          const editing = settings?.name === data.name.trim();
          if (!editing && connections.some(p => p.name === data.name.trim())) {
            throw Error('That profile already exists. Edit it from Saved connections.');
          }
          payload.revision = editing ? settings.revision : null;
          payload.stream = Boolean(data.stream);
          if (Boolean(data.input_price) !== Boolean(data.output_price)) throw Error('Enter both rates or leave both blank.');
          for (const field of ['input_price','output_price']) {
            if (payload[field]) payload[field] = Number(payload[field]);
            else delete payload[field];
          }
        }
        if (payload.mounted) payload.mounted = true;
        if (data.autonomous) {
          payload.autonomous = true;
          payload.code = Boolean(data.code && sandbox && chatSnapshot?.data?.sandbox);
          if (data.code && !payload.code) throw Error('Sandbox unavailable. Reopen model settings to check.');
          for (const [name,[,,,fallback]] of Object.entries(limits)) payload[name] = Number(data[name] ?? fallback);
          payload.models = roleModels(data.models || '');
        }
        await call('chat_connect', payload);
        modal.close();
        toast('Model connected');
        await refreshChat();
      } finally {
        button.textContent = 'Test & save';
      }
    }, true);
  const fields = modal.querySelector('form').elements;
  function sync() {
    const autonomous = fields.autonomous.checked, mounted = fields.mounted.checked;
    fields.api_key.disabled = mounted;
    if (mounted) fields.api_key.value = '';
    fields.code.disabled = !sandbox || !autonomous;
    if (fields.code.disabled) fields.code.checked = false;
    $('#code-help').textContent = !sandbox ? 'Sandbox execution is unavailable on this deployment.' :
      !autonomous ? 'Enable autonomous agents to allow code execution.' :
      'This lets agents run generated code. Project readers can see saved files and logs.';
    const execution = $('.chat-limits');
    execution.hidden = execution.disabled = !autonomous;
    fields.sandbox_timeout.disabled = !fields.code.checked;
    $('.role-models').hidden = fields.models.disabled = !autonomous || mounted;
    $('.mounted-note').hidden = !autonomous || !mounted;
  }
  for (const name of ['autonomous', 'mounted', 'code']) fields[name].onchange = sync;
  sync();
}

const firstTools = {
  text:'Text', read_file:'Read a file', write_file:'Write a file', run_python:'Run Python', run_shell:'Run shell',
};
const selectedTeam = () => chatTeams.get(chatSnapshot.id) || [];
function blockedAgent(agent) {
  const {connection, sandbox} = chatSnapshot.data;
  if (!agent) return 'Agent changed. Remove and reselect it.';
  if (!connection?.ready || !connection.autonomous) return 'Connect a model with autonomous agents enabled.';
  if (agent.tool !== 'text' && connection.steps < 2) return 'Allow at least two steps per agent.';
  if (agent.tool.startsWith('run_') && (!connection.code || !sandbox)) return 'Sandbox execution required.';
  return '';
}

function teamProblem(team) {
  const {agents, connection} = chatSnapshot.data;
  if (team.length > connection?.max_agents) return 'Remove agents to meet the current model limit.';
  for (const ref of team) {
    const reason = blockedAgent(agents?.find(a => a.name === ref.name && a.revision === ref.revision));
    if (reason) return reason;
  }
  return '';
}

function teamEditor() {
  const team = selectedTeam();
  if (!chatSnapshot.data.agents) return '';
  return `<div class="team-editor">
    <div class="heading"><h3>${team.length ? 'Run in order' : 'Automatic planning'}</h3>
      ${btn('chat-agents', 'Agent library', {}, '', 'agents')}</div>
    ${team.length ? `<ol>${team.map(({name}, i) => `<li>
      <strong>${i+1}. ${esc(name)}</strong>
      ${i ? `<button type="button" data-action="chat-earlier" data-index="${i}" aria-label="Move ${esc(name)} earlier">←</button>` : ''}
      <button type="button" data-action="chat-remove" data-index="${i}" aria-label="Remove ${esc(name)}">×</button>
    </li>`).join('')}</ol>
    <small>Each agent receives the previous output. Clear the list to let the model plan and delegate.</small>
    ${error(teamProblem(team))}` : '<small>Let the model choose the agents or pick a sequence from the library.</small>'}
  </div>`;
}

function agentLibrary() {
  const {agents, connection} = chatSnapshot.data;
  const team = selectedTeam();
  function cards(builtin) {
    const rows = agents.filter(a => a.builtin === builtin);
    if (!rows.length) return '';
    return `<h3>${builtin ? 'Built-in templates' : 'Saved agents'}</h3><div class="chat-library">${rows.map(agent => {
      const ref = {revision:agent.revision, name:agent.name};
      const blocked = blockedAgent(agent);
      const rank = team.findIndex(a => a.name === agent.name);
      const full = team.length >= connection?.max_agents;
      return `<section>
        <div class="heading"><h3>${esc(agent.name)}</h3><span class="tool-label">${esc(firstTools[agent.tool])}</span></div>
        <p>${esc(agent.instructions)}</p>
        ${blocked ? `<small>${esc(blocked)}</small>` : ''}
        <div class="actions">
          ${rank >= 0 ? btn('chat-unpick', 'Remove step ' + (rank+1), {index:rank}) :
            !blocked && !full ? btn('chat-pick','Add',ref,'primary','plus') : ''}
          ${btn('chat-edit-agent', builtin ? 'Customize' : 'Edit', ref)}
          ${builtin ? '' : btn('chat-delete-agent', 'Delete', ref, 'danger')}
        </div>
      </section>`;
    }).join('')}</div>`;
  }
  showDialog('Agent library', `<p>Create a specialist or use a built-in template. Each role runs in a native pipeline.</p>
    <div class="library-actions">
      ${btn('chat-new-agent', 'Create agent', {}, '', 'plus')}
      ${btn('close', 'Done', {}, 'primary')}
    </div>
    <div class="team-status" role="status">${team.length ?
      `${team.map(a => esc(a.name)).join(' → ')} · ${team.length} of ${esc(connection?.max_agents)} roles` :
      'Automatic planning'}</div>${cards(false)}${cards(true)}`, '', true);
}

function editAgent(action, {name, revision}) {
  const agent = chatSnapshot.data.agents.find(a => a.name === name && a.revision === revision);
  if (!agent && action !== 'chat-new-agent') return toast('Agent changed. Reopen the library.');
  if (action === 'chat-delete-agent') {
    return form(`Delete ${name}?`, '<p>Existing output commits and conversation history will remain available.</p>',
      'Delete agent', async () => {
        await call('chat_delete_agent', {name, revision});
        await refreshChat();
        if (modal.open && chatSnapshot?.data) agentLibrary();
      }, false, true);
  }
  const edit = agent && !agent.builtin;
  form(edit ? 'Edit agent' : agent ? 'Customize template' : 'Create agent', `
    <label>Role name<input name="name" required maxlength="16" autocapitalize="off"
      pattern="[a-z][a-z0-9\\-]{0,15}" placeholder="analyst-east" ${edit ? `readonly value="${esc(name)}"` : ''}></label>
    <small>Use lowercase letters, digits and hyphens. Begin with a letter and end with a letter or digit.</small>
    <label>First action<select name="tool">${Object.entries(firstTools).map(([key, text]) =>
      selection(key, text, agent?.tool)).join('')}</select></label>
    <label>Instructions<textarea required rows="5" name="instructions" maxlength="1000"
      placeholder="Describe one short task and any required files.">${esc(agent?.instructions)}</textarea></label>
    <p>Agents are shared in this project. Keep secrets out of instructions.</p>`,
    'Save agent', async data => {
      if (edit) data.revision = revision;
      if (data.name.endsWith('-') || ['planner', 'assistant', 'dispatch'].includes(data.name)) {
        throw Error('Choose a role name without a trailing hyphen. Planner, assistant and dispatch are reserved.');
      }
      await call('chat_save_agent', data);
      await refreshChat();
      if (modal.open && chatSnapshot?.data) agentLibrary();
    });
}

function changeTeam(action, {index, name, revision}) {
  if (sending) return;
  const team = selectedTeam().slice();
  if (action === 'chat-pick') {
    const agent = chatSnapshot.data.agents.find(a => a.name === name && a.revision === revision);
    if (blockedAgent(agent) || team.length >= chatSnapshot.data.connection.max_agents ||
        team.some(a => a.name === name)) return agentLibrary();
    team.push({name, revision});
  } else if (action === 'chat-earlier') {
    team.splice(+index - 1, 0, team.splice(+index, 1)[0]);
  } else team.splice(+index, 1);
  chatTeams.set(chatSnapshot.id, team);
  render();
  if (modal.open) agentLibrary();
}

function chatFiles(node) {
  if (node.status !== 'completed' || !node.files?.length || !node.commit || !node.pipeline) return '';
  const base = `${project}/repos/${encodeURIComponent(node.pipeline)}/commit/${encodeURIComponent(node.commit)}/`;
  // Console's file preview takes the full path as one URL segment.
  const files = node.files.filter(name => typeof name === 'string' && !/[\\/]/.test(name) && !/^\.*$/.test(name));
  if (!files.length) return '';
  return `<h3>Artifacts in this commit</h3><div class="chat-files actions">
    ${files.map(file => external(base + encodeURIComponent('artifacts/' + file), file)).join('')}</div>`;
}

function activity(items) {
  return `<ol class="chat-events scroll">${items.slice().reverse().map(item => `<li>${esc(item)}</li>`).join('')}</ol>`;
}

function chatDag(id, turn, selected, roundId) {
  const archived = turn.rounds?.find(r => String(r.round) === roundId);
  if (roundId && !archived) return error('This round is unavailable.') + link('Show current round', 'chat', id, turn.id);
  const snapshot = archived || turn;
  if (!snapshot.nodes.length) return '<p role="status">Waiting for the planning pipeline…</p>';
  const steps = snapshot.nodes.map(node => ({...node, agent:node.model || node.pipeline || 'Awaiting pipeline'}));
  const node = steps.find(s => s.name === selected) || steps.find(s => tone(s.status) === 'live') ||
    steps.find(s => s.status === 'failed') || steps.at(-1);
  const dag = graph(steps, null, node.name, name =>
    archived ? href('chat', id, turn.id, name, roundId) : href('chat', id, turn.id, name));
  const progress = steps.filter(s => s.status === 'completed').length;
  const rounds = turn.rounds?.length ? `<label class="round-select">View
    <select id="chat-round" data-turn="${esc(turn.id)}">${selection('', `Round ${turn.round} · latest`, roundId || '')}
      ${turn.rounds.map(r => selection(String(r.round), `Round ${r.round} · archived`, roundId)).join('')}</select></label>` : '';
  return `<div class="heading"><h2>Pipeline DAG</h2>${rounds}
      <span class="meta" role="status">${progress} of ${steps.length} completed</span></div>
    ${dag}
    <div class="chat-step">
      <div class="section-row"><strong>${esc(node.name)}</strong> ${badge(node.status)}
        ${elapsed(node.started_at, node.finished_at)}
        <span>${node.needs.length ? 'After ' + esc(node.needs.join(', ')) : 'Conversation input'}</span></div>
      ${node.model ? `<p class="chat-role">${icon('models')} ${esc(node.model)}</p>` : ''}
      ${chatUsage(node.usage)}
      <p>${esc(node.pipeline)}${node.commit ? ' · Commit ' + esc(node.commit) : ''}</p>
      ${nativeLinks({...node, verified:node.status === 'completed'})}
      ${chatFiles(node)}
      ${node.activity?.length ? '<h3>Agent activity</h3>' + activity(node.activity) : ''}
      ${node.logs?.length ? `<h3>Execution logs</h3><pre class="chat-logs scroll">${esc(node.logs.join('\n'))}</pre>` : ''}
      ${node.text ? '<h3>Step output</h3>' + message(node.text) : ''}
    </div>`;
}

function turnProgress(turn) {
  const usage = Number.isInteger(turn.calls) && turn.budget ?
    `<span class="chat-count">${esc(turn.calls)} / ${esc(turn.budget)} model calls</span>` : '';
  const recent = turn.events?.at(-1);
  if (!usage && !turn.round && !recent && !turn.created_at) return '';
  return `<div class="chat-progress">
    <div class="section-row" role="status">${icon('activity')}
      ${turn.round ? `<strong>Round ${esc(turn.round)}</strong>` : ''}${usage}
      ${elapsed(turn.created_at, turn.finished_at)}
      ${!terminal(turn) && turn.deadline ? `<span>Deadline ${stamp(turn.deadline)}</span>` : ''}
      ${recent ? `<span>${esc(recent)}</span>` : ''}</div>
    ${chatUsage(turn.usage)}
    ${turn.agents?.length ? `<p>Fixed agent sequence · ${turn.agents.map(a => esc(a.name)).join(' → ')}</p>` : ''}
    ${turn.paused && !terminal(turn) ? '<p>Current actions may finish. Further work waits until you resume. The deadline still applies.</p>' : ''}
    ${turn.events?.length > 1 ? `<details id="chat-activity">
      <summary>All activity (${turn.events.length})</summary>${activity(turn.events)}</details>` : ''}
  </div>`;
}

function turnControl(id, turn, ready, latest) {
  const data = {conversation:id, id:turn.id};
  if (turn.status === 'cancelling') return '<span role="status">Stopping work…</span>';
  if (!terminal(turn) && latest) {
    const control = turn.paused ? btn('chat-resume', 'Resume', data, 'primary', 'runs') :
      btn('chat-pause', 'Pause', data, '', 'pause');
    return control + btn('chat-cancel', 'Terminate', data, 'danger');
  }
  if (!ready) return '';
  return (latest && turn.status !== 'completed' ? btn('chat-retry', 'Retry turn', data, '', 'runs') : '') +
    (turn.can_branch ? btn('chat-branch', 'Branch', data, '', 'branch') : '') +
    (turn.can_replay ? btn('chat-replay', 'Replay', data, '', 'replay') : '');
}

const targetModel = profile => `${profile.name} · ${profile.model} at ${profile.endpoint}`;

// A revision identifies the confirmed provider. The logical request survives a reconnect.
async function repeatTurn(action, ref, profile) {
  const current = chatSnapshot?.data?.connection;
  if (!current?.ready) throw Error('Reconnect the model before continuing.');
  if (current.revision !== profile.revision &&
      !confirm(`The shared connection changed. Continue with ${targetModel(current)}?`)) return;
  const identity = JSON.stringify([action, ref]);
  if (!pendingTurns.has(identity)) pendingTurns.set(identity, newId());
  const result = await call(action, {...ref, request_id:pendingTurns.get(identity), revision:current.revision});
  pendingTurns.delete(identity);
  return result;
}

function forkChat(action, {conversation, id}) {
  const replay = action === 'chat-replay', profile = chatSnapshot.data.connection;
  const turn = chatSnapshot.data.conversation.turns.find(t => t.id === id);
  if (!turn || !profile?.ready) return;
  const note = replay ? 'A new DAG will rerun this message from the preceding checkpoint using the current settings.' :
    'Start a separate DAG from this completed turn. The new chat inherits history and agent state up to this point.';
  form(replay ? 'Replay this message?' : 'Branch from this turn', `
    <p>${note} This starts new work and may incur model charges.</p>
    <p>${esc(targetModel(profile))}</p>
    <h3>Original message</h3>${message(turn.message)}
    ${replay ? '' : '<label>New message<textarea required rows="4" name="message" maxlength="4000"></textarea></label>'}`,
    replay ? 'Replay in new chat' : 'Start branch', async data => {
      const result = await repeatTurn(replay ? 'chat_replay' : 'chat_branch', {conversation, id, ...data}, profile);
      if (result && route()[0] === 'chat' && route()[1] === conversation) {
        finish(replay ? 'Replay started' : 'Branch started', 'chat', result.conversation);
      }
    });
}

function chatControl(action, {conversation, id}) {
  const retry = action === 'chat-retry';
  const profile = chatSnapshot.data.connection;
  if (retry && !profile?.ready) return;
  const note = retry ? 'This starts a new attempt using the same message and the current model settings. Previous work may have completed. Repeating it may incur charges.' :
    'Cancel the active turn and stop pending agents. Model calls already sent may still finish and incur charges.';
  form(`${retry ? 'Retry' : 'Cancel'} turn ${short(id)}?`, `<p>${note}</p>` +
    (retry ? `<p>${esc(targetModel(profile))}</p>` : ''),
    retry ? 'Start retry' : 'Confirm cancellation', async () => {
      const result = retry ? await repeatTurn('chat_retry', {conversation, id}, profile) :
        await call('chat_cancel', {conversation, id});
      if (retry && !result) return;
      modal.close();
      if (route()[0] !== 'chat' || route()[1] !== conversation) return;
      if (retry) go('chat', result.conversation);
      toast(retry ? 'New attempt started' : 'Cancellation requested');
      await refreshChat();
    }, false, !retry);
}

function chat(id = '', turnId, selected, roundId) {
  if (chatSnapshot?.id !== id) return '<p role="status">Loading model chat…</p>';
  if (chatSnapshot.problem) {
    return empty('Could not load model chat', chatSnapshot.problem, link('Open model chat', 'chat') + btn('refresh', 'Retry'));
  }
  const {connection, connections, conversations, conversation, sandbox} = chatSnapshot.data;
  const turns = conversation?.turns || [], latest = turns.at(-1);
  const turn = turnId ? turns.find(t => t.id === turnId) : latest;
  const active = latest && !terminal(latest);
  const ready = connection?.ready;
  const controls = (connections ? btn('chat-connections', 'Saved connections', {}, '', 'models') : '') +
    (!ready && chatSnapshot.data.agents ? btn('chat-agents', 'Agent library', {}, '', 'agents') : '') +
    (ready ? btn('connect-model', 'Model settings') : '') +
    (!connections && connection ? btn('disconnect-model', 'Disconnect', {}, '', 'models') : '') +
    (id ? `<a href="#chat" class="button primary">${icon('plus')}New chat</a>` : '');
  const history = conversations.map(c => `<a href="${esc(href('chat', c.id))}" ${id === c.id ? 'aria-current="page"' : ''}>
    <span>${esc(c.title)}</span>${badge(c.status)}</a>`).join('');
  const settings = connection ? `<div class="chat-model">${icon('models')}<strong>${esc(connection.name)}</strong>
    ${badge(ready ? 'online' : 'offline')}<p>${esc(connection.model)} · up to ${esc(connection.max_agents)} agents</p>
    <small>${esc(connection.endpoint)}</small>
    ${connection.autonomous ? `<div class="chat-mode">${icon('agents')} Autonomous agents</div>
       <p>${esc(connection.budget)} calls per turn · ${esc(connection.depth)} extra rounds</p>
      <p>${connection.code ? sandbox ? 'Python and shell enabled' : 'Sandbox unavailable' : 'Code execution off'}</p>` : ''}
    ${connection.stream ? '<small>Response streaming enabled</small>' : ''}
    </div>` : '';
  const memory = Object.entries(conversation?.memory || {});
  const notes = memory.length ? `<details id="chat-memory"><summary>Current conversation memory (${memory.length})</summary>
    ${facts(memory.map(([name,value]) => [name,esc(value)]))}</details>` : '';
  const demo = !id && connection?.autonomous && connection?.code && sandbox && connection.max_agents > 1 &&
    connection.depth && connection.steps > 1 ?
    btn('chat-example', 'Load example', {}, '', 'sandboxes') : '';
  const intro = ready ? empty('What would you like to work on?',
    'Send a message to start a new DAG. Your model will plan the steps, and Pachyderm will run each agent in its own pipeline.', demo) : '';
  const source = conversation?.source;
  const timeline = turn ? `
    <div class="heading"><h2>Turn ${esc(short(turn.id))} ${badge(turn.paused && !terminal(turn) ? 'paused' : turn.status)}</h2>
      <div class="actions">${turnControl(id, turn, ready, turn === latest)}${external(project, 'Project DAG')}</div></div>
    <div class="chat-prompt">${esc(turn.message)}</div>
    ${error(turn.error)}
    ${turnProgress(turn)}
    ${turn.answer ? `<div class="chat-answer"><h3>${roundId ? 'Final response for this turn' : 'Response'}</h3><div>${esc(turn.answer)}</div></div>` :
      turn.preview && !terminal(turn) ? `<div class="chat-answer preview"><h3>Streaming response · pending verification</h3><div id="chat-preview">${esc(turn.preview)}</div></div>` : ''}
    ${turn.nodes.length || !terminal(turn) ? chatDag(id, turn, selected, roundId) : ''}` :
    turnId ? empty('Turn unavailable', 'Only recent turns are shown.', link('Latest turn', 'chat', id)) : intro;
  const selector = turns.length > 1 ? `<label class="chat-turn">Recent messages
      <select id="chat-turn">${turns.map(t => selection(t.id, `${short(t.id)} · ${t.message.slice(0, 70)}`, turn?.id)).join('')}</select>
    </label>` : '';
  const composer = ready && turn === latest ? `<form id="chat-compose" data-conversation="${esc(id)}">
    <label>${id ? 'Follow up on this DAG' : 'Message'}<textarea rows="3" name="message" maxlength="4000" required
      placeholder="Ask your model to plan and delegate a task…" ${sending ? 'readonly' : ''}></textarea></label>
    <div class="chat-send">
      <small>Use synthetic data. Messages and results are shared with the model service and project readers.</small>
      <button class="primary" type="submit" ${sending || active || teamProblem(selectedTeam()) ? 'disabled' : ''}>
        ${sending ? 'Sending…' : active ? 'Running…' : 'Send message'}</button>
    </div></form>` : '';
  return title('Model chat', 'Each chat keeps one DAG. Follow-ups create new commits.', controls) +
    `<div class="chat-layout"><aside class="panel">${settings}<h2>Chats</h2>
      <div class="chat-history scroll">${history || '<p>New chats appear here.</p>'}</div>
    </aside><section class="panel chat-workspace">
      ${!ready ? empty('Connect your model', 'Add a model endpoint to plan and run agents from Console.',
        btn('connect-model', 'Connect model', {}, 'primary', 'models')) : ''}
      ${source ? `<p>${source.mode === 'branch' ? 'Branched' : 'Replayed'} from ${link('turn ' + short(source.id), 'chat', source.conversation, source.id)}</p>` : ''}
      ${selector}${timeline}${notes}
      ${turn !== latest ? link('Return to latest message →', 'chat', id) : ''}
      ${composer ? teamEditor() + composer : ''}
    </section></div>`;
}

async function sendChat(id, text) {
  // Retry the same uncertain delivery with the same id, never a second reservation.
  const agents = selectedTeam(), connection = chatSnapshot.data.connection;
  if (teamProblem(agents)) return;
  const identity = JSON.stringify([id, text, agents]);
  if (delivery?.identity !== identity || delivery.revision !== connection.revision) {
    const draft = chatDrafts.get(id);
    if (draft?.revision && draft.revision !== connection.revision &&
        !confirm(`The shared connection changed. Send this draft to ${connection.model} at ${connection.endpoint}?`)) return;
    delivery = {identity, key:delivery?.identity === identity ? delivery.key : newId(), revision:connection.revision};
  }
  sending = true;
  render();
  const epoch = generation;
  try {
    const result = await call('chat_send', {conversation:id, request_id:delivery.key, message:text, revision:delivery.revision,
      ...(agents.length ? {agents} : {})});
    delivery = undefined;
    chatDrafts.delete(id);
    chatTeams.delete(id);
    if (route()[0] !== 'chat' || (route()[1] || '') !== id) return;
    const draft = $('#chat-compose textarea');
    if (draft) draft.value = '';
    if (id !== result.conversation || route()[2]) go('chat', result.conversation);
    await refreshChat();
  } finally {
    if (epoch === generation) {
      sending = false;
      render();
    }
  }
}

const pages = {
  overview, chat, agents, workflows, runs, approvals, conversations, models, sandboxes, evaluations, governance, metrics,
  memory: () => title('Memory', 'Versioned values scoped to a conversation.', btn('remember', 'Add memory', {}, 'primary', 'plus')) +
    panel('Revision history', memoryTable(state.memory)),
  activity: () => title('Activity', 'Manager events from Console, MCP and the execution service.') +
    panel('Event log', eventTable(state.events)),
};
const missing = () => empty('Unavailable', 'This page or record is unavailable in the current workspace.', link('Overview →', 'overview'));

function showDialog(heading, body, submit = '', wide = false, danger = false) {
  modal.classList.toggle('wide', wide);
  modal.innerHTML = `<form>
    <div class="heading"><h2 id="dialog-title">${esc(heading)}</h2>${btn('close', 'Close')}</div>
    ${body}<div role="alert" class="error" id="problem"></div>
    ${submit ? `<div class="actions form-actions">${btn('close', 'Cancel')}
      <button type="submit" class="${danger ? 'danger' : 'primary'}">${esc(submit)}</button></div>` : ''}</form>`;
  if (!modal.open) modal.showModal();
  modal.scrollTop = 0;
  modal.querySelector('input:not([readonly]), select, textarea')?.focus();
}
function form(heading, body, submit, handle, wide, danger) {
  showDialog(heading, body, submit, wide, danger);
  modal.querySelector('form').onsubmit = event => {
    event.preventDefault();
    const data = Object.fromEntries(new FormData(event.currentTarget));
    perform(() => handle(data));
  };
}
const words = s => s.split(',').map(x => x.trim()).filter(Boolean);
const nameRules = 'maxlength="24" pattern="[a-z][a-z0-9\\-]{0,23}" title="Start with a lowercase letter. Use lowercase letters, digits and hyphens." required';
const keyRules = 'maxlength="64" pattern="[A-Za-z0-9][A-Za-z0-9_\\-]{0,63}" title="Start with a letter or number. Use letters, digits, underscores and hyphens." required';
const sessionField = conversation => `<label>Conversation<input name="conversation" list="conversations"
  ${keyRules} value="${esc(conversation)}" placeholder="data-review"></label>
  <datalist id="conversations">${sessions().map(s => selection(s, s)).join('')}</datalist>`;
const newId = () => crypto.randomUUID().replaceAll('-', '');

function draft({name, revision:rev}) {
  const a = revision(name, rev);
  const kind = a?.kind || 'analyst';
  form(a ? `New revision of ${a.name}` : 'Create agent', `
    <div class="pair"><label>Name<input name="name" ${nameRules} value="${esc(a?.name)}" ${a ? 'readonly' : ''} placeholder="data-analyst"></label>
      <label>Capability<select name="kind">${Object.entries(kinds).map(([id, description]) =>
        selection(id, `${id} · ${description}`, kind)).join('')}</select></label></div>
    <label>Description<textarea name="description" maxlength="1000" rows="2" placeholder="What should this agent do?">${esc(a?.description)}</textarea></label>
    <div id="language" ${isModel(kind) ? '' : 'hidden'}>
      <label>Instructions<textarea name="instructions" maxlength="1000" rows="4" placeholder="Explain your findings and cite the supporting rows.">${esc(a?.instructions)}</textarea></label>
      <label>Token limit<input type="number" name="budget" value="${esc(a?.budget || 512)}" min="64" max="512" required></label>
    </div>
    <label>Allowed delegates<input name="delegates" value="${esc(a ? a.delegates.join(', ') : '*')}">
      <small>Use * for any agent, comma-separated names for specific agents or leave blank to block delegation.</small></label>
    <label class="check"><input name="approval" type="checkbox" ${a?.approval ? 'checked' : ''}> Require approval before dispatch</label>
    <p>Save an immutable draft, then deploy its pipeline from the agent page.</p>`, 'Save draft', async data => {
    if (!a && state.agents.some(item => item.name === data.name)) throw Error('That name exists. Open the agent and create a revision.');
    const result = await call('create_agent', {...data, budget:Number(data.budget), approval:!!data.approval,
      delegates:words(data.delegates), instructions:isModel(data.kind) ? data.instructions : ''});
    finish('Draft saved', 'agents', result.name, result.revision);
  });
  $('select[name=kind]').onchange = e => { $('#language').hidden = !isModel(e.target.value); };
}

function start({conversation, agent, workflow, example:demo}) {
  const canReuse = conversation && state.runs.some(r => r.conversation === conversation);
  const chosen = demo ? 'example' : workflow ? 'w-' + workflow : agent ? 'a-' + agent :
    canReuse ? 'reuse' : deployed().some(a => a.name === 'analyst') ? 'a-analyst' : '';
  const key = newId();
  form(conversation ? 'Send a message' : 'New run', `${sessionField(conversation || 'chat-' + short(key))}
    <label>Run with<select name="target" required>
      ${selection('reuse', 'Reuse the latest conversation DAG', chosen)}
      ${selection('example', 'Example · Data review', chosen)}
      <optgroup label="Workflows">${state.workflows.map(w => selection('w-' + w.name, w.name, chosen)).join('')}</optgroup>
      <optgroup label="Deployed agents">${deployed().map(a => selection('a-' + a.name, `${a.name} · v${a.revision}`, chosen)).join('')}</optgroup>
    </select></label><div id="preview"></div>
    <label>Message<textarea name="message" maxlength="4000" required rows="5" placeholder="Describe your task or paste sample data."></textarea></label>
    <p>Messages and outputs are stored in Pachyderm. Keep credentials and private data out of prompts.</p>`,
  'Start run', async data => {
    const args = {conversation:data.conversation, request_id:key, message:data.message};
    if (data.target === 'example') args.steps = example;
    else if (data.target.startsWith('w-')) args.workflow = data.target.slice(2);
    else if (data.target.startsWith('a-')) {
      const name = data.target.slice(2);
      args.steps = [{name, agent:name, needs:[]}];
    }
    const result = await call('run', args);
    finish('Run submitted', 'runs', result.id);
  }, true);
  const select = $('select[name=target]'), input = $('input[name=conversation]'), text = $('textarea[name=message]');
  function preview() {
    const latest = state.runs.find(r => r.conversation === input.value);
    const reuse = select.querySelector('[value=reuse]');
    reuse.disabled = !latest;
    if (select.value === 'reuse' && !latest) select.value = 'example';
    const target = select.value;
    const steps = target === 'reuse' ? nodes(latest) : target === 'example' ? example :
      target.startsWith('w-') ? state.workflows.find(w => w.name === target.slice(2))?.steps || [] :
      [{name:target.slice(2), agent:target.slice(2), needs:[]}];
    const sample = '[{"region":"west","amount":10},{"region":"east","amount":30},{"region":"east","amount":30}]';
    if (target === 'example' && !text.value) text.value = sample;
    if (target !== 'example' && text.value === sample) text.value = '';
    const unavailable = steps.filter(s => !deployed().some(item => item.name === s.agent));
    $('#preview').innerHTML = graph(steps.map(({name, agent, needs, condition}) => ({name, agent, needs, condition}))) +
      (unavailable.length ? error('Deploy these agents first — ' + unavailable.map(s => s.agent).join(', ')) : '');
    modal.querySelector('[type=submit]').disabled = !!unavailable.length;
  }
  input.oninput = select.onchange = preview;
  preview();
}

function stepRow(s) {
  const agents = [...new Set([...deployed().map(a => a.name), s.agent].filter(Boolean))];
  return `<fieldset><legend>Step</legend><div class="step-fields">
    <label>Step name<input name="step" ${nameRules} value="${esc(s.name)}"></label>
    <label>Agent<select name="agent" required>${agents.map(a => selection(a, a, s.agent)).join('')}</select></label>
    <label>After<input name="needs" value="${esc(s.needs.join(', '))}" placeholder="Step names"></label>
    <label>Condition<select name="condition">${['success','failure','always','contains'].map(c =>
      selection(c, c, s.condition || 'success')).join('')}</select></label>
    ${btn('remove-step', 'Remove')}</div>
    <label class="match">Contains text<input name="match" maxlength="512" value="${esc(s.match)}"></label></fieldset>`;
}
function design({workflow, example:demo}) {
  const original = state.workflows.find(w => w.name === workflow);
  const steps = original?.steps || (demo ? example : [{name:'input', agent:deployed()[0]?.name, needs:[]}]);
  if (!deployed().length) return showDialog('New workflow', '<p>Deploy an agent before creating a workflow.</p>' + link('Agents →', 'agents'));
  form('New workflow', `<label>Workflow name<input name="name" ${nameRules} placeholder="data-review"></label>
    <div id="preview"></div><p>Enter up to four parent step names separated by commas under After.
    Leave it blank for an input step. Contains checks for an exact phrase in a verified parent output.</p>
    <div id="steps">${steps.map(stepRow).join('')}</div>${btn('add-step', 'Add step', {}, '', 'plus')}`,
  'Save workflow', async ({name}) => {
    const result = await call('workflow', {name, steps:readSteps()});
    finish('Workflow saved', 'workflows', result.name);
  }, true);
  $('#steps').oninput = updateDesign;
  updateDesign();
}
function readSteps() {
  return [...modal.querySelectorAll('fieldset')].map(row => {
    const value = name => row.querySelector(`[name=${name}]`).value;
    const condition = value('condition');
    return {name:value('step'), agent:value('agent'), needs:words(value('needs')), condition,
      match:condition === 'contains' ? value('match') : ''};
  });
}
function updateDesign() {
  const steps = readSteps();
  modal.querySelectorAll('fieldset').forEach((row, index) => {
    const contains = steps[index].condition === 'contains';
    row.querySelector('.match').hidden = !contains;
    row.querySelector('[name=match]').required = contains;
    row.querySelector('button').disabled = steps.length < 2;
  });
  modal.querySelector('[data-action=add-step]').disabled = steps.length >= 12;
  $('#preview').innerHTML = graph(steps);
}

function remember({conversation, key, revision:rev}) {
  const item = state.memory.find(m => m.conversation === conversation && m.key === key && m.revision === Number(rev));
  form('Save memory', `${sessionField(conversation || '')}<label>Key<input name="key" ${keyRules} value="${esc(key)}" placeholder="report_format"></label>
    <label>Value<textarea name="value" rows="4" maxlength="512" required>${esc(item?.value)}</textarea></label>
    <p>New runs use the latest revision of each key, up to 1,000 characters per conversation. Existing runs keep their snapshots.</p>`,
  'Save revision', async args => {
    const result = await call('memory', args);
    finish(`Memory v${result.revision} saved`, 'conversations', result.conversation);
  });
}

function evaluate({id, step}) {
  form('Evaluate output', message(findRun(id).nodes[step].text) +
    '<label>Expected text<textarea name="expected" rows="3" maxlength="512" required></textarea><small>Case-sensitive substring check</small></label>',
  'Evaluate', async ({expected}) => {
    const result = await call('evaluate', {run_id:id, step, expected});
    finish(result.passed ? 'Evaluation passed' : 'Evaluation failed', 'evaluations');
  });
}
function compare({id}) {
  form(`Compare ${short(id)} with`, `<label>Run<select name="right">${state.runs.filter(r => r.id !== id).map(r =>
    selection(r.id, `${short(r.id)} · ${r.conversation} · ${r.message.slice(0, 60)}`)).join('')}</select></label>`,
  'Compare', async ({right}) => {
    const pair = await call('compare', {left:id, right});
    showDialog('Compare runs', `<div class="pair">${[pair.left, pair.right].map(run =>
      `<div><h3>${runLink(run)} ${badge(run.status)}</h3>${message(run.message)}
      <h3>Memory</h3>${message(run.memory || '—')}` +
      nodes(run).map(step => `<h3>${esc(step.name)} · ${agentLink(step)}</h3>${badge(step.status)}
        <p>Approved by ${esc(step.approved_by || '—')} · ${tokens([step])} tokens · ${cost([step])}</p>` +
        message(step.verified ? step.text : step.error || 'No verified output')).join('') + '</div>').join('')}</div>`, '', true);
  });
}

async function lifecycle(action, {name, revision:rev}) {
  const args = {name, revision:Number(rev)};
  const nameTag = `${name} · v${rev}`;
  const deploy = async () => {
    await call(action, args);
    finish('Agent updated', 'agents', name, rev);
  };
  if (action === 'deploy_agent') return deploy();
  const impact = await call('impact', args);
  const list = impact.runs.length ? runTable(impact.runs) : '<p>No runs pinned to this revision.</p>';
  if (action === 'impact') return showDialog(`Impact of ${nameTag}`, list, '', true);
  const retire = action === 'retire_agent';
  form(nameTag, `<p>${retire ? 'Retirement is permanent and interrupts affected active runs.' :
    'Suspension pauses affected active runs. Redeploy the agent before resuming them.'}</p>${list}`,
  retire ? 'Retire revision' : 'Suspend revision', deploy, true, true);
}

function control(action, {id, step}) {
  const apply = async () => {
    const args = {id};
    if (step) args.step = step;
    if (action === 'retry') args.request_id = newId();
    const run = await call(action, args);
    const result = action === 'recover' ? 'Recheck requested. Resume after verification.' : 'Run updated';
    finish(result, 'runs', run.id, ...(step && action === 'approve' ? [step] : []));
  };
  if (action === 'retry') return form('Retry execution', `<p>A new run will use the original message, memory and agent revisions.
    ${step ? `Recompute ${esc(step)} and its descendants. Reuse verified or skipped steps outside this branch.` : 'Recompute all steps.'}</p>`,
    'Start retry', apply);
  if (action === 'deny' || action === 'cancel') {
    return form(`Cancel run ${short(id)}?`, '<p>Pending work will stop. Any active steps may have an unknown outcome.</p>',
      action === 'deny' ? 'Deny and cancel' : 'Confirm cancellation', apply, false, true);
  }
  return apply();
}

function toast(text) {
  clearTimeout(toastTimer);
  $('#notice').textContent = text;
  toastTimer = setTimeout(() => { $('#notice').textContent = ''; }, 4500);
}
function finish(text, ...parts) {
  modal.close();
  toast(text);
  go(...parts);
}
function render() {
  if (!state) return;
  const [path, ...params] = route(), page = path || 'overview';
  document.title = `${Object.hasOwn(routes, page) ? routes[page] : 'Unavailable'} · Agent Manager`;
  nav.hidden = false;
  const queue = reviews().length;
  nav.innerHTML = Object.entries(routes).map(([id, name]) =>
    (id === 'overview' ? '<h2>Workspace</h2>' : id === 'sandboxes' ? '<h2>Operations</h2>' : '') +
    `<a href="#${id}" ${id === page ? 'aria-current="page"' : ''}>${icon(id)}${name}
      ${id === 'approvals' && queue ? `<b>${queue}</b>` : ''}</a>`).join('');
  session.innerHTML = page === 'chat' ? `<span class="user">${esc(state.user)}</span>` : `<span class="user">${esc(state.user)}</span>
    <a href="#models">Broker ${badge(state.broker.online ? 'online' : 'offline')}</a>`;
  const offsets = new Map();
  const scrollKey = (el, i) => el.closest('.chat-layout') ? el.parentElement.id + '/' + el.className : i;
  main.querySelectorAll('.scroll').forEach((el, i) => offsets.set(scrollKey(el, i), [el.scrollLeft, el.scrollTop]));
  const expanded = new Set();
  main.querySelectorAll('details').forEach((el, i) => { if (el.open) expanded.add(el.id || i); });
  const before = document.activeElement;
  const focused = before?.matches('button, a, summary') ? before.outerHTML : '';
  const draft = $('#chat-compose textarea');
  const previousStep = $('.chat-workspace .node.selected title')?.textContent;
  main.innerHTML = (page !== 'chat' && !state.broker.online ?
    '<div class="warning" role="status">Sandbox broker offline. Check the worker before starting work.</div>' : '') +
    (Object.hasOwn(pages, page) ? pages[page](...params) : missing());
  const composer = $('#chat-compose');
  if (composer) {
    const input = composer.elements.message;
    const id = composer.dataset.conversation;
    const rememberDraft = () => {
      if (!input.value) chatDrafts.delete(id);
      else chatDrafts.set(id, {text:input.value, revision:chatDrafts.get(id)?.revision || chatSnapshot.data.connection.revision});
    };
    input.oninput = rememberDraft;
    if (draft && draft.form.dataset.conversation === id) {
      input.value = draft.value;
      input.setSelectionRange(draft.selectionStart, draft.selectionEnd);
      if (before === draft) input.focus({preventScroll:true});
    } else if (chatDrafts.has(id)) input.value = chatDrafts.get(id).text;
    composer.onsubmit = event => {
      event.preventDefault();
      if (!input.value.trim() || composer.querySelector('button').disabled) return;
      rememberDraft();
      perform(() => sendChat(id, input.value));
    };
  }
  const turn = $('#chat-turn');
  if (turn) turn.onchange = () => go('chat', chatSnapshot.id, turn.value);
  const round = $('#chat-round');
  if (round) round.onchange = () => {
    const step = route()[3];
    go('chat', chatSnapshot.id, round.dataset.turn, ...(round.value ? [step || '', round.value] : step ? [step] : []));
  };
  main.querySelectorAll('details').forEach((el, i) => { el.open = expanded.has(el.id || i); });
  if (before?.matches('#chat-turn, #chat-round')) document.getElementById(before.id)?.focus({preventScroll:true});
  main.querySelectorAll('.scroll').forEach((el, i) => {
    const offset = offsets.get(scrollKey(el, i));
    if (offset) el.scrollTo(...offset);
  });
  // Keep the active pipeline in view without moving the page or stealing keyboard focus.
  const activeNode = $('.chat-workspace .node.selected');
  if (activeNode && activeNode.querySelector('title').textContent !== previousStep) {
    const viewport = activeNode.closest('.graph');
    const box = viewport.getBoundingClientRect(), node = activeNode.getBoundingClientRect();
    if (node.left < box.left || node.right > box.right) viewport.scrollLeft += node.left - box.left - 20;
    if (node.top < box.top || node.bottom > box.bottom) viewport.scrollTop += node.top - box.top - 20;
  }
  if (focused && !modal.open && !before.isConnected) {
    [...main.querySelectorAll('button, a, summary')].find(el => el.outerHTML === focused)?.focus({preventScroll:true});
  }
}

function token() {
  try { return window.managerToken() || ''; }
  catch { return ''; }
}
const denied = `Sign in as ${reviewerEmail} to access the ${workspace} project. You’ll return here after signing in.`;
const offline = 'Could not verify access. Check your connection to Console and retry.';
const accessHelp = {
  session_expired: `Your Console session has expired or belongs to an earlier installation. Sign in again as ${reviewerEmail}.`,
  reviewer_required: `This project requires ${reviewerEmail} with project viewer access. Switching accounts signs you out of Console in this browser.`,
  origin_mismatch: `Open Agent Manager at ${consoleOrigin} in a regular browser tab. The browser did not confirm the Console address.`,
  verification_unavailable: 'Console could not check your session. Your sign-in has been kept. Try reconnecting in a moment.',
  storage_unavailable: `Allow site data for Console in this browser, then reload Agent Manager.`,
};
let rejectedToken;
function clearSession(reason, code = '') {
  generation++;
  clearChat();
  currentToken = '';
  state = undefined;
  busy = refreshing = false;
  modal.close();
  modal.replaceChildren();
  nav.replaceChildren();
  nav.hidden = true;
  document.title = 'Agent Manager · Pachyderm';
  session.replaceChildren();
  $('#notice').textContent = '';
  if (!reason) {
    main.innerHTML = '<p role="status">Checking your Console session…</p>';
    return;
  }
  const action = code === 'session_expired' ? 'Sign in again' :
    code === 'reviewer_required' ? 'Switch Console account' :
    code === 'signed_out' ? 'Sign in to Console' : '';
  const open = code === 'origin_mismatch'
    ? `<a class="button primary" href="${esc(consoleOrigin)}/manager/">Open Manager</a>` : ``;
  main.innerHTML = empty('Connect to Console', reason,
    '<div class="actions">' + (action ? btn('signin', action, {}, 'primary') : open) +
    btn('refresh', 'Reconnect') + '</div>');
}
const changed = Symbol('stale session');
async function call(action, args) {
  const identity = token(), epoch = generation;
  if (!identity || identity !== currentToken) {
    clearSession(denied);
    throw changed;
  }
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), action === 'chat_connect' ? 60000 : 15000);
  try {
    const response = await fetch('./api', {
      method:'POST', credentials:'same-origin', mode:'same-origin', referrerPolicy:'same-origin',
      redirect:'error', cache:'no-store',
      headers:{'Content-Type':'application/json', 'authn-token':identity},
      signal:controller.signal, body:JSON.stringify({action, args}),
    });
    const result = await response.json().catch(() => null);
    if (epoch !== generation) throw changed;
    if (identity !== token()) {
      clearSession('');
      refresh();
      throw changed;
    }
    if ([401, 403, 503].includes(response.status)) {
      const code = Object.hasOwn(accessHelp, result?.code) ? result.code :
        response.status === 503 ? 'verification_unavailable' :
        response.status === 401 ? 'session_expired' : 'reviewer_required';
      if (response.status !== 503) rejectedToken = identity;
      clearSession(accessHelp[code], code);
      throw changed;
    }
    if (!result || (!response.ok && !result.error)) throw Error(offline);
    if (result.error && !result.id && !result.name) throw Error(result.error);
    return result;
  } catch (err) {
    if (epoch !== generation) throw changed;
    if (action === 'state') {
      clearSession(offline);
      throw changed;
    }
    if (err instanceof TypeError || err.name === 'AbortError') {
      throw Error('Request interrupted. Check the latest state before retrying.');
    }
    throw err;
  } finally {
    clearTimeout(timeout);
  }
}

async function refresh() {
  let identity;
  try { identity = window.managerToken(); }
  catch { return clearSession(accessHelp.storage_unavailable); }
  if (identity === rejectedToken) return;
  rejectedToken = undefined;
  if (!identity) {
    rejectedToken = '';
    return clearSession(denied, 'signed_out');
  }
  if (identity !== currentToken) clearSession('');
  if (refreshing) return;
  currentToken = identity;
  const epoch = generation;
  refreshing = true;
  try {
    const latest = await call('state', {});
    if (epoch !== generation) return;
    if (state && latest.user !== state.user) {
      clearSession(denied);
      return;
    }
    if (JSON.stringify(latest) !== JSON.stringify(state)) {
      state = latest;
      render();
    }
    await refreshChat();
  } catch (err) {
    if (err !== changed) clearSession(offline);
  } finally {
    if (epoch === generation) refreshing = false;
  }
}
async function perform(handle) {
  if (busy || !state) return;
  busy = true;
  const epoch = generation;
  const submit = modal.querySelector('[type=submit]');
  if (submit) submit.disabled = true;
  try {
    await handle();
  } catch (err) {
    if (err === changed || epoch !== generation) return;
    if (modal.open) $('#problem').textContent = err.message;
    else toast(err.message);
  } finally {
    if (epoch === generation) {
      if (submit) submit.disabled = false;
      busy = false;
      refresh();
    }
  }
}
document.addEventListener('click', event => {
  if (event.target.closest('a.skip')) {
    event.preventDefault();
    main.focus();
    return;
  }
  const target = event.target.closest('button[data-action]');
  if (!target) return;
  const {action, ...data} = target.dataset;
  if (action === 'refresh') {
    rejectedToken = undefined;
    return refresh();
  }
  if (action === 'signin' && !state) {
    try {
      if (!window.managerSignIn(rejectedToken || '')) refresh();
    } catch { clearSession(accessHelp.storage_unavailable); }
    return;
  }
  if (!state) return;
  if (action === 'close') return modal.close();
  if (busy) return;
  if (action === 'chat-example') {
    const input = $('#chat-compose textarea');
    if (input.value.trim()) return toast('Clear your draft before loading the example.');
    if (selectedTeam().length) return toast('Clear your agent sequence to use automatic planning for this example.');
    input.value = exampleMessage;
    input.dispatchEvent(new Event('input'));
    input.focus();
    return;
  }
  if (route()[0] === 'chat' && !chatSnapshot?.data) return toast('Refresh Model chat and try again.');
  if (action === 'chat-connections') return connectionLibrary();
  if (action === 'chat-new-profile') return configureChat();
  if (action === 'connect-model') return configureChat(chatSnapshot.data.connection);
  if (['chat-edit-profile','chat-activate','chat-delete-profile'].includes(action))
    return changeProfile(action, data.revision);
  if (action === 'chat-agents') return agentLibrary();
  if (['chat-new-agent','chat-edit-agent','chat-delete-agent'].includes(action)) return editAgent(action, data);
  if (['chat-pick','chat-unpick','chat-remove','chat-earlier'].includes(action)) return changeTeam(action, data);
  if (action === 'chat-branch' || action === 'chat-replay') return forkChat(action, data);
  if (action === 'chat-pause' || action === 'chat-resume') {
    return perform(async () => {
      await call(action === 'chat-pause' ? 'chat_pause' : 'chat_resume', data);
      toast(action === 'chat-pause' ? 'Pause requested' : 'Turn resumed');
      await refreshChat();
    });
  }
  if (action === 'chat-cancel' || action === 'chat-retry') return chatControl(action, data);
  if (action === 'disconnect-model') {
    const revision = data.revision || chatSnapshot?.data?.connection?.revision;
    if (revision && confirm('Disconnect the shared model for new messages? Active turns will finish.')) {
      return perform(async () => {
        await call('chat_disconnect', {revision});
        modal.close();
        await refreshChat();
      });
    }
    return;
  }
  const open = {draft, start, design, evaluate, remember, compare};
  if (Object.hasOwn(open, action)) return open[action](data);
  if (action === 'add-step' || action === 'remove-step') {
    if (action === 'remove-step') target.closest('fieldset').remove();
    else {
      const last = readSteps().at(-1);
      $('#steps').insertAdjacentHTML('beforeend', stepRow({name:'', needs:last?.name ? [last.name] : []}));
      $('#steps').lastElementChild.querySelector('input').focus();
    }
    return updateDesign();
  }
  if (['impact', 'deploy_agent', 'suspend_agent', 'retire_agent'].includes(action)) {
    return perform(() => lifecycle(action, data));
  }
  if (['approve', 'deny', 'pause', 'resume', 'cancel', 'retry', 'recover'].includes(action)) {
    perform(() => control(action, data));
  }
});
modal.addEventListener('close', () => {
  if (!modal.open) modal.replaceChildren();
});
window.addEventListener('hashchange', () => {
  modal.close();
  if (route()[0] !== 'chat') clearChat();
  render();
  refreshChat();
  main.focus({preventScroll:true});
  window.scrollTo(0, 0);
  main.querySelector('.selected')?.scrollIntoView({block:'nearest', inline:'nearest'});
});
window.addEventListener('storage', refresh);
window.addEventListener('focus', refresh);
window.addEventListener('pageshow', refresh);
window.addEventListener('pagehide', () => { rejectedToken = undefined; clearSession(''); });
document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh(); });
setInterval(refreshProgress, 500);
setInterval(refresh, 3000);
refresh();
