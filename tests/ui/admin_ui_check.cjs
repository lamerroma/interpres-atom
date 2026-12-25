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
  model: 'gemma', model_available: true, builtin_model: 'gemma', builtin_model_available: true, text_model: 'hy', text_model_available: true,
  gateway: {used: true, problem: null, version: '0.2.0', ollama_version: '0.30',
    queue: {slots: 1, active: 1, waiting: 3, oldest_wait_seconds: 65, max_waiting: 200}, counters: {completed: 1234, upstream_errors: 2},
    models: [{name: 'gemma', size_vram_bytes: 8589934592, quantization: 'Q4', context_length: 8192, expires_at: null}]},
  polyglot: {used: true, ok: true, version: '1.14.0'},
  docutranslate: {used: true, ok: true, version: '1.7.11', formats: ['docx', 'xlsx', 'pptx'], refused_formats: []},
  builtin_formats: ['pdf', 'txt'], online_users: 3, online_clients: [{ip: '192.0.2.1', sessions: 2}, {ip: '192.0.2.2', sessions: 1}],
  gpu: {available: true, gpus: []}, stored_results: 1, result_memory: {bytes: 524288, max_bytes: 1048576},
  input_memory: memory, parse_memory: memory, upload_cap_mb: 200, llm_slots: {slots: 1, busy: 0, waiting: 0},
  jobs_by_kind: {text: 2, file: 1}, active_jobs: 3, oldest_job_ms: 5000, maintenance: false,
  server_memory: {bytes: 1048576, max_bytes: 2097152}, server_limits: {jobs_per_browser: 3, jobs: 50, docutranslate_jobs: 4}};

