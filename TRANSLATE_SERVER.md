# API Interpres Atom

Сервер на FastAPI (`translate_server.py`). Відповіді перекладу передаються потоком SSE (`text/event-stream`), кожна подія — рядок `data: {json}`.

## Ідентифікація клієнта

Під час першого запиту сервер видає cookie `ia_sid` (HttpOnly, SameSite=Strict). Завдання і результати прив'язані до неї: зупинити переклад, завантажити або переглянути результат може лише той самий клієнт. Для чужого ID відповідь — 404. API-клієнтам (curl) потрібно зберігати cookie між запитами (`-c/-b cookies.txt`).

## Переклад

| Метод і шлях | Що робить |
|---|---|
| `POST /translate` | JSON `{"text", "lang_from", "lang_to"}`. Текст із кількох абзаців перекладається пакетами абзаців, порожні рядки зберігаються. |
| `POST /translate-html` | JSON `{"html", "lang_from", "lang_to"}`. HTML → Markdown → переклад; результат у Markdown (`format: "markdown"`). Використовується полем вводу інтерфейсу. |
| `POST /translate-file` | multipart: `file`, `lang_from`, `lang_to`. DOCX, XLSX, PPTX, PDF, TXT. |
| `POST /stop/{id}` | Зупинити своє завдання. |
| `GET /download/{id}` | Завантажити свій результат (`Cache-Control: no-store`). |
| `GET /preview/{id}` | HTML-перегляд перекладеного DOCX. |
| `POST /results/release` | `{"ids": [...]}` — видалити свої результати з пам'яті одразу. |

Мови — англійські назви (`English`, `Ukrainian`, …, список у `GET /languages`), `lang_from` може бути `auto`.

**Події SSE:** `id` (ID завдання), `queue` (`ahead` — скільки запитів попереду), `log`, `progress` (`pct`), `stats` (токени), `token`, `result`, `download` (`url`, `filename`, `result_id`), `preview`, `error`, `done`.

**Обмеження:** розмір файлу `max_upload_mb`, довжина тексту `max_chars`, сторінки PDF `max_pdf_pages` (налаштування), активні завдання на клієнта/сервер (`INTERPRES_MAX_JOBS_PER_USER`, `INTERPRES_MAX_JOBS`) — понад ліміт відповідь 429 з подією `error`.

## Службові

| Метод і шлях | Що робить |
|---|---|
| `GET /health` | `{"status":"ok","version",...}` — для моніторингу, без автентифікації. `?deep=1` перевіряє Ollama (503, якщо недоступна). |
| `GET /languages`, `GET /models`, `GET /limits` | Мови, моделі Ollama, ліміти для інтерфейсу. |
| `GET /announcement` | Поточне оголошення для користувачів. |
| `POST /heartbeat`, `POST /heartbeat-leave` | Лічильник відкритих сторінок. |
| `GET /static/marked.min.js` | Вбудована бібліотека Markdown. |

## Адміністрування (Basic-auth, захист від CSRF)

`GET /admin`, `GET /admin/status`, `GET /admin/stats`, `POST /admin/stats/clear`, `GET /admin/gpu-history`, `GET|POST /config`, `GET /config/defaults`, `GET|POST /admin/announcement`, `GET|POST /admin/glossary`, `GET /admin/glossary/export`, `POST /admin/glossary/clear`, `GET /admin/logout`.

## Конфігурація

`translator_config.json` (шаблон — `translator_config.example.json`) змінюється з адмін-панелі без перезапуску: адреса Ollama, модель, токени, тайм-аут, розмір фрагмента, температура, повтори, ліміти, власний промпт. Змінні середовища — у [DEPLOY.md](DEPLOY.md).
