// The decision: what is proposed, who it touches, why it is safe, and the one next button.
import { TIERS, clock, h, icon, kwh, needText, num, plural } from './dom.js';
import { stageName } from './pipeline.js';

const RULES = [
  ['BELOW_RESERVE', 'Battery stays above the reserve'], ['INVERTER_OVERLOAD', 'Inverter is not overloaded'],
  ['TOO_MANY_OUTLETS', 'Enough sockets'], ['PROMISE_NOT_MET', 'Every promise is kept in full'],
  ['OUTSIDE_STAY', 'Power only while people are here'], ['POWER_WITHOUT_PROMISE', 'Nobody gets power without a promise'],
  ['REWRITES_HISTORY', 'The past is not changed'], ['MALFORMED', 'The plan is complete'],
];
const when = (by, view, word) => (by === view.hub.clock ? 'now' : word ? `${word} ${by}` : by);
const names = (people) => people.map((p) => p.label).join(', ');

function slackText(rule, slack, hub) {
  if (!slack) return '';
  if (rule === 'BELOW_RESERVE') return slack.battery_wh < 0 ? `${num(-slack.battery_wh)} Wh short` : `${num(slack.battery_wh)} Wh spare`;
  if (rule === 'INVERTER_OVERLOAD') return `${num(slack.inverter_w)} of ${num(hub.inverter)} W spare`;
  if (rule === 'TOO_MANY_OUTLETS') return `${slack.outlets} of ${hub.outlets} spare`;
  return '';
}

function broken(v) {
  const where = [v.label, v.clock && `at ${v.clock}`].filter(Boolean).join(' ');
  const units = { BELOW_RESERVE: 'Wh', INVERTER_OVERLOAD: 'W', TOO_MANY_OUTLETS: 'sockets' }[v.rule];
  return where + (units ? `, ${num(Math.abs(v.margin))} ${units} past the limit` : '');
}

function rules(violations, slack, hub) {
  return h('ul', { class: 'rules' }, RULES.map(([rule, text]) => {
    const bad = violations.filter((v) => v.rule === rule);
    return h('li', { class: bad.length ? 'bad' : '', 'data-rule': rule }, icon(bad.length ? 'rejected' : 'ok'), h('span', {}, text),
      h('span', { class: 'slack' }, bad.length ? `${broken(bad[0])}${bad.length > 1 ? `, and ${bad.length - 1} more` : ''}` : slackText(rule, slack, hub)));
  }));
}

const made = (plan) => (plan.engine === 'cp-sat' ? `Made by the solver, ${plan.optimal ? 'proved to be the best possible plan' : 'stopped before it could prove this is the best plan'}`
  : 'Made by the backup planner, which is safe but may leave some battery unused');

function timing(ms) {
  const stages = Object.entries(ms || {});
  if (!stages.length) return null;
  return h('dl', { class: 'timing' }, stages.map(([stage, n]) => h('div', {}, h('dt', {}, stageName(stage)), h('dd', {}, `${n < 10 ? n.toFixed(1) : Math.round(n)} ms`))));
}

const line = (title, people, kind) => people.length > 0 && h('p', { class: `line ${kind}` }, h('b', {}, title), ' ', names(people));

function quoteBox(ctx) {
  const { quote, view } = ctx;
  if (!quote) return null;
  const label = (id) => view.people.find((p) => p.id === id)?.label || id;
  const beyond = quote.beyond_help.length > 0 && h('p', { class: 'bad-text' }, `More battery cannot help: ${quote.beyond_help.map(label).join(', ')}. Find them another place with power.`);
  if (!quote.wh) {
    return h('section', { class: 'quote' }, h('h3', {}, 'No extra battery is needed'),
      h('p', {}, quote.served.length ? 'What is here can serve every critical and essential person who can be helped. Make a plan.' : 'Nobody critical or essential is waiting on more battery.'), beyond);
  }
  return h('section', { class: 'quote' }, h('h3', {}, 'The smallest fix'),
    h('p', { class: 'hero' }, kwh(quote.wh)),
    h('p', {}, `One charged battery this size gives power to all ${quote.served.length} critical and essential people. Nobody has to leave.`), beyond,
    h('button', { class: 'primary write wide', 'data-focus': 'add-battery', onclick: () => ctx.addBattery(quote.wh) }, `Add ${kwh(quote.wh)} and make a new plan`));
}

function moves(view) {
  if (!view.must_move.length) return null;
  const urgent = !view.proposal;
  return h('section', { class: urgent ? 'moves urgent' : 'moves' }, h('h3', {}, urgent ? 'These people must have power elsewhere' : 'Move them before their power stops'),
    h('ul', {}, view.must_move.map((m) => h('li', {}, h('b', {}, m.label), ` ${when(m.by, view, 'by')}`))));
}

