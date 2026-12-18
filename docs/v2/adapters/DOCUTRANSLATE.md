# Адаптер DocuTranslate (Issue #5)

Код: `adapters/docutranslate.py`, спільний контракт: `adapters/base.py` (за ARCHITECTURE.md, #3).
Адаптер ще не підключено до вебінтерфейсу: це робота #7 (з перевіркою власності сесії) та #8 (спільний ліміт Ollama).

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
