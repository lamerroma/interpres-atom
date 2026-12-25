// Browser check of the text section without Polyglot (/translate), run by
// tests/test_text_ui_browser.py.
//   node tests/ui/text_ui_check.mjs http://127.0.0.1:PORT
// Needs Node Playwright with Chromium. Prints one JSON line with results.
import { createRequire } from 'module';
const require = createRequire(import.meta.url);
const { chromium } = require('playwright');

const base = process.argv[2];
const results = {};
const check = (name, passed, seen) => { results[name] = passed ? 'ok' : 'FAIL: ' + JSON.stringify(seen); };

const browser = await chromium.launch(process.env.PW_CHROMIUM ? { executablePath: process.env.PW_CHROMIUM } : {});
const page = await browser.newPage();
const posts = [], external = [];
page.on('request', r => {
  if (r.method() === 'POST') posts.push(new URL(r.url()).pathname);
  if (!r.url().startsWith(base) && !r.url().startsWith('data:')) external.push(r.url());
});
const translateCalls = () => posts.filter(p => p.startsWith('/translate') || p.startsWith('/polyglot')).length;
const translated = async (part) => {
  await page.click('#text-go');
  await page.waitForFunction((part) => document.getElementById('text-outcome').textContent.startsWith('Переклад завершено')
    && document.getElementById('text-result').value.includes(part), part, { timeout: 15000 });
  return page.inputValue('#text-result');
};

await page.goto(base + '/', { waitUntil: 'load' });
await page.waitForSelector('#text-from option', { state: 'attached' });

const langs = [await page.inputValue('#text-from'), await page.inputValue('#text-to')];
check('default_langs', langs.join() === 'auto,Ukrainian', langs);
check('no_polyglot_settings', await page.isHidden('#text-glossary-label') && await page.isHidden('#text-more'));

await page.click('#text-input');
await page.keyboard.type('Close the valve.');
await page.waitForTimeout(1000);
check('no_translate_on_typing', translateCalls() === 0, posts);

// layout (blank line, tabs) is kept; the result is plain text
const source = 'Bold text\n\n\tTH-01\t12.5';
await page.fill('#text-input', source);
const laidOut = await translated('TH-01');
check('button_translates_with_layout', laidOut === 'UK<Bold text>\n\n\tTH-01\t12.5', laidOut);
check('one_request', translateCalls() === 1 && posts.includes('/translate'), posts);

await page.fill('#text-input', '');
await page.click('#text-input');
await page.keyboard.type('Line one.');
await page.keyboard.press('Enter');
await page.keyboard.press('Enter');
await page.keyboard.type('Line two.');
const typed = await translated('Line two');
check('typed_lines_kept', typed === 'UK<Line one.>\n\nUK<Line two.>', typed);

await page.fill('#text-input', '<img src=x onerror="window.__xss=1"> *a* # b');
const literal = await translated('<img src=x');
check('result_is_literal_text', await page.locator('main img').count() === 0
  && !(await page.evaluate(() => window.__xss)), literal);

await page.fill('#text-input', 'SLOW sentence that takes a while to translate for the stop button test.');
await page.click('#text-go');
await page.waitForFunction(() => document.getElementById('text-result').value.length > 3, null, { timeout: 10000 });
await page.click('#text-stop');
await page.waitForSelector('#text-go:not([disabled])');
const afterStop = await page.textContent('#text-outcome');
check('stop_cancels', afterStop.startsWith('Переклад скасовано.') && posts.some(p => p.startsWith('/stop/')),
  { afterStop, posts });

check('no_external_requests', external.length === 0, external);

await browser.close();
console.log(JSON.stringify(results));
