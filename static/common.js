// Shared by the pages: sections, stream of events, running job, outcome, languages.
export const $ = (id) => document.getElementById(id);

/** Element with text and children; text is never read as HTML. */
export function el(tag, content = '', className = '') {
  const node = document.createElement(tag);
  node.append(...[content].flat());
  if (className) node.className = className;
  return node;
}

export const number = (n) => n.toLocaleString('uk-UA');

/** Formats as the user knows them: DOCX, PDF */
export const list = (formats) => formats.map((f) => f.toUpperCase()).join(', ');

/** "DOCX, XLSX до 50 МБ; PDF до 20 МБ": the engines have limits of their own. */
export function uploadLimits({formats, upload_mb: limits}) {
  const sizes = [...new Set(formats.map((f) => limits[f]))];
  return sizes.map((mb) => `${list(formats.filter((f) => limits[f] === mb))} до ${mb} МБ`).join('; ');
}

/** plural(5, 'запит', 'запити', 'запитів') */
export function plural(n, one, few, many) {
  const d = n % 10, h = n % 100;
  return d === 1 && h !== 11 ? one : d >= 2 && d <= 4 && (h < 12 || h > 14) ? few : many;
}

export function duration(ms) {
  const s = Math.max(0, Math.round(ms / 1000));
  if (s < 60) return `${s} с`;
  const m = Math.floor(s / 60);
  return m < 60 ? `${m} хв ${s % 60} с` : `${Math.floor(m / 60)} год ${m % 60} хв`;
}

/** Sections of one page, chosen by the address (#name); the first by default. */
export function openSections(names, opened = () => {}) {
  const open = () => {
    const asked = location.hash.slice(1), name = names.includes(asked) ? asked : names[0];
    for (const id of names) $(id).hidden = id !== name;
    for (const a of document.querySelectorAll('nav a')) {
      if (a.getAttribute('href') === '#' + name) a.setAttribute('aria-current', 'page');
      else a.removeAttribute('aria-current');
    }
    scrollTo(0, 0);
    opened(name);
  };
  addEventListener('hashchange', open);
  open();
}

export async function getJson(url) {
  const resp = await fetch(url, {cache: 'no-store', signal: AbortSignal.timeout(15000)});
  if (!resp.ok) throw new Error(String(resp.status));
  return resp.json();
}

/** Events of a translation.  Errors of the server come as events too. */
export async function* events(resp) {
  if (!(resp.headers.get('content-type') || '').startsWith('text/event-stream')) throw new Error('refused');
  const reader = resp.body.getReader(), decoder = new TextDecoder();
  let buffer = '';
  while (true) {
    const {done, value} = await reader.read();
    if (done) return;
    buffer += decoder.decode(value, {stream: true});
    const lines = buffer.split('\n');
    buffer = lines.pop();
    for (const line of lines) if (line.startsWith('data: ')) yield JSON.parse(line.slice(6));
  }
}

export function fillLanguages(from, to, languages) {
  const options = () => languages.map((l) => new Option(l.label, l.value));
  from.replaceChildren(new Option('Визначити автоматично', 'auto'), ...options());
  to.replaceChildren(...options());
  to.value = 'Ukrainian';
}

/** `detected`: the language found in the text, for the swap from "auto". */
export function swapLanguages(from, to, detected = null) {
  const source = from.value === 'auto' ? detected : from.value;
  if (!source || source === to.value) return false;
  from.value = to.value;
  to.value = source;
  return true;
}

/** Queue, work and the whole: the shown numbers add up. */
export function timesOf(waited, worked) {
  const queue = Math.round(waited / 1000), total = Math.round((waited + worked) / 1000);
  return [['у черзі', queue], ['виконання', total - queue], ['усього', total]]
    .map(([name, s]) => `${name} ${duration(s * 1000)}`).join(' · ');
}

// A forecast needs a known share of finished work and some time to measure
const ETA_SHARE = 0.1, ETA_MS = 10000;

/** State of a running job: queue, progress, time of waiting and of work. */
export class JobView {
  constructor(root) {
    this.root = root;
    this.state = el('strong');
    this.times = el('span', '', 'job-times');
    this.bar = el('progress');
    this.bar.setAttribute('aria-label', 'Виконано');
    const line = el('div', [this.state, this.times], 'job-line');
    line.setAttribute('aria-live', 'off');
    this.state.setAttribute('role', 'status');
    root.replaceChildren(line, this.bar);
  }

  start(label) {
    this.waited = this.worked = 0;
    this.share = 0;
    this.waiting = false;
    this.seen = performance.now();
    this.bar.removeAttribute('value');
    this.root.hidden = false;
    dispatchEvent(new Event('ia-job'));       // the state of the server changes
    this.show(label);
    clearInterval(this.timer);
    this.timer = setInterval(() => this.tick(), 500);
    this.tick();
  }

  show(label) {
    if (this.state.textContent !== label) this.state.textContent = label;
    this.root.classList.toggle('waiting', this.waiting);
  }

  /** `ahead`: requests to the model before ours, as the gateway counts them. */
  queue(ahead) {
    this.tick();
    this.waiting = true;
    this.show(`У черзі: попереду ${ahead} ${plural(ahead, 'запит', 'запити', 'запитів')}`);
  }

  work(label) {
    this.tick();
    this.waiting = false;
    this.show(label);
  }

  /** Times of the server, where it knows them: the page alone sees the queue
      once a second and misses short waits. */
  sync({waited_ms: waited, total_ms: total}) {
    if (!Number.isFinite(waited) || !Number.isFinite(total)) return;
    this.waited = waited;
    this.worked = total - waited;
    this.seen = performance.now();
  }

  summary() { return timesOf(this.waited, this.worked); }

  /** `share` 0..1 of the work that is really done; 0: nothing to show yet. */
  progress(share) {
    if (!share || share === this.share) return;
    this.tick();
    this.share = share;
    this.workedAtShare = this.worked;
    this.bar.value = share;
  }

  eta() {
    if (this.waiting || this.share < ETA_SHARE || this.share >= 1 || this.workedAtShare < ETA_MS) return null;
    const left = this.workedAtShare * (1 - this.share) / this.share - (this.worked - this.workedAtShare);
    return left > 0 ? left : null;
  }

  tick() {
    const now = performance.now();
    if (this.waiting) this.waited += now - this.seen;
    else this.worked += now - this.seen;
    this.seen = now;
    const parts = [];
    if (this.share > 0) parts.push(`${Math.floor(this.share * 100)}%`);
    parts.push(timesOf(this.waited, this.worked));
    const left = this.eta();
    if (left) parts.push(`залишилося орієнтовно ${duration(left)}`);
    this.times.textContent = parts.join(' · ');
  }

  stop() {
    if (!this.timer) return;
    this.tick();
    clearInterval(this.timer);
    this.timer = null;
    this.root.hidden = true;
    dispatchEvent(new Event('ia-job'));
  }
}

/** kind: ok, warn, bad or '' (neutral); `notes` are lines for the reader. */
export function showOutcome(root, kind, title, {time = '', notes = [], more = []} = {}) {
  root.className = `outcome ${kind}`;
  root.replaceChildren(el('strong', title));
  if (time) root.append(el('small', time));
  if (notes.length) root.append(el('ul', notes.map((n) => el('li', n))));
  root.append(...more);
  root.hidden = false;
}

export function details(title, ...children) {
  return el('details', [el('summary', title), ...children]);
}

export async function cancelJob(id) {
  if (id) await fetch('/stop/' + encodeURIComponent(id), {method: 'POST'}).catch(() => {});
}