function proposed(ctx) {
  const { view, told } = ctx, p = view.proposal, who = (ids) => view.people.filter((x) => ids.includes(x.id));
  const gained = who(p.gained), refused = who(p.refused), tell = p.withdrawn.filter((w) => w.must_tell), rest = p.withdrawn.filter((w) => !w.must_tell);
  const by = Object.fromEntries(view.must_move.map((m) => [m.id, m.by]));
  const yes = view.people.filter((x) => p.rows[x.id]?.some(Boolean)).length;
  const lost = p.withdrawn.length, unheard = who(p.unheard);
  const title = lost ? `${gained.length ? `Power for ${gained.length < 3 ? names(gained) : `${gained.length} more people`} means` : 'To stay safe,'} ${plural(lost, 'person loses', 'people lose')} theirs${unheard.length ? `, and ${names(unheard)} gets a no` : ''}`
    : `Power for ${yes} of ${view.people.length}. ${unheard.length ? `This says no to ${names(unheard)}.` : 'Nobody loses a promise.'}`;
  return {
    body: [
      h('h2', { class: lost || unheard.length ? 'bad-text' : '' }, title),
      p.note && h('p', { class: 'note' }, p.note),
      quoteBox(ctx),
      tell.length > 0 && h('fieldset', { class: 'tell' }, h('legend', {}, 'Tick each person once you have told them'),
        h('div', { class: 'ticks' }, tell.map((w) => h('label', { class: 'tick-box' },
          h('input', { type: 'checkbox', value: w.id, 'data-focus': `told-${w.id}`, checked: told.has(w.id), onchange: (e) => ctx.tell(w.id, e.target.checked) }),
          h('span', {}, h('b', {}, w.label), h('small', {}, by[w.id] ? `power stops ${when(by[w.id], view)}` : `${w.device}, ${TIERS[w.tier].toLowerCase()}`)))))),
      line('Gets power:', gained, 'gain'), line('Loses power (comfort):', rest, 'loss'), line('Refused:', refused, ''),
      h('h3', {}, 'Safety check on this plan: passed'), rules([], p.slack, view.hub),
      h('h3', {}, 'How it was made'), h('p', {}, `${made(p)}.`), timing(p.ms),
    ],
    actions: [
      h('button', { class: 'primary write', id: 'publish', 'data-focus': 'publish', 'data-off': tell.some((w) => !told.has(w.id)), onclick: () => ctx.publish() }, 'Publish this plan'),
      lost || refused.some((r) => r.tier < 3) ? h('button', { class: 'write', 'data-focus': 'quote', onclick: () => ctx.findFix() }, 'Find the smallest fix')
        : h('button', { class: 'write', 'data-focus': 'make', onclick: () => ctx.makePlan() }, 'Make it again'),
    ],
    hint: tell.some((w) => !told.has(w.id)) && 'You can publish when everyone who loses power has been told.',
  };
}

function current(ctx) {
  const { view } = ctx, { people, published, check, hub } = view;
  const waiting = people.filter((p) => p.status === 'waiting'), yes = people.filter((p) => p.status === 'yes'), no = people.filter((p) => p.status === 'no');
  const unsafe = published && !check.safe, over = hub.now >= 48;
  const title = unsafe ? 'The published plan is no longer safe' : !people.length ? 'Nobody needs power yet' : over ? 'The 24 hours are over'
    : !published ? `${plural(people.length, 'person is', 'people are')} waiting for an answer`
      : waiting.length ? `${waiting.length < 3 ? names(waiting) : `${waiting.length} people`} ${waiting.length === 1 ? 'is' : 'are'} waiting for an answer` : `Power promised to ${yes.length} of ${people.length}`;
  const demo = published && !over && !unsafe && [
    hub.now < 8 && h('button', { class: 'write', 'data-focus': 'skip', onclick: () => ctx.advance(8) }, 'Skip to 20:00'),
    !people.some((p) => p.label === 'Grace') && hub.now <= 12 && h('button', { class: 'write', 'data-focus': 'grace', onclick: () => ctx.grace() }, 'Grace arrives')].filter(Boolean);
  const urgent = !published || waiting.length > 0 || unsafe;
  return {
    body: [
      h('h2', { class: unsafe ? 'bad-text' : '' }, title),
      moves(view),
      quoteBox(ctx),
      !published && people.length > 0 && h('p', {}, 'LastWatt works out who can rely on this battery all night, even if the weather turns bad. Nothing changes until you publish.'),
      waiting.length > 0 && published && waiting.map((p) => h('p', { class: 'line' }, h('b', {}, p.label), ` ${p.device}, ${num(p.watts)} W, ${needText(p.need)}, ${clock(p.arrive)} to ${clock(p.depart)}`)),
      demo?.length > 0 && h('section', { class: 'demo' }, h('h3', {}, 'Next in the demo'), h('div', { class: 'pair' }, demo)),
      published && [
        line('No power:', no, ''),
        h('h3', {}, unsafe ? 'Safety check: failed' : 'Safety check: passed'), rules(check.violations, check.slack, hub),
        h('h3', {}, 'How the published plan was made'), h('p', {}, `${made(published)}.`),
      ],
    ],
    actions: over ? [] : [
      h('button', { class: `${urgent ? 'primary ' : ''}write`, id: 'make', 'data-focus': 'make', onclick: () => ctx.makePlan() }, 'Make a plan'),
      h('button', { class: 'write', 'data-focus': 'quote', onclick: () => ctx.findFix() }, 'Find the smallest fix'),
    ],
  };
}

export const planPanel = (ctx) => (ctx.view.proposal ? proposed(ctx) : current(ctx));
