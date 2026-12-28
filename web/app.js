// Start-up, the live stream, and the rule that only one write runs at a time.
import { $, clock, h, kwh, swap } from './dom.js';
import { command, get, post } from './api.js';
import * as chart from './chart.js';
import * as timetable from './timetable.js';
import * as pipeline from './pipeline.js';
import * as people from './panel-people.js';
import * as night from './panel-night.js';
import * as chaos from './panel-chaos.js';
import * as log from './panel-log.js';
import { planPanel } from './panel-plan.js';

let view = null, stream = null, loading = null, again = false, busy = null, comparing = false;
let demo = false;                 // a public demo has a start button in place of the PIN
let told = new Set(), toldFor = null, quote = null, quoteFor = null, noticeTimer = null, retry = null;

const MODES = {
  NORMAL: ['Normal', () => 'Everyone has an answer and the plan is safe'],
  REPLANNING: ['Needs a plan', (v) => (!v.published ? 'No plan is published yet' : !v.check.safe ? 'The published plan is no longer safe' : 'Someone is waiting for an answer')],
  HOLD_LAST_SAFE: ['Holding', () => 'New planning failed. The published plan is still safe'],
  FALLBACK: ['Backup plan', () => 'Made by the backup planner. It passed the check'],
  EMERGENCY: ['Emergency', () => 'No safe plan exists. Move people now'],
};

const DEMO_OVER = 'Your last demo night was cleared after a quiet spell. Start a new one.';

// ---- messages
function notice(text, kind = 'info') {
  clearTimeout(noticeTimer);
  $('notice').className = `notice ${kind}`;
  $('notice').hidden = !text;
  $('notice-text').textContent = text || '';
  if (text && kind === 'info') noticeTimer = setTimeout(() => notice(null), 6000);
}

async function failed(err) {
  if (err.code === 'UNAUTHENTICATED') { signIn(demo ? DEMO_OVER : 'You were signed out. Sign in again.'); return; }
  if (err.code === 'NEEDS_HOSPITAL') { $('hospital-text').textContent = err.message; $('hospital').showModal(); return; }
  await refresh().catch(() => {});
  if (err.code === 'STALE_VERSION') notice('Something changed while you were working. The screen now shows the newest state. Check it, then press the button again.', 'bad');
  else notice(err.message, 'bad');
}

// ---- one write at a time
function refreshButtons() {
  for (const b of document.querySelectorAll('button.write')) {
    if (b.classList.contains('drill') && !busy) continue;
    b.disabled = Boolean(busy) || b.dataset.off === 'true' || b.dataset.off === '';
  }
  document.body.classList.toggle('busy', Boolean(busy));
  $('working').textContent = busy || '';
}

/** Run one write. Returns null, or the error after it has been shown. */
async function write(label, action, done) {
  if (busy) return new Error('Wait for the last change to finish.');
  busy = label;
  notice(null);
  refreshButtons();
  let error = null;
  try {
    const said = await action();
    await refresh();
    notice(typeof said === 'string' ? said : done);
  } catch (err) {
    error = err;
    await failed(err);
  }
  busy = null;
  if (view) render();
  return error;
}

const send = (body) => command(view.version, body);

async function plan() {
  pipeline.setPlanning(true);
  try { await post('/api/plans'); } finally { pipeline.setPlanning(false); }
}

