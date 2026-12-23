// Browser check of the text tab (Issue #6), run by tests/test_text_ui_browser.py.
//   node tests/ui/text_ui_check.mjs http://127.0.0.1:PORT
// Needs Node Playwright with Chromium. Prints one JSON line with results.
import { createRequire } from 'module';
const require = createRequire(import.meta.url);
const { chromium } = require('playwright');

const base = process.argv[2];
const results = {};
const fail = (name, msg) => { results[name] = 'FAIL: ' + msg; };
const ok = (name) => { results[name] = 'ok'; };

const browser = await chromium.launch(process.env.PW_CHROMIUM ? { executablePath: process.env.PW_CHROMIUM } : {});
const page = await browser.newPage();
const posts = [];
page.on('request', r => { if (r.method() === 'POST') posts.push(new URL(r.url()).pathname); });
const translateCalls = () => posts.filter(p => p === '/translate' || p === '/translate-html').length;
const external = [];
page.on('request', r => { if (!r.url().startsWith(base)) external.push(r.url()); });

await page.goto(base + '/', { waitUntil: 'load' });
await page.waitForSelector('#lang_from option', { state: 'attached' });

// 1. auto language detection is still the default source
const from = await page.$eval('#lang_from', el => el.value);
const to = await page.$eval('#lang_to', el => el.value);
from === 'auto' && to === 'Ukrainian' ? ok('default_langs') : fail('default_langs', `${from} -> ${to}`);

// 2. typing does not translate
await page.click('#input');
await page.keyboard.type('Close the valve.');
await page.waitForTimeout(1500);
translateCalls() === 0 ? ok('no_translate_on_typing') : fail('no_translate_on_typing', String(translateCalls()));

// 3. paste of HTML + image inserts plain text only, no translation
await page.$eval('#input', el => { el.textContent = ''; el.focus(); });
await page.evaluate(() => {
  const dt = new DataTransfer();
  dt.setData('text/html', '<p><b>Bold</b> <img src="data:image/png;base64,iVBORw0KGgo="> text</p>');
  dt.setData('text/plain', 'Bold text\n\n\tTH-01\t12.5');
  dt.items.add(new File([new Uint8Array([137, 80, 78, 71])], 'x.png', { type: 'image/png' }));
  document.getElementById('input').dispatchEvent(
    new ClipboardEvent('paste', { clipboardData: dt, bubbles: true, cancelable: true }));
});
await page.waitForTimeout(1200);
const pasted = await page.$eval('#input', el => ({ html: el.innerHTML, text: el.innerText }));
const noRich = !/<img|<b>|<p>/i.test(pasted.html);
noRich && pasted.text.includes('Bold text') ? ok('paste_plain_text_only')
  : fail('paste_plain_text_only', JSON.stringify(pasted));
translateCalls() === 0 ? ok('no_translate_on_paste') : fail('no_translate_on_paste', String(translateCalls()));

// 4. button translates; layout (blank line, tabs) is kept; result is plain text
await page.click('#btn-translate');
await page.waitForFunction(() => document.getElementById('text-status').textContent.startsWith('Готово'), null, { timeout: 15000 });
const res = await page.$eval('#result', el => ({ text: el.innerText, html: el.innerHTML }));
const expected = 'UK<Bold text>\n\n\tTH-01\t12.5';
res.text === expected ? ok('button_translates_with_layout') : fail('button_translates_with_layout', JSON.stringify(res));
translateCalls() === 1 && posts.includes('/translate') ? ok('one_request') : fail('one_request', JSON.stringify(posts));

// 4b. lines typed with Enter keep their blank line
await page.$eval('#input', el => { el.textContent = ''; el.focus(); });
await page.keyboard.type('Line one.');
await page.keyboard.press('Enter');
await page.keyboard.press('Enter');
await page.keyboard.type('Line two.');
await page.click('#btn-translate');
await page.waitForFunction(() => document.getElementById('text-status').textContent.startsWith('Готово')
  && document.getElementById('result').innerText.includes('Line two'), null, { timeout: 15000 });
const typed = await page.$eval('#result', el => el.innerText);
typed === 'UK<Line one.>\n\nUK<Line two.>' ? ok('typed_lines_kept') : fail('typed_lines_kept', JSON.stringify(typed));

// 4c. number format: "as in the source" by default, the choice is sent
const bodies = [];
page.on('request', r => { if (r.url().endsWith('/translate')) bodies.push(JSON.parse(r.postData())); });
const sendNumbers = async () => {
  await page.click('#btn-translate');
  await page.waitForFunction(() => document.getElementById('text-status').textContent.startsWith('Готово'), null, { timeout: 15000 });
};
await sendNumbers();
await page.selectOption('#number_format', 'target');
await sendNumbers();
await page.selectOption('#number_format', 'source');
bodies.map(b => b.number_format).join() === 'source,target' ? ok('number_format_choice')
  : fail('number_format_choice', JSON.stringify(bodies.map(b => b.number_format)));

// 5. HTML-looking text is shown literally (no injection)
await page.$eval('#input', el => { el.textContent = ''; el.focus(); });
await page.keyboard.insertText('<img src=x onerror="window.__xss=1"> *a* # b');
await page.click('#btn-translate');
await page.waitForFunction(() => document.getElementById('text-status').textContent.startsWith('Готово'), null, { timeout: 15000 });
const lit = await page.$eval('#result', el => ({ text: el.innerText, imgs: el.querySelectorAll('img').length }));
const xss = await page.evaluate(() => window.__xss === 1);
lit.imgs === 0 && !xss && lit.text.includes('<img src=x') ? ok('result_is_literal_text') : fail('result_is_literal_text', JSON.stringify({ lit, xss }));

// 6. stop cancels a running translation
await page.$eval('#input', el => { el.textContent = ''; el.focus(); });
await page.keyboard.insertText('SLOW sentence that takes a while to translate for the stop button test.');
await page.click('#btn-translate');
await page.waitForFunction(() => document.getElementById('result').innerText.length > 3, null, { timeout: 10000 });
await page.click('#btn-stop');
await page.waitForTimeout(800);
const afterStop = await page.evaluate(() => ({
  status: document.getElementById('text-status').textContent,
  enabled: !document.getElementById('btn-translate').disabled,
}));
afterStop.status === 'Зупинено' && afterStop.enabled && posts.some(p => p.startsWith('/stop/'))
  ? ok('stop_cancels') : fail('stop_cancels', JSON.stringify({ afterStop, posts }));

external.length === 0 ? ok('no_external_requests') : fail('no_external_requests', external.join(' '));

await browser.close();
console.log(JSON.stringify(results));
