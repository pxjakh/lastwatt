// The signed record of what happened, and a rebuild from nothing to prove it is complete.
import { $, h, icon, num, plural, swap } from './dom.js';
import { commandName } from './pipeline.js';

let ctx, view = null, result = null, busy = false;

export function start(context) { ctx = context; }
export function setView(next) {
  if (result && view && next.version !== view.version) result = null;
  view = next;
  draw();
}

async function replay() {
  busy = true;
  draw();
  try { result = await ctx.get('/api/replay'); } catch (err) { result = { ok: false, error: err.message }; }
  busy = false;
  draw();
}

const print = (text) => h('code', { class: 'print' }, text ? text.slice(0, 32) : 'none');

function draw() {
  const { ingest, solver, log } = view;
  swap($('panel-log'),
    h('h2', {}, 'The log'),
    h('p', {}, 'Every change is one entry, chained to the one before it by its hash.'),
    h('button', { class: 'primary wide', id: 'replay', 'data-focus': 'replay', disabled: busy, onclick: replay }, busy ? 'Replaying…' : 'Replay the log'),
    result && h('section', { class: `replay${result.ok ? '' : ' failed'}`, role: 'status' },
      h('p', { class: 'outcome' }, icon(result.ok ? 'ok' : 'rejected'), h('b', {}, result.ok ? 'They match' : 'They do not match')),
      result.live && h('dl', { class: 'chain' }, h('dt', {}, 'Live'), h('dd', {}, print(result.live)), h('dt', {}, 'Rebuilt'), h('dd', {}, print(result.rebuilt))),
      h('p', {}, result.error || `${plural(result.entries, 'entry', 'entries')} replayed from nothing in ${num(result.ms)} ms.`)),
    h('table', { class: 'log' }, h('thead', {}, h('tr', {}, ['Entry', 'What', 'Who', 'Hash'].map((t) => h('th', { scope: 'col' }, t)))),
      h('tbody', {}, log.map((e) => h('tr', {}, h('td', {}, e.seq), h('td', {}, commandName(e.type)), h('td', {}, e.who), h('td', {}, h('code', {}, e.hash.slice(0, 8))))))),
    h('h3', {}, 'Readings and solver'),
    h('p', {}, `${num(ingest.accepted)} inputs accepted, ${num(ingest.quarantined)} set aside.${ingest.last_bad ? ` Last problem: ${ingest.last_bad}` : ''}`),
    h('p', {}, `Solver restarted ${plural(solver.restarts, 'time', 'times')}. It has ${solver.deadline_s} seconds to answer before it is stopped.`));
}
