// Time, battery reading, weather and the demo reset. Built once; only the current values change.
import { $, SLOTS, clock, dayClock, h, kwh } from './dom.js';

let last = -1;

const row = (id, title, control, unit, button, run) => h('form', { class: 'setting', id, onsubmit: (e) => { e.preventDefault(); run(); } },
  h('label', { for: `${id}-value` }, title, h('small', { id: `${id}-now` })),
  h('div', { class: 'setting-row' }, control, unit && h('span', {}, unit), h('button', { class: 'write', type: 'submit' }, button)));
const number = (id, min, max, step = 1) => h('input', { id: `${id}-value`, type: 'number', min, max, step, required: true });

export function start(ctx) {
  const value = (id) => Number($(`${id}-value`).value);
  const confirm = h('div', { class: 'confirm', id: 'reset-confirm', hidden: true },
    h('p', {}, 'This clears everyone and every plan, and starts the demo night again at 16:00. The log keeps its history.'),
    h('div', { class: 'pair' }, h('button', { class: 'danger write', id: 'reset-yes', onclick: async () => { ask(false); await ctx.reset(); } }, 'Yes, start again'),
      h('button', { id: 'reset-no', onclick: () => { ask(false); $('reset').focus(); } }, 'Keep this night')));
  const ask = (on) => { confirm.hidden = !on; $('reset').hidden = on; if (on) $('reset-no').focus(); };
  $('panel-night').append(
    h('h2', {}, 'Tonight'),
    h('div', { class: 'pair' }, h('button', { class: 'primary write', id: 'skip-eight', onclick: () => ctx.advance(8) }, 'Skip to 20:00')),
    row('time', 'Move time forward to', h('select', { id: 'time-value' }), null, 'Move', () => ctx.advance(value('time'))),
    row('reading', 'Correct the battery reading', number('reading', 0, 100), '%', 'Correct', () => ctx.set({ type: 'read_battery', percent: value('reading') }, 'The battery reading was corrected.')),
    row('cloud', 'Cloudy half-hours to plan for', number('cloud', 0, SLOTS), 'of 48', 'Set', () => ctx.set({ type: 'set_forecast', cloudy_slots: value('cloud') }, 'The forecast was changed.')),
    row('pack', 'Battery added, or lost if negative', number('pack', -20, 20, 0.1), 'kWh', 'Apply', () => ctx.set({ type: 'change_battery', wh: Math.round(value('pack') * 1000) }, 'The battery size was changed.')),
    h('section', { class: 'reset' }, h('h3', {}, 'Start over'), h('button', { id: 'reset', onclick: () => ask(true) }, 'Reset the demo night'), confirm));
}

export function setView({ hub }) {
  $('time-now').textContent = hub.now < SLOTS ? `It is ${clock(hub.now)}` : 'The 24 hours are over';
  $('reading-now').textContent = `Now ${hub.percent}%`;
  $('cloud-now').textContent = `Now ${hub.gamma}`;
  $('pack-now').textContent = `Now ${kwh(hub.cap)}`;
  $('skip-eight').hidden = hub.now >= 8;
  $('time').querySelector('button').dataset.off = String(hub.now >= SLOTS);
  if (hub.now === last) return;
  last = hub.now;
  $('time-value').replaceChildren(...Array.from({ length: SLOTS - hub.now }, (_, i) => h('option', { value: hub.now + i + 1 }, i + hub.now + 1 === SLOTS ? '16:00 end of night' : dayClock(hub.now + i + 1))));
}