const actions = {
  get,
  refreshButtons,
  tell(id, yes) { if (yes) told.add(id); else told.delete(id); renderPlan(); },
  makePlan: () => write('Making a plan', plan, null),
  publish: () => write('Publishing', () => send({ type: 'publish_plan', plan_id: view.proposal.id, told: [...told] }), 'Published. Every ticket now shows its answer.'),
  findFix: () => write('Looking for the smallest battery that helps', async () => { quote = await get('/api/quote'); quoteFor = view.version; $('panel-plan').scrollTop = 0; }),
  addBattery: (wh) => write('Adding the battery and planning again', async () => {
    await send({ type: 'change_battery', wh });
    await refresh();
    if (!view.proposal && view.people.some((p) => p.tier < 3 && p.status !== 'yes')) await plan();
  }, `${kwh(wh)} was added.`),
  advance: (to) => write('Moving time', async () => {
    const { result } = await send({ type: 'advance', to });
    return result.stopped_early ? `Stopped at ${result.clock}, because the published plan stopped being safe there.` : `It is now ${result.clock}.`;
  }),
  set: (body, done) => write('Saving', () => send(body), done),
  grace() { show('people'); people.grace(); },
  async addPerson(body) {
    const error = await write('Adding', () => send(body), `${body.label} was added. Make a plan to give them an answer.`);
    if (!error) { show('plan'); $('make')?.focus(); }
    return error;
  },
  remove: (p) => write('Removing', () => send({ type: 'remove_request', request_id: p.id }), `${p.label} was removed.`),
  reset: async () => { const error = await write('Starting again', () => send({ type: 'open_outage' }), 'The demo night starts again at 16:00.'); if (!error) { setCompare(false); show('plan'); } },
  async runDrill(name, target) {
    const url = `/api/chaos/${encodeURIComponent(name)}?target=${target}`;
    if (target === 'sandbox') return post(url);
    let verdict;
    const error = await write('Running a drill on this hub', async () => {
      pipeline.setDrilling(true);
      try { verdict = await post(url); } finally { pipeline.setDrilling(false); }
    });
    if (error) throw error;
    return verdict;
  },
};

// ---- drawing
function render() {
  const { hub, mode } = view, [name, meaning] = MODES[mode] || [mode, () => ''];
  $('hub').textContent = hub.name;
  $('clock').textContent = clock(hub.now);
  $('percent').textContent = `${hub.percent}%`;
  $('energy').textContent = `${kwh(hub.soc)} of ${kwh(hub.cap)}`;
  $('level').style.width = `${Math.min(100, hub.percent)}%`;
  $('mode').textContent = name;
  $('mode').dataset.mode = mode;
  $('meaning').textContent = meaning(view);
  $('version').textContent = `Version ${view.version}`;
  $('fingerprint').textContent = view.fingerprint.slice(0, 8);
  $('fingerprint').title = `State fingerprint ${view.fingerprint}`;
  if (toldFor !== view.proposal?.id) { told = new Set(); toldFor = view.proposal?.id; }
  if (quoteFor !== view.version) quote = null;
  chart.setView(view);
  timetable.setView(view);
  people.setView(view);
  night.setView(view);
  log.setView(view);
  renderPlan();
}

function renderPlan() {
  const panel = planPanel({ ...actions, view, told, quote });
  swap($('panel-plan'), panel.body);
  swap($('plan-actions'), panel.hint && h('p', {}, panel.hint), panel.actions.length > 0 && h('div', { class: 'pair' }, panel.actions));
  refreshButtons();
}

/** Load the newest view. Calls made while one is running share a single follow-up load. */
async function refresh() {
  if (loading) { again = true; return loading; }
  loading = (async () => {
    try {
      do {
        again = false;
        const next = await get('/api/view');
        const changed = !view || next.version !== view.version || next.fingerprint !== view.fingerprint || next.mode !== view.mode || quoteFor === next.version;
        view = next;
        if (changed) {
          render();
          if (comparing) await loadCompare();
        }
      } while (again);
    } finally { loading = null; }
  })();
  return loading;
}

async function loadCompare() {
  try { chart.setCompare(true, await get('/api/compare')); } catch (err) { setCompare(false); notice(err.message, 'bad'); }
}

function setCompare(on) {
  comparing = on;
  $('compare').setAttribute('aria-pressed', String(on));
  chart.setCompare(on, null);
  if (on) loadCompare();
}

function show(name) {
  for (const tab of document.querySelectorAll('[role=tab]')) {
    const on = tab.id === `tab-${name}`;
    tab.setAttribute('aria-selected', String(on));
    tab.tabIndex = on ? 0 : -1;
    $(`panel-${tab.id.slice(4)}`).hidden = !on;
  }
  $('plan-actions').hidden = name !== 'plan';
  $(`panel-${name}`).scrollTop = 0;
  if (name === 'chaos') chaos.load();
}

