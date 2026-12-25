// Section "Текст".  Polyglot translates and Interpres-Atom checks the result
// (/polyglot/*); with Polyglot switched off the former engine (/translate).
import {$, JobView, cancelJob, details, duration, el, events, fillLanguages, getJson, number, plural,
  showOutcome, swapLanguages} from './common.js';
import {detectLanguage} from './detect.js';

const input = $('text-input'), result = $('text-result'), from = $('text-from'), to = $('text-to');
const outcome = $('text-outcome');
const job = new JobView($('text-job'));
let polyglot = true, maxChars = null, ready = false;
let controller = null, requestId = null;

const PROFILES = {'control': 'Polyglot без змін', 'polyglot': 'Polyglot', 'hy-mt3': 'шаблон Tencent Hy-MT3'};
const CHECKS = {numbers: 'Числа, ', units: 'Одиниці, ', designations: 'Позначення, ',
                abbreviations: 'Абревіатури, ', terms: 'Терміни, ', more: 'І '};

export async function initText(limits) {
  polyglot = limits.text_engine === 'polyglot';
  maxChars = limits.max_chars;
  for (const id of ['text-glossary-label', 'text-more']) $(id).hidden = !polyglot;
  if (polyglot) return loadInfo();
  try {
    fillLanguages(from, to, await getJson('/languages'));
    ready = true;
  } catch { setTimeout(() => initText(limits), 15000); }
  update();
}

async function loadInfo() {
  let info;
  try { info = await getJson('/polyglot/info'); } catch { info = {ok: false, error: "Немає з'єднання із сервером."}; }
  if (!info.ok) {
    if (!controller) showOutcome(outcome, 'bad', info.error || 'Сервіс перекладу тексту недоступний.');
    setTimeout(loadInfo, 15000);
    return;
  }
  outcome.hidden = true;
  fillLanguages(from, to, info.languages);
  maxChars = info.max_chars;
  $('text-model').replaceChildren(...info.models.map((m) => new Option(m, m)));
  if (info.models.includes(info.current)) $('text-model').value = info.current;
  else if (info.models.length) {
    showOutcome(outcome, 'warn', `Типова модель ${info.current} недоступна на сервері. Вибрано ${$('text-model').value}.`);
  } else showOutcome(outcome, 'bad', 'На сервері немає доступних моделей.');
  for (const [name, n] of [['shared', info.shared_glossary], ['npp', info.npp_glossary]]) {
    $(`text-${name}-count`).textContent = `${n} ${plural(n, 'термін', 'терміни', 'термінів')}`;
    if (!n) $(`text-${name}`).checked = false;
    $(`text-${name}`).disabled = !n;
  }
  ready = info.models.length > 0;
  update();
}

const detected = () => (from.value === 'auto' ? detectLanguage(input.value) : null);

/** Everything on the page that follows from the text and the languages. */
function update() {
  const n = input.value.length;
  $('text-counter').textContent = maxChars ? `${number(n)} / ${number(maxChars)} символів` : '';
  $('text-counter').classList.toggle('over', maxChars !== null && n > maxChars);
  const found = detected();
  $('text-detected').textContent = !found ? ''
    : labelOf(found.language) + (found.sure ? '' : '? Перевірте мову');
  $('text-go').disabled = !ready || controller !== null || !input.value.trim();
  $('text-clear').disabled = controller !== null || !(input.value || result.value);
}

const labelOf = (language) => [...from.options].find((o) => o.value === language)?.text
  || 'мова не підтримується';

// "термін = переклад" lines; throws with the number of a wrong line
function parseTerms() {
  const out = [];
  $('text-terms').value.split('\n').forEach((line, i) => {
    if (!line.trim()) return;
    const at = line.indexOf('=');
    const forms = (part) => part.replace(/\t/g, ' ').split('|').map((f) => f.trim()).filter(Boolean);
    const sources = forms(line.slice(0, Math.max(at, 0))), targets = forms(line.slice(at + 1));
    if (!sources.length || !targets.length || sources.length > 11 || targets.length > 11
        || [...sources, ...targets].some((f) => f.length > 200)) {
      throw new Error(`Власні терміни, рядок ${i + 1}: потрібно «термін = переклад», до 200 символів і до 10 інших форм.`);
    }
    out.push({source: sources[0], target: targets[0],
              source_variants: sources.slice(1), target_variants: targets.slice(1)});
  });
  if (out.length > 100) throw new Error('Власні терміни: не більше 100 рядків.');
  return out;
}