(async () => {
  const browser = await chromium.launch();
  const context = await browser.newContext({colorScheme: 'light', viewport: {width: 1440, height: 900},
    httpCredentials: {username: 'admin', password}, timezoneId: 'Europe/Kyiv', acceptDownloads: true});
  const page = await context.newPage();
  const errors = [], external = [];
  page.on('pageerror', (e) => errors.push(e.message));
  page.on('console', (m) => { if (m.type() === 'error' && !/40[019]/.test(m.text())) errors.push(m.text()); });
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
    ['builtin_model', {builtin_model: 'gone', builtin_model_available: false}, 'вбудованого рушія «gone» немає на сервері', 'bad'],
    ['long_queue', {gateway: {...GOOD.gateway, queue: {...GOOD.gateway.queue, oldest_wait_seconds: 700}}}, 'Черга до GPU довга: 3 запити, найдовше очікування 11 хв 40 с', 'warn'],
    ['full_queue', {gateway: {...GOOD.gateway, queue: {...GOOD.gateway.queue, waiting: 190}}}, 'Черга до GPU довга: 190 запитів', 'warn'],
    ['stuck_job', {oldest_job_ms: 3.7e6}, 'Одне із завдань триває 1 год 1 хв', 'warn'],
    ['memory', {server_memory: {bytes: 95, max_bytes: 100}}, "Interpres-Atom загалом: пам'ять майже вичерпано, 95 %", 'warn'],
    ['maintenance', {maintenance: true}, 'режим обслуговування', 'warn'],
    ['text_model', {text_model: 'gone', text_model_available: false}, 'буде обрано іншу', 'warn'],
    ['settings_file', {settings_problem: 'previous'}, 'Файл налаштувань був пошкоджений', 'warn']]) {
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
  const asked = page.waitForRequest('**/admin/gpu-history?hours=12');
  await page.selectOption('#gpu-hours', '12');
  check('gpu_period', await asked.then(() => true));

  // ── running jobs, maintenance ────────────────────────────────────────────
  let jobs = [{id: 'a/b', ip: '192.0.2.7', kind: 'file', format: 'docx', size_bytes: 2048, chars: null, pct: 40, state: 'running', ahead: 0, waited_ms: 3000, total_ms: 65000},
    {id: 'c', ip: '192.0.2.8', kind: 'text', format: null, size_bytes: null, chars: 1200, pct: 0, state: 'waiting', ahead: 2, waited_ms: 5000, total_ms: 5000}];
  await page.route('**/admin/jobs', (route) => route.fulfill({json: {jobs}}));
  let cancelled = '';
  await page.route('**/admin/jobs/*/cancel', (route) => { cancelled = route.request().url(); jobs = [jobs[1]]; return route.fulfill({json: {ok: true}}); });
  await reload();
  await page.waitForSelector('#jobs-table tbody tr');
  const running = (await text('jobs-table')).replace(/\s+/g, ' ');
  await page.click('#jobs-table button');
  await page.click('#confirm button[value=no]');
  const untouchedJob = cancelled === '';
  await page.click('#jobs-table button');
  await page.click('#confirm-yes');
  await page.waitForFunction(() => document.querySelectorAll('#jobs-table tbody tr').length === 1);
  check('jobs', untouchedJob && cancelled.endsWith('/admin/jobs/a%2Fb/cancel')
    && running.includes('192.0.2.7 DOCX 2 КБ виконується, 40 % 3 с 1 хв 5 с') && running.includes('192.0.2.8 Текст 1 200 симв. у черзі, попереду 2'), [running, cancelled]);
  await page.click('#maintenance-switch');
  await page.click('#confirm-yes');
  await page.waitForResponse('**/admin/maintenance').catch(() => {});
  state = {...GOOD, maintenance: true, active_jobs: 0, stored_results: 2};
  await reload();
  const closed = await (await context.request.get(base + '/announcement')).json(), ready = await text('maintenance-state');
  await open('settings');
  const alerted = await page.isVisible('#status-alert') && (await page.title()).startsWith('(1) ');
  await open('status');
  state = GOOD;
  await page.click('#maintenance-switch');
  await said('maintenance-switch', 'Увімкнути');
  check('maintenance', closed.maintenance && ready.includes('можна оновлювати') && ready.includes(': 2') && alerted
    && !(await (await context.request.get(base + '/announcement')).json()).maintenance && await page.isHidden('#status-alert'), [closed, ready, alerted]);

  // ── settings ─────────────────────────────────────────────────────────────
  await open('settings');
  const visible = (selector) => page.isVisible(`#settings-form ${selector}`);
  check('only_settings_with_effect', !await visible('[name=base_url]') && !await visible('[name=insert_mode]')
    && await visible('[name=polyglot_model]') && await visible('[name=temperature]')
    && await text('builtin-formats') === 'PDF, TXT' && await text('docutranslate-formats') === 'DOCX, XLSX, PPTX'
    && await text('chars-hint') === 'Лише TXT' && (await text('docutranslate-hint')).includes('не більше 4 документів')
    && (await text('server-limits')).includes('3 одночасних завдань на браузер')
    && await page.isDisabled('#settings-save'), [await text('builtin-formats'), await text('chars-hint'), await text('server-limits')]);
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
    && JSON.stringify(after) === JSON.stringify({...before, model: 'hy', max_upload_mb: 77})    // not the built-in engine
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
    && !await visible('[name=max_upload_mb]') && (await text('builtin-formats')).startsWith('Текст, DOCX'));
  await page.click('#settings-undo');
  state = GOOD;
  await open('status');
  await reload();
  await open('settings');

  // two administrators: each one edits an older page of the other
  const second = await context.newPage();
  await second.goto(base + '/admin#settings');
  await second.waitForFunction(() => document.querySelector('[name=retry]').value);
  const config = async () => (await context.request.get(base + '/config')).json();
  await page.fill('[name=max_upload_mb]', '20');
  await page.click('#settings-save');
  await said('settings-said', 'Збережено');
  await second.fill('[name=max_pdf_pages]', '7');
  await second.click('#settings-save');
  await second.waitForFunction(() => document.getElementById('settings-said').textContent.includes('Збережено'));
  const both = await config(), told = await second.innerText('#settings-said');
  check('other_changes_stay', both.max_upload_mb === 20 && both.max_pdf_pages === 7
    && told.includes('Розмір файла') && await second.inputValue('[name=max_upload_mb]') === '20', [both, told]);
  await page.fill('[name=max_pdf_pages]', '9');
  await page.click('#settings-save');
  await said('settings-said', 'Не збережено');
  const refusedText = await text('settings-said'), untouched = (await config()).max_pdf_pages;
  await page.click('#settings-save');
  await said('settings-said', 'Збережено');
  check('same_setting_asks_first', refusedText.includes('Сторінок у PDF (зараз 7)') && untouched === 7
    && (await config()).max_pdf_pages === 9, [refusedText, untouched]);
  await second.close();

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
  await page.selectOption('#usage-days', '7');
  await page.waitForSelector('#days-chart .bar');
  const address = (await text('ip-table')).replace(/\s+/g, ' ');
  await page.hover('#days-chart .hit:last-of-type');
  const lastDay = await page.innerText('#days-chart .tip');
  const [report] = await Promise.all([page.waitForEvent('download'), page.click('#usage-jobs')]);
  check('usage', address.includes('192.0.2.1 3 2 1 1 200 2 КБ 0 1 хв 10 с 2 с 2') && lastDay.includes('3 завдання, з помилкою 2')
    && await page.$$eval('.bars', (c) => c.every((e) => Math.abs(e.firstChild.getBoundingClientRect().width - e.clientWidth) < 1
      && e.querySelector('.hit:last-of-type').getBoundingClientRect().right <= e.getBoundingClientRect().right))
    && (await text('usage-total')).includes('2 (66,7 %)') && await page.$$eval('#days-chart .hit', (h) => h.length) === 7
    && require('fs').readFileSync(await report.path(), 'utf8').trim().split('\n').length === 4, [address, lastDay, await text('usage-total')]);
  await page.click('#stats-clear');
  await page.click('#confirm-yes');
  check('stats_clear', await said('stats-table', 'Завдань ще не було') && await said('ip-table', 'завдань не було'));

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

  // ── journal, copy ────────────────────────────────────────────────────────
  await context.request.post(base + '/admin/announcement', {data: {enabled: false, text: 'інше', level: 'info'}});
  await page.fill('[name=text]', 'моє');
  await page.click('#ann-form button');
  const clash = await said('ann-said', '«інше»');
  await page.click('#ann-form button');
  check('announcement_of_another', clash && await said('ann-said', 'Збережено')
    && (await (await context.request.get(base + '/admin/announcement')).json()).text === 'моє', await text('ann-said'));
  await open('maintenance');
  const [copy] = await Promise.all([page.waitForEvent('download'), page.click('#backup')]);
  const saved = require('fs').readFileSync(await copy.path());
  await context.request.patch(base + '/config', {data: {changes: {retry: 6}, base: {retry: (await config()).retry}}});
  const restore = async (buffer) => {
    await page.setInputFiles('#restore-file', {name: 'copy.json', mimeType: 'application/json', buffer});
    await page.click('#restore-form button');
  };
  await restore(Buffer.from('{}'));
  const notCopy = await said('restore-said', 'не резервна копія');
  await restore(saved);
  await page.waitForSelector('#confirm[open]');
  const plan = await text('confirm-text');
  await page.click('#confirm-yes');
  check('backup_and_restore', notCopy && plan.includes('Спроб на один запит: 6 → ') && await said('restore-said', 'Відновлено')
    && (await config()).retry === JSON.parse(saved).settings.retry && !/auth|pass/.test(saved), plan);
  await said('journal-table', 'Відновлено з копії');
  const journal = await text('journal-table');
  check('journal', ['Розмір файла, МБ: 77 → 20', 'Видалено власні терміни', 'Очищено статистику', 'Завантажено резервну копію',
    'Змінено оголошення'].every((t) => journal.includes(t)) && !journal.includes('моє'), journal);

  // ── frame ────────────────────────────────────────────────────────────────
  const theme = () => page.evaluate(() => document.documentElement.dataset.theme);
  await page.click('#theme');
  await page.reload();
  check('theme', await theme() === 'dark', await theme());
  const wide = [];
  for (const width of [360, 768, 1280, 2560]) {
    await page.setViewportSize({width, height: 800});
    for (const id of ['status', 'settings', 'glossary', 'stats', 'announcement', 'maintenance']) {
      await open(id);
      const over = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
      if (over > 0) wide.push([width, id, over]);
    }
  }
  check('no_horizontal_scroll', !wide.length, wide);
  const other = await context.newPage();             // stays open after the sign-out
  await other.clock.install();
  await other.goto(base + '/admin');
  await other.waitForSelector('#services li');
  const answers = [], prompts = [];
  other.on('response', (r) => { if (r.url().includes('/admin/')) {
    answers.push(r.status());
    if (r.headers()['www-authenticate']) prompts.push(r.url());
  }});
  await page.click('#logout');
  await page.waitForURL(base + '/');
  check('logout', true);
  await page.goto('about:blank');                   // the page of the user has checks of its own
  for (let i = 0; i < 20; i++) { await other.clock.runFor(10000); await other.waitForTimeout(20); }
  check('open_tab_stops_after_logout', answers.length >= 1 && answers.length <= 3 && answers.every((s) => s === 401)
    && !prompts.length && (await other.innerText('#verdict')).includes('ввійти знову'), [answers, prompts]);
  check('no_errors_or_external_requests', !errors.length && !external.length, [errors, external]);
  console.log(JSON.stringify(results));
  await browser.close();
})().catch((e) => { console.error(e, results); process.exit(1); });
