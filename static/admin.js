// The admin panel: state of the services, settings, glossary, statistics,
// announcement.  Everything goes through the API under /admin and /config.
import {$, duration, el, list, number, openSections, plural, showOutcome} from './common.js';

const OFFICE = ['docx', 'xlsx', 'pptx'];
const FIELD_NAMES = {base_url: 'Адреса Ollama', polyglot_model: 'Модель тексту', max_chars: 'Символів тексту за один раз',
  model: 'Модель DocuTranslate', max_upload_mb: 'Розмір файла для DocuTranslate, МБ',
  builtin_model: 'Модель вбудованого рушія', builtin_max_upload_mb: 'Розмір файла для вбудованого рушія, МБ',
  builtin_max_chars: 'Символів у файлі', max_pdf_pages: 'Сторінок у PDF', max_jobs_per_ip: 'Одночасних завдань з однієї IP-адреси',
  temperature: 'Температура', max_tokens: 'Токенів у відповіді', chunk_size: 'Символів в одному запиті',
  llm_timeout: 'Очікування відповіді, с', retry: 'Спроб на один запит', insert_mode: 'Куди вставляти переклад',
  separator: 'Роздільник', custom_prompt: 'Додаткова вказівка для моделі',
  starts_at: 'Показувати від', ends_at: 'Показувати до', text: 'Текст'};

// ── requests, answers, small parts ──────────────────────────────────────────
let signedOut = false;      // the page stops asking by itself until the reader comes back
async function request(url, options = {}) {
  let resp;
  try {
    resp = await fetch(url, {cache: 'no-store', signal: AbortSignal.timeout(30000), ...options,
      headers: {...options.headers, 'X-Requested-With': 'fetch'}});       // no password window for these
  } catch { throw new Error("Немає з'єднання із сервером"); }
  signedOut = resp.status === 401 || resp.status === 429;
  const data = await resp.json().catch(() => null);
  if (resp.ok && data) return data;
  if (resp.status === 401) throw new Error('Потрібно ввійти знову: відкрийте адміністрування в новій вкладці, увійдіть і поверніться сюди');
  if (resp.status === 429) {
    const minutes = Math.ceil((Number(resp.headers.get('Retry-After')) || 300) / 60);
    throw new Error(`Забагато невдалих спроб входу. Спробуйте знову через ${minutes} хв`);
  }
  if (Array.isArray(data?.detail)) {
    throw new Error('Перевірте поле: ' + data.detail.map((d) => FIELD_NAMES[d.loc?.at(-1)] || d.loc?.at(-1)).join(', '));
  }
  throw Object.assign(new Error(data?.error || `Сервер відповів помилкою ${resp.status}`), {status: resp.status, data});
}

const post = (url, data, method = 'POST') => request(url, {method, headers: {'Content-Type': 'application/json'},
                                          body: JSON.stringify(data)});

function say(node, text, kind = '') {
  node.textContent = text;
  node.className = 'said ' + kind;
}

function confirmed(question, action) {
  $('confirm-text').textContent = question;
  $('confirm-yes').textContent = action;
  const dialog = $('confirm');
  dialog.returnValue = '';
  dialog.showModal();
  return new Promise((done) => {
    dialog.addEventListener('close', () => done(dialog.returnValue === 'yes'), {once: true});
  });
}

/** Rows [name, value] of a <dl>. */
const pairs = (node, rows) => node.replaceChildren(...rows.flatMap(([name, value]) => [el('dt', name), el('dd', String(value))]));

/** columns: [title, class]; a cell is text or [text, class, small text below]. */
function table(root, columns, rows, empty) {
  if (!rows.length) { root.replaceChildren(el('p', empty, 'empty')); return; }
  const cell = (value, i) => {
    const [text, kind = '', more] = [value].flat();
    const td = el('td', String(text ?? ''), `${columns[i][1] || ''} ${kind}`.trim());
    if (text instanceof Node) td.replaceChildren(text);
    if (more) td.append(el('br'), el('small', more));
    return td;
  };
  root.replaceChildren(el('table', [
    el('thead', el('tr', columns.map(([title, kind]) => el('th', title, kind || '')))),
    el('tbody', rows.map((row) => el('tr', row.map(cell)))),
  ]));
}

const mib = (bytes) => number(Math.round(bytes / 1048576));
const gib = (mibs) => (mibs / 1024).toLocaleString('uk-UA', {minimumFractionDigits: 1, maximumFractionDigits: 1});
const time = (date) => date.toLocaleTimeString('uk-UA', {hour: '2-digit', minute: '2-digit'});

// ── state ───────────────────────────────────────────────────────────────────
let status = null;

const GATEWAY_PROBLEMS = {
  settings: 'Шлюз налаштовано неправильно: перевірте адресу й токен (INTERPRES_GATEWAY_URL, INTERPRES_GATEWAY_TOKEN_FILE).',
  unreachable: 'Шлюз Ollama Gateway не відповідає. Перевірте контейнер ollama-gateway.',
  identity: 'Шлюз не підтвердив справжність: перевірте його адресу, токен і версію (0.2.0 або новіша).',
  refused: 'Шлюз працює, але не повідомив свого стану.',
};

