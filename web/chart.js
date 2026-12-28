// Battery level over the 24 hours. The side gutters match the timetable, so both share one time axis.
import { $, SLOTS, TIERS, clock, h, hideTip, kwh, num, s, showTip, swap } from './dom.js';

const INK = { past: '#14191d', normal: '#4d8db8', worst: '#12344d', old: '#98a5ae', strip: '#8a5cf0', panel: '#d1568f' };
const POLICY = { strip: ['Power strip', INK.strip], panel: ['Smart panel', INK.panel], lastwatt: ['LastWatt', INK.worst] };
let view = null, compare = null, comparing = false, table = false, at = null, lines = [], frame = null;

export function setView(next) { view = next; draw(); }
export function setCompare(on, rows) { comparing = on; compare = rows; at = null; draw(); }
export function toggleTable() { table = !table; draw(); return table; }

/** A height for a label between x0 and x1 that touches no line, starting just above `from` and moving up. */
function clearHeight(x0, x1, from, tall) {
  const { x, y, top } = frame, spans = [];
  for (const l of lines) {
    const ys = l.values.flatMap((v, i) => {
      const a = x(l.from + i), b = x(l.from + Math.min(i + 1, l.values.length - 1));
      if (b < x0 || a > x1) return [];
      const next = l.values[Math.min(i + 1, l.values.length - 1)];
      const at = (px) => y(v + (next - v) * (b > a ? (Math.min(b, Math.max(a, px)) - a) / (b - a) : 0));
      return [[at(x0), at(x1)].sort((p, q) => p - q)];
    });
    spans.push(...ys);
  }
  for (let bottom = from; bottom - tall > top; bottom -= 3) {
    if (!spans.some(([hi, lo]) => lo > bottom - tall - 3 && hi < bottom + 5)) return bottom;
  }
  return from;
}

const low = (curve, from) => curve.reduce((best, v, i) => (v < best[0] ? [v, from + i] : best), [Infinity, from]);

/** Every line on the plot: {name, colour, from, values, width, dash}. */
function series() {
  const { hub, curves, proposal, published } = view;
  if (comparing && compare) {
    return compare.filter((r) => r.policy !== 'lastwatt' || published).map((r) => ({
      name: POLICY[r.policy][0], colour: POLICY[r.policy][1], from: 0, values: r.curve, width: r.policy === 'lastwatt' ? 3 : 2, dark: r.dark_at }));
  }
  const out = [];
  if (hub.now > 0) out.push({ name: 'So far', colour: INK.past, from: 0, values: [...curves.past, curves.normal[0]], width: 2.5 });
  if (proposal && published) {
    out.push({ name: 'Published, normal', colour: INK.old, from: hub.now, values: curves.normal, width: 1.5 });
    out.push({ name: 'Published, worst', colour: INK.old, from: hub.now, values: curves.worst, width: 1.5, dash: '2 3' });
  }
  const shown = proposal ? proposal.curves : curves;
  const plan = proposal ? 'Proposed, ' : '';
  const name = (text) => (plan ? plan + text : text[0].toUpperCase() + text.slice(1));
  out.push({ name: published || proposal ? name('normal') : 'Nothing plugged in', colour: INK.normal, from: hub.now, values: shown.normal, width: 2 });
  if (published || proposal) out.push({ name: name(proposal ? 'worst' : 'worst case'), colour: INK.worst, from: hub.now, values: shown.worst, width: 3 });
  return out;
}

