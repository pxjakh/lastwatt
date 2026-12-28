// Small helpers for building the page. Text always goes in as text nodes, never as HTML.
const SVG = 'http://www.w3.org/2000/svg';

function build(node, props, children) {
  for (const [name, value] of Object.entries(props || {})) {
    if (value == null || value === false) continue;
    if (name.startsWith('on')) node.addEventListener(name.slice(2), value);
    else if (name === 'style') for (const [k, v] of Object.entries(value)) node.style.setProperty(k, v);
    else if (name in node && ['value', 'checked', 'selected', 'disabled', 'hidden', 'open'].includes(name)) node[name] = value;
    else node.setAttribute(name, value === true ? '' : value);
  }
  node.append(...children.flat(9).filter((c) => c != null && c !== false).map((c) => (c instanceof Node ? c : String(c))));
  return node;
}

export const h = (tag, props, ...children) => build(document.createElement(tag), props, children);
export const s = (tag, props, ...children) => build(document.createElementNS(SVG, tag), props, children);
export const $ = (id) => document.getElementById(id);

export const SLOTS = 48;
export const TIERS = { 1: 'Critical', 2: 'Essential', 3: 'Comfort' };

export function clock(slot) {
  const minutes = (16 * 60 + slot * 30) % 1440;
  return `${String(Math.floor(minutes / 60)).padStart(2, '0')}:${String(minutes % 60).padStart(2, '0')}`;
}
/** Clock time with the day, for places where "02:00" alone could be misread. */
export const dayClock = (slot) => `${clock(slot)} ${slot < 16 ? 'tonight' : 'tomorrow'}`;
export const kwh = (wh, digits = 1) => `${(wh / 1000).toFixed(digits)} kWh`;
export const num = (n) => Math.round(n).toLocaleString('en-US');
export const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`;
export const hours = (slots) => (slots === 1 ? '30 min' : `${slots / 2} h`);

export function needText(need) {
  if (need.kind === 'block') return `${hours(need.slots)} without a break`;
  if (need.kind === 'total') return `${hours(need.slots)} in total`;
  return `${hours(need.slots)} in every ${hours(need.every)}`;
}

/** [[from, to], ...] for the powered stretches of a row. */
export function runs(row) {
  const out = [];
  row.forEach((on, t) => {
    if (!on) return;
    if (out.length && out.at(-1)[1] === t) out.at(-1)[1] = t + 1;
    else out.push([t, t + 1]);
  });
  return out;
}

const PATHS = {
  ok: 'M3 8.5l3.2 3.2L13 5', rejected: 'M4 4l8 8M12 4l-8 8', fallback: 'M3 4v4h9M9 5l3 3-3 3',
  blocked: 'M5.5 3.5v9M10.5 3.5v9', wait: 'M8 4v4l2.5 2M8 2a6 6 0 100 12A6 6 0 008 2z',
};
export const icon = (name) => s('svg', { viewBox: '0 0 16 16', class: 'icon', 'aria-hidden': 'true' }, s('path', { d: PATHS[name] }));

/** Replace a node's children but keep keyboard focus on the element with the same id or data-focus. */
export function swap(node, ...children) {
  const active = document.activeElement;
  const mark = active && node.contains(active) ? active.dataset.focus : null;
  node.replaceChildren(...children.flat(9).filter(Boolean));
  if (mark) [...node.querySelectorAll('[data-focus]')].find((n) => n.dataset.focus === mark)?.focus({ preventScroll: true });
}

let tip;
/** One shared tooltip. rows: [[value, name, line colour or null], ...] */
export function showTip(x, y, title, rows) {
  if (!tip) document.body.append((tip = h('div', { class: 'tip', role: 'status' })));
  tip.replaceChildren(h('div', { class: 'tip-title' }, title), ...rows.map(([value, name, colour]) =>
    h('div', { class: 'tip-row' }, h('i', { class: 'key', style: { background: colour || 'transparent' } }), h('b', {}, value), h('span', {}, name))));
  tip.hidden = false;
  const box = tip.getBoundingClientRect();
  tip.style.left = `${Math.max(8, x + 16 + box.width > innerWidth ? x - box.width - 16 : x + 16)}px`;
  tip.style.top = `${Math.min(innerHeight - box.height - 8, Math.max(8, y - box.height / 2))}px`;
}
export const hideTip = () => { if (tip) tip.hidden = true; };