/** [stops, text]: `stops` means that something is not translated at all. */
function problemsOf(s) {
  const out = [], {gateway, polyglot, docutranslate: docs} = s;
  if (s.settings_problem === 'previous') {
    out.push([false, 'Файл налаштувань був пошкоджений. Відновлено попередню збережену версію: перевірте налаштування, останньої зміни в них може не бути.']);
  } else if (s.settings_problem) {
    out.push([false, 'Файл налаштувань не вдалося прочитати. Діють типові значення: перевірте налаштування або відновіть їх із копії.']);
  }
  if (gateway.problem) out.push([gateway.problem !== 'refused', GATEWAY_PROBLEMS[gateway.problem]]);
  if (!s.ollama_ok && (!gateway.problem || gateway.problem === 'refused')) {
    out.push([true, 'Сервер Ollama не відповідає: переклад не працює.']);
  }
  if (polyglot.used && !polyglot.ok) out.push([true, 'Polyglot не відповідає: переклад тексту не працює. Перевірте контейнер polyglot.']);
  if (docs.refused_formats.length) {
    out.push([true, `DocuTranslate налаштовано неповністю: ${list(docs.refused_formats)} не перекладаються.`]);
  } else if (docs.used && !docs.ok) {
    out.push([true, `DocuTranslate не відповідає: ${list(docs.formats)} не перекладаються. Перевірте контейнер docutranslate.`]);
  }
  if (s.ollama_ok) {
    if (docs.used && !s.model_available) out.push([true, `Моделі документів «${s.model}» немає на сервері. Виберіть іншу в налаштуваннях.`]);
    if (builtinWorks(s) && !s.builtin_model_available) {
      out.push([true, `Моделі вбудованого рушія «${s.builtin_model}» немає на сервері. Виберіть іншу в налаштуваннях.`]);
    }
    if (polyglot.used && !s.text_model_available) {
      out.push([false, `Моделі тексту «${s.text_model}» немає на сервері: на сторінці перекладу буде обрано іншу.`]);
    }
  }
  if (s.maintenance) out.push([false, 'Увімкнено режим обслуговування: нові переклади не приймаються.']);
  const q = gateway.queue;
  if (q && (q.oldest_wait_seconds >= LONG_WAIT || q.waiting >= FULL * q.max_waiting)) {
    out.push([false, `Черга до GPU довга: ${number(q.waiting)} ${plural(q.waiting, 'запит', 'запити', 'запитів')}, найдовше очікування ${duration(q.oldest_wait_seconds * 1000)}.`]);
  }
  if (s.oldest_job_ms >= LONG_JOB * 1000) {
    out.push([false, `Одне із завдань триває ${duration(s.oldest_job_ms)}. Якщо воно зависло, скасуйте його в «Активних завданнях».`]);
  }
  for (const [name, m, effect] of memoryOf(s)) {
    if (m.bytes >= FULL * m.max_bytes) out.push([false, `${name}: пам'ять майже вичерпано, ${percent(m.bytes, m.max_bytes)}. ${effect}`]);
  }
  return out;
}

// when the panel warns
const LONG_WAIT = 600, LONG_JOB = 3600, FULL = .9;
const builtinWorks = (s) => s.builtin_formats.length > 0 || !s.polyglot.used;
const memoryOf = (s) => [
  ['Завантажені файли', s.input_memory, 'Нові документи можуть бути відхилені.'],
  ['Розпаковані документи', s.parse_memory, 'Нові документи можуть бути відхилені.'],
  [`Готові переклади (${s.stored_results})`, s.result_memory, 'Нові результати можуть не зберегтися.'],
  ['Interpres-Atom загалом', s.server_memory, 'Сервіс може аварійно перезапуститися.']].filter(([, m]) => m);

/** Seen from every section and, by the title, from another browser tab. */
const TITLE = document.title;
function showAlert(count) {
  $('status-alert').hidden = !count;
  document.title = count ? `(${count}) ${TITLE}` : TITLE;
}

function showStatus(s) {
  const problems = problemsOf(s), stops = problems.some(([stop]) => stop);
  showAlert(problems.length);
  showOutcome($('verdict'), problems.length ? (stops ? 'bad' : 'warn') : 'ok',
    problems.length ? (stops ? 'Переклад працює не повністю' : 'Є зауваження') : 'Усі сервіси працюють',
    {time: `перевірено о ${new Date().toLocaleTimeString('uk-UA')}`, notes: problems.map(([, text]) => text)});

  const {gateway, polyglot, docutranslate: docs} = s;
  const service = (name, state, version, note) => {
    const row = el('li', [el('i'), el('strong', name),
      el('span', {ok: version || 'працює', bad: 'не працює', off: 'не використовується', unknown: 'невідомо'}[state])], state);
    if (note) row.append(el('small', note));
    return row;
  };
  const gatewayDown = gateway.problem && gateway.problem !== 'refused';
  $('services').replaceChildren(
    service('Polyglot', !polyglot.used ? 'off' : polyglot.ok ? 'ok' : 'bad', polyglot.version, 'Переклад тексту'),
    service('DocuTranslate', !docs.used ? 'off' : docs.ok ? 'ok' : 'bad', docs.version,
      docs.formats.length ? 'Документи: ' + list(docs.formats) : 'Документи'),
    service('Вбудований рушій', s.builtin_formats.length ? 'ok' : 'off', '', list(s.builtin_formats)),
    service('Ollama Gateway', !gateway.used ? 'off' : gatewayDown ? 'bad' : 'ok', gateway.version, 'Спільна черга до GPU'),
    service('Ollama', s.ollama_ok ? 'ok' : gatewayDown ? 'unknown' : 'bad', gateway.ollama_version,
      s.ollama_ok ? `${s.models_count} ${plural(s.models_count, 'модель', 'моделі', 'моделей')}, відповідь за ${s.ollama_latency_ms} мс` : ''));

  const q = gateway.queue, c = gateway.counters, jobs = s.jobs_by_kind;
  const rows = [['Завдань із текстом', jobs.text || 0], ['Завдань із документами', jobs.file || 0]];
  if (q) {
    rows.push(['Запитів виконується', `${q.active} із ${q.slots}`], ['Запитів у черзі', q.waiting]);
    if (q.waiting) rows.push(['Найдовше очікування', duration(q.oldest_wait_seconds * 1000)]);
  } else if (!gateway.used) {
    rows.push(['Запитів виконується', `${s.llm_slots.busy} із ${s.llm_slots.slots}`], ['Запитів у черзі', s.llm_slots.waiting]);
  }
  if (c) {
    const sum = (...names) => names.reduce((n, name) => n + (c[name] || 0), 0);
    rows.push(['Виконано від запуску шлюзу', number(c.completed || 0)],
      ['Відхилено через переповнення', number(sum('rejected_queue_full', 'rejected_memory_budget', 'queue_timeouts'))],
      ['Помилок сервера Ollama', number(sum('upstream_errors', 'upstream_timeouts', 'upstream_unavailable'))]);
  }
  pairs($('queue'), rows);

  // the gateway knows the models; without it Ollama is asked by the server
  const models = gateway.models?.map((m) => ({name: m.name, vram: m.size_vram_bytes / 1048576, more: [m.quantization,
    m.context_length && `контекст ${number(m.context_length)}`], until: m.expires_at}))
    ?? (s.gpu.models || []).map((m) => ({name: m.name, vram: m.vram_mib, more: [], until: m.expires_at}));
  $('loaded').replaceChildren(...models.map((m) => {
    const until = new Date(m.until), left = until - Date.now();
    // Ollama writes a date far ahead for a model that is never unloaded
    if (left > 0 && left < 864e5) m.more.push(`вивантажиться о ${time(until)}, якщо не буде запитів`);
    return el('div', [el('strong', m.name), el('span', `${gib(m.vram || 0)} ГБ`), el('small', m.more.filter(Boolean).join(' · '))]);
  }));
  if (!models.length) {
    $('loaded').append(el('p', s.ollama_ok ? 'Жодної. Модель завантажиться з першим запитом, він триватиме довше.' : 'Немає даних.'));
  }

  pairs($('users'), [['Відкритих сторінок', s.online_users],
    ...s.online_clients.map((u) => [u.ip, `${u.sessions} ${plural(u.sessions, 'сторінка', 'сторінки', 'сторінок')}`])]);

  $('maintenance-state').textContent = !s.maintenance ? 'Вимкнено. Увімкніть перед оновленням: розпочаті переклади завершаться, нові не почнуться.'
    : s.active_jobs ? `Увімкнено. Ще ${s.active_jobs === 1 ? 'виконується' : 'виконуються'} ${jobsText(s.active_jobs)}.`
    : 'Увімкнено, активних завдань немає: можна оновлювати.'
      + (s.stored_results ? ` Після перезапуску зникнуть готові файли, ще не прибрані з пам'яті: ${s.stored_results}.` : '');
  $('maintenance-switch').textContent = s.maintenance ? 'Вимкнути' : 'Увімкнути';

  $('memory').replaceChildren(...memoryOf(s).map(([name, m]) => {
    const bar = el('progress');
    bar.max = m.max_bytes;
    bar.value = m.bytes;
    bar.setAttribute('aria-label', name);
    return el('div', [el('span', name), el('span', `${mib(m.bytes)} із ${mib(m.max_bytes)} МБ`), bar]);
  }));
}

