// Frame of the page: sections, theme, state of the server, announcement.
import {$, el, getJson, list, number, plural} from './common.js';
import {initDocuments, releaseResults} from './documents.js';
import {initText} from './text.js';

// All sections live in one page: a running translation and a finished file
// stay while the user looks at another section.
const SECTIONS = ['text', 'documents', 'about'];
function openSection() {
  const name = SECTIONS.includes(location.hash.slice(1)) ? location.hash.slice(1) : 'text';
  for (const id of SECTIONS) $(id).hidden = id !== name;
  for (const a of document.querySelectorAll('nav a')) {
    if (a.getAttribute('href') === '#' + name) a.setAttribute('aria-current', 'page');
    else a.removeAttribute('aria-current');
  }
  scrollTo(0, 0);
}
addEventListener('hashchange', openSection);
openSection();
$('theme').onclick = () => window.toggleTheme();

async function loadLimits() {
  let limits;
  try { limits = await getJson('/limits'); } catch { setTimeout(loadLimits, 5000); return; }
  $('about-chars').textContent = number(limits.max_chars);
  $('about-formats').textContent = list(limits.formats) || 'зараз недоступні';
  $('about-upload').textContent = limits.max_upload_mb;
  $('about-pdf').textContent = limits.formats.includes('pdf') ? `, PDF до ${limits.max_pdf_pages} сторінок` : '';
  $('about-ttl').textContent = limits.result_ttl_min;
  initText(limits);
  initDocuments(limits);
}
loadLimits();

// ── server ──────────────────────────────────────────────────────────────────
async function loadServer() {
  let state = 'bad', text = "Немає з'єднання із сервером";
  try {
    const resp = await fetch('/health?deep=1', {cache: 'no-store', signal: AbortSignal.timeout(10000)});
    const h = await resp.json();
    if (h.llm === 'ok') {
      state = 'ok';
      text = h.active_jobs ? `Сервер працює: ${h.active_jobs} ${plural(h.active_jobs, 'завдання', 'завдання', 'завдань')}`
        : 'Сервер вільний';
    } else text = 'Сервер перекладу недоступний';
  } catch {}
  $('server').className = 'server ' + state;
  if ($('server-text').textContent !== text) $('server-text').textContent = text;
}
loadServer();
setInterval(loadServer, 15000);
addEventListener('ia-job', () => setTimeout(loadServer, 700));

const sid = crypto.randomUUID ? crypto.randomUUID() : Math.random().toString(36).slice(2) + Date.now().toString(36);
async function heartbeat() {
  try {
    const resp = await fetch('/heartbeat', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                            body: JSON.stringify({sid})});
    $('about-online').textContent = `Користувачів зараз: ${(await resp.json()).online}.`;
  } catch {}
}
heartbeat();
setInterval(heartbeat, 15000);
addEventListener('pagehide', () => {
  navigator.sendBeacon('/heartbeat-leave', JSON.stringify({sid}));
  releaseResults(true);
});

// ── announcement of the administrator ───────────────────────────────────────
const DISMISSED = 'ia_announce_dismissed';

/** Plain text; only http(s) addresses become links. */
function withLinks(text) {
  return text.split(/(https?:\/\/[^\s<>"']*[^\s<>"'.,;:!?)])/g).map((part, i) => {
    if (i % 2 === 0) return part;
    const a = el('a', part);
    a.href = part;
    a.target = '_blank';
    a.rel = 'noopener noreferrer';
    return a;
  });
}

async function loadAnnouncement() {
  let a;
  try { a = await getJson('/announcement'); } catch { return; }
  let hidden = !a.active;
  try { hidden ||= a.dismissible && localStorage.getItem(DISMISSED) === a.id; } catch {}
  const box = $('announce');
  box.hidden = hidden;
  if (hidden) return;
  box.className = 'notice ' + (['warning', 'critical'].includes(a.level) ? a.level : '');
  $('announce-text').replaceChildren(...withLinks(String(a.text || '')));
  $('announce-close').hidden = !a.dismissible;
  $('announce-close').onclick = () => {
    try { localStorage.setItem(DISMISSED, a.id); } catch {}
    box.hidden = true;
  };
}
loadAnnouncement();
setInterval(loadAnnouncement, 60000);
document.addEventListener('visibilitychange', () => { if (!document.hidden) loadAnnouncement(); });
