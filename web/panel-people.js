// Add a person, and the list with ticket links. The form is built once so typing is never lost.
import { $, SLOTS, TIERS, clock, dayClock, h, needText, num, swap } from './dom.js';

const GRACE = { label: 'Grace', device: 'Oxygen concentrator', watts: 300, tier: 1, arrive: 10, depart: 36, need: { kind: 'block', slots: 24 } };
const OTHER = 'other';
const KINDS = { block: 'One run without a break', total: 'Any times that add up', cycle: 'Short runs, again and again' };
let form, ctx, catalog = [], now = -1;

const field = (label, control, extra = {}) => h('label', { class: 'field', ...extra }, h('span', {}, label), control);
const hoursInput = (name) => h('input', { name, type: 'number', min: 0.5, max: 24, step: 0.5, required: true, inputmode: 'decimal' });

export function start(context) {
  ctx = context;
  form = h('form', { id: 'person-form', autocomplete: 'off', onsubmit: submit },
    h('h2', { id: 'form-title' }, 'Add a person'),
    h('div', { class: 'grid2' },
      field('Device', h('select', { name: 'choice', onchange: () => useCatalog() }), { class: 'field span' }),
      field('Name of the device', h('input', { name: 'device', maxlength: 40 }), { class: 'field span', id: 'device-field' }),
      field('Name of the person', h('input', { name: 'label', maxlength: 40, required: true })),
      field('Priority', h('select', { name: 'tier' }, Object.entries(TIERS).map(([v, t]) => h('option', { value: v }, t)))),
      field('Arrives', h('select', { name: 'arrive' })), field('Leaves', h('select', { name: 'depart' })),
      field('Draws (watts)', h('input', { name: 'watts', type: 'number', min: 1, max: 5000, step: 1, required: true, inputmode: 'numeric' })),
      field('Hours needed', hoursInput('slots')),
      field('How the hours may fall', h('select', { name: 'kind', onchange: shape }, Object.entries(KINDS).map(([v, t]) => h('option', { value: v }, t))), { class: 'field span' }),
      field('In every (hours)', hoursInput('every'), { id: 'every-field' })),
    h('div', { class: 'pair' }, h('button', { class: 'primary write', type: 'submit' }, 'Add this person'),
      h('button', { type: 'button', id: 'fill-grace', onclick: grace }, 'Fill in Grace')));
  $('people-form').append(form);
}

const el = (name) => form.elements[name];

function shape() {
  $('every-field').hidden = el('kind').value !== 'cycle';
  el('every').disabled = el('kind').value !== 'cycle';
  const own = el('choice').value === OTHER;
  $('device-field').hidden = !own;
  el('device').required = own;
}

function fill(p) {
  el('watts').value = p.watts;
  el('tier').value = p.tier;
  el('arrive').value = p.arrive;
  el('depart').value = p.depart;
  el('kind').value = p.need.kind;
  el('slots').value = p.need.slots / 2;
  el('every').value = (p.need.every || 4) / 2;
  shape();
}

function useCatalog() {
  const item = catalog.find((c) => c.device === el('choice').value);
  if (item) {
    const arrive = Math.min(now, SLOTS - 1), depart = Math.min(SLOTS, arrive + item.stay_slots), stay = depart - arrive;
    fill({ ...item, arrive, depart, need: { ...item.need, slots: Math.min(item.need.slots, stay) } });
  } else { el('device').value = ''; shape(); el('device').focus(); }
}

export function grace() {
  const arrive = Math.max(GRACE.arrive, now);
  el('choice').value = GRACE.device;
  el('label').value = GRACE.label;
  fill({ ...GRACE, arrive });
  $('form-title').textContent = 'Check these details, then add Grace';
  form.querySelector('[type=submit]').focus();
}

function clear() {
  el('label').value = '';
  $('form-title').textContent = 'Add a person';
  el('choice').value = catalog[0].device;
  useCatalog();
}

async function submit(e) {
  e.preventDefault();
  const need = { kind: el('kind').value, slots: Math.round(el('slots').value * 2) };
  if (need.kind === 'cycle') need.every = Math.round(el('every').value * 2);
  const body = { type: 'add_request', label: el('label').value.trim(), device: el('choice').value === OTHER ? el('device').value.trim() : el('choice').value,
    watts: Number(el('watts').value), tier: Number(el('tier').value), arrive: Number(el('arrive').value), depart: Number(el('depart').value), need };
  if (!(await ctx.addPerson(body))) clear();
}

export function setView(view) {
  if (now !== view.hub.now || !catalog.length) {
    const first = !catalog.length;
    now = view.hub.now;
    catalog = view.catalog;
    if (first) el('choice').replaceChildren(...catalog.map((c) => h('option', { value: c.device }, c.device)), h('option', { value: OTHER }, 'Something else'));
    const old = [el('arrive').value, el('depart').value];
    const options = (from, to) => Array.from({ length: Math.max(0, to - from + 1) }, (_, i) => h('option', { value: from + i }, dayClock(from + i)));
    el('arrive').replaceChildren(...options(now, SLOTS - 1));
    el('depart').replaceChildren(...options(now + 1, SLOTS));
    if (first) useCatalog();
    else { el('arrive').value = Math.max(now, old[0]); el('depart').value = Math.max(now + 1, old[1]); }
  }
  form.querySelector('[type=submit]').dataset.off = String(now >= SLOTS);
  $('fill-grace').hidden = view.people.some((p) => p.label === GRACE.label) || now > 12;
  swap($('people-list'), h('h3', {}, `On the list (${view.people.length})`), h('ul', { class: 'people' }, view.people.map((p) => h('li', {},
    h('div', {}, h('b', {}, p.label), h('span', {}, `${p.device}, ${TIERS[p.tier].toLowerCase()}, ${num(p.watts)} W`),
      h('span', {}, `${needText(p.need)}, ${clock(p.arrive)} to ${clock(p.depart)}`)),
    h('a', { class: 'button', href: `/t/${encodeURIComponent(p.ticket)}`, target: '_blank', rel: 'noopener', 'aria-label': `Open the ticket for ${p.label}` }, 'Ticket'),
    h('button', { class: 'write', 'data-focus': `remove-${p.id}`, 'aria-label': `Remove ${p.label}`, 'data-off': p.row.slice(0, now).some(Boolean),
      title: p.row.slice(0, now).some(Boolean) ? 'This device has already used power, so its record stays.' : null, onclick: () => ctx.remove(p) }, 'Remove')))));
}
