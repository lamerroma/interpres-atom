// Browser check of the admin panel; run by tests/test_admin_ui.py.
//   node tests/ui/admin_ui_check.cjs http://127.0.0.1:PORT PASSWORD
// Settings, glossary, statistics and the announcement go to the real server;
// only the state of the services is made here, to look at every failure.
const {chromium} = require('playwright');

const [base, password] = process.argv.slice(2);
const results = {};
const check = (name, passed, seen) => { results[name] = passed ? 'ok' : 'FAIL: ' + JSON.stringify(seen); };

const memory = {bytes: 0, max_bytes: 1048576};
const GOOD = {version: '2', ollama_ok: true, ollama_latency_ms: 5, models: ['gemma', 'hy'], models_count: 2,
  model: 'gemma', model_available: true, text_model: 'hy', text_model_available: true,
  gateway: {used: true, problem: null, version: '0.2.0', ollama_version: '0.30',
    queue: {slots: 1, active: 1, waiting: 3, oldest_wait_seconds: 65}, counters: {completed: 1234, upstream_errors: 2},
    models: [{name: 'gemma', size_vram_bytes: 8589934592, quantization: 'Q4', context_length: 8192, expires_at: null}]},
  polyglot: {used: true, ok: true, version: '1.14.0'},
  docutranslate: {used: true, ok: true, version: '1.7.11', formats: ['docx', 'xlsx', 'pptx'], refused_formats: []},
  builtin_formats: ['pdf', 'txt'], online_users: 3, online_clients: [{ip: '192.0.2.1', sessions: 2}, {ip: '192.0.2.2', sessions: 1}],
  gpu: {available: true, gpus: []}, stored_results: 1, result_memory: {bytes: 524288, max_bytes: 1048576},
  input_memory: memory, parse_memory: memory, upload_cap_mb: 200, llm_slots: {slots: 1, busy: 0, waiting: 0},
  jobs_by_kind: {text: 2, file: 1}};