/** One look at a time; asked again while the section or the settings need it. */
let asking = null;
function loadStatus() {
  asking ||= request('/admin/status').then((s) => {
    status = s;
    showStatus(s);
    for (const name of MODELS) fillModels(form.elements[name], form.elements[name].value);
    fitSettings();
  }, (e) => { showOutcome($('verdict'), 'bad', e.message); showAlert(1); }).finally(() => { asking = null; });
  return asking;
}

// ── running jobs, maintenance ───────────────────────────────────────────────
const JOB_STATES = {running: 'виконується', outside: 'виконується', stopped: 'скасовується'};

async function loadJobs() {
  let jobs;
  try { ({jobs} = await request('/admin/jobs')); }
  catch (e) { $('jobs-table').replaceChildren(el('p', e.message, 'empty')); return; }
  table($('jobs-table'), [['IP'], ['Що'], ['Обсяг', 'num'], ['Стан'], ['У черзі', 'num'], ['Усього', 'num'], ['']], jobs.map((j) => {
    const button = el('button', 'Скасувати', 'danger');
    button.type = 'button';
    button.disabled = j.state === 'stopped';
    button.setAttribute('aria-label', `Скасувати завдання з ${j.ip}`);
    button.onclick = () => cancel(j);
    return [j.ip, j.kind === 'file' ? j.format.toUpperCase() : 'Текст', j.size_bytes != null ? kilobytes(j.size_bytes) : `${number(j.chars)} симв.`,
      j.state === 'waiting' ? `у черзі, попереду ${j.ahead}` : JOB_STATES[j.state] + (j.state !== 'stopped' && j.pct ? `, ${j.pct} %` : ''),
      j.waited_ms == null ? '' : duration(j.waited_ms), duration(j.total_ms), [button]];
  }), 'Зараз завдань немає.');
}

async function cancel(j) {
  if (!await confirmed(`Скасувати переклад з адреси ${j.ip}? Він триває ${duration(j.total_ms)}. Продовжити його потім не можна.`, 'Скасувати переклад')) return;
  try { await request(`/admin/jobs/${encodeURIComponent(j.id)}/cancel`, {method: 'POST'}); }
  catch (e) { showOutcome($('verdict'), 'warn', e.message); }
  loadJobs();
}

$('maintenance-switch').onclick = async () => {
  const enabled = !status.maintenance;
  if (enabled && !await confirmed('Увімкнути режим обслуговування? Користувачі не зможуть почати новий переклад, доки ви його не вимкнете, навіть після перезапуску.', 'Увімкнути')) return;
  try { await post('/admin/maintenance', {enabled}); say($('maintenance-said'), ''); }
  catch (e) { say($('maintenance-said'), e.message, 'bad'); }
  await loadStatus();
};

// ── GPU history ─────────────────────────────────────────────────────────────
const METRICS = {
  memory: {title: "Пам'ять GPU", unit: 'ГБ', of: (p) => p.memory_used_mib == null ? null : p.memory_used_mib / 1024,
    max: (points) => Math.max(...points.map((p) => (p.memory_total_mib || p.memory_used_mib || 0) / 1024)), digits: 1},
  utilization: {title: 'Завантаження GPU', unit: '%', of: (p) => p.utilization_percent, max: () => 100, digits: 0},
  temperature: {title: 'Температура GPU', unit: '°C', of: (p) => p.temperature_c, max: () => 100, digits: 0},
  power: {title: 'Потужність GPU', unit: 'Вт', of: (p) => p.power_w, digits: 0},
};
const GAP = 120;            // seconds without a record: the line is broken
let history = [];

async function loadHistory() {
  try { history = (await request('/admin/gpu-history?hours=' + $('gpu-hours').value)).points; }
  catch (e) { $('gpu-note').textContent = e.message; return; }
  const devices = new Map(history.map((p) => [String(p.gpu_index), p.name]));
  options($('gpu-device'), [...devices].map(([i, name]) => [i, name]));
  options($('gpu-metric'), Object.entries(METRICS)
    .filter(([, m]) => history.some((p) => Number.isFinite(m.of(p)))).map(([k, m]) => [k, m.title]));
  drawHistory();
}

/** Fill a select, keep the choice; nothing to choose from: hidden. */
function options(select, values) {
  const kept = select.value;
  select.replaceChildren(...values.map(([value, name]) => new Option(name, value)));
  if (values.some(([v]) => v === kept)) select.value = kept;
  select.hidden = values.length < 2;
}

function svg(tag, attributes, text = '') {
  const node = document.createElementNS('http://www.w3.org/2000/svg', tag);
  for (const [k, v] of Object.entries(attributes)) node.setAttribute(k, v);
  node.textContent = text;
  return node;
}

