// The six stages every request goes through, played back in the order they happened.
import { $, h, icon, swap } from './dom.js';

const STAGES = [['ingest', 'Read'], ['normalise', 'Prepare'], ['plan', 'Plan'], ['check', 'Check'], ['policy', 'Policy'], ['record', 'Record']];
const NAMES = Object.fromEntries(STAGES);
const WORDS = { ok: 'Passed', rejected: 'Rejected', fallback: 'Fallback', blocked: 'Blocked' };
const COMMANDS = {
  open_outage: 'Demo night reset', add_request: 'Person added', remove_request: 'Person removed', meter_reading: 'Meter reading',
  set_forecast: 'Forecast changed', change_battery: 'Battery changed', read_battery: 'Battery corrected',
  publish_plan: 'Plan published', advance: 'Time moved',
};
const JOIN_MS = 900;            // events closer together than this belong to one run
const KEEP = 30;

const runs = [];                // newest last: {title, events, drill, last, at}
const queue = [];
let timer = null, planning = false, open = false, drilling = false;

export const stageName = (stage) => NAMES[stage] || stage;
export const commandName = (type) => COMMANDS[type] || { make_plan: 'Plan made', meter_silent: 'Meter went silent' }[type] || type;

function titleOf(event) {
  if (event.stage === 'ingest' && event.status === 'ok') {
    return COMMANDS[event.detail] || (event.detail.startsWith('version') ? 'New plan' : null);
  }
  if (event.stage === 'ingest') return 'Input refused';
  return event.stage === 'check' ? 'Safety re-check' : null;
}

export function trace(event) { queue.push({ event, at: performance.now(), clock: new Date(), whole: drilling }); pump(); }

/** A finished drill: mark the stage that caught the injected fault. */
export function drill(verdict) { queue.push({ verdict, at: performance.now(), clock: new Date() }); pump(); }

/** While a live drill runs, everything that comes through belongs to it. */
export function setDrilling(on) { drilling = on; }

export function setPlanning(on) { planning = on; draw(); }

function pump() {
  if (timer) return;
  const step = () => {
    const item = queue.shift();
    if (!item) { timer = null; return; }
    if (item.verdict) addVerdict(item); else addEvent(item);
    draw(item.event?.stage || item.verdict?.caught_by);
    timer = setTimeout(step, item.verdict ? 250 : queue.length > 40 ? 15 : 70);
  };
  timer = setTimeout(step, 0);
}

/** Automatic recovery: a failed re-check of the published plan, the new plan it causes, and its publication. */
function follows(run, event) {
  const recovering = run.events.some((e) => e.stage === 'check' && e.status === 'rejected' && e.detail.startsWith('published plan'));
  return event.stage === 'check' || (recovering && event.stage === 'ingest' && /^(version|publish_plan)/.test(event.detail));
}

function addEvent({ event, at, clock, whole }) {
  let run = runs.at(-1);
  const same = run && !run.drill && (run.events.at(-1)?.trace === event.trace || (run.whole && whole) || (at - run.last < JOIN_MS && follows(run, event)));
  if (!same) {
    run = { title: titleOf(event) || 'Request', events: [], at: clock, whole };
    runs.push(run);
    if (runs.length > KEEP) runs.shift();
  }
  run.events.push(event);
  run.last = at;
}

function addVerdict({ verdict, at, clock }) {
  const current = runs.at(-1);
  if (current && !current.drill && (current.whole || at - current.last < JOIN_MS)) {
    current.drill = verdict;                      // a live drill: keep the real stages it went through
    current.title = verdict.title;
    return;
  }
  runs.push({ title: verdict.title, events: [], drill: verdict, at: clock, last: at });
  if (runs.length > KEEP) runs.shift();
}

/** The two attempts most worth reading, in the order they happened. */
function telling(events) {
  if (events.length < 3) return events;
  const rank = { rejected: 0, blocked: 1, fallback: 2, ok: 3 };
  const kept = [...events].sort((a, b) => rank[a.status] - rank[b.status]).slice(0, 2);
  return events.filter((e) => kept.includes(e));
}

