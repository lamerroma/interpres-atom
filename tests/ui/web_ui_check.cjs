// Browser check of the user page; run by tests/test_web_ui.py.
//   node tests/ui/web_ui_check.cjs http://127.0.0.1:PORT
// The page is the real one; answers about jobs are made here, event by event,
// so that the queue, the progress and every outcome can be looked at.
const {chromium} = require('playwright');

const base = process.argv[2];
const results = {};
const check = (name, passed, seen) => { results[name] = passed ? 'ok' : 'FAIL: ' + JSON.stringify(seen); };

const LIMITS = {max_chars: 100, max_pdf_pages: 10, upload_mb: {docx: 1, xlsx: 1, pptx: 1, pdf: 1, txt: 1}, text_engine: 'polyglot',
  formats: ['docx', 'xlsx', 'pptx', 'pdf', 'txt'], glossary_formats: ['docx', 'xlsx', 'pptx'],
  result_ttl_min: 15};
const LANGUAGES = [['Англійська', 'English'], ['Німецька', 'German'], ['Українська', 'Ukrainian']]
  .map(([label, value]) => ({label, value}));
const INFO = {ok: true, version: '1.14.0', languages: LANGUAGES, models: ['hy', 'gemma'], current: 'hy',
  max_chars: 100, shared_glossary: 5, npp_glossary: 3, error: null};

/** Runs in the page: fetch() answers from `fake`, streams are fed by push(). */
function fakeServer(answers) {
  const real = window.fetch;
  window.fake = {answers, sent: [], progress: {}};
  window.fetch = async (url, options = {}) => {
    url = String(url);
    const body = options.body instanceof FormData
      ? Object.fromEntries([...options.body].map(([k, v]) => [k, v.name || v])) : options.body;
    if (options.method === 'POST') window.fake.sent.push({url, body});
    if (url.endsWith('/progress')) return Response.json(window.fake.progress);
    if (url in window.fake.answers) return Response.json(window.fake.answers[url]);
    if (url !== '/translate-file' && url !== '/polyglot/translate') return real(url, options);
    if (window.fake.refuse) {
      const [status, type, text] = window.fake.refuse;
      if (!status) throw new TypeError('Failed to fetch');
      return new Response(text, {status, headers: {'content-type': type}});
    }
    const stream = new ReadableStream({start(c) { window.fake.stream = c; }});
    options.signal.addEventListener('abort', () => window.fake.stream.error(new DOMException('', 'AbortError')));
    return new Response(stream, {headers: {'content-type': 'text/event-stream'}});
  };
  window.push = (...events) => {
    for (const e of events) window.fake.stream.enqueue(new TextEncoder().encode(`data: ${JSON.stringify(e)}\n\n`));
  };
  window.end = () => window.fake.stream.close();
}

