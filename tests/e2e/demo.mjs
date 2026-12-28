// The whole demo in a real browser against a real server. Run: node tests/e2e/demo.mjs
// SCREENS=folder saves screenshots. PYTHON chooses the interpreter. Playwright is found locally, on NODE_PATH or globally.
import assert from 'node:assert/strict';
import { execSync, spawn } from 'node:child_process';
import { existsSync, mkdirSync, mkdtempSync, rmSync } from 'node:fs';
import { createRequire } from 'node:module';
import { createServer } from 'node:net';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '../..');
const PIN = '1357';
const SCREENS = process.env.SCREENS;
const SCRIPT = '<script>window.hacked=1</script><img src=x onerror=window.hacked=1>';
if (SCREENS) mkdirSync(SCREENS, { recursive: true });

function playwright() {
  const require = createRequire(import.meta.url);
  try { return require('playwright'); } catch { return require(join(execSync('npm root -g').toString().trim(), 'playwright')); }
}

const freePort = () => new Promise((done) => {
  const probe = createServer().listen(0, '127.0.0.1', () => { const { port } = probe.address(); probe.close(() => done(port)); });
});

async function serve() {
  const folder = mkdtempSync(join(tmpdir(), 'lastwatt-')), port = await freePort();
  const windows = process.platform === 'win32';
  const own = join(ROOT, windows ? '.venv/Scripts/python.exe' : '.venv/bin/python');
  const python = process.env.PYTHON || (existsSync(own) ? own : windows ? 'python' : 'python3');
  const child = spawn(python, ['-m', 'lastwatt'], { cwd: ROOT, stdio: ['ignore', 'ignore', 'inherit'],
    env: { ...process.env, HOST: '127.0.0.1', PORT: String(port), LASTWATT_DB: join(folder, 'hub.db'), LASTWATT_PIN: PIN } });
  const url = `http://127.0.0.1:${port}`;
  for (let i = 0; ; i++) {
    if (await fetch(`${url}/api/health`).then((r) => r.ok, () => false)) break;
    if (i > 150 || child.exitCode !== null) { child.kill(); throw new Error('The server did not start.'); }
    await new Promise((r) => setTimeout(r, 100));
  }
  process.on('exit', () => child.kill());          // even after a crash no server is left behind
  const gone = new Promise((done) => child.once('exit', done));
  const stop = async () => {
    child.kill('SIGTERM');
    await gone;
    rmSync(folder, { recursive: true, force: true });
  };
  return { url, stop };
}

const results = [], problems = [], expected = [];
let cut = false;                  // true only while a step has cut the connection on purpose
async function step(name, run) {
  const start = performance.now();
  await run();
  results.push(name);
  console.log(`ok ${results.length} ${name} (${Math.round(performance.now() - start)} ms)`);
}

/** Collect everything the browser complains about. A refused request is allowed only where a step announced it. */
function watch(page) {
  page.on('pageerror', (e) => problems.push(`page error: ${e.message}`));
  page.on('console', (m) => {
    if (m.type() !== 'error' && !/content security policy/i.test(m.text())) return;
    if (cut && /net::ERR_/.test(m.text())) return;
    const status = Number(/status of (\d+)/.exec(m.text())?.[1]);
    const i = expected.findIndex((e) => e.status === status && m.location().url.includes(e.path));
    if (i >= 0) expected.splice(i, 1); else problems.push(`console: ${m.text()} ${m.location().url}`);
  });
  page.on('request', (r) => { if (!/^(http:\/\/127\.0\.0\.1|data:|blob:)/.test(r.url())) problems.push(`outside request: ${r.url()}`); });
}
const expectRefusal = (status, path) => expected.push({ status, path });

const server = await serve();
const { chromium } = playwright();
const browser = await chromium.launch();
let failure = null;