/** A round step so that three or four of them reach the maximum. */
function niceStep(max) {
  const rough = max / 4, power = 10 ** Math.floor(Math.log10(rough));
  return [1, 2, 2.5, 5, 10].map((n) => n * power).find((n) => n >= rough);
}

function drawHistory() {
  const root = $('gpu-chart'), metric = METRICS[$('gpu-metric').value || 'memory'];
  const points = history.filter((p) => String(p.gpu_index) === $('gpu-device').value)
    .map((p) => ({...p, value: metric.of(p)})).filter((p) => Number.isFinite(p.value));
  $('gpu-title').textContent = `${metric.title}, ${metric.unit}`;
  if (!points.length) {
    root.replaceChildren(el('p', 'Записів за цей час немає.', 'empty'));
    $('gpu-note').textContent = '';
    return;
  }
  const show = (v) => `${v.toLocaleString('uk-UA', {minimumFractionDigits: metric.digits, maximumFractionDigits: metric.digits})} ${metric.unit}`;
  const last = points.at(-1);
  $('gpu-note').textContent = `Останнє значення о ${time(new Date(last.timestamp * 1000))}: ${show(last.value)}.`
    + (history.some((p) => p.utilization_percent != null) ? ''
      : " Ollama повідомляє лише пам'ять, яку зайняли моделі. Завантаження, температура й потужність потребують nvidia-smi.");

  const width = root.clientWidth, height = root.clientHeight;
  if (!width) return;                                       // another section is open
  const left = 36, right = 12, top = 12, bottom = 24;
  const end = Date.now() / 1000, start = end - $('gpu-hours').value * 3600;
  const step = niceStep(Math.max(1, metric.max ? metric.max(points) : Math.max(...points.map((p) => p.value))));
  const highest = step * Math.max(1, Math.ceil((metric.max ? metric.max(points) : Math.max(...points.map((p) => p.value))) / step));
  const x = (t) => left + (t - start) / (end - start) * (width - left - right);
  const y = (v) => height - bottom - v / highest * (height - top - bottom);

  const picture = svg('svg', {role: 'img', 'aria-label': `${metric.title}: останнє значення ${show(last.value)}, найбільше ${show(Math.max(...points.map((p) => p.value)))}`});
  for (let v = 0; v <= highest + step / 2; v += step) {
    picture.append(svg('line', {class: 'grid', x1: left, x2: width - right, y1: y(v), y2: y(v)}),
      svg('text', {x: left - 8, y: y(v) + 4, 'text-anchor': 'end'}, v.toLocaleString('uk-UA')));
  }
  const ticks = width < 500 ? 2 : 4;
  for (let i = 0; i <= ticks; i++) {
    const t = start + (end - start) * i / ticks;
    picture.append(svg('text', {x: x(t), y: height - 4, 'text-anchor': i === 0 ? 'start' : i === ticks ? 'end' : 'middle'},
      time(new Date(t * 1000))));
  }
  let path = '';
  points.forEach((p, i) => {
    path += `${i && p.timestamp - points[i - 1].timestamp < GAP ? 'L' : 'M'}${x(p.timestamp).toFixed(1)} ${y(p.value).toFixed(1)}`;
  });
  const cross = svg('line', {class: 'cross', y1: top, y2: height - bottom, visibility: 'hidden'});
  const mark = svg('circle', {class: 'mark', r: 5, visibility: 'hidden'});
  picture.append(svg('path', {class: 'line', d: path}), cross, mark);
  const tip = el('div', '', 'tip');
  tip.hidden = true;
  root.replaceChildren(picture, tip);

  root.onpointermove = (e) => {
    const at = e.clientX - root.getBoundingClientRect().left;
    const p = points.reduce((a, b) => Math.abs(x(b.timestamp) - at) < Math.abs(x(a.timestamp) - at) ? b : a);
    const px = x(p.timestamp);
    cross.setAttribute('x1', px); cross.setAttribute('x2', px);
    mark.setAttribute('cx', px); mark.setAttribute('cy', y(p.value));
    for (const node of [cross, mark]) node.setAttribute('visibility', 'visible');
    tip.textContent = `${time(new Date(p.timestamp * 1000))} · ${show(p.value)}`;
    tip.hidden = false;
    tip.style.left = `${Math.min(Math.max(0, px + 10), width - tip.offsetWidth)}px`;
  };
  root.onpointerleave = () => {
    tip.hidden = true;
    for (const node of [cross, mark]) node.setAttribute('visibility', 'hidden');
  };
}

$('gpu-hours').onchange = loadHistory;
for (const id of ['gpu-device', 'gpu-metric']) $(id).onchange = drawHistory;

// ── settings ────────────────────────────────────────────────────────────────
const form = $('settings-form');
const MODELS = ['model', 'polyglot_model', 'builtin_model'];
const inputs = [...form.elements].filter((e) => e.name);
let saved = null;           // values of the server

const values = () => Object.fromEntries(inputs.map((i) => [i.name, 
  i.type === 'number' ? i.valueAsNumber : i.value]));
/** What the administrator changed on this page. */
const edits = () => {
  const now = values();
  return Object.fromEntries(inputs.map((i) => i.name)
    .filter((n) => String(now[n]) !== String(saved[n])).map((n) => [n, now[n]]));
};
const changed = () => saved !== null && Object.keys(edits()).length > 0;
const fieldNames = (names) => names.map((n) => FIELD_NAMES[n]).join(', ');
const shown = (value) => value === '' ? 'порожньо' : String(value).slice(0, 80);

/** Take the settings of the server, keep what is still being edited here.
    Returns the names of the settings that are new for this page. */
function accept(config) {
  const mine = edits(), news = inputs.map((i) => i.name).filter((n) => String(config[n]) !== String(saved[n]));
  saved = config;
  fill({...saved, ...mine});
  return news;
}

/** Models of the server; one that is set but missing stays visible. */
function fillModels(select, value) {
  const models = status?.ollama_ok ? status.models : [];
  const names = [...new Set([value, ...models])].filter(Boolean);
  select.replaceChildren(...names.map((name) => new Option(
    status?.ollama_ok && !models.includes(name) ? `${name} (немає на сервері)` : name, name)));
  select.value = value;
}

function fill(config) {
  for (const input of inputs) {
    if (MODELS.includes(input.name)) fillModels(input, config[input.name]);
    else input.value = config[input.name];
  }
  fitSettings();
}

/** Only what has an effect with the engines in use is shown; the rest keeps
    its value and is sent back unchanged. */