(async () => {
  const browser = await chromium.launch();
  const context = await browser.newContext({colorScheme: 'light', viewport: {width: 1440, height: 900},
    httpCredentials: {username: 'admin', password}, timezoneId: 'Europe/Kyiv', acceptDownloads: true});
  const page = await context.newPage();
  const errors = [], external = [];
  page.on('pageerror', (e) => errors.push(e.message));
  page.on('console', (m) => { if (m.type() === 'error' && !/40[01]/.test(m.text())) errors.push(m.text()); });
  page.on('request', (r) => { if (!/^(data|blob):/.test(r.url()) && !r.url().startsWith(base)) external.push(r.url()); });
  let state = GOOD;
  await page.route('**/admin/status', (route) => route.fulfill({json: state}));
  const now = Date.now() / 1000;
  let point = {gpu_index: 0, name: 'GPU', memory_used_mib: 8192, memory_total_mib: null, utilization_percent: null};
  await page.route('**/admin/gpu-history*', (route) => route.fulfill({json: {points:
    [3000, 2970, 2940, 600, 570, 540].map((ago) => ({...point, timestamp: now - ago}))}}));
  const text = (id) => page.innerText('#' + id);
  const open = async (id) => { await page.click(`nav a[href="#${id}"]`); await page.waitForSelector(`#${id}`); };
  const reload = async () => { await page.reload(); await page.waitForSelector('#services li'); };
  const said = (id, want) => page.waitForFunction(([id, want]) => document.getElementById(id).textContent.includes(want),
    [id, want], {timeout: 5000}).then(() => true, () => false);

  // ── state ────────────────────────────────────────────────────────────────
  await page.goto(base + '/admin');
  await page.waitForSelector('#services li');
  check('all_is_well', (await page.getAttribute('#verdict', 'class')).includes('ok')
    && (await text('queue')).replace(/\s+/g, ' ').includes('Запитів у черзі 3 Найдовше очікування 1 хв 5 с')
    && (await text('loaded')).includes('8,0 ГБ') && (await text('users')).includes('192.0.2.1')
    && (await text('services')).includes('1.7.11'), [await text('verdict'), await text('queue')]);
  const wrong = {};
  for (const [name, change, want, kind] of [
    ['gateway', {ollama_ok: false, models: [], gateway: {used: true, problem: 'unreachable'}}, 'Ollama Gateway не відповідає', 'bad'],
    ['ollama', {ollama_ok: false, models: []}, 'Сервер Ollama не відповідає', 'bad'],
    ['polyglot', {polyglot: {used: true, ok: false}}, 'Polyglot не відповідає', 'bad'],
    ['documents', {docutranslate: {...GOOD.docutranslate, ok: false}}, 'DocuTranslate не відповідає: DOCX, XLSX, PPTX', 'bad'],
    ['refused', {docutranslate: {used: true, ok: false, formats: [], refused_formats: ['docx']}}, 'налаштовано неповністю: DOCX', 'bad'],
    ['model', {model: 'gone', model_available: false}, '«gone» немає на сервері', 'bad'],
    ['text_model', {text_model: 'gone', text_model_available: false}, 'буде обрано іншу', 'warn']]) {
    state = {...GOOD, ...change};
    await reload();
    const got = [await page.getAttribute('#verdict', 'class'), await page.$$eval('#verdict li', (l) => l.map((e) => e.textContent))];
    if (got[0] !== 'outcome ' + kind || got[1].length !== 1 || !got[1][0].includes(want)) wrong[name] = got;
  }
  check('every_failure_is_named', !Object.keys(wrong).length, wrong);
  state = GOOD;
  await reload();
  await page.waitForSelector('#gpu-chart svg');
  const line = await page.getAttribute('#gpu-chart .line', 'd');
  await page.hover('#gpu-chart');
  check('gpu_history', (line.match(/M/g) || []).length === 2 && (await page.innerText('.tip')).includes('8,0 ГБ')
    && await page.isHidden('#gpu-metric') && (await text('gpu-note')).includes('nvidia-smi'), [line, await text('gpu-note')]);
  point = {...point, memory_total_mib: 12288, utilization_percent: 40, temperature_c: 60, power_w: 100};
  await reload();
  await page.waitForSelector('#gpu-metric:not([hidden])');
  await page.selectOption('#gpu-metric', 'utilization');
  check('gpu_metrics', await text('gpu-title') === 'Завантаження GPU, %' && (await text('gpu-note')).includes('40 %'), await text('gpu-title'));
  const asked = page.waitForRequest('**/admin/gpu-history?hours=6');
  await page.selectOption('#gpu-hours', '6');
  check('gpu_period', await asked.then(() => true));

  // ── settings ─────────────────────────────────────────────────────────────
  await open('settings');
  const visible = (selector) => page.isVisible(`#settings-form ${selector}`);
  check('only_settings_with_effect', !await visible('[name=base_url]') && !await visible('[name=insert_mode]')
    && await visible('[name=polyglot_model]') && await visible('[name=temperature]')
    && (await text('builtin-hint')).startsWith('Перекладає PDF, TXT.') && await text('chars-hint') === 'Текст і файли TXT'
    && await page.isDisabled('#settings-save'), await text('builtin-hint'));
  const before = await (await context.request.get(base + '/config')).json();
  await page.selectOption('[name=model]', 'hy');
  await page.fill('[name=max_upload_mb]', '201');
  const marked = await page.isVisible('#settings-dirty');
  await page.click('#settings-save');
  const same = await (await context.request.get(base + '/config')).json();
  await page.fill('[name=max_upload_mb]', '77');
  await page.click('#settings-save');
  const stored = await said('settings-said', 'Збережено');
  const after = await (await context.request.get(base + '/config')).json();
  check('settings_are_saved', marked && same.max_upload_mb === before.max_upload_mb && stored
    && JSON.stringify(after) === JSON.stringify({...before, model: 'hy', max_upload_mb: 77})
    && await page.isHidden('#settings-dirty'), [before, after]);
  await page.fill('[name=retry]', '5');
  await page.click('#settings-undo');
  const undone = await page.inputValue('[name=retry]');
  await page.click('#settings-defaults');
  await said('settings-said', 'ще не збережено');
  check('undo_and_defaults', undone === String(after.retry) && await page.inputValue('[name=max_upload_mb]') === '50'
    && (await (await context.request.get(base + '/config')).json()).max_upload_mb === 77, undone);
  await page.click('#settings-undo');
  state = {...GOOD, gateway: {used: false}, polyglot: {used: false}, docutranslate: {used: false, formats: [], refused_formats: []},
    builtin_formats: ['docx', 'xlsx', 'pptx', 'pdf', 'txt']};
  await open('status');
  await open('settings');
  await page.waitForSelector('[name=base_url]', {state: 'visible'});
  await page.selectOption('[name=insert_mode]', 'append');
  check('settings_without_v2_services', !await visible('[name=polyglot_model]') && await visible('[name=separator]')
    && (await text('model-hint')) === 'Документи й текст');
  await page.click('#settings-undo');
  state = GOOD;

  // ── glossary ─────────────────────────────────────────────────────────────
  await open('glossary');
  const upload = async (content) => {
    await page.setInputFiles('#glossary-file', {name: 't.csv', mimeType: 'text/csv', buffer: Buffer.from(content)});
    await page.click('#glossary-form button');
  };
  await upload('en,uk,domain,note\nvalve,<b>клапан</b>,nuclear,"=1+1"\n');
  await said('glossary-table', '<b>клапан</b>');
  check('glossary_upload', (await text('glossary-said')).includes('Власних термінів: 1') && !await page.$('#glossary-table b'),
    await text('glossary-said'));
  await upload(Buffer.from([0x65, 0x6e, 0x2c, 0x75, 0x6b, 0x0a, 0x61, 0x2c, 0xcf, 0x0a]));
  check('glossary_error', await said('glossary-said', 'UTF-8'), await text('glossary-said'));
  const [file] = await Promise.all([page.waitForEvent('download'), page.click('#glossary-export')]);
  check('glossary_export', file.suggestedFilename() === 'glossary_custom.csv', file.suggestedFilename());
  await page.click('#glossary-clear');
  await page.click('#confirm button[value=no]');
  const kept = await text('glossary-table');
  await page.click('#glossary-clear');
  await page.click('#confirm-yes');
  check('glossary_clear_asks_first', kept.includes('valve') && await said('glossary-table', 'Власних термінів ще немає'), kept);

  // ── statistics (rows written by tests/test_admin_ui.py) ──────────────────
  await open('stats');
  await page.waitForSelector('#stats-table tbody tr');
  const rows = () => page.$$eval('#stats-table tbody tr', (r) => r.map((e) => e.innerText.replace(/\s+/g, ' ')));
  const all = await rows();
  check('stats', all.length === 3 && all[0].includes('XLSX') && all[0].includes('Неповний')
    && all[1].includes('Помилка Обрана модель недоступна') && all[2].includes('Англійська → Українська 1 200 симв. 1 хв 2 с Успішно'), all);
  await page.selectOption('#stats-kind', 'text');
  await page.selectOption('#stats-status', 'error');
  const filtered = await rows();
  await page.selectOption('#stats-status', '');
  await page.selectOption('#stats-kind', '');
  await page.fill('#stats-search', 'xlsx українська');
  check('stats_filters', filtered.length === 1 && filtered[0].includes('Помилка') && (await rows()).length === 1, [filtered, await rows()]);
  await page.click('#stats-clear');
  await page.click('#confirm-yes');
  check('stats_clear', await said('stats-table', 'Завдань ще не було'));

  // ── announcement ─────────────────────────────────────────────────────────
  await open('announcement');
  await page.check('[name=enabled]');
  await page.click('#ann-form button');
  const refused = await said('ann-said', 'Текст оголошення порожній');
  await page.fill('[name=text]', 'Роботи <i>о 18:00</i>');
  await page.selectOption('[name=level]', 'critical');
  await page.fill('[name=ends_at]', '2099-01-02T10:30');
  await page.click('#ann-form button');
  await said('ann-said', 'Збережено');
  const announced = await (await context.request.get(base + '/admin/announcement')).json();
  check('announcement', refused && announced.ends_at === '2099-01-02T08:30:00.000Z' && announced.dismissible === false
    && (await text('ann-state')).startsWith('Зараз його бачать') && await text('ann-preview') === 'Роботи <i>о 18:00</i>'
    && await page.isDisabled('[name=dismissible]'), announced);
  await page.reload();
  await said('ann-state', 'Збережено');
  check('announcement_time_of_the_reader', await page.inputValue('[name=ends_at]') === '2099-01-02T10:30');

  // ── frame ────────────────────────────────────────────────────────────────
  const theme = () => page.evaluate(() => document.documentElement.dataset.theme);
  await page.click('#theme');
  await page.reload();
  check('theme', await theme() === 'dark', await theme());
  const wide = [];
  for (const width of [360, 768, 1280, 2560]) {
    await page.setViewportSize({width, height: 800});
    for (const id of ['status', 'settings', 'glossary', 'stats', 'announcement']) {
      await open(id);
      const over = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
      if (over > 0) wide.push([width, id, over]);
    }
  }
  check('no_horizontal_scroll', !wide.length, wide);
  await page.click('#logout');
  await page.waitForURL(base + '/');
  check('logout', true);
  check('no_errors_or_external_requests', !errors.length && !external.length, [errors, external]);
  console.log(JSON.stringify(results));
  await browser.close();
})().catch((e) => { console.error(e, results); process.exit(1); });
