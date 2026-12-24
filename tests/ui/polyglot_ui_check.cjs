// Browser check of /polyglot; run by tests/integration/test_polyglot.py.
// Prints one JSON line with what the user would see.
const {chromium} = require('playwright');

(async () => {
  const browser = await chromium.launch();
  const context = await browser.newContext();
  const errors = [];
  context.on('page', (p) => {
    p.on('pageerror', (e) => errors.push(e.message));
    p.on('console', (m) => { if (m.type() === 'error') errors.push(m.text()); });
  });
  const main = await context.newPage();
  await main.goto(process.argv[2]);
  const [page] = await Promise.all([context.waitForEvent('page'), main.click('a.tab')]);
  await page.waitForSelector('#go:not([disabled])');
  const text = (id) => page.textContent('#' + id);
  const seen = {default_model: await page.inputValue('#model')};
  await page.waitForSelector('#announce:not([hidden])');
  seen.announcement = await text('announce');
  await page.selectOption('#model', process.argv[4]);

  await page.fill('#input', 'Pressure 17.6 MPa.\n\nCheck valve K-101 and the MSIV.');
  await page.fill('#terms', 'no equals sign');
  await page.click('#go');
  seen.bad_glossary = await text('status');

  await page.fill('#terms', 'valve | valves = клапан | вентиль');
  await page.click('#go');
  await page.waitForSelector('#copy:not([hidden])');
  for (const id of ['result', 'metrics', 'warnings', 'review', 'status']) seen[id] = await text(id);
  seen.terms = await text('term-counts');

  await page.click('#go');
  await page.waitForFunction(() => document.getElementById('result').textContent.length > 5);
  await page.click('#stop');
  await page.waitForFunction(() => !document.getElementById('go').disabled);
  seen.stopped = await text('status');
  await page.fill('#input', process.argv[3]);
  await page.click('#go');
  await page.waitForSelector('#copy:not([hidden])');
  seen.lost = await page.$eval('#status', (e) => [e.textContent, e.className]);
  seen.stored = await page.evaluate(() => localStorage.length + sessionStorage.length);
  seen.errors = errors;
  console.log(JSON.stringify(seen));
  await browser.close();
})().catch((e) => { console.error(e); process.exit(1); });