export function draw() {
  if (!view) return;
  const area = $('plot');
  lines = series();
  $('chart-title').textContent = comparing ? 'The same night under three policies' : 'Battery level from 16:00 to 16:00';
  swap($('chart-left'), comparing ? scoreboard() : headline());
  swap($('chart-right'), legend());
  $('chart').classList.toggle('comparing', comparing);
  $('chart').classList.toggle('as-table', table);
  $('chart-table').hidden = !table;
  if (table) { swap($('chart-table'), numbers()); return; }

  const W = area.clientWidth, H = area.clientHeight;
  if (W < 50 || H < 50) return;
  const top = 22, bottom = 24, plotH = H - top - bottom;
  const peak = Math.max(view.hub.cap, ...lines.flatMap((l) => l.values));
  const x = (t) => (t / SLOTS) * W, y = (wh) => top + plotH * (1 - Math.max(0, wh) / peak);   // a battery cannot go below empty
  frame = { x, y, W, top, base: top + plotH };
  const { now, reserve } = view.hub, tick = peak > 24000 ? 10000 : peak > 9000 ? 4000 : 2000;
  const path = (l) => l.values.map((v, i) => `${i ? 'L' : 'M'}${x(l.from + i).toFixed(1)} ${y(v).toFixed(1)}`).join('');
  const nodes = [];

  if (now > 0 && !comparing) nodes.push(s('rect', { x: 0, y: top, width: x(now), height: plotH, class: 'past-area' }));
  nodes.push(s('rect', { x: 0, y: y(reserve), width: W, height: y(0) - y(reserve), class: 'reserve-area' }));
  for (let v = 0; v <= peak; v += tick) {
    nodes.push(s('line', { x1: 0, x2: W, y1: y(v), y2: y(v), class: v ? 'grid' : 'axis' }));
    nodes.push(s('text', { x: -8, y: y(v) + 4.5, class: 'tick', 'text-anchor': 'end' }, v ? `${v / 1000} kWh` : '0'));
  }
  const every = W < 330 ? 16 : W < 440 ? 8 : 4;
  for (let t = 0; t <= SLOTS; t += every) {
    nodes.push(s('line', { x1: x(t), x2: x(t), y1: top, y2: y(0), class: 'grid' }));
    nodes.push(s('text', { x: x(t), y: H - 6, class: 'tick', 'text-anchor': W < 440 ? (t === 0 ? 'start' : t === SLOTS ? 'end' : 'middle') : 'middle' }, clock(t)));
  }
  nodes.push(s('line', { x1: 0, x2: W, y1: y(reserve), y2: y(reserve), class: 'reserve-line' }));

  const normal = lines.find((l) => l.colour === INK.normal), worst = lines.find((l) => l.colour === INK.worst);
  if (!comparing && worst && normal) {
    const back = worst.values.map((v, i) => `L${x(worst.from + i).toFixed(1)} ${y(v).toFixed(1)}`).reverse().join('');
    nodes.push(s('path', { d: `${path(normal)}${back}Z`, class: 'range' }));
  }
  for (const l of lines) {
    nodes.push(s('path', { d: path(l), fill: 'none', stroke: l.colour, 'stroke-width': l.width, 'stroke-dasharray': l.dash,
      'stroke-linejoin': 'round', 'stroke-linecap': 'round', 'data-line': l.name }));
  }
  const beside = $('chart-right').offsetTop === area.offsetTop;                       // wide screens have a gutter for it
  nodes.push(s('text', { x: beside ? W + 16 : W - 6, y: beside ? y(reserve) + 5 : Math.min(y(0) - 4, y(reserve) + 15), class: 'mark-label', 'text-anchor': beside ? 'start' : 'end' }, `Reserve ${kwh(reserve, 2)}`));

  if (!comparing && worst) {
    const empty = worst.values.findIndex((v) => v <= 0);
    const [wh, slot] = empty < 0 ? low(worst.values, worst.from) : [0, worst.from + empty], cx = x(slot);
    const half = 62, tx = Math.min(W - half, Math.max(half, empty < 0 ? cx : cx + half + 6)), ty = clearHeight(tx - half, tx + half, y(wh) - 14, 30);
    nodes.push(s('line', { x1: cx, x2: cx, y1: y(wh), y2: ty + 5, class: 'stem' }));
    nodes.push(s('circle', { cx, cy: y(wh), r: 5, fill: worst.colour, class: 'dot' }));
    nodes.push(s('text', { x: tx, y: ty - 16, class: 'mark-label', 'text-anchor': 'middle' }, empty < 0 ? 'Lowest, worst case' : 'In the worst case'));
    nodes.push(s('text', { x: tx, y: ty, class: 'mark-label strong', 'text-anchor': 'middle' }, empty < 0 ? `${kwh(wh, 2)} at ${clock(slot)}` : `empty by ${clock(slot)}`));
  }
  if (comparing) {
    for (const l of lines.filter((l) => l.dark != null)) {
      const cx = x(l.dark), cy = y(l.values[l.dark]);
      const ty = clearHeight(cx, cx + 96, cy - 14, 32);
      nodes.push(s('line', { x1: cx, x2: cx, y1: cy - 8, y2: ty - 28, class: 'dark-stem' }));
      nodes.push(s('circle', { cx, cy, r: 6, class: 'dark-dot' }));
      nodes.push(s('text', { x: cx + 6, y: ty - 16, class: 'mark-label strong' }, l.name));
      nodes.push(s('text', { x: cx + 6, y: ty, class: 'mark-label alarm' }, `dark at ${clock(l.dark)}`));
    }
  }
  if (now > 0 && now < SLOTS) {
    nodes.push(s('line', { x1: x(now), x2: x(now), y1: top - 4, y2: y(0), class: 'now-line' }));
    nodes.push(s('text', { x: x(now), y: 13, class: 'mark-label strong', 'text-anchor': now < 3 ? 'start' : now > 45 ? 'end' : 'middle' }, `Now ${clock(now)}`));
  }
  nodes.push(s('line', { id: 'crosshair', y1: top, y2: y(0), class: 'crosshair', visibility: 'hidden' }));
  const svg = $('chart-svg');
  svg.setAttribute('viewBox', `0 0 ${W} ${H}`);
  svg.setAttribute('aria-label', describe());
  svg.replaceChildren(...nodes);
}

