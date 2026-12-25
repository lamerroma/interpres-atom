// Section "Документи": upload, state of the job, result.
import {$, JobView, cancelJob, details, duration, el, events, fillLanguages, getJson, list, showOutcome,
  swapLanguages} from './common.js';

const drop = $('doc-drop'), picker = $('doc-input'), outcome = $('doc-outcome');
const job = new JobView($('doc-job'));
let limits = null, ready = false, file = null, controller = null, requestId = null, previewUrl = null;
let resultIds = [];

const OUTCOMES = {
  complete: ['ok', 'Переклад завершено'],
  check: ['warn', 'Переклад завершено, є зауваження'],
  partial: ['bad', 'Документ перекладено неповністю'],
};

const extension = (name) => (name.includes('.') ? name.split('.').pop().toLowerCase() : '');

export async function initDocuments(data) {
  limits = data;
  picker.accept = limits.formats.map((f) => '.' + f).join(',');
  $('doc-kept').textContent = `Файл лежить лише в пам'яті сервера: до ${limits.result_ttl_min} хв, доки відкрита ця сторінка.`;
  try {
    fillLanguages($('doc-from'), $('doc-to'), await getJson('/languages'));
    ready = true;
  } catch { setTimeout(() => initDocuments(data), 15000); }
  update();
}

function size(bytes) {
  const mb = bytes / 1048576;
  return mb >= 1 ? `${mb.toLocaleString('uk-UA', {maximumFractionDigits: 1})} МБ`
    : `${Math.max(1, Math.round(bytes / 1024))} КБ`;
}

function update() {
  drop.classList.toggle('chosen', file !== null);
  drop.disabled = controller !== null || !limits;
  $('doc-name').textContent = file ? file.name : 'Перетягніть файл сюди або натисніть, щоб вибрати';
  $('doc-meta').textContent = file ? `${extension(file.name).toUpperCase()}, ${size(file.size)}`
    : !limits ? '' : limits.formats.length ? `${list(limits.formats)}, до ${limits.max_upload_mb} МБ`
    : 'Переклад документів зараз недоступний';
  $('doc-go').disabled = !file || !ready;
  $('doc-go').hidden = controller !== null;
  $('doc-stop').hidden = controller === null;
  $('doc-clear').hidden = !file || controller !== null;
  if (!limits) return;
  // the switch works only where DocuTranslate translates with its own glossary
  const own = file ? limits.glossary_formats.includes(extension(file.name)) : limits.glossary_formats.length > 0;
  $('doc-glossary').disabled = !own || controller !== null;
  $('doc-glossary-hint').textContent = own ? 'лише англійська ⇄ українська'
    : file ? `для ${extension(file.name).toUpperCase()} діють налаштування сервера` : 'діють налаштування сервера';
}

/** Ask the server to drop our finished files from its memory. */
export function releaseResults(leaving = false) {
  if (!resultIds.length) return;
  const body = JSON.stringify({ids: resultIds});
  resultIds = [];
  if (leaving) navigator.sendBeacon('/results/release', body);
  else fetch('/results/release', {method: 'POST', body}).catch(() => {});
}

function reset() {
  releaseResults();
  previewUrl = null;
  for (const id of ['doc-outcome', 'doc-ready', 'doc-preview', 'doc-kept']) $(id).hidden = true;
  $('doc-download').removeAttribute('href');
  $('doc-empty').hidden = false;
}

function outcomeOf(kind, title, more) {
  $('doc-empty').hidden = true;
  showOutcome(outcome, kind, title, more);
}

function choose(chosen) {
  if (!chosen || controller || !limits) return;
  picker.value = '';
  reset();
  file = null;
  if (!limits.formats.includes(extension(chosen.name))) {
    outcomeOf('bad', `Файл ${chosen.name} не підтримується.`,
      {notes: limits.formats.length ? [`Можна перекласти: ${list(limits.formats)}.`] : []});
  } else if (chosen.size > limits.max_upload_mb * 1048576) {
    outcomeOf('bad', `Файл завеликий: ${size(chosen.size)}, а можна до ${limits.max_upload_mb} МБ.`);
  } else file = chosen;
  update();
}

// DocuTranslate reports steps, not work: 10 at once, 30..90 while the model
// translates (30 + 60 × finished parts / all parts).  Only that range is shown.
const shareOf = (p) => (p.unit === 'percent'
  ? Math.min(1, Math.max(0, (p.completed - 30) / 60)) : p.total ? p.completed / p.total : 0);