(async () => {
  const browser = await chromium.launch();
  const context = await browser.newContext({colorScheme: 'light', viewport: {width: 1440, height: 900}});
  const page = await context.newPage();
  const errors = [], external = [];
  page.on('pageerror', (e) => errors.push(e.message));
  page.on('console', (m) => { 
    // the init script of this test in the frame of the preview, where no script may run
    if (m.type() === 'error' && !m.text().includes("in 'about:blank'")) errors.push(m.text());
  });
  page.on('request', (r) => { if (!/^(data|blob):/.test(r.url()) && !r.url().startsWith(base)) external.push(r.url()); });
  await page.clock.install();
  await page.addInitScript(fakeServer, {'/limits': LIMITS, '/languages': LANGUAGES, '/polyglot/info': INFO,
    '/stop/job5': {ok: true}, '/health?deep=1': {status: 'ok', llm: 'ok', active_jobs: 2}});
  await page.goto(base + '/#documents');
  await page.waitForSelector('#doc-from option', {state: 'attached'});
  const text = (id) => page.textContent('#' + id);
  const push = (...e) => page.evaluate((e) => window.push(...e), e);
  const fake = (values) => page.evaluate((v) => Object.assign(window.fake, v), values);
  const sent = (url) => page.evaluate((url) => window.fake.sent.filter((s) => s.url === url), url);
  const outcome = (id) => page.$eval('#' + id, (e) => e.className + '|' + e.querySelector('strong').textContent);
  const file = (name, bytes = 2048) => page.setInputFiles('#doc-input',
    {name, mimeType: 'application/octet-stream', buffer: Buffer.alloc(bytes)});

  // ── frame ────────────────────────────────────────────────────────────────
  check('sections', await page.isVisible('#documents') && await page.isHidden('#text')
    && await text('server-text') === 'Сервер працює: 2 завдання'
    && await page.textContent('nav a[aria-current]') === 'Документи', await text('server-text'));
  const theme = () => page.evaluate(() => [document.documentElement.dataset.theme,
    getComputedStyle(document.body).backgroundColor].join());
  const light = await theme();
  await page.click('#theme');
  const dark = await theme();
  await page.reload();
  const kept = await theme();
  await page.click('#theme');
  check('themes', light.startsWith('light') && dark.startsWith('dark') && kept === dark
    && await theme() === light, [light, dark, kept]);
  const system = await browser.newContext({colorScheme: 'dark'});
  const other = await system.newPage();
  await other.goto(base);
  check('theme_of_the_system', await other.evaluate(() => document.documentElement.dataset.theme) === 'dark');
  await system.close();

  // ── documents ────────────────────────────────────────────────────────────
  await page.waitForFunction(() => document.getElementById('doc-meta').textContent.includes('PDF'));
  check('formats', await text('doc-meta') === 'DOCX, XLSX, PPTX, PDF, TXT до 1 МБ'
    && await page.getAttribute('#doc-input', 'accept') === '.docx,.xlsx,.pptx,.pdf,.txt', await text('doc-meta'));
  await file('program.exe');
  const refused = await text('doc-outcome');
  await file('big.docx', 1048577);
  check('wrong_files', refused.includes('не підтримується') && (await text('doc-outcome')).includes('завеликий')
    && await page.isDisabled('#doc-go'), refused);
  await file('scan.pdf');
  const pdf = await page.isDisabled('#doc-glossary');
  await page.evaluate(() => {
    const data = new DataTransfer();
    data.items.add(new File([new Uint8Array(1536)], 'Звіт <b>.docx'));
    document.getElementById('doc-drop').dispatchEvent(new DragEvent('drop', {dataTransfer: data, bubbles: true, cancelable: true}));
  });
  check('drop_name_and_size', await text('doc-name') === 'Звіт <b>.docx' && await text('doc-meta') === 'DOCX, 2 КБ',
    [await text('doc-name'), await text('doc-meta')]);
  check('glossary_switch', pdf && await page.isEnabled('#doc-glossary'));

  await page.uncheck('#doc-glossary');
  await fake({progress: {state: 'waiting', ahead: 2, completed: 10, total: 100, unit: 'percent'}});
  await page.click('#doc-go');
  await page.waitForFunction(() => window.fake.stream);
  await push({type: 'id', text: 'job1'});
  await page.waitForSelector('#doc-job.waiting');
  await page.clock.runFor(30000);
  const queued = await text('doc-job');
  check('queue', queued.includes('У черзі: попереду 2 запити') && /у черзі (29|30) с · виконання [01] с · усього 30 с/.test(queued)
    && !queued.includes('%') && !queued.includes('залишилося')
    && await page.$eval('#doc-job progress', (e) => !e.hasAttribute('value')), queued);
  const form = (await sent('/translate-file'))[0].body;
  check('upload', form.file === 'Звіт <b>.docx' && form.lang_from === 'auto' && form.lang_to === 'Ukrainian'
    && form.use_glossary === 'false', form);
  await fake({progress: {state: 'running', ahead: 0, completed: 30, total: 100, unit: 'percent'}});
  await page.clock.runFor(20000);
  const early = await text('doc-job');
  await fake({progress: {state: 'running', ahead: 0, completed: 60, total: 100, unit: 'percent'}});
  await page.clock.runFor(20000);
  const half = await text('doc-job');
  check('forecast_only_when_it_can_be_made', !early.includes('%') && !early.includes('залишилося')
    && half.includes('50%') && /залишилося орієнтовно \d+ с/.test(half) && half.includes('у черзі'), [early, half]);

  // the server measures the times; a wait between two looks of the page counts too
  await fake({progress: {state: 'waiting', ahead: 1, completed: 60, total: 100, unit: 'percent',
    waited_ms: 45000, worked_ms: 12000, total_ms: 57000}});
  await page.clock.runFor(1100);
  const exact = await text('doc-job');
  check('times_of_the_server', /у черзі 4[56] с · виконання 12 с · усього 5[78] с/.test(exact), exact);
  // another section and back: the same job, its state still followed
  await page.click('nav a[href="#text"]');
  await fake({progress: {state: 'running', ahead: 0, completed: 75, total: 100, unit: 'percent',
    waited_ms: 45000, worked_ms: 20000, total_ms: 65000}});
  await page.clock.runFor(1100);
  await page.click('nav a[href="#documents"]');
  const back = await text('doc-job');
  check('section_change_keeps_the_job', back.includes('75%') && back.includes('Переклад документа')
    && /виконання 2[01] с/.test(back) && (await sent('/translate-file')).length === 1, back);

  const download = {type: 'download', url: '/download/x', filename: 'out.docx', result_id: 'r1'};
  const finish = async (...e) => {
    await push(...e, {type: 'done'});
    await page.evaluate(() => window.end());
    await page.waitForSelector('#doc-go:not([disabled])');
    return outcome('doc-outcome');
  };
  const again = async (id) => {
    await page.evaluate(() => { window.fake.stream = null; });
    await page.click('#doc-go');
    await page.waitForFunction(() => window.fake.stream);
    await push({type: 'id', text: id});
  };
  const red = await finish({...download, status: 'partial', waited_ms: 45000, worked_ms: 21000, total_ms: 66000},
    {type: 'log', text: 'Абзац 3: <i>W-046</i> втрачено', level: 'partial'}, {type: 'preview', url: '/preview/x'});
  check('red', red === 'outcome bad|Документ перекладено неповністю'
    && (await page.textContent('#doc-outcome > ul')).includes('<i>W-046</i> втрачено')
    && await page.isVisible('#doc-download') && await page.isVisible('#doc-preview')
    && await page.getAttribute('#doc-download', 'download') === 'out.docx', red);
  check('times_of_the_result', await page.textContent('#doc-outcome > small')
    === 'у черзі 45 с · виконання 21 с · усього 1 хв 6 с', await page.textContent('#doc-outcome > small'));
  await again('job2');
  const released = await sent('/results/release');
  const yellow = await finish({...download, status: 'check'}, {type: 'log', text: 'Додано число', level: 'check'});
  check('yellow', yellow === 'outcome warn|Переклад завершено, є зауваження' && await page.isHidden('#doc-preview'), yellow);
  check('old_result_is_released', released.length === 1 && released[0].body.includes('r1'), released);
  await again('job3');
  const green = await finish({...download, status: 'complete'});
  check('green', green === 'outcome ok|Переклад завершено' && !await page.$('#doc-outcome > ul'), green);
  await again('job4');
  const failed = await finish({type: 'error', text: 'Сервіс перекладу недоступний.'});
  const states = {};
  for (const [name, status, want] of [['a.docx', 'complete', 'ok'], ['a.xlsx', 'complete', 'ok'], ['a.pptx', 'check', 'warn'],
    ['a.pdf', 'unchecked', 'warn'], ['a.txt', 'unchecked', 'warn'], ['b.txt', undefined, 'warn'], ['b.pptx', 'partial', 'bad']]) {
    await file(name);
    await again('job-' + name);
    const got = await finish({...download, status});
    const unchecked = got.endsWith('|Переклад завершено. Повноту перекладу та числові значення автоматично не перевірено');
    if (!got.startsWith('outcome ' + want + '|') || unchecked !== /pdf|txt/.test(name)
      || await page.isHidden('#doc-download')) states[name] = got;
  }
  check('state_of_every_format', !Object.keys(states).length, states);

  // the server says no: its words are shown, no file is offered, the next try works
  const refusals = [];
  const sse = (m) => `data: ${JSON.stringify({type: 'error', text: m})}\n\ndata: {"type":"done"}\n\n`;
  for (const [answer, want] of [
    [[413, 'text/event-stream', sse('Файл завеликий: максимальний розмір 1 MB')], 'Файл завеликий'],
    [[503, 'text/event-stream', sse('Сервер зайнятий')], 'Сервер зайнятий'],
    [[500, 'text/plain', 'Internal Server Error'], "Немає з'єднання"], [[0], "Немає з'єднання"]]) {
    await fake({refuse: answer});
    await page.click('#doc-go');
    await page.waitForSelector('#doc-outcome:not([hidden])');
    const got = await outcome('doc-outcome');
    if (!got.startsWith('outcome bad|' + want) || await page.isVisible('#doc-ready')
      || await page.isDisabled('#doc-go')) refusals.push(got);
  }
  await fake({refuse: null});
  check('upload_errors', !refusals.length, refusals);
  check('error', failed === 'outcome bad|Сервіс перекладу недоступний.' && await page.isHidden('#doc-ready'), failed);
  await again('job5');
  await page.click('nav a[href="#text"]');            // the job goes on beside another section
  await page.click('nav a[href="#documents"]');
  await page.waitForSelector('#doc-stop');
  await page.click('#doc-stop');
  await page.waitForSelector('#doc-go:not([disabled])');
  check('cancel', await outcome('doc-outcome') === 'outcome |Переклад скасовано.'
    && (await sent('/stop/job5')).length === 1, await outcome('doc-outcome'));

  // ── text ─────────────────────────────────────────────────────────────────
  await page.click('nav a[href="#text"]');
  await page.fill('#text-input', 'Die Pumpe ist nicht mit dem Ventil verbunden.');
  const german = await text('text-detected');
  await page.click('#text-swap');
  check('detection_and_swap', german === 'Німецька' && await page.inputValue('#text-from') === 'Ukrainian'
    && await page.inputValue('#text-to') === 'German', german);
  await page.fill('#text-input', 'x'.repeat(101));
  check('counter', await text('text-counter') === '101 / 100 символів'
    && await page.$eval('#text-counter', (e) => e.classList.contains('over')), await text('text-counter'));
  await page.click('#text-clear');
  check('clear', await page.inputValue('#text-input') === '' && await page.isDisabled('#text-go'));
  const found = await page.evaluate(async () => {
    const {detectLanguage} = await import('/static/detect.js');
    const samples = {English: 'The valve is closed by the operator.', Ukrainian: 'Засувка закрита, тиск у нормі.',
      Russian: 'Насос выключен, давление в норме.', Bulgarian: 'Налягането в първи контур е нормално.',
      Polish: 'Ciśnienie jest niższe niż w obiegu pierwotnym.', French: 'La pompe est dans le bâtiment des auxiliaires.',
      Czech: 'Čerpadlo je připojeno při tlaku, který není měřen.', Chinese: '反应堆冷却剂系统', Japanese: '原子炉の圧力'};
    const wrong = Object.entries(samples).filter(([name, s]) => {
      const d = detectLanguage(s);
      return d?.language !== name || !d.sure;
    }).map(([name, s]) => [name, detectLanguage(s)]);
    // too little to go by: a guess is called a guess
    for (const s of ['MSIV K-101', 'Насос']) if (detectLanguage(s).sure) wrong.push(s);
    if (detectLanguage('12.5 / 3') !== null) wrong.push('digits');
    return wrong;
  });
  check('detection', found.length === 0, found);

  // ── every screen size ────────────────────────────────────────────────────
  const wide = [];
  for (const width of [360, 768, 1280, 2560]) {
    await page.setViewportSize({width, height: 800});
    for (const id of ['text', 'documents', 'about']) {
      await page.click(`nav a[href="#${id}"]`);
      const over = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
      if (over > 0) wide.push([width, id, over]);
    }
  }
  check('no_horizontal_scroll', wide.length === 0, wide);
  check('no_errors_or_external_requests', !errors.length && !external.length, [errors, external]);
  console.log(JSON.stringify(results));
  await browser.close();
})().catch((e) => { console.error(e); process.exit(1); });
