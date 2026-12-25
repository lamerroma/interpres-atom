# Ollama Gateway — довідка API та запуску

Окремий сервіс: одна справедлива черга GPU для всіх модулів перекладу.
Архітектура та рішення: [`docs/v2/OLLAMA_GATEWAY.md`](../docs/v2/OLLAMA_GATEWAY.md).

Залежності: лише `fastapi`, `uvicorn`, `httpx` (`requirements.txt`, версії зафіксовані).
Не імпортує `translate_server.py`; з репозиторію використовує тільки власний пакет.

## Запуск

```bash
# локально / нативно
pip install -r ollama_gateway/requirements.txt
GATEWAY_CLIENTS='interpres=<токен>:text|file,docutranslate=<токен>:file' \
GATEWAY_OLLAMA_URL=http://127.0.0.1:11434 GATEWAY_HOST=127.0.0.1 \
python -m ollama_gateway

# Docker (з кореня репозиторію)
docker build -f ollama_gateway/Dockerfile -t interpres/ollama-gateway:0.2.0 .
cd deploy/ollama-gateway && cp gateway.env.example gateway.env && docker compose up -d
```

Нативний systemd-юніт: `deploy/ollama-gateway/ollama-gateway.service`.
Docker Compose: `deploy/ollama-gateway/compose.yaml` (`network_mode: host`,
read-only FS, без swap, без capabilities).

## Налаштування (змінні середовища)