let polling = null, asking = false;
async function poll() {
  const id = requestId;
  if (!id || asking) return;
  asking = true;
  try {
    const p = await getJson(`/jobs/${encodeURIComponent(id)}/progress`);
    if (id !== requestId || polling === null) return;
    const share = shareOf(p);
    job.progress(share);
    if (p.state === 'waiting') job.queue(p.ahead);
    else if (!p.total) job.work('Аналіз документа');
    else if (share >= 1) job.work('Формування файла');
    else job.work({segments: `Переклад: фрагмент ${p.completed + 1} з ${p.total}`,
      pages: `Переклад: сторінка ${p.completed + 1} з ${p.total}`,
      paragraphs: `Переклад: абзац ${p.completed + 1} з ${p.total}`}[p.unit] || 'Переклад документа');
  } catch { /* the stream of events decides about the job */ } finally { asking = false; }
}

function stopPolling() { clearInterval(polling); polling = null; }

async function run() {
  if (!file || !ready || controller) return;
  const mine = controller = new AbortController();
  reset();
  $('doc-empty').hidden = true;
  job.start('Надсилання файла');
  update();
  const form = new FormData();
  form.append('file', file, file.name);
  form.append('lang_from', $('doc-from').value);
  form.append('lang_to', $('doc-to').value);
  form.append('use_glossary', String($('doc-glossary').checked));
  const checked = limits.checked_formats.includes(extension(file.name));
  let download = null, error = null;
  const notes = [], log = [];
  try {
    const resp = await fetch('/translate-file', {method: 'POST', signal: mine.signal, body: form});
    for await (const e of events(resp)) {
      if (e.type === 'id') {
        requestId = e.text;
        job.work('Аналіз документа');
        polling = setInterval(poll, 1000);
        poll();
      }
      else if (e.type === 'log') (e.level ? notes : log).push(e.text);
      else if (e.type === 'download') { download = e; stopPolling(); job.stop(); if (e.result_id) resultIds.push(e.result_id); }
      else if (e.type === 'preview') previewUrl = e.url;
      else if (e.type === 'error') error = e.text || 'Переклад не виконано.';
    }
  } catch (e) {
    if (e.name !== 'AbortError' && !download) error = "Немає з'єднання із сервером або він відхилив запит.";
  }
  stopPolling();
  job.stop();
  controller = requestId = null;
  const time = `Виконання ${duration(job.worked)}`
    + (job.waited >= 1000 ? ` · очікування ${duration(job.waited)}` : '');
  const journal = log.length ? [details('Подробиці', ...log.map((line) => el('p', line)))] : [];
  if (download) {
    const [kind, title] = OUTCOMES[download.status || 'complete'] || OUTCOMES.check;
    if (!checked) notes.push('Повноту й числа в цьому форматі автоматично не перевірено.');
    outcomeOf(kind, title, {time, notes, more: journal});
    $('doc-download').href = download.url;
    $('doc-download').download = download.filename;
    $('doc-preview').hidden = !previewUrl;
    $('doc-ready').hidden = $('doc-kept').hidden = false;
  } else if (error) outcomeOf('bad', error, {more: journal});
  else outcomeOf('', 'Переклад скасовано.');
  update();
}

async function stop() {
  const id = requestId;
  controller?.abort();
  await cancelJob(id);
}

drop.onclick = () => picker.click();
picker.onchange = () => choose(picker.files[0]);
// a file dropped beside the field must not replace the page
addEventListener('dragover', (e) => {
  if (!e.dataTransfer.types.includes('Files')) return;
  e.preventDefault();
  drop.classList.toggle('over', !$('documents').hidden && !drop.disabled);
});
addEventListener('dragleave', (e) => { if (!e.relatedTarget) drop.classList.remove('over'); });
addEventListener('drop', (e) => {
  if (!e.dataTransfer.types.includes('Files')) return;
  e.preventDefault();
  drop.classList.remove('over');
  if (!$('documents').hidden) choose(e.dataTransfer.files[0]);
});
$('doc-go').onclick = run;
$('doc-stop').onclick = stop;
$('doc-clear').onclick = () => { reset(); file = null; update(); };
$('doc-swap').onclick = () => swapLanguages($('doc-from'), $('doc-to'));

$('doc-preview').onclick = () => { $('preview-iframe').src = previewUrl; $('preview').showModal(); };
$('preview-close').onclick = () => $('preview').close();
$('preview').onclose = () => { $('preview-iframe').src = 'about:blank'; };
$('preview-print').onclick = () => { $('preview-iframe').contentWindow.focus(); $('preview-iframe').contentWindow.print(); };