function fitSettings() {
  markChanges();
  if (!status) return;
  const {builtin_formats: builtin, gateway, polyglot, docutranslate: docs, server_limits: server} = status;
  form.elements.polyglot_model.closest('.field').hidden = !polyglot.used;
  $('text-engine').textContent = polyglot.used ? ': Polyglot' : '';
  $('docutranslate').hidden = !docs.used;
  $('docutranslate-formats').textContent = list(docs.formats);
  $('docutranslate-hint').textContent = server.docutranslate_jobs
    ? `Одночасно не більше ${server.docutranslate_jobs} документів: задано на сервері (INTERPRES_DOCUTRANSLATE_MAX_JOBS).` : '';
  $('field-base_url').hidden = gateway.used;
  const office = builtin.some((f) => OFFICE.includes(f));
  $('field-insert_mode').hidden = !office;
  $('field-separator').hidden = !office || form.elements.insert_mode.value === 'replace';
  $('builtin').hidden = !builtinWorks(status);
  $('builtin-formats').textContent = [polyglot.used ? '' : 'Текст', list(builtin)].filter(Boolean).join(', ');
  $('builtin-model-hint').textContent = docs.used
    ? 'Якщо вона інша, ніж у DocuTranslate, GPU може перемикати моделі, і перший переклад триватиме довше' : '';
  $('chars-hint').textContent = `Лише ${list(builtin.filter((f) => f !== 'pdf'))}`;
  for (const name of ['max_upload_mb', 'builtin_max_upload_mb']) form.elements[name].max = Math.min(500, status.upload_cap_mb);
  for (const hint of form.querySelectorAll('.upload-hint')) hint.textContent = `Сервер має пам'ять для ${number(status.upload_cap_mb)} МБ`;
  $('server-limits').textContent = 'Задано на сервері: '
    + `${server.jobs_per_browser || 'без обмеження'} одночасних завдань на браузер (INTERPRES_MAX_JOBS_PER_USER), `
    + `${server.jobs || 'без обмеження'} на весь сервер (INTERPRES_MAX_JOBS).`;
}

function markChanges() {
  const dirty = changed();
  $('settings-dirty').hidden = !dirty;
  $('settings-save').disabled = $('settings-undo').disabled = !dirty;
}

async function loadSettings() {
  try {
    saved = await request('/config');
    fill(saved);
  } catch (e) { say($('settings-said'), 'Налаштування не завантажено. ' + e.message, 'bad'); }
}

form.addEventListener('input', () => { say($('settings-said'), ''); fitSettings(); });
form.addEventListener('submit', async (e) => {
  e.preventDefault();
  const wrong = inputs.find((i) => i.offsetParent && !i.checkValidity());
  if (wrong) { wrong.reportValidity(); return; }
  // only what was edited here, so that the changes of another administrator stay
  const sent = edits(), names = Object.keys(sent);
  $('settings-save').disabled = true;
  try {
    const {config} = await post('/config', {changes: sent, base: Object.fromEntries(names.map((n) => [n, saved[n]]))}, 'PATCH');
    const others = accept(config).filter((n) => !names.includes(n));
    say($('settings-said'), 'Збережено' + (others.length ? `. Інший адміністратор тим часом змінив: ${fieldNames(others)}` : ''), 'ok');
    loadStatus();
  } catch (error) {
    if (error.status === 409) {
      accept(error.data.config);
      say($('settings-said'), `Не збережено. Інший адміністратор уже змінив: ${error.data.conflicts
        .map((n) => `${FIELD_NAMES[n]} (зараз ${shown(error.data.config[n])})`).join(', ')}. Щоб поставити своє значення, збережіть ще раз.`, 'bad');
    } else say($('settings-said'), 'Не збережено. ' + error.message, 'bad');
  }
  fitSettings();
});
$('settings-undo').onclick = () => { fill(saved); say($('settings-said'), ''); };
$('settings-defaults').onclick = async () => {
  try {
    const defaults = await request('/config/defaults');
    // an address that is not shown is not changed behind the reader's back
    fill({...defaults, base_url: $('field-base_url').hidden ? saved.base_url : defaults.base_url});
    say($('settings-said'), changed() ? 'Типові значення ще не збережено' : 'Уже встановлено типові значення');
  } catch (e) { say($('settings-said'), e.message, 'bad'); }
};
addEventListener('beforeunload', (e) => { if (changed() || announcementChanged()) e.preventDefault(); });

// ── glossary ────────────────────────────────────────────────────────────────
async function loadGlossary() {
  let g;
  try { g = await request('/admin/glossary'); }
  catch (e) { showOutcome($('glossary-said'), 'bad', e.message); return; }
  const names = {nuclear: 'атомна енергетика', construction: 'будівництво', design: 'проєктування'};
  pairs($('glossary-counts'), [['Власні', number(g.custom_terms)],
    ['АЕС, на перевірці фахівця', number(g.npp_terms)],
    ['Вбудовані', number(g.builtin_terms)],
    ...Object.entries(g.builtin_domains).map(([d, n]) => ['· ' + (names[d] || d), number(n)])]);
  if (!g.enabled) showOutcome($('glossary-said'), 'warn', 'Глосарій вимкнено на сервері (INTERPRES_GLOSSARY=0)');
  table($('glossary-table'), [['Англійська'], ['Українська'], ['Галузь'], ['Примітка']],
    g.custom.map((t) => [t.en, t.uk, t.domain, t.note]), 'Власних термінів ще немає.');
  $('glossary-shown').textContent = g.custom.length < g.custom_terms
    ? `Показано перші ${number(g.custom.length)} із ${number(g.custom_terms)}. Повний список в експорті.` : '';
  $('glossary-clear').hidden = $('glossary-export').hidden = !g.custom_terms;
}

$('glossary-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const data = new FormData(e.target), file = $('glossary-file').files[0];
  if (data.get('mode') === 'replace' && !await confirmed('Замінити всі власні терміни вмістом файла? Поточні буде видалено.', 'Замінити')) return;
  data.append('file', file);
  try {
    const answer = await request('/admin/glossary', {method: 'POST', body: data});
    e.target.reset();
    showOutcome($('glossary-said'), 'ok', `Збережено. Власних термінів: ${number(answer.custom_terms)}`);
  } catch (error) { showOutcome($('glossary-said'), 'bad', 'Глосарій не завантажено. ' + error.message); }
  loadGlossary();
});
$('glossary-clear').onclick = async () => {
  if (!await confirmed('Видалити всі власні терміни? Повернути їх можна лише з експортованого файла.', 'Видалити')) return;
  try {
    await request('/admin/glossary/clear', {method: 'POST'});
    showOutcome($('glossary-said'), '', 'Власні терміни видалено');
  } catch (e) { showOutcome($('glossary-said'), 'bad', e.message); }
  loadGlossary();
};