const SOLVER = { SolverDown: 'the solver gave no answer', PlannerError: 'the solver found no plan' };
/** What a stage said, with program words put into plain ones. */
const said = (e) => (e.stage === 'ingest' && COMMANDS[e.detail]) || SOLVER[e.detail] || e.detail;

/** The same, short enough for a cell. The history has the full text. */
const brief = (e) => said(e).replace(/^published plan: /, '').replace(/^[A-Z_]{6,}/, (rule) => rule.toLowerCase().replaceAll('_', ' '));

const ms = (n) => `${n < 10 ? n.toFixed(1) : Math.round(n).toLocaleString('en-US')} ms`;

function cell([stage, name], run, lit) {
  const events = run ? run.events.filter((e) => e.stage === stage) : [];
  const caught = run?.drill?.caught_by === stage;
  const last = events.at(-1);
  const running = stage === 'plan' && planning && (!last || run.events.at(-1).stage === 'normalise');
  const worst = events.find((e) => e.status === 'rejected') || events.find((e) => e.status !== 'ok');
  const state = running ? 'running' : caught ? 'caught' : worst ? worst.status : last ? 'ok' : 'idle';
  const lines = caught && !events.length ? [h('p', { class: 'detail', title: run.drill.injected }, run.drill.injected)]
    : telling(events).map((e) => h('p', { class: `detail ${e.status}`, title: said(e) },
      events.length > 1 && [icon(e.status), ' '], brief(e) || (e.status === 'ok' ? 'done' : WORDS[e.status])));
  const word = running ? 'Working' : caught ? 'Caught' : last ? WORDS[(worst || last).status] : 'Idle';
  return h('li', { class: `stage ${state}${lit === stage ? ' lit' : ''}${events.length > 1 ? ' many' : ''}`, 'data-stage': stage },
    h('div', { class: 'stage-head' }, h('b', {}, name), h('span', { class: 'word' },
      state !== 'idle' && state !== 'running' && icon(caught ? 'rejected' : (worst || last).status), word),
    last && h('span', { class: 'ms' }, ms(events.reduce((sum, e) => sum + e.ms, 0)))),
    lines);
}

function draw(lit) {
  const run = runs.at(-1);
  swap($('stages'), STAGES.map((stage) => cell(stage, run, lit)));
  $('run-title').textContent = run ? run.title : 'Waiting for the first request';
  $('run-kind').textContent = run?.drill ? 'Chaos drill' : 'Pipeline';
  $('pipeline').classList.toggle('drill', Boolean(run?.drill));
  if (open) drawHistory();
}

function drawHistory() {
  const list = [...runs].reverse();
  swap($('history'), list.length ? h('ol', { class: 'runs' }, list.map((run) => h('li', {},
    h('div', { class: 'run-head' }, h('b', {}, run.title), h('span', {}, run.at.toLocaleTimeString('en-GB'))),
    run.drill && h('p', { class: 'injected' }, `Injected: ${run.drill.injected}. Caught by: ${stageName(run.drill.caught_by)}.`),
    h('ol', { class: 'steps' }, run.events.map((e) => h('li', { class: e.status },
      icon(e.status), h('b', {}, NAMES[e.stage] || e.stage), h('span', {}, WORDS[e.status] || e.status), h('span', { class: 'ms' }, ms(e.ms)), h('span', { class: 'why' }, said(e))))))))
    : h('p', { class: 'empty' }, 'Nothing has gone through the pipeline since this screen was opened.'));
}

export function start() {
  const button = $('history-button');
  const toggle = (to) => {
    open = to;
    $('history').hidden = !open;
    button.setAttribute('aria-expanded', String(open));
    button.textContent = open ? 'Hide history' : 'History';
    if (open) drawHistory();
  };
  button.addEventListener('click', () => toggle(!open));
  $('pipeline').addEventListener('keydown', (e) => { if (e.key === 'Escape' && open) { toggle(false); button.focus(); } });
  draw();
}