function request() {
  const text = input.value;
  let source = from.value;
  if (!polyglot) return ['/translate', {text, lang_from: source, lang_to: to.value}];
  if (source === 'auto') {
    source = detected()?.language;
    if (!source || ![...from.options].some((o) => o.value === source)) {
      throw new Error('Не вдалося визначити мову оригіналу. Виберіть її зі списку.');
    }
  }
  if (source === to.value) throw new Error(`Мова оригіналу й мова перекладу однакові: ${labelOf(source)}. Змініть одну з них.`);
  const on = $('text-glossary').checked;
  return ['/polyglot/translate', {
    text, lang_from: source, lang_to: to.value, model: $('text-model').value, mode: $('text-mode').value,
    glossary: on ? parseTerms() : [], use_shared_glossary: on && $('text-shared').checked,
    use_npp_glossary: on && $('text-npp').checked}];
}

// The stream comes in hundreds of small pieces: drawn once per frame
let shown = '', drawing = false;
function draw(text) {
  shown = text;
  if (drawing) return;
  drawing = true;
  requestAnimationFrame(() => {
    drawing = false;
    const follow = result.scrollHeight - result.scrollTop - result.clientHeight < 40;
    result.value = shown;
    if (follow) result.scrollTop = result.scrollHeight;
  });
}

function finalText(text) {
  const at = result.scrollTop;
  shown = result.value = text;
  result.scrollTop = at;
  $('text-copy').disabled = !text;
  $('text-result-counter').textContent = text ? `${number(text.length)} символів` : '';
}

function working(on) {
  $('text-stop').hidden = !on;
  $('text-go').hidden = on;
  update();
}