// ── usage for a period ──────────────────────────────────────────────────────
/** Bars from zero: [{label, value, tip}]; a label is shown where there is room. */
function drawBars(root, bars, title) {
  const width = root.clientWidth, height = root.clientHeight;
  if (!width) return;
  const left = 36, right = 4, top = 12, bottom = 22, most = Math.max(1, ...bars.map((b) => b.value));
  const step = Math.ceil(niceStep(most)), highest = step * Math.ceil(most / step);
  const slot = (width - left - right) / bars.length, y = (v) => height - bottom - v / highest * (height - top - bottom);
  const busiest = bars.reduce((a, b) => b.value > a.value ? b : a);
  const picture = svg('svg', {role: 'img', 'aria-label': `${title}. Найбільше: ${busiest.tip}`});
  for (let v = 0; v <= highest; v += step) {
    picture.append(svg('line', {class: 'grid', x1: left, x2: width - right, y1: y(v), y2: y(v)}),
      svg('text', {x: left - 8, y: y(v) + 4, 'text-anchor': 'end'}, number(v)));
  }
  const tip = el('div', '', 'tip'), every = Math.ceil(44 / slot);
  tip.hidden = true;
  bars.forEach((b, i) => {
    const x = left + i * slot, w = Math.min(36, slot - 2), h = y(0) - y(b.value), r = Math.min(4, h, w / 2);
    if (h > 0) {
      picture.append(svg('path', {class: 'bar', d: `M${x + (slot - w) / 2} ${y(0)}v${r - h}q0 ${-r} ${r} ${-r}h${w - 2 * r}q${r} 0 ${r} ${r}v${h - r}z`}));
    }
    if (i % every === 0) picture.append(svg('text', {x: x + slot / 2, y: height - 4, 'text-anchor': 'middle'}, b.label));
    const hit = svg('rect', {class: 'hit', x, y: top, width: slot, height: height - top - bottom});
    hit.onpointerenter = () => {
      tip.textContent = b.tip;
      tip.hidden = false;
      tip.style.left = `${Math.min(Math.max(0, x + slot / 2 - tip.offsetWidth / 2), width - tip.offsetWidth)}px`;
    };
    picture.append(hit);
  });
  root.onpointerleave = () => { tip.hidden = true; };
  root.replaceChildren(picture, tip);
}

const jobsText = (n, errors) => `${number(n)} ${plural(n, 'завдання', 'завдання', 'завдань')}`
  + (errors ? `, з помилкою ${number(errors)}` : '');
const dayMonth = (date) => date.toLocaleDateString('uk-UA', {day: '2-digit', month: '2-digit'});
const kilobytes = (bytes) => bytes < 1048576 ? `${number(Math.ceil(bytes / 1024))} КБ`
  : `${(bytes / 1048576).toLocaleString('uk-UA', {maximumFractionDigits: 1})} МБ`;
const waitOf = (ms) => ms == null ? 'невідомо' : duration(ms);
const percent = (part, all) => `${(all ? part / all * 100 : 0).toLocaleString('uk-UA', {maximumFractionDigits: 1})} %`;
let usage = null;

/** Midnight here, `days` - 1 days ago. */
function periodStart() {
  const start = new Date();
  start.setHours(0, 0, 0, 0);
  start.setDate(start.getDate() + 1 - $('usage-days').value);
  return start;
}

