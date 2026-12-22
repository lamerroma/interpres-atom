# Адаптер DocuTranslate (Issue #5)

Код: `adapters/docutranslate.py`, спільний контракт: `adapters/base.py` (за ARCHITECTURE.md, #3).
Підключення до вебінтерфейсу та спільної черги шлюзу — розділ «Вебінтерфейс і шлюз (#4, #7, #8)» нижче.

## Перевірені endpoint-и (DocuTranslate 1.7.11)

| Дія | Endpoint | Примітка |
|---|---|---|
| start | `POST /service/translate` | JSON: `file_name`, `file_content` (Base64), `payload` |
| status | `GET /service/status/{task_id}` | `status`: running / completed / error / cancelled / idle; `progress_percent`; `download_ready`; `downloads` |
| result | `GET /service/content/{task_id}/{file_type}` | JSON, `content` у Base64 |
| cancel | `POST /service/cancel/{task_id}` | 400, якщо завдання вже завершене (адаптер вважає це успіхом) |
| release | `POST /service/release/{task_id}` | 404, якщо невідоме (адаптер вважає це успіхом); скасовує активне завдання |
| health | `GET /service/meta` | `{"version": ...}` |

`POST /service/translate/file` (multipart) на 1.7.11 з FastAPI 0.168 повертає 422 для будь-якого payload: поле форми валідується як усе тіло. Тому адаптер використовує JSON-варіант.

## Поведінка адаптера

- Назовні лише власний випадковий `job_id`; `task_id` DocuTranslate не виходить за межі адаптера. `job_id` не є авторизацією: вебшар має перевіряти власника.
- DocuTranslate отримує нейтральну назву `document.<ext>`; оригінальна назва лишається в адаптері лише для назви результату (`<назва>_uk.docx`, очищена від шляхів і спецсимволів).
- URL LLM, модель, `concurrent`, тайм-аути задає тільки конфігурація сервера. Клієнт може передати лише `to_lang`, `custom_prompt`, `glossary`.
- `concurrent=1` за замовчуванням (у DocuTranslate типово 30 паралельних викликів моделі).
- 100% прогресу лише разом із готовим результатом; до того прогрес обмежено 99.
- Повтори: старт повторюється лише якщо з'єднання не встановлено (без дублювання завдань). Status/content/cancel/release повторюються при обривах і 502/503/504.
- Помилки для користувача без назв файлів, тексту, URL і повідомлень рушія (вони можуть цитувати документ). У журнал пишеться лише назва endpoint-а і код HTTP.
- `cancel` і `release` ідемпотентні й вважаються виконаними лише після відповіді рушія (cancel: 200/400/404, release: 200/404). Доки підтвердження немає, завдання лишається активним зі `stage="cancelling"` або `"releasing"`, займає слот і не віддає результат; `status()` і `sweep()` повторюють запит.
- Два окремі дедлайни: `job_timeout` (від старту, для активного завдання: після нього скасування в рушії і FAILED) та `result_ttl` (від завершення, для результату чи помилки, яких не забрав власник: після нього release). TTL ніколи не звільняє активне завдання. `release_all()` для зупинки сервера.
- Перенаправлення HTTP не виконуються (`allow_redirects=False`), 3xx вважається помилкою, тіло запиту з документом і ключем не йде на іншу адресу.
- Кожна відповідь читається потоком із жорстким лімітом (керівні відповіді 1 МіБ, результат: Base64 від `max_result_bytes`), зокрема chunked і без Content-Length; з'єднання закривається завжди.
- Вхід і результат перевіряються як OOXML-пакет: `[Content_Types].xml`, головна частина формату (`word/document.xml`, `xl/workbook.xml`, `ppt/presentation.xml`), без `..` у шляхах, сума розпакованих розмірів не більше `max_unpacked_bytes`.
- Ліміти: `max_upload_bytes`, `max_result_bytes`, `max_unpacked_bytes`, `max_active_jobs`, `job_timeout`, `result_ttl`.
- Формати: лише `docx` за замовчуванням. `xlsx` і `pptx` вмикаються в `formats` після перевірки якості.

## Конфігурація

```python
from adapters.docutranslate import DocuTranslateAdapter, DocuTranslateConfig
cfg = DocuTranslateConfig.from_mapping({
    "base_url": "http://127.0.0.1:8010",
    "llm_base_url": "http://<ollama>:11434/v1",
    "model": "translategemma:12b",
    "formats": ["docx"],
})
adapter = DocuTranslateAdapter(cfg)
```

Реальні адреси тримати в локальній конфігурації, не в Git.

## Тести

- Модульні (mock API): `python -m pytest tests/test_docutranslate_adapter.py`.
- Інтеграційні запускаються лише явно, коли задано `INTERPRES_IT_DOCUTRANSLATE_URL` (див. docstring `tests/integration/test_docutranslate_live.py`):

```bash
INTERPRES_IT_DOCUTRANSLATE_URL=http://127.0.0.1:8010 \
INTERPRES_IT_LLM_URL=http://<ollama>:11434/v1 \
INTERPRES_IT_MODEL=translategemma:12b \
python -m pytest -v -s tests/integration/test_docutranslate_live.py
```

Без GPU контракт можна перевірити з фейковою LLM: `python tests/integration/fake_llm_server.py --port 18080`, потім `INTERPRES_IT_LLM_URL=http://127.0.0.1:18080/v1 INTERPRES_IT_FAKE_LLM=1`.

## Знахідки для #4 / #8

1. DocuTranslate пише вхід і всі експортовані формати (docx, html тощо) у `tempfile.gettempdir()`, тобто на диск. Потрібен `TMPDIR` на tmpfs, без swap; release видаляє теку.
2. Після кожного завдання DocuTranslate робить HEAD-запит до зовнішнього CDN (`s4.zstatic.net`) для HTML-експорту. Вміст документа не передається, але це вихід у мережу: заблокувати egress контейнера.
3. `POST /service/translate` генерує `task_id` на сервері. Якщо з'єднання обірветься після відправлення, завдання може лишитися в рушії без власника. Адаптер такий старт не повторює. Тимчасова тека такого завдання лишається до перезапуску рушія, і навіть тоді видаляються лише теки, старші за `DOCUTRANSLATE_TEMP_CLEANUP_AGE_HOURS` (типово 24 год): для v2 варто поставити значно менше.

## Вебінтерфейс і шлюз (#4, #7, #8)

Вмикається `INTERPRES_DOC_ENGINE=docutranslate` (відкат — `legacy` або не задавати). Потрібен Ollama Gateway (`INTERPRES_GATEWAY_URL` і токен). Якщо DocuTranslate увімкнено, але його не можна використати (немає шлюзу, не читається токен, хибні налаштування, невідоме значення `INTERPRES_DOC_ENGINE`), його формати відхиляються з повідомленням для адміністратора: автоматичного переходу на старий рушій немає (fail closed).

| Що | Як |
|---|---|
| Які файли | Формати з `INTERPRES_DOCUTRANSLATE_FORMATS` (типово `docx`); PDF, TXT і решта — старий рушій. XLSX/PPTX вмикати після тестів формул, структури й оформлення. |
| Вебінтерфейс | Той самий `/translate-file` і той самий SSE-протокол: `id`, `progress` (відсоток рушія, позиція в черзі GPU зі шлюзу), `download`, `preview` (DOCX), `error`, `done`. Браузер бачить лише Interpres-Atom: адреси, `task_id` і повідомлення DocuTranslate не передаються. |
| Спільна черга | Interpres-Atom передає DocuTranslate для кожного завдання `api_key = <токен>:<власник>:<завдання>:file` (власник — HMAC сесії, завдання — `request_id`). Тому всі виклики моделі DocuTranslate чекають у тій самій черзі шлюзу, що й текст, і чергуються з ним по одному виклику. Локальний `LLMScheduler` для цих завдань не використовується. Окремий токен `INTERPRES_GATEWAY_DOC_TOKEN(_FILE)` (у шлюзі клієнт лише з видом `file`); без нього — токен тексту. |
| Скасування | «Зупинити», закриття вкладки або помилка: `cancel` + `release` в адаптері (DocuTranslate видаляє тимчасову теку) і `DELETE /gateway/v1/jobs/{job}` у шлюзі (очікувані виклики знімаються, пізні — 409). Непідтверджені release повторює фоновий `sweep()` кожні 30 с; при зупинці сервера — `release_all()`. |
| Ізоляція | `/stop`, `/jobs/{id}/progress`, `/download` перевіряють власника; чужий `request_id` → 404. |
| Неперекладений результат | DocuTranslate (1.7.6 і 1.7.11) повідомляє про завершення, навіть якщо виклики моделі впали, і лишає для них оригінальний текст. Тому `statistics` обов'язкові: результат видається лише якщо `statistics.translation` (і `glossary`/`total`, якщо є) має цілі `request_count` ≥ 0 і `unresolved_errors` = 0 та `unresolved_error_rate` = 0. Відсутні, порожні чи некоректні статистики або будь-яка невирішена помилка — завдання FAILED. Обидві версії ставлять `statistics` в одному оновленні з `download_ready` (перевірено в коді 1.7.6 і 1.7.11 та на запущених серверах). |
| Пам'ять і прев'ю | Результат і HTML-прев'ю рахуються в квотах `INTERPRES_RESULT_MAX_MB`, `INTERPRES_RESULT_MAX_MB_PER_USER`, `INTERPRES_RESULT_MAX_PER_USER`; що не вміщається — відхиляється (прев'ю просто не створюється). Прев'ю очищується `html_sanitize.py` під час збереження і ще раз під час видачі, з CSP без скриптів і `sandbox`; перегляд і друк працюють. |
| Ліміти | `INTERPRES_DOCUTRANSLATE_MAX_JOBS` (4), `INTERPRES_DOCUTRANSLATE_RESULT_TTL` (300 с у рушії; результат у RAM Interpres-Atom — `INTERPRES_RESULT_TTL`), розмір завантаження — `max_upload_mb`. |

RAM-only запуск у Docker: `deploy/stack/` (DocuTranslate без запису на диск, без виходу в мережу, без збереження журналів).

Тести: `tests/integration/test_shared_queue.py` — справжній DocuTranslate (`pip install docutranslate==1.7.11`; без нього модуль пропускається), справжній шлюз, фейкова модель: документ через вебінтерфейс, текст + документ одночасно (виклики не перекриваються, текст проходить між викликами документа), скасування активного й очікуваного документа, розрив з'єднання, недоступні DocuTranslate і модель, чужий job ID, жодних тек `docutranslate_*` у `TMPDIR` після кожного тесту.