// ---- live stream
function connect() {
  stream?.close();
  clearTimeout(retry);
  stream = new EventSource('/api/stream');
  const on = (kind, handle) => stream.addEventListener(kind, (e) => handle(JSON.parse(e.data)));
  stream.onopen = () => { $('offline').hidden = true; };
  on('state', (now) => { if (!view || now.version !== view.version || now.mode !== view.mode) refresh().catch(lost); });
  on('trace', pipeline.trace);
  on('meters', timetable.setMeters);
  on('chaos', pipeline.drill);
  stream.onerror = lost;
}

function lost() {
  if ($('app').hidden) return;
  $('offline-text').textContent = `Connection lost. This is the last known state${view ? `, from ${clock(view.hub.now)}` : ''}. Trying again…`;
  $('offline').hidden = false;
  if (stream?.readyState !== EventSource.CLOSED) return;      // the browser is already reconnecting
  clearTimeout(retry);
  retry = setTimeout(async () => {
    try { await refresh(); connect(); } catch (err) { if (err.code === 'UNAUTHENTICATED') failed(err); else lost(); }
  }, 2000);
}

// ---- signing in
function signIn(message) {
  stream?.close();
  clearTimeout(retry);
  localStorage.removeItem('signed-in');
  $('app').hidden = true;
  $('sign-in').hidden = false;
  $('sign-in-form').hidden = demo;
  $('demo-form').hidden = !demo;
  const error = $(demo ? 'demo-error' : 'sign-in-error');
  error.textContent = message || '';
  error.hidden = !message;
  $('pin').value = '';
  $(demo ? 'demo-button' : 'pin').focus();
}

async function enter() {
  try { await get('/api/view').then((first) => { view = first; }); } catch (err) {
    signIn(err.code !== 'UNAUTHENTICATED' ? err.message : demo ? DEMO_OVER : 'Sign in again.');
    return;
  }
  localStorage.setItem('signed-in', 'yes');                    // only a hint to skip the form; the cookie is what counts
  $('sign-in').hidden = true;
  $('app').hidden = false;
  render();
  connect();
}

async function start() {
  chart.start();
  pipeline.start();
  people.start(actions);
  night.start(actions);
  chaos.start(actions);
  log.start(actions);
  $('compare').addEventListener('click', () => setCompare(!comparing));
  $('numbers').addEventListener('click', () => { $('numbers').setAttribute('aria-pressed', String(chart.toggleTable())); });
  $('notice-close').addEventListener('click', () => notice(null));
  $('hospital-close').addEventListener('click', () => $('hospital').close());
  $('sign-out').addEventListener('click', async () => { await post('/api/logout').catch(() => {}); signIn(); });
  $('sign-in-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    $('sign-in-button').disabled = true;
    try { await post('/api/login', { name: $('name').value.trim(), pin: $('pin').value }); await enter(); }
    catch (err) { signIn(err.message); }
    $('sign-in-button').disabled = false;
  });
  $('demo-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    $('demo-button').disabled = true;
    try { await post('/api/demo'); await enter(); } catch (err) { signIn(err.message); }
    $('demo-button').disabled = false;
  });
  const tabs = [...document.querySelectorAll('[role=tab]')];
  tabs.forEach((tab, i) => {
    tab.addEventListener('click', () => show(tab.id.slice(4)));
    tab.addEventListener('keydown', (e) => {
      const to = { ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: tabs.length - 1 }[e.key];
      if (to === undefined) return;
      e.preventDefault();
      const next = tabs[(to + tabs.length) % tabs.length];
      show(next.id.slice(4));
      next.focus();
    });
  });
  demo = await get('/api/demo').then((answer) => answer.demo, () => false);
  if (demo) $('sign-out').textContent = 'Leave the demo';
  if (localStorage.getItem('signed-in')) enter(); else signIn();
}

start();
