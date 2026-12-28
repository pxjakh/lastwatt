// Two strangers use the public demo at once. Run: node tests/e2e/public.mjs https://the-demo.example
// The server must run with LASTWATT_DEMO=1. Waits are long, because a free server may have to wake up first.
import assert from 'node:assert/strict';
import { execSync } from 'node:child_process';
import { createRequire } from 'node:module';
import { join } from 'node:path';

const url = process.argv[2];
if (!url) { console.error('Give the address of the demo.'); process.exit(2); }

function playwright() {
  const require = createRequire(import.meta.url);
  try { return require('playwright'); } catch { return require(join(execSync('npm root -g').toString().trim(), 'playwright')); }
}

const browser = await playwright().chromium.launch();
const problems = [];
let last = performance.now();
const done = (name) => { console.log(`ok ${name} (${((performance.now() - last) / 1000).toFixed(1)} s)`); last = performance.now(); };

async function visitor() {
  const context = await browser.newContext({ viewport: { width: 1366, height: 768 } });
  const page = await context.newPage();
  page.setDefaultTimeout(90_000);
  page.on('pageerror', (e) => problems.push(e.message));
  await page.goto(url, { timeout: 120_000 });
  await page.getByRole('button', { name: 'Start the demo' }).click();
  await page.getByText('11 people are waiting for an answer').first().waitFor();
  const press = (name, exact = true) => page.getByRole('button', { name, exact }).click();
  const seen = (text) => page.getByText(text).first().waitFor();
  const view = () => page.evaluate(() => fetch('/api/view').then((r) => r.json()));
  return { page, press, seen, view };
}

try {
  const ann = await visitor();
  done('a visitor starts the demo without a PIN');
  const bob = await visitor();
  const untouched = (await bob.view()).fingerprint;
  done('a second visitor gets a hub too');

  await ann.press('Make a plan');
  await ann.seen('Power for 9 of 11. Nobody loses a promise.');
  assert.equal((await ann.view()).proposal.engine, 'cp-sat', 'the solver was too slow, so the backup planner stepped in');
  await ann.press('Publish this plan');
  await ann.page.locator('#mode', { hasText: 'Normal' }).waitFor();
  done('plan and publish');

  await ann.press('Skip to 20:00');
  await ann.page.locator('#clock', { hasText: '20:00' }).waitFor();
  await ann.press('Grace arrives');
  await ann.press('Add this person');
  await ann.press('Make a plan');
  await ann.seen('Power for Grace means 4 people lose theirs');
  await ann.press('Find the smallest fix');
  await ann.press(/^Add [\d.]+ kWh and make a new plan$/, false);
  await ann.seen('Power for 10 of 12. Nobody loses a promise.');
  await ann.press('Publish this plan');
  await ann.seen('Power promised to 10 of 12');
  done('Grace arrives, smallest fix, publish');

  await ann.page.locator('.live', { hasText: /\d+ W/ }).first().waitFor();
  const phone = await browser.newPage();
  phone.setDefaultTimeout(60_000);
  const rosa = (await ann.view()).people.find((p) => p.label === 'Rosa');
  await phone.goto(`${url.replace(/\/$/, '')}/t/${rosa.ticket}`);
  await phone.getByRole('heading', { name: 'Yes, you have power' }).waitFor();
  done('a ticket opens on another device');

  await ann.page.getByRole('tab', { name: 'Chaos' }).click();
  for (const drill of ['poisoned_plan', 'solver_hang']) {
    const card = ann.page.locator(`[data-case=${drill}]`);
    await card.getByRole('button', { name: /^Run live/ }).click();
    await card.locator('.verdict').waitFor();
    assert.match(await card.locator('.outcome').innerText(), /^Recovered/);
    done(`live drill ${drill}`);
  }
  await ann.page.getByRole('tab', { name: 'Log' }).click();
  await ann.press('Replay the log');
  await ann.seen('They match');
  done('replay the log');

  assert.equal((await bob.view()).fingerprint, untouched);
  await bob.press('Make a plan');
  await bob.seen('Power for 9 of 11. Nobody loses a promise.');
  done('the second visitor noticed nothing and can still plan');

  await ann.press('Leave the demo');
  await ann.page.getByRole('button', { name: 'Start the demo' }).waitFor();
  assert.equal(await ann.page.evaluate(() => fetch('/api/view').then((r) => r.status)), 401);
  done('leaving removes the hub');
  assert.deepEqual(problems, []);
} finally { await browser.close(); }