async function loadUsage() {
  const start = periodStart(), since = start.getTime() / 1000;
  for (const what of ['jobs', 'ip']) {
    $('usage-' + what).href = `/admin/usage/export?what=${what}&since=${since}&offset=${-start.getTimezoneOffset()}`;
  }
  try { usage = {start, ...await request('/admin/usage?since=' + since)}; }
  catch (e) { $('usage-note').textContent = e.message; return; }
  const t = usage.total;
  $('usage-total').replaceChildren(...[['Завдань', number(t.jobs)], ['Текстів', number(t.texts)], ['Документів', number(t.files)],
    ['IP-адрес', number(usage.by_ip.length)], ['Помилок і неповних', `${number(t.errors)} (${percent(t.errors, t.jobs)})`],
    ['Скасованих', number(t.stopped)], ['Символів тексту', number(t.chars)], ['Обсяг файлів', kilobytes(t.bytes)],
    ['Середнє в черзі', waitOf(t.waited_avg_ms)], ['Найдовше в черзі', waitOf(t.waited_max_ms)]]
    .map(([name, value]) => el('div', [el('dt', name), el('dd', value)])));
  table($('ip-table'), [['IP'], ['Завдань', 'num'], ['Текстів', 'num'], ['Документів', 'num'], ['Символів', 'num'], ['Файли', 'num'],
    ['Сторінок PDF', 'num'], ['Виконання', 'num'], ['Середнє в черзі', 'num'], ['Помилок і неповних', 'num'], ['Останнє', 'when']],
    usage.by_ip.map((r) => [r.ip || 'невідомо', number(r.jobs), number(r.texts), number(r.files), number(r.chars), kilobytes(r.bytes),
      number(r.pages), duration(r.worked_ms), waitOf(r.waited_avg_ms), [number(r.errors), r.errors ? 'bad' : ''],
      new Date(r.last * 1000).toLocaleString('uk-UA', {day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit'})]),
    'За цей час завдань не було.');
  const first = usage.first && new Date(usage.first * 1000);
  $('usage-note').textContent = 'Час за годинником цього комп\'ютера.'
    + (usage.retention_days > 0 ? ` Записи зберігаються ${usage.retention_days} ${plural(usage.retention_days, 'день', 'дні', 'днів')}.` : '')
    + (first > start ? ` Найстаріший запис: ${first.toLocaleString('uk-UA', {dateStyle: 'short', timeStyle: 'short'})}.` : '');
  drawUsage();
}

function drawUsage() {
  if (!usage) return;
  const days = Number($('usage-days').value), sum = (list) => list.reduce((a, h) => [a[0] + h.jobs, a[1] + h.errors], [0, 0]);
  const hours = usage.hours.map((h) => ({...h, at: new Date(h.time * 1000)}));
  $('days').hidden = days === 1;                            // first: it halves the other chart
  $('hours-title').textContent = days === 1 ? 'Завдань за годинами' : 'Завдань за годинами доби, разом за період';
  drawBars($('hours-chart'), Array.from({length: 24}, (_, i) => {
    const [value, errors] = sum(hours.filter((h) => h.at.getHours() === i));
    return {label: String(i), value, tip: `${i}:00–${i}:59 · ${jobsText(value, errors)}`};
  }), $('hours-title').textContent);
  if (days > 1) {
    drawBars($('days-chart'), Array.from({length: days}, (_, i) => {
      const day = new Date(usage.start);
      day.setDate(day.getDate() + i);
      const [value, errors] = sum(hours.filter((h) => h.at.toDateString() === day.toDateString()));
      return {label: dayMonth(day), value, tip: `${dayMonth(day)} · ${jobsText(value, errors)}`};
    }), 'Завдань за днями');
  }
}
$('usage-days').onchange = $('usage-refresh').onclick = loadUsage;

// ── statistics ──────────────────────────────────────────────────────────────
let stats = [], retention = 30;
const languages = new Map();

/** A document that was given out with lost content is stored as an error. */
const resultOf = (r) => r.error === 'doc_needs_review' ? 'partial' : r.status;
const RESULTS = {success: ['Успішно', 'ok'], partial: ['Неповний', 'bad'], error: ['Помилка', 'bad'], stopped: ['Скасовано', '']};

async function loadStats() {
  try {
    if (!languages.size) for (const l of await request('/languages')) languages.set(l.value, l.label);
    const data = await request('/admin/stats?limit=200'), s = data.summary;
    $('stats-summary').replaceChildren(...[['Завдань', number(s.total)], ['Успішних', number(s.success)],
      ['Помилок і неповних', number(s.errors)], ['Скасованих', number(s.stopped)],
      ['Символів', number(s.total_chars)], ['Сторінок PDF', number(s.total_pages)],
      ['Час завдань', duration(s.total_seconds * 1000)]]
      .map(([name, value]) => el('div', [el('dt', name), el('dd', value)])));
    stats = data.recent;
    retention = data.retention_days;
    showStats();
  } catch (e) { $('stats-table').replaceChildren(el('p', e.message, 'empty')); }
}

function showStats() {
  const kind = $('stats-kind').value, state = $('stats-status').value;
  const words = $('stats-search').value.trim().toLowerCase().split(/\s+/);
  const language = (name) => name === 'auto' ? 'авто' : languages.get(name) || name || '';
  const rows = stats.map((r) => ({...r, file: r.kind === 'file', state: resultOf(r),
    pair: `${language(r.lang_from)} → ${language(r.lang_to)}`}))
    .filter((r) => (!kind || r.file === (kind === 'file')) && (!state || r.state === state)
      && words.every((w) => [r.ip, r.file ? r.file_ext : 'текст', r.pair, r.error_text].join(' ').toLowerCase().includes(w)));
  table($('stats-table'), [['Час', 'when'], ['IP'], ['Що'], ['Мови'], ['Обсяг', 'num'], ['Тривалість', 'num'], ['Результат']],
    rows.map((r) => [
      r.time ? new Date(r.time).toLocaleString('uk-UA', {day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit'}) : '',
      r.ip, r.file ? (r.file_ext || 'файл').toUpperCase() : 'Текст', r.pair,
      r.pages ? `${number(r.pages)} стор.` : r.chars ? `${number(r.chars)} симв.` : '',
      duration((r.duration || 0) * 1000),
      [...(RESULTS[r.state] || [r.state, '']), r.state === 'error' ? r.error_text : '']]),
    stats.length ? 'За цими умовами нічого немає.' : 'Завдань ще не було.');
  $('stats-note').textContent = `Показано ${rows.length} із ${stats.length} останніх. Тривалість охоплює і чергу. `
    + 'Назви й вміст файлів не зберігаються'
    + (retention > 0 ? `; записи з IP видаляються через ${retention} ${plural(retention, 'день', 'дні', 'днів')}.` : '.');
}
for (const id of ['stats-kind', 'stats-status', 'stats-search']) $(id).addEventListener('input', showStats);
$('stats-refresh').onclick = loadStats;
$('stats-clear').onclick = async () => {
  if (!await confirmed('Видалити всю статистику, разом із підсумками? Повернути її не можна.', 'Видалити')) return;
  try { await request('/admin/stats/clear', {method: 'POST'}); await Promise.all([loadStats(), loadUsage()]); }
  catch (e) { $('stats-note').textContent = 'Статистику не видалено. ' + e.message; }
};

// ── announcement ────────────────────────────────────────────────────────────
const ann = $('ann-form').elements;
let annSaved = null;

/** The server keeps UTC; the field shows the time of the administrator. */
function localTime(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  return new Date(d - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
}
const utc = (value) => value ? new Date(value).toISOString() : null;

const announcement = () => ({enabled: ann.enabled.checked, text: ann.text.value, level: ann.level.value,
  dismissible: ann.dismissible.checked, starts_at: utc(ann.starts_at.value), ends_at: utc(ann.ends_at.value)});
let annSeen = null;          // which version is edited here
const announcementChanged = () => annSaved !== null && JSON.stringify(announcement()) !== annSaved;

function previewAnnouncement() {
  const level = ann.level.value;
  ann.dismissible.disabled = level === 'critical';
  if (level === 'critical') ann.dismissible.checked = false;
  $('ann-counter').textContent = `${ann.text.value.length} / 500`;
  $('ann-preview').className = `notice ${level === 'info' ? '' : level} ${ann.enabled.checked ? '' : 'off'}`;
  $('ann-preview').textContent = ann.text.value.trim().replace(/\s+/g, ' ') || 'Тексту немає';
}

function showAnnouncement(a, active) {
  ann.enabled.checked = a.enabled;
  ann.text.value = a.text;
  ann.level.value = a.level;
  ann.dismissible.checked = a.dismissible;
  ann.starts_at.value = localTime(a.starts_at);
  ann.ends_at.value = localTime(a.ends_at);
  previewAnnouncement();
  annSaved = JSON.stringify(announcement());
  annSeen = a.updated_at;
  $('ann-state').textContent = (active ? 'Зараз його бачать користувачі.'
    : a.enabled ? 'Зараз не показується: час показу ще не настав або минув.' : 'Зараз не показується.')
    + (a.updated_at ? ` Збережено ${new Date(a.updated_at).toLocaleString('uk-UA')}.` : '');
}

async function loadAnnouncement() {
  try {
    const [a, now] = await Promise.all([request('/admin/announcement'), request('/announcement')]);
    showAnnouncement(a, now.active);
  } catch (e) { say($('ann-said'), e.message, 'bad'); }
}
$('ann-form').addEventListener('input', () => { say($('ann-said'), ''); previewAnnouncement(); });
$('ann-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  try {
    const answer = await post('/admin/announcement', {...announcement(), seen: annSeen});
    showAnnouncement(answer.announcement, answer.public.active);
    say($('ann-said'), 'Збережено', 'ok');
  } catch (error) {
    const now = error.status === 409 && error.data.announcement;
    if (now) annSeen = now.updated_at;
    say($('ann-said'), `Не збережено. ${error.message}` + (now ? `: ${now.enabled ? 'показується' : 'вимкнено'}, `
      + `«${shown(now.text)}». Щоб поставити своє, збережіть ще раз.` : ''), 'bad');
  }
});

// ── maintenance: copy and journal ───────────────────────────────────────────
const LEVELS = {info: 'інформація', warning: 'попередження', critical: 'критичне'};
const change = (c) => 'old' in c ? `${FIELD_NAMES[c.field]}: ${shown(c.old)} → ${shown(c.new)}` : `${FIELD_NAMES[c.field]}: змінено`;
const terms = (n) => `власних термінів: ${number(n)}`;
const EVENTS = {
  settings: ['Змінено налаштування', (d) => d.changes.map(change).join('; ')],
  settings_recovered: ['Файл налаштувань був пошкоджений', (d) => d.version === 'previous' ? 'відновлено попередню версію' : 'діють типові значення'],
  password_changed: ['Змінено пароль адміністратора', () => 'командою на сервері'],
  glossary_upload: ['Завантажено глосарій', (d) => `${d.mode === 'merge' ? 'додано' : 'замінено'}, ${terms(d.terms)}`],
  glossary_clear: ['Видалено власні терміни'],
  announcement: ['Змінено оголошення', (d) => `${d.enabled ? 'показується' : 'вимкнено'}, ${LEVELS[d.level]}`],
  stats_clear: ['Очищено статистику'],
  backup: ['Завантажено резервну копію', (d) => terms(d.terms)],
  restore: ['Відновлено з копії', (d) => d.complete ? [...d.changes.map(change), terms(d.terms)].join('; ') : 'не повністю: помилка запису'],
  job_cancelled: ['Скасовано завдання', (d) => `${d.kind === 'file' ? 'документ' : 'текст'} з адреси ${d.user_ip}, тривало ${duration(d.seconds * 1000)}`],
  maintenance: ['Режим обслуговування', (d) => d.enabled ? 'увімкнено' : 'вимкнено'],
  login_failed: ['Невдалий вхід'],
  login_blocked: ['Вхід заблоковано', () => 'забагато невдалих спроб, на 5 хвилин'],
};

async function loadJournal() {
  try {
    const data = await request('/admin/log');
    table($('journal-table'), [['Час', 'when'], ['IP'], ['Подія'], ['Подробиці']], data.recent.map((r) => {
      const [name, details] = EVENTS[r.action] || [r.action];
      return [new Date(r.time).toLocaleString('uk-UA'), r.ip || 'сервер',
        [name, r.action.startsWith('login') || r.action === 'settings_recovered' ? 'bad' : ''], details?.(r.details) || ''];
    }), 'Записів ще немає.');
    $('journal-note').textContent = `Показано останні ${data.recent.length}. Записи зберігаються ${data.keep_days} днів. `
      + 'Текстів, назв файлів і паролів тут немає.';
  } catch (e) { $('journal-table').replaceChildren(el('p', e.message, 'empty')); }
}
$('journal-refresh').onclick = loadJournal;
$('backup').addEventListener('click', () => setTimeout(loadJournal, 1000));

$('restore-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const file = $('restore-file').files[0], said = $('restore-said');
  const send = (check) => {
    const data = new FormData();
    data.append('file', file);
    data.append('check', check);
    return request('/admin/restore', {method: 'POST', body: data});
  };
  try {
    if (changed() || announcementChanged()) throw new Error('Спершу збережіть або скасуйте зміни в налаштуваннях та оголошенні');
    const plan = await send(true);
    if (!await confirmed(`${plan.changes.length ? 'Зміняться налаштування: ' + plan.changes.map(change).join('; ') : 'Налаштування не зміняться'}. `
      + `Власних термінів буде ${number(plan.terms)} замість ${number(plan.current_terms)}. Оголошення з копії буде вимкнене. Пароль не зміниться.`, 'Відновити')) return;
    await send(false);
    e.target.reset();
    showOutcome(said, 'ok', 'Відновлено');
  } catch (error) { showOutcome(said, 'bad', 'Не відновлено. ' + error.message); }
  await Promise.all([loadSettings(), loadAnnouncement(), loadJournal()]);
});

// ── frame ───────────────────────────────────────────────────────────────────
$('theme').onclick = () => window.toggleTheme();
$('logout').onclick = async () => {
  if ((changed() || announcementChanged())
    && !await confirmed('Є незбережені зміни. Вийти без збереження?', 'Вийти')) return;
  saved = annSaved = null;
  // the browser forgets the password when a wrong one is refused
  await fetch('/admin/logout', {headers: {Authorization: 'Basic ' + btoa('logout:logout')}, cache: 'no-store'}).catch(() => {});
  location.href = '/';
};

let current = '';
openSections(['status', 'settings', 'glossary', 'stats', 'announcement', 'maintenance'], (name) => {
  current = name;
  if (name === 'status') { loadStatus(); loadJobs(); loadHistory(); }
  if (name === 'settings') loadStatus();
  if (name === 'glossary') loadGlossary();
  if (name === 'stats') { loadStats(); loadUsage(); }
  if (name === 'maintenance') loadJournal();
});
loadSettings();
loadAnnouncement();
const watching = () => current === 'status' && !document.hidden;
setInterval(() => { if (watching() && !signedOut) { loadStatus(); loadJobs(); } }, 10000);
setInterval(() => { if (!watching() && !signedOut) loadStatus(); }, 60000);     // for the warnings
setInterval(() => { if (watching() && !signedOut) loadHistory(); }, 60000);
document.addEventListener('visibilitychange', () => { if (watching()) { loadStatus(); loadJobs(); loadHistory(); } });
addEventListener('resize', () => { if (current === 'status') drawHistory(); if (current === 'stats') drawUsage(); });
