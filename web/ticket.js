// A guest's own answer. Reloads by itself so a changed plan is seen quickly.
import { $, h, swap } from './dom.js';
import { get } from './api.js';

const code = location.pathname.split('/').filter(Boolean).at(-1) || '';
let shown = null, timer = null;

const HEAD = { yes: 'Yes, you have power', no: 'No, not tonight', waiting: 'Waiting for an answer' };
const ADVICE = {
  yes: ['Plug in only at the times below, at the plug the coordinator showed you.', 'If your device needs more than was agreed, tell the coordinator first.'],
  no: ['Speak to the coordinator now. They can help you find another place with power.', 'Do not plug in here. It could cut off someone who depends on it.',
    'If your health depends on this device, or you feel unwell, call emergency services.'],
  waiting: ['Stay close to the coordinator. This page changes by itself when there is an answer.', 'Do not rely on this battery yet.',
    'If you cannot wait safely without power, call emergency services.'],
};

function draw(t, offline) {
  const unsure = t.status === 'yes' && !t.message.startsWith('You have a promise');
  const state = unsure ? 'waiting' : t.status;
  document.title = `${t.label}: ${unsure ? 'ask the coordinator' : HEAD[t.status]}`;
  swap($('ticket'),
    offline && h('p', { class: 'offline', role: 'alert' }, 'No connection. This is the last answer we received.'),
    h('p', { class: 'ticket-hub' }, `${t.hub}, ${t.clock}`),
    h('h1', { class: `ticket-answer ${state}` }, unsure ? 'Ask before you rely on this' : HEAD[t.status]),
    h('p', { class: 'ticket-who' }, h('b', {}, t.label), h('span', {}, t.device)),
    h('p', { class: 'ticket-message' }, t.message),
    t.runs.length > 0 && t.status === 'yes' && h('section', {}, h('h2', {}, 'Your times'),
      h('ul', { class: 'ticket-runs' }, t.runs.map(([a, b]) => h('li', {}, h('b', {}, a), h('span', {}, 'to'), h('b', {}, b))))),
    h('section', {}, h('h2', {}, 'What to do'), h('ul', {}, ADVICE[unsure ? 'waiting' : t.status].map((text) => h('li', {}, text)))),
    h('p', { class: 'ticket-foot' }, 'This page updates by itself every 15 seconds.'));
}

async function load() {
  clearTimeout(timer);
  try {
    shown = await get(`/api/tickets/${encodeURIComponent(code)}`);
    draw(shown, false);
  } catch (err) {
    if (err.code === 'NOT_FOUND') {
      swap($('ticket'), h('h1', { class: 'ticket-answer waiting' }, 'This ticket is not valid'),
        h('p', { class: 'ticket-message' }, 'It may be from an earlier night. Ask the coordinator for a new one, and do not rely on power here until you have it.'));
      return;
    }
    if (shown) draw(shown, true);
    else swap($('ticket'), h('h1', { class: 'ticket-answer waiting' }, 'No connection'), h('p', { class: 'ticket-message' }, 'Your answer could not be loaded. Trying again. Speak to the coordinator if this is urgent.'));
  }
  timer = setTimeout(load, 15000);
}

document.addEventListener('visibilitychange', () => { if (!document.hidden && timer) load(); });
load();
