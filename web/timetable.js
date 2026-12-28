// One row per person on the chart's time axis. With a proposal open, each row shows both plans.
import { $, SLOTS, TIERS, clock, dayClock, h, hideTip, needText, num, runs, showTip, swap } from './dom.js';

let view = null, meters = new Map();
const pct = (t) => `${(100 * t) / SLOTS}%`;

/** What the answer is, and what the open proposal would make it. */
export function answer(person, proposal) {
  if (proposal?.withdrawn.some((w) => w.id === person.id)) return ['Loses it', 'loses'];
  if (proposal?.gained.includes(person.id)) return ['Gets it', 'gains'];
  if (proposal?.refused.includes(person.id)) return ['Refused', 'no'];
  return { yes: ['Yes', 'yes'], no: ['No', 'no'], waiting: ['Waiting', 'waiting'] }[person.status];
}

const lane = (row, tier, kind) => runs(row).map(([a, b]) => h('i', { class: `run ${kind}`, 'data-tier': tier, style: { left: pct(a), width: pct(b - a) } }));

function detail(p) {
  const { proposal, hub } = view, text = (row) => runs(row).map(([a, b]) => `${clock(a)}–${clock(b)}`).join(', ') || 'none';
  const rows = [[p.device, `${TIERS[p.tier]}, plug ${p.outlet}`], [needText(p.need), `needed, here ${clock(p.arrive)}–${clock(p.depart)}`]];
  if (view.published || !proposal) rows.push([text(p.row), 'published times']);
  if (proposal) rows.push([text(proposal.rows[p.id] || []), 'proposed times']);
  if (p.watts !== p.declared) rows.push([`${num(p.watts)} W`, `planned with, after it drew more than ${num(p.declared)} W`]);
  if (hub.now < p.arrive) rows.push([dayClock(p.arrive), 'arrives']);
  return rows;
}

function row(p) {
  const { proposal, published, hub } = view, [word, kind] = answer(p, proposal);
  const both = proposal && published;
  const node = h('div', { class: `row${kind === 'loses' ? ' losing' : ''}`, role: 'row', tabindex: '0', 'data-person': p.id, 'data-focus': `row-${p.id}` },
    h('div', { class: 'who', role: 'cell' }, h('b', {}, p.label), h('span', { class: 'device' }, p.device)),
    h('div', { class: 'tier', role: 'cell' }, h('i', { class: 'swatch', 'data-tier': p.tier }), TIERS[p.tier]),
    h('div', { class: `answer ${kind}`, role: 'cell' }, word),
    h('div', { class: `slots${both ? ' both' : ''}`, role: 'cell', 'aria-label': detail(p).map((d) => d.join(' ')).join('. ') },
      h('i', { class: 'stay', style: { left: pct(p.arrive), width: pct(p.depart - p.arrive) } }),
      (published || !proposal) && lane(p.row, p.tier, both ? 'upper' : 'full'),
      proposal && lane(proposal.rows[p.id] || [], p.tier, both ? 'lower' : 'full'),
      hub.now > 0 && hub.now < SLOTS && h('i', { class: 'now', style: { left: pct(hub.now) } })),
    h('div', { class: 'live', role: 'cell', 'data-live': p.outlet }));
  const tip = (x, y) => showTip(x, y, p.label, detail(p));
  node.addEventListener('pointermove', (e) => tip(e.clientX, e.clientY));
  node.addEventListener('pointerleave', hideTip);
  node.addEventListener('focus', () => { if (node.matches(':focus-visible')) { const b = node.getBoundingClientRect(); tip(b.left + b.width / 3, b.top); } });
  node.addEventListener('blur', hideTip);
  return node;
}

export function setView(next) {
  view = next;
  setMeters(view.meters);
  const people = [...view.people].sort((a, b) => a.tier - b.tier || a.arrive - b.arrive);
  $('lanes').textContent = view.proposal && view.published ? 'Top bar: published plan. Bottom bar: proposed plan.' : view.proposal ? 'Proposed plan' : 'Powered half-hours';
  swap($('rows'), people.length ? people.map(row) : h('p', { class: 'empty' }, 'Nobody is on the list yet. Add the first person under People.'));
  drawMeters();
}

export function setMeters(rows) { meters = new Map(rows.map((m) => [m.outlet, m])); drawMeters(); }

function drawMeters() {
  if (!view) return;
  for (const p of view.people) {
    const cell = $('rows').querySelector(`[data-live="${p.outlet}"]`), m = meters.get(p.outlet);
    if (!cell || !m) continue;
    const corrected = p.watts > p.declared, off = m.watts === 0 && !m.stale;
    const share = Math.min(1, m.score / m.limit);
    const state = m.stale ? 'Silent' : corrected ? 'Corrected' : off ? 'Off' : null;
    cell.classList.toggle('alarm', m.stale || corrected);
    cell.replaceChildren(
      h('span', { class: 'draw' }, `${off || m.stale ? '–' : num(m.watts)} / ${num(p.declared)} W`),
      state ? h('span', { class: `drift word${off ? ' quiet' : ''}` }, state)
        : h('span', { class: 'drift', title: `Drift score ${m.score} of ${m.limit}. At ${m.limit} the plan is corrected.` },
          h('i', { class: 'bar' }, h('i', { style: { width: `${100 * share}%` } })), m.score.toFixed(1)));
  }
}