function describe() {
  if (comparing) return lines.map((l) => `${l.name}: ${l.dark == null ? 'stays on all night' : `goes dark at ${clock(l.dark)}`}`).join('. ');
  const worst = lines.find((l) => l.colour === INK.worst);
  if (!worst) return 'Battery level with nothing plugged in. Use the arrow keys to read values.';
  const [wh, slot] = low(worst.values, worst.from);
  return `Battery level. In the worst case the lowest point is ${kwh(wh, 2)} at ${clock(slot)}; the reserve is ${kwh(view.hub.reserve, 2)}. Use the arrow keys to read values.`;
}

function headline() {
  const { proposal, published, curves, hub } = view;
  if (!proposal && !published) return [h('p', { class: 'big' }, 'No plan yet'), h('p', {}, 'The line shows the battery if nothing is plugged in.')];
  const worst = proposal ? proposal.curves.worst : curves.worst;
  const [wh, slot] = low(worst, hub.now), spare = wh - hub.reserve;
  return [h('p', {}, proposal ? 'Proposed plan, worst case' : 'Worst case'),
    h('p', { class: `big${spare < 0 ? ' alarm' : ''}` }, `${num(Math.abs(spare))} Wh`),
    h('p', {}, `${spare < 0 ? 'short of' : 'above'} the reserve at ${clock(slot)}, even if ${hub.gamma} more half-hours turn cloudy`)];
}

function scoreboard() {
  if (!compare) return h('p', { class: 'empty' }, 'Running the same night three ways…');
  const cell = (r, t) => { const [met, all] = r.by_tier[t]; return h('td', { 'data-policy': r.policy, class: met < all && t < 3 ? 'alarm' : '' }, `${met} of ${all}`); };
  return h('table', { class: 'scores' }, h('caption', {}, 'Needs met'),
    h('thead', {}, h('tr', {}, h('td'), compare.map((r) => h('th', { scope: 'col' }, POLICY[r.policy][0])))),
    h('tbody', {}, [1, 2, 3].map((t) => h('tr', {}, h('th', { scope: 'row' }, TIERS[t]), compare.map((r) => cell(r, t))))));
}

function legend() {
  const key = (l) => h('li', {}, h('i', { class: 'key', style: { background: l.dash ? `repeating-linear-gradient(90deg, ${l.colour} 0 2px, transparent 2px 5px)` : l.colour } }), l.name);
  return [h('ul', { class: 'legend' }, lines.map(key)),
    comparing && !view.published && h('p', {}, 'Publish a plan to add LastWatt to this comparison.')];
}

function numbers() {
  return h('table', {}, h('thead', {}, h('tr', {}, h('th', { scope: 'col' }, 'Time'), lines.map((l) => h('th', { scope: 'col' }, `${l.name} (Wh)`)), h('th', { scope: 'col' }, 'Reserve (Wh)'))),
    h('tbody', {}, Array.from({ length: SLOTS + 1 }, (_, t) => h('tr', {}, h('th', { scope: 'row' }, clock(t)),
      lines.map((l) => { const v = l.values[t - l.from]; return h('td', {}, v == null ? '' : num(v)); }), h('td', {}, num(view.hub.reserve))))));
}

function point(t, clientX, clientY) {
  if (!frame) return;
  at = Math.max(0, Math.min(SLOTS, t));
  const line = $('crosshair');
  if (!line) return;
  line.setAttribute('x1', frame.x(at));
  line.setAttribute('x2', frame.x(at));
  line.setAttribute('visibility', 'visible');
  const box = $('chart-svg').getBoundingClientRect();
  const rows = lines.filter((l) => l.values[at - l.from] != null).map((l) => [`${num(l.values[at - l.from])} Wh`, l.name, l.colour]);
  showTip(clientX ?? box.left + frame.x(at), clientY ?? box.top + 60, clock(at), [...rows, [`${num(view.hub.reserve)} Wh`, 'Reserve', '#66737d']]);
}

function leave() { $('crosshair')?.setAttribute('visibility', 'hidden'); hideTip(); }

export function start() {
  const svg = $('chart-svg');
  svg.addEventListener('pointermove', (e) => {
    const box = svg.getBoundingClientRect();
    point(Math.round(((e.clientX - box.left) / box.width) * SLOTS), e.clientX, e.clientY);
  });
  svg.addEventListener('pointerleave', leave);
  svg.addEventListener('blur', leave);
  svg.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') { leave(); return; }
    const step = { ArrowLeft: -1, ArrowRight: 1, PageUp: -4, PageDown: 4 }[e.key];
    if (step === undefined && e.key !== 'Home' && e.key !== 'End') return;
    e.preventDefault();
    point(e.key === 'Home' ? 0 : e.key === 'End' ? SLOTS : (at ?? view.hub.now) + step);
  });
  new ResizeObserver(() => draw()).observe($('plot'));
}