| Змінна | Типово | Зміст |
|---|---|---|
| `GATEWAY_OLLAMA_URL` | `http://127.0.0.1:11434` | Єдиний upstream. Клієнт не може задати інший. `/v1` в кінці відкидається. |
| `GATEWAY_HOST` / `GATEWAY_PORT` | `127.0.0.1` / `11435` | Адреса прослуховування: внутрішній інтерфейс, не `0.0.0.0` на доступному користувачам хості. |
| `GATEWAY_CLIENTS` | — (обов'язково) | `ім'я=токен:види,…`; види `text`, `file` або `text\|file`, перший — типовий. Токен ≥ 16 символів, без `:`. |
| `GATEWAY_CLIENTS_FILE` | — | JSON `[{"name","token","kinds":["file"]}]` (Docker secret). |
| `GATEWAY_MONITOR_TOKEN` / `GATEWAY_ADMIN_TOKEN` | — | Токени моніторингу та адміністрування (`*_FILE` — із файлу). |
| `GATEWAY_SLOTS` | `1` | Одночасних викликів моделі. Змінюється також `PUT /gateway/v1/slots`. |
| `GATEWAY_MAX_WAITING` / `GATEWAY_MAX_WAITING_PER_OWNER` | `200` / `20` | Межі черги (інакше 429). |
| `GATEWAY_QUEUE_TIMEOUT` | `900` с | Найдовше очікування в черзі (інакше 503 + `Retry-After`). |
| `GATEWAY_CONNECT_TIMEOUT` / `GATEWAY_READ_TIMEOUT` | `10` / `300` с | З'єднання з Ollama / пауза між фрагментами відповіді. |
| `GATEWAY_REQUEST_TIMEOUT` | `1800` с | Загальна межа одного виклику. |
| `GATEWAY_ABORT_GRACE` | `1.0` с | Якщо виклик перервано після того, як запит міг дійти до Ollama (також до отримання headers), слот переходить у стан `grace` і утримується стільки часу; повторний cancel, розрив чи release його не скорочують. Евристика, не гарантія зупинки GPU. |
| `GATEWAY_CANCELLED_JOB_TTL` | `600` с | Скільки нові виклики скасованого завдання відхиляються (409). |
| `GATEWAY_MAX_BODY_BYTES` | 2 MiB | Розмір тіла одного запиту (інакше 413). |
| `GATEWAY_MAX_INFLIGHT_BYTES` | 64 MiB | Загальна квота RAM для тіл усіх запитів (прийом + черга + виконання). Байти резервуються до читання (`Content-Length`) або по фрагментах (chunked); перевищення — 429 `busy`. Має бути значно меншою за ліміт пам'яті процесу (Compose: 256 MiB). |
| `GATEWAY_MAX_INFLIGHT_REQUESTS` | `256` | Запитів із тілом одночасно (прийом + черга + виконання + grace), інакше 429; uvicorn додатково обмежує з'єднання (`limit_concurrency` = це значення + 32). |
| `GATEWAY_BODY_TIMEOUT` | `30` с | Час на отримання тіла запиту (інакше 408). |
| `GATEWAY_ALLOWED_MODELS` | усі | Перелік дозволених моделей через кому (інакше 403); фільтрує `/api/tags`, `/v1/models`. |
| `GATEWAY_GPU_METRICS` | `auto` | `auto` / `nvidia-smi` / `off`. |
| `GATEWAY_TLS_CERT` / `GATEWAY_TLS_KEY` | — | Увімкнути HTTPS. |
| `GATEWAY_ALLOW_ANONYMOUS` | — | `1` лише для локального тесту: без токенів. |

## Автентифікація та мітки

Тільки для довірених backend-сервісів (Interpres-Atom, DocuTranslate,
PDFMathTranslate Next), не для браузерів.

```
Authorization: Bearer <токен>[:<власник>[:<завдання>[:<вид>]]]
```

або окремі заголовки `X-Interpres-Owner`, `X-Interpres-Job`, `X-Interpres-Kind`
(мають пріоритет). OpenAI-клієнти передають усе це як `api_key`.

* **власник** — непрозорий хеш сесії користувача (`[A-Za-z0-9_.-]{1,64}`), не ім'я;
  ключ справедливості — пара (модуль, власник);
* **завдання** — непрозорий ідентифікатор для `GET/DELETE /gateway/v1/jobs/{job}`;
  простір імен — модуль: інший модуль не бачить і не скасовує його;
* **вид** — `text` або `file`; модуль може заявити лише дозволені йому види
  (DocuTranslate з `file` отримає 403 на `text`).

Токени, мітки, тексти, промпти, відповіді й тіла помилок Ollama в журнал не
потрапляють. Журнал: `call client=… kind=… path=… status=… outcome=… bytes_in=… bytes_out=… seconds=…`.

## Ендпоїнти Ollama

| Шлях | Черга | Примітка |
|---|---|---|
| `POST /api/chat`, `/api/generate`, `/api/embed`, `/api/embeddings` | так | NDJSON-потік передається як є |
| `POST /v1/chat/completions`, `/v1/completions`, `/v1/embeddings` | так | SSE-потік або JSON |
| `GET /api/tags`, `/api/ps`, `/api/version`, `/v1/models`, `/v1/models/{m}`; `POST /api/show` | ні | потрібен токен |
| `/api/pull`, `/api/push`, `/api/create`, `/api/copy`, `/api/delete`, `/api/blobs` | — | 403 |
| будь-що інше | — | 404 |

Помилки шлюзу: для `/api/*` — `{"error": "...", "code": "..."}`, для `/v1/*` —
`{"error": {"message", "type", "code"}}`. Коди: `unauthorized` 401,
`kind_not_allowed`/`model_not_allowed`/`forbidden` 403, `cancelled` 409,
`body_timeout` 408, `too_large` 413, `queue_full`/`busy` 429, `ollama_unavailable`/`ollama_error` 502,
`queue_timeout` 503, `ollama_timeout` 504. Якщо потік уже почався, помилка
приходить останнім рядком потоку (NDJSON або `data:`-подія SSE) з тим самим
`code`; для не-потокового JSON з'єднання обривається.

Відповідь містить `X-Gateway-Queue-Seconds` — час очікування в черзі.

## Службові ендпоїнти

| Метод і шлях | Доступ | Відповідь |
|---|---|---|
| `GET /gateway/health` | без токена | `{"status":"ok"}` — лише «процес живий» |
| `GET /gateway/v1/status` | монітор, адмін або модуль | див. нижче |
| `GET /gateway/v1/jobs/{job}` | модуль-власник | `{"state":"running\|waiting\|stopping\|idle\|cancelled","ahead":N,"active":N,"waiting":N,"waited_ms":N}`; `waited_ms` — час, коли виклики завдання чекали і жоден не виконувався |
| `DELETE /gateway/v1/jobs/{job}` | модуль-власник | `{"cancelled": N}` — скасовано очікуваних і активних викликів |
| `GET /gateway/v1/identity` | модуль (HMAC, без передачі токена) | `{"instance":"…","proof":"…"}` — доказ, що адреса веде саме до цього процесу шлюзу (`client.py`) |
| `PUT /gateway/v1/slots` `{"slots":N}` | адмін | `{"slots":N}`, 1…64 |

`/gateway/v1/status`:

```json
{
  "gateway": {"version": "0.2.0"},
  "ollama": {"reachable": true, "version": "0.13.0", "latency_ms": 3.1, "error": null},
  "queue": {"slots": 1, "active": 1, "waiting": 3,
            "active_by_kind": {"text": 0, "file": 1},
            "waiting_by_kind": {"text": 1, "file": 2},
            "owners_waiting": 2, "oldest_wait_seconds": 4.2,
            "in_grace": 0, "max_waiting": 200, "max_waiting_per_owner": 20},
  "memory": {"requests": 4, "max_requests": 256, "bytes": 18432,
             "max_bytes": 67108864, "rejected": 0},
  "counters": {"submitted": 120, "granted": 117, "completed": 110,
               "cancelled_by_api": 2, "client_disconnects": 1, "aborted_generations": 3,
               "upstream_unavailable": 0, "queue_timeouts": 0, "rejected_queue_full": 0},
  "models": [{"name": "translategemma:12b", "size_vram_bytes": 8650000000,
              "expires_at": "...", "parameter_size": "12B", "quantization": "Q4_K_M"}],
  "gpu": {"source": "nvidia-smi", "vram_used_by_models_bytes": 8650000000,
          "gpus": [{"index": 0, "name": "NVIDIA GeForce RTX 3060",
                    "utilization_percent": 97, "memory_used_mib": 9120,
                    "memory_total_mib": 12288, "temperature_c": 64, "power_w": 151.2}]}
}
```

Лише агреговані числа: жодних міток власників, завдань чи текстів. Для UI
користувача Interpres-Atom показує ці агрегати та стан власного завдання.

## Тести

```bash
python -m pytest -q tests/gateway            # фейкова Ollama, справжні HTTP-сервери
python tools/gateway_cancel_check.py         # лабораторія: справжня Ollama + GPU
```