async function run() {
  if (controller || !ready || !input.value.trim()) return;
  let url, body;
  try { [url, body] = request(); } catch (e) { showOutcome(outcome, 'bad', e.message); return; }
  const mine = controller = new AbortController();
  finalText('');
  outcome.hidden = true;
  job.start('Надсилання тексту');
  working(true);
  let text = '', label = 'Переклад', finished = false;
  try {
    const resp = await fetch(url, {method: 'POST', signal: mine.signal,
      headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
    for await (const e of events(resp)) {
      if (e.type === 'id') { requestId = e.text; job.work(label); }
      else if (e.type === 'queue') { if (e.ahead > 0) job.queue(e.ahead); else job.work(label); }
      else if (e.type === 'progress') {
        if (e.total > 1) {
          label = `Переклад: частина ${Math.min(e.done + 1, e.total)} з ${e.total}`;
          job.progress(e.done / e.total);
          if (!job.waiting) job.work(label);
        }
        if (polyglot && e.done) text += '\n\n';
      }
      else if (e.type === 'delta') { if (job.waiting) job.work(label); draw(text += e.text); }
      else if (e.type === 'partial') draw(text = e.text);
      else if (e.type === 'result') { finished = true; job.stop(); showResult(e); }
      else if (e.type === 'error') { finished = true; failed(text, e.text); }
    }
    if (!finished) stopped(text);
  } catch (e) {
    if (e.name === 'AbortError') stopped(text);
    else failed(text, "Немає з'єднання із сервером або він відхилив запит.");
  }
  job.stop();
  controller = requestId = null;
  working(false);
}

function failed(text, message) {
  finalText(text);
  showOutcome(outcome, 'bad', message || 'Переклад не виконано.',
    {notes: text.trim() ? ['Праворуч лише частина перекладу, без перевірок.'] : []});
}

function stopped(text) {
  finalText(text);
  showOutcome(outcome, '', 'Переклад скасовано.',
    {notes: text.trim() ? ['Праворуч лише частина перекладу, без перевірок.'] : []});
}

function showResult(e) {
  finalText(e.text);
  if (!polyglot) {
    const notes = e.warnings || [];
    showOutcome(outcome, notes.length ? 'warn' : 'ok',
      notes.length ? 'Переклад завершено, є зауваження' : 'Переклад завершено', {notes, time: `Виконання ${duration(job.worked)}`});
    return;
  }
  const notes = [...e.warnings, ...e.checks.map((c) => CHECKS[c.kind] + c.text)];
  const [kind, title] = e.status === 'partial' ? ['bad', 'Текст перекладено неповністю']
    : e.completeness === 'unconfirmed' ? ['warn', 'Переклад завершено, але повноту не підтверджено']
    : e.status === 'check' ? ['warn', 'Переклад завершено, є зауваження'] : ['ok', 'Переклад завершено'];
  const time = `Виконання ${duration(e.duration_ms - e.queue_ms)}`
    + (e.queue_ms >= 1000 ? ` · очікування ${duration(e.queue_ms)}` : '');
  showOutcome(outcome, kind, title, {time, notes, more: [...termReview(e.terms), technical(e)]});
}

function termReview(t) {
  const n = t.review.length;
  if (!n) return [];
  const box = details(`Терміни глосарія, які варто перевірити: ${n}`,
    el('ul', t.review.map((r) => el('li', `${r.source} → ${r.target}: `
      + (r.in_prompt ? 'не виявлено в перекладі' : 'не передано моделі й не виявлено в перекладі')))),
    el('p', "Це не обов'язково помилки: модель могла вжити іншу форму слова."));
  box.id = 'text-review';
  return [box];
}

function technical(e) {
  const t = e.terms, s = e.structure;
  const facts = [`модель ${e.model}`, `запит: ${PROFILES[e.profile] || e.profile}`, `частин: ${e.chunks}`];
  if (e.eval_ms > 0) facts.push(`${Math.round(e.output_tokens / e.eval_ms * 1000)} токенів/с`);
  if (e.ctx_used) facts.push(`контекст: ${e.ctx_used} з ${e.num_ctx} токенів`);
  if (s) facts.push(`абзаців: ${s.result} з ${s.source}` + (s.lost ? `, без перекладу рядків: ${s.lost}` : '')
    + (s.restored ? `, меж відновлено: ${s.restored}` : ''));
  const box = details('Подробиці', el('p', facts.join(' · ')),
    el('p', `Глосарій: завантажено ${t.loaded} · знайдено в оригіналі ${t.found} · передано моделі ${t.in_prompt}`
      + ` · виявлено в перекладі ${t.detected} · перевірити ${t.review.length}`));
  box.id = 'text-details';
  return box;
}

async function stop() {
  const id = requestId;
  controller?.abort();
  await cancelJob(id);
}

let copied = null;
function copy() {
  // navigator.clipboard does not exist on plain http; a textarea copies plain text
  result.select();
  const done = document.execCommand('copy');
  if (done) result.setSelectionRange(0, 0);
  $('text-copy').textContent = done ? 'Скопійовано' : 'Натисніть Ctrl+C';
  clearTimeout(copied);
  copied = setTimeout(() => { $('text-copy').textContent = 'Копіювати'; }, 2000);
}

$('text-go').onclick = run;
$('text-stop').onclick = stop;
$('text-copy').onclick = copy;
$('text-clear').onclick = () => {
  input.value = '';
  finalText('');
  outcome.hidden = true;
  update();
  input.focus();
};
$('text-swap').onclick = () => { swapLanguages(from, to, detected()?.language); update(); };
$('text-more').onclick = () => {
  const open = $('text-settings').hidden;
  $('text-settings').hidden = !open;
  $('text-more').setAttribute('aria-expanded', String(open));
};
$('text-glossary').onchange = () => {
  $('text-glossaries').disabled = $('text-terms').disabled = !$('text-glossary').checked;
};
input.oninput = from.onchange = to.onchange = update;
input.onkeydown = (e) => { if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') { e.preventDefault(); run(); } };
