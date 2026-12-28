// Break it on purpose: each drill injects a real fault and reports what caught it.
import { $, h, icon, num, swap } from './dom.js';
import { stageName } from './pipeline.js';

const results = new Map();          // case name -> {verdict, target} or {error}
let cases = null, ctx, failed = null, progress = null, running = null, sameDigest = null;

export function start(context) { ctx = context; }

export async function load() {
  if (cases) return;
  failed = null;
  draw();
  try { cases = await ctx.get('/api/chaos'); } catch (err) { failed = err.message; }
  draw();
}

async function run(name, target) {
  running = name;
  draw();
  try {
    const verdict = await ctx.runDrill(name, target), old = results.get(name)?.verdict;
    sameDigest = target === 'sandbox' && old && results.get(name).target === 'sandbox' ? old.digest === verdict.digest : null;
    results.set(name, { verdict, target, repeat: sameDigest });
  } catch (err) { results.set(name, { error: err.message }); }
  running = null;
  draw();
}

async function runAll() {
  results.clear();
  for (const [i, c] of cases.entries()) {
    progress = i + 1;
    await run(c.name, 'sandbox');
  }
  progress = null;
  draw();
}

function verdictBox({ verdict: v, target, repeat }) {
  return h('div', { class: `verdict${v.recovered ? '' : ' failed'}` },
    h('p', { class: 'outcome' }, icon(v.recovered ? 'ok' : 'rejected'), h('b', {}, v.recovered ? 'Recovered' : 'Did not recover'), h('span', {}, `${target === 'live' ? 'on this hub' : 'in a sandbox'}, ${num(v.ms)} ms`)),
    h('dl', { class: 'chain' }, h('dt', {}, 'Injected'), h('dd', {}, v.injected), h('dt', {}, 'Caught by'), h('dd', {}, h('b', {}, stageName(v.caught_by))), h('dt', {}, 'Response'), h('dd', {}, v.response)),
    h('details', { open: target === 'live' || !v.recovered }, h('summary', {}, `${v.checks.filter((c) => c.ok).length} of ${v.checks.length} checks passed`),
      h('ul', { class: 'checks' }, v.checks.map((c) => h('li', { class: c.ok ? '' : 'bad' }, icon(c.ok ? 'ok' : 'rejected'), c.name))),
      h('p', { class: 'digest' }, 'Result digest ', h('code', {}, v.digest.slice(0, 12)), repeat === true && ', same as last time', repeat === false && ', different from last time')));
}

function draw() {
  const list = $('panel-chaos');
  if (failed) { swap(list, h('h2', {}, 'Chaos drills'), h('p', { class: 'bad-text' }, failed), h('button', { onclick: load }, 'Try again')); return; }
  if (!cases) { swap(list, h('h2', {}, 'Chaos drills'), h('p', { class: 'empty' }, 'Loading the drills…')); return; }
  const done = [...results.values()], good = done.filter((r) => r.verdict?.recovered).length, busy = running !== null;
  swap(list,
    h('h2', {}, progress ? `Running drill ${progress} of ${cases.length}` : done.length === cases.length ? `${good} of ${cases.length} drills recovered` : 'Break it on purpose'),
    h('p', {}, 'Sandbox drills run on a throwaway hub. Live drills change tonight’s plan; reset under Night when you are done.'),
    h('button', { class: 'primary wide drill', id: 'run-all', 'data-focus': 'run-all', disabled: busy || progress !== null, onclick: runAll }, `Run all ${cases.length === 10 ? 'ten' : cases.length} in sandboxes`),
    h('ol', { class: 'cases' }, cases.map((c) => {
      const result = results.get(c.name);
      return h('li', { 'data-case': c.name }, h('h3', {}, c.title), h('p', {}, c.injects),
        h('div', { class: 'pair' },
          h('button', { class: 'drill write', 'data-focus': `live-${c.name}`, 'aria-label': `Run live: ${c.title}`, disabled: busy || progress !== null, onclick: () => run(c.name, 'live') }, 'Run live'),
          h('button', { class: 'drill', 'data-focus': `sand-${c.name}`, 'aria-label': `Run in a sandbox: ${c.title}`, disabled: busy || progress !== null, onclick: () => run(c.name, 'sandbox') }, 'Run in a sandbox')),
        running === c.name ? h('p', { class: 'empty' }, 'Running…') : result?.error ? h('p', { class: 'bad-text', role: 'alert' }, result.error) : result && verdictBox(result));
    })));
  ctx.refreshButtons();
}
