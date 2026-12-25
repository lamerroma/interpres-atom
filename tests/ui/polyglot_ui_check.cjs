// Browser check of the text section with Polyglot; run by
// tests/integration/test_polyglot.py.  Prints one JSON line with what the user sees.
const {chromium} = require('playwright');

(async () => {
  const browser = await chromium.launch();
  const page = await (await browser.newContext()).newPage();
  const errors = [];
  page.on('pageerror', (e) => errors.push(e.message));
  page.on('console', (m) => { if (m.type() === 'error') errors.push(m.text()); });
  await page.goto(process.argv[2] + '/polyglot');       // the former address
  const text = (id) => page.textContent('#' + id);
  const outcome = () => page.$eval('#text-outcome', (e) => [e.className, e.querySelector('strong').textContent]);
  const finished = async () => {
    await page.click('#text-go');
    await page.waitForSelector('#text-outcome:not([hidden]) #text-details', {state: 'attached'});
  };
  await page.waitForSelector('#text-model option', {state: 'attached'});
  const seen = {default_model: await page.inputValue('#text-model')};
  await page.waitForSelector('#announce:not([hidden])');
  seen.announcement = await text('announce-text');
  await page.click('#text-more');
  await page.selectOption('#text-model', process.argv[4]);

  // the source language is left to the detection
  await page.fill('#text-input', 'Pressure 17.6 MPa.\n\nCheck valve K-101 and the MSIV.');
  seen.detected = await text('text-detected');
  await page.fill('#text-terms', 'no equals sign');
  await page.click('#text-go');
  seen.bad_glossary = await text('text-outcome');

  await page.fill('#text-terms', 'valve | valves = клапан | вентиль');
  await finished();
  seen.result = await page.inputValue('#text-result');
  seen.outcome = await outcome();
  seen.notes = await page.textContent('#text-outcome > ul');
  seen.review = await text('text-review');
  seen.details = await text('text-details');
  await page.click('#text-copy');
  seen.copy = await text('text-copy');
  await page.fill('#text-terms', '');
  await page.click('#text-terms');
  await page.keyboard.press('Control+V');
  seen.copied = await page.inputValue('#text-terms');
  await page.fill('#text-terms', 'valve = клапан');

  await page.uncheck('#text-glossary');
  await finished();
  seen.without_glossary = await text('text-details');
  await page.check('#text-glossary');

  await page.click('#text-go');
  await page.waitForFunction(() => document.getElementById('text-result').value.length > 5);
  await page.click('#text-stop');
  await page.waitForSelector('#text-go:not([disabled])');
  seen.stopped = await text('text-outcome');
  await page.fill('#text-input', process.argv[3]);
  await finished();
  seen.lost = await outcome();
  seen.stored = await page.evaluate(() => localStorage.length + sessionStorage.length);
  seen.errors = errors;
  console.log(JSON.stringify(seen));
  await browser.close();
})().catch((e) => { console.error(e); process.exit(1); });
