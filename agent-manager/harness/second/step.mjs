// Deterministic, one-turn capacity review. Only the host can execute a tool.
import {createHash} from 'node:crypto';

function requireStep(ok) {
  if (!ok) throw new Error('refused');
}

function next({agent, free_m, history}) {
  const finding = (free_m < 500 ? 'HOLD' : 'PASS') +
    ` | Need 500m CPU, ${free_m}m free, shortfall ${Math.max(0, 500 - free_m)}m.`;
  const request = (name, args, reason) => ({name, arguments: {args, reason}});
  const sequence = history.map(item => item.tool);
  const results = history.map(item => item.result);
  const stage = sequence.length;

  if (agent === 'Coordinator') {
    const expected = ['spawn_agent', 'wait_agent', 'inspect_agent'];
    requireStep(sequence.every((name, i) => name === expected[i]));
    if (!stage) return request('spawn_agent', {
      name: 'Capacity', task: `Review two extra 250m CPU requests against ${free_m}m free.`,
    }, 'Delegate the synthetic capacity check.');
    const {id} = results[0];
    requireStep(id === 'a2');
    if (stage === 1) return request('wait_agent', {id}, 'Wait for the capacity finding.');
    if (stage === 2) return request('inspect_agent', {id}, 'Check the child result.');
    const child = results[2];
    requireStep(child.id === id && child.status === 'completed' && child.result === finding);
    return request('complete', {result: child.result}, 'Report the simulated finding.');
  }

  requireStep(agent === 'Capacity');
  const expected = ['pfs_put', 'pps_run', 'pps_inspect', 'pfs_get'];
  requireStep(sequence.every((name, i) => name === expected[i]));
  if (!stage) return request('pfs_put', {path: 'capacity.md', content: finding},
                             'Record the calculated CPU shortfall.');
  const {commit} = results[0];
  requireStep(/^c[1-9]\d*$/.test(commit));
  if (stage === 1) return request('pps_run', {pipeline: 'review-notes', commit},
                                  'Generate metadata for this exact report.');
  const {job, output_commit, status} = results[1];
  requireStep(status === 'success' && /^j[1-9]\d*$/.test(job));
  if (stage === 2) return request('pps_inspect', {job}, 'Check the pipeline and input.');
  const seen = results[2];
  requireStep(seen.id === job && seen.pipeline === 'review-notes' && seen.status === 'success' &&
              seen.input_commit === commit && seen.output_commit === output_commit);
  if (stage === 3) return request('pfs_get', {commit: output_commit}, 'Read the pinned output.');
  const digest = createHash('sha256').update(finding).digest('hex');
  const report = `Input: ${commit}\nLines: 1\nWords: ${finding.split(' ').length}\nSHA-256: ${digest}\n`;
  requireStep(results[3].id === output_commit && results[3].content === report);
  return request('complete', {result: finding}, 'Return the finding after verifying its digest.');
}

try {
  const chunks = [];
  let length = 0;
  for await (const chunk of process.stdin) {
    length += chunk.length;
    requireStep(length <= 16384);
    chunks.push(chunk);
  }
  const raw = new TextDecoder('utf-8', {fatal: true}).decode(Buffer.concat(chunks));
  const step = JSON.parse(raw);
  // The fixture host writes compact UTF-8. Reject duplicate keys and extra frames.
  requireStep(JSON.stringify(step) === raw);
  requireStep(Object.keys(step).sort().join(',') === 'agent,free_m,history,remaining,tools,version');
  requireStep(step.version === 'pach_harness.tree.v1' && [400, 500].includes(step.free_m));
  requireStep(Number.isInteger(step.remaining) && step.remaining > 0 && step.remaining <= 9);
  requireStep(Array.isArray(step.history) && step.history.length <= 4 &&
              step.history.every(item => typeof item.tool === 'string' && item.result));
  const request = next(step);
  requireStep(Array.isArray(step.tools) && step.tools.includes(request.name));
  const response = JSON.stringify(request);
  requireStep(Buffer.byteLength(response) <= 4096);
  process.stdout.write(response);
} catch {
  // A refusal has no partial request, input echo or diagnostic payload.
  process.exitCode = 2;
}