try {
  const context = await browser.newContext({ viewport: { width: 1366, height: 768 } });
  const page = await context.newPage();
  page.setDefaultTimeout(15000);
  watch(page);
  const button = (name, exact = true) => page.getByRole('button', { name, exact });
  const tab = (name) => page.getByRole('tab', { name });
  const seen = (text) => page.getByText(text).first().waitFor();
  const shot = async (name, target = page) => { if (SCREENS) { await page.waitForTimeout(900); await target.screenshot({ path: join(SCREENS, `${name}.png`) }); } };
  const sizes = async (name) => {
    for (const [width, height] of [[1366, 768], [1920, 1080], [400, 860]]) {
      await page.setViewportSize({ width, height });
      await page.waitForTimeout(150);
      const wide = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
      assert.ok(wide <= 0, `${name} overflows sideways by ${wide}px at ${width}`);
      if (width > 1300) {
        const tall = await page.evaluate(() => document.documentElement.scrollHeight - innerHeight);
        assert.ok(tall <= 0, `${name} needs ${tall}px of page scrolling at ${width}x${height}`);
      }
      if (SCREENS) await page.screenshot({ path: join(SCREENS, `${name}-${width}.png`), fullPage: width === 400 });
    }
    await page.setViewportSize({ width: 1366, height: 768 });
  };
  const view = () => page.evaluate(() => fetch('/api/view').then((r) => r.json()));
  const mode = (text) => page.locator('#mode', { hasText: text }).waitFor();
  const calm = () => page.waitForFunction(() => !document.body.classList.contains('busy'));

  const started = performance.now();
  await step('a wrong PIN is refused, the right one signs in', async () => {
    await page.goto(server.url);
    await page.getByLabel('PIN').fill('0000');
    expectRefusal(401, '/api/login');
    await button('Sign in').click();
    await seen('That name and PIN do not match.');
    await page.getByLabel('PIN').fill(PIN);
    await button('Sign in').click();
    await seen('11 people are waiting for an answer');
    await seen('Maple Street Library');
    await mode('Needs a plan');
  });
  await sizes('1-start');

  await step('make a plan: proposal, rules, solver and stages are shown', async () => {
    await button('Make a plan').click();
    await seen('Power for 9 of 11. Nobody loses a promise.');
    await seen('Made by the solver, proved to be the best possible plan.');
    assert.equal(await page.locator('.rules li').count(), 8);
    assert.match(await page.locator('[data-rule=BELOW_RESERVE]').innerText(), /[\d,]+ Wh spare/);
    await page.locator('.stage.ok[data-stage=plan]', { hasText: 'cp-sat: 9 of 11 promised' }).waitFor();
    await page.locator('.stage.ok[data-stage=record]').waitFor();
  });
  await sizes('2-first-plan');

  await step('publish: everyone has an answer', async () => {
    await button('Publish this plan').click();
    await mode('Normal');
    await seen('Power promised to 9 of 11');
    assert.equal(await page.locator('#rows .answer.yes').count(), 9);
    assert.equal(await page.locator('#rows .answer.no').count(), 2);
  });
  await shot('3-published');

  await step('compare: the other two policies go dark', async () => {
    await button('Compare').click();
    await page.locator('#chart-svg text', { hasText: 'dark at' }).nth(1).waitFor();
    const live = await page.evaluate(() => fetch('/api/compare').then((r) => r.json()));
    for (const row of live) {
      const shown = await page.locator(`td[data-policy=${row.policy}]`).allInnerTexts();
      assert.deepEqual(shown, ['1', '2', '3'].map((t) => row.by_tier[t].join(' of ')));
    }
  });
  await sizes('4-compare');

  await step('skip to 20:00', async () => {
    await button('Compare').click();
    await button('Skip to 20:00').click();
    await page.locator('#clock', { hasText: '20:00' }).waitFor();
  });

  await step('Grace arrives: details can be reviewed before adding', async () => {
    await calm();
    await button('Grace arrives').click();
    assert.equal(await page.getByLabel('Name of the person').inputValue(), 'Grace');
    assert.equal(await page.getByLabel('Draws (watts)').inputValue(), '300');
    assert.match(await page.locator('select[name=arrive]').evaluate((n) => n.selectedOptions[0].text), /^21:00/);
    await shot('5-grace-form');
    await button('Add this person').click();
    await seen('Grace is waiting for an answer');
  });

  await step('the new plan names who would lose power, and cannot be published untold', async () => {
    await button('Make a plan').click();
    await seen('Power for Grace means 4 people lose theirs');
    assert.equal(await page.locator('.tick-box').count(), 4);
    assert.match(await page.locator('.tick-box').first().innerText(), /power stops (\d\d:\d\d|now)/);
    assert.ok(await button('Publish this plan').isDisabled());
    await page.locator('.stage.blocked[data-stage=policy]').waitFor();
    for (const box of await page.locator('.tick-box input').all()) await box.check();
    assert.ok(await button('Publish this plan').isEnabled());
    for (const box of await page.locator('.tick-box input').all()) await box.uncheck();
    assert.ok(await button('Publish this plan').isDisabled());
  });
  await sizes('6-who-loses');

  await step('find the smallest fix, add it, publish without anyone losing power', async () => {
    await button('Find the smallest fix').click();
    const add = button(/^Add [\d.]+ kWh and make a new plan$/, false);
    await add.waitFor();
    await sizes('7-smallest-fix');
    await add.click();
    await seen('Power for 10 of 12. Nobody loses a promise.');
    await shot('8-fixed-plan');
    await calm();
    await button('Publish this plan').click();
    await seen('Power promised to 10 of 12');
    await mode('Normal');
  });

  await step('a ticket says yes with its times', async () => {
    const rosa = (await view()).people.find((p) => p.label === 'Rosa');
    const phone = await browser.newPage({ viewport: { width: 400, height: 800 } });
    watch(phone);
    await phone.goto(`${server.url}/t/${rosa.ticket}`);
    await phone.getByRole('heading', { name: 'Yes, you have power' }).waitFor();
    await phone.locator('.ticket-runs li', { hasText: '17:00' }).waitFor();
    if (SCREENS) await phone.screenshot({ path: join(SCREENS, '17-ticket-yes.png') });
    await phone.close();
  });

  await step('replay: live and rebuilt fingerprints match', async () => {
    await tab('Log').click();
    await button('Replay the log').click();
    await seen('They match');
    const prints = await page.locator('.replay .print').allInnerTexts();
    assert.equal(prints[0], prints[1]);
    assert.equal(prints[0], (await view()).fingerprint.slice(0, 32));
  });
  await shot('9-log');

  await step('a live drill shows on the pipeline and in the verdict', async () => {
    await tab('Chaos').click();
    await page.locator('.cases > li').nth(9).waitFor();
    await page.locator('[data-case=solver_hang]').getByRole('button', { name: /^Run live/ }).click();
    await page.locator('[data-case=solver_hang] .verdict').waitFor({ timeout: 30000 });
    await page.locator('#run-kind', { hasText: 'Chaos drill' }).waitFor();
    assert.match(await page.locator('[data-case=solver_hang] .outcome').innerText(), /^Recovered/);
    await page.locator('.stage[data-stage=plan] .detail.fallback').waitFor();
  });
  await sizes('10-live-drill');
  const flow = performance.now() - started;

  await step('all ten drills recover in sandboxes and leave the live hub alone', async () => {
    const before = await view();
    await button('Run all ten in sandboxes').click();
    await seen('10 of 10 drills recovered');
    assert.equal(await page.locator('.verdict:not(.failed)').count(), 10);
    assert.equal((await view()).fingerprint, before.fingerprint);
    await shot('11-all-drills');
    await button('History').click();
    await page.locator('.history .runs > li').nth(12).waitFor();
    await shot('12-history');
    await button('Hide history').click();
  });

  await step('a script typed as a name is shown as plain text', async () => {
    await calm();
    await tab('People').click();
    await page.getByLabel('Name of the person').fill(SCRIPT.slice(0, 40));
    await button('Add this person').click();
    await page.locator('#rows .who b').getByText(SCRIPT.slice(0, 40), { exact: true }).waitFor();
    await tab('People').click();
    await page.locator('.people b').getByText(SCRIPT.slice(0, 40), { exact: true }).waitFor();
    assert.equal(await page.evaluate(() => window.hacked), undefined);
    assert.equal(await page.locator('#app script, #app img').count(), 0);
  });
  await sizes('13-people');

  await step('a ventilator is sent to hospital, not added', async () => {
    const before = (await view()).people.length;
    await page.locator('select[name=choice]').selectOption({ label: 'Something else' });
    await page.getByLabel('Name of the device').fill('Ventilator');
    await page.getByLabel('Name of the person').fill('Sam');
    expectRefusal(422, '/api/commands');
    await button('Add this person').click();
    await page.getByRole('dialog').getByText('Get this person to a hospital').waitFor();
    await seen('Call emergency services');
    await shot('14-hospital');
    await button('I understand').click();
    assert.equal((await view()).people.length, before);
  });

  await step('a change made elsewhere is explained, and nothing is applied twice', async () => {
    await page.locator('select[name=choice]').selectOption({ label: 'CPAP' });
    await page.getByLabel('Name of the person').fill('Lee');
    // Another coordinator changes the forecast while this screen's request is on its way.
    await page.route('**/api/commands', async (route) => {
      const now = await view();
      await context.request.post(`${server.url}/api/commands`, { data: { idempotency_key: 'other-screen-1', expected_version: now.version, body: { type: 'set_forecast', cloudy_slots: 5 } } });
      await route.continue();
    }, { times: 1 });
    expectRefusal(409, '/api/commands');
    await button('Add this person').click();
    await seen('Something changed while you were working.');
    assert.equal((await view()).people.filter((p) => p.label === 'Lee').length, 0);
    assert.equal(await page.getByLabel('Name of the person').inputValue(), 'Lee');
    await shot('15-stale');
  });

  await step('a lost answer is retried with the same key', async () => {
    const keys = [];
    await page.route('**/api/commands', async (route) => {
      keys.push(route.request().postDataJSON().idempotency_key);
      if (keys.length === 1) { await route.fetch(); await route.abort(); } else await route.continue();
    });
    cut = true;
    await calm();
    await button('Add this person').click();
    await seen('Lee was added.');
    await page.unroute('**/api/commands');
    cut = false;
    assert.equal(keys.length, 2);
    assert.equal(keys[0], keys[1]);
    assert.equal((await view()).people.filter((p) => p.label === 'Lee').length, 1);
  });

  await step('time, battery reading and forecast can be set', async () => {
    await calm();
    await tab('Night').click();
    await page.getByLabel('Correct the battery reading').fill('70');
    await button('Correct').click();
    await page.locator('#percent', { hasText: '70%' }).waitFor();
    await calm();
    await page.getByLabel('Cloudy half-hours to plan for').fill('3');
    await button('Set').click();
    await page.locator('#cloud-now', { hasText: 'Now 3' }).waitFor();
    await calm();
    await shot('16-night');
  });

  await step('the chart can be read by keyboard and as a table', async () => {
    await page.locator('#chart-svg').focus();
    await page.keyboard.press('ArrowRight');
    await page.locator('.tip', { hasText: 'Reserve' }).waitFor();
    await page.keyboard.press('Escape');
    await button('Show numbers').click();
    assert.equal(await page.locator('#chart-table tbody tr').count(), 49);
    await button('Show numbers').click();
    await tab('Night').focus();
    await page.keyboard.press('ArrowRight');
    assert.equal(await tab('Chaos').getAttribute('aria-selected'), 'true');
  });

  await step('guest tickets answer yes, no and waiting, with nobody else on them', async () => {
    const { people } = await view();
    for (const status of ['yes', 'no', 'waiting']) {
      const person = people.find((p) => p.status === status);
      if (!person) { assert.notEqual(status, 'yes'); continue; }
      const phone = await browser.newPage({ viewport: { width: 400, height: 800 } });
      watch(phone);
      await phone.goto(`${server.url}/t/${person.ticket}`);
      await phone.locator('.ticket-who', { hasText: person.label }).waitFor();
      const text = await phone.locator('body').innerText();
      for (const other of people.filter((p) => p.id !== person.id && p.label !== person.label)) assert.ok(!text.includes(other.label), `${other.label} is on the ticket of ${person.label}`);
      if (SCREENS) await phone.screenshot({ path: join(SCREENS, `17-ticket-${status === 'yes' ? 'being-changed' : status}.png`) });
      await phone.close();
    }
    const phone = await browser.newPage({ viewport: { width: 400, height: 800 } });
    watch(phone);
    expectRefusal(404, '/api/tickets/');
    await phone.goto(`${server.url}/t/not-a-ticket`);
    await phone.getByText('This ticket is not valid').waitFor();
    await phone.close();
  });

  await step('reset asks first, then starts again at 16:00', async () => {
    await tab('Night').click();
    await button('Reset the demo night').click();
    await button('Keep this night').click();
    assert.notEqual(await page.locator('#clock').innerText(), '16:00');
    await button('Reset the demo night').click();
    await button('Yes, start again').click();
    await page.locator('#clock', { hasText: '16:00' }).waitFor();
    await seen('11 people are waiting for an answer');
  });

  await step('losing the hub is shown, and nothing pretends to work', async () => {
    await calm();
    cut = true;
    await server.stop();
    await seen('Connection lost.');
    await shot('18-offline');
  });

  assert.deepEqual(problems, [], 'the browser reported problems');
  assert.deepEqual(expected, [], 'an expected refusal never came');
  console.log(`\n${results.length} steps passed. Demo flow, sign-in to live drill: ${(flow / 1000).toFixed(1)} s${SCREENS ? ' including screenshots' : ''}.`);
} catch (err) {
  failure = err;
  const page = browser.contexts()[0]?.pages()[0];
  if (page && SCREENS) await page.screenshot({ path: join(SCREENS, 'failed.png') }).catch(() => {});
  console.error(`\nFailed after ${results.length} steps: ${err.stack}`);
  if (problems.length) console.error(problems.join('\n'));
} finally {
  await browser.close();
  await server.stop();
}
process.exit(failure ? 1 : 0);
