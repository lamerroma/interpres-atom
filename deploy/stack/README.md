# Interpres-Atom + Ollama Gateway + DocuTranslate у Docker Compose (лабораторія)

Три контейнери:

* `interpres-atom` — вебінтерфейс на порту 7862 (мережі `front` і `backend`); текст — через шлюз, DOCX — через DocuTranslate, решта форматів — старими рушіями, але їхні виклики моделі теж ідуть через шлюз;
* `ollama-gateway` — спільна черга GPU (`backend` + `egress` до Ollama); порт не публікується;
* `docutranslate` — лише в `backend` (внутрішня мережа без виходу назовні: ні CDN, ні інших адрес); порт не публікується.

Усі: read-only FS, без swap (`memswap_limit = mem_limit`), без capabilities, без core dump.
DocuTranslate пише лише в tmpfs `/tmp` (файли завдання до release), його журнали не зберігаються (`logging: none`, бо помилки моделі можуть цитувати текст).
Записуваний диск — лише том `interpres-data` (`/data`: `stats.db`, `translator_config.json`, глосарій, оголошення). Документи на диск не пишуться.

Токени (`make-secrets.sh`): `interpres` — `text` і `file` (старі рушії документів), `docutranslate` — лише `file`.

## Запуск

```bash
cd deploy/stack
./make-secrets.sh                      # токени в ./secrets (каталог 0700, у .gitignore); токени не друкуються
cp gateway.env.example gateway.env     # GATEWAY_OLLAMA_URL = поточна Ollama
docker compose build                   # DocuTranslate 1.7.11, версія — build-arg DOCUTRANSLATE_VERSION
docker compose run --rm --entrypoint python interpres-atom \
    -c "import shutil; shutil.copy('/app/translator_config.example.json', '/data/translator_config.json')"
docker compose run --rm interpres-atom --set-admin-password
docker compose up -d
```

Потім в адмінці задати модель; вона має бути в `GATEWAY_ALLOWED_MODELS`. `base_url` у режимі шлюзу для викликів моделі не використовується.

Ротація токенів: `rm -r secrets && ./make-secrets.sh && docker compose up -d --force-recreate`.

Стан черги (агрегати, без міток користувачів):

```bash
docker compose exec ollama-gateway python -c "import urllib.request as u;r=u.Request('http://127.0.0.1:11435/gateway/v1/status',headers={'Authorization':'Bearer '+open('/run/secrets/gateway_monitor_token').read().strip()});print(u.urlopen(r).read().decode())"
```

## Лабораторне приймання

Повний шлях «веб → DocuTranslate → шлюз → Ollama» перевіряється за [`docs/v2/LAB_BETA1.md`](../../docs/v2/LAB_BETA1.md). `compose.lab.yaml` лише на час перевірки відкриває стан шлюзу на `127.0.0.1` цього хоста.

## XLSX і PPTX

Типово через DocuTranslate іде лише DOCX. Після лабораторного приймання (`docs/v2/LAB_BETA1.md`):

```bash
INTERPRES_DOCUTRANSLATE_FORMATS=docx,xlsx,pptx docker compose up -d interpres-atom
```

Спершу оновіть шлюз (`docker compose build && docker compose up -d`): Interpres-Atom працює лише зі шлюзом 0.2.0 або новішим, бо перед роботою перевіряє його справжність. Зі старим шлюзом тексти й документи відхиляються.

## Polyglot (експеримент)

Сторінка `/polyglot` з другим рушієм тексту, типово вимкнена. Опис: [`docs/v2/adapters/POLYGLOT.md`](../../docs/v2/adapters/POLYGLOT.md).

```bash
# секрети, створені раніше, не мають токена Polyglot: створіть їх наново
rm -r secrets && ./make-secrets.sh
docker compose -f compose.yaml -f compose.polyglot.yaml up -d --build --force-recreate
```

Контейнер `polyglot` — лише в `backend`, без виходу назовні, порт не публікується; токен шлюзу дозволяє тільки `text`.

Моделі для порівняння мають бути в `GATEWAY_ALLOWED_MODELS` (`gateway.env`), наприклад `hf.co/tencent/Hy-MT3-7B-GGUF:Q8_0`; після зміни: `docker compose up -d ollama-gateway`. Моделі не завантажуються автоматично.

Оновити лише цю частину: `docker compose -f compose.yaml -f compose.polyglot.yaml up -d --build interpres-atom polyglot`. Обидва контейнери треба оновлювати разом.

Вимкнути: `docker compose up -d --remove-orphans`.

## Відкат

* Лише DOCX через DocuTranslate (XLSX/PPTX — старим рушієм): `INTERPRES_DOCUTRANSLATE_FORMATS=docx docker compose up -d interpres-atom`.
* Усі документи знову старим рушієм: `INTERPRES_DOC_ENGINE=legacy docker compose up -d interpres-atom`.
* Увесь стек: `docker compose down` (том `interpres-data` лишається; `down -v` видаляє статистику й конфіг). v1 і поточні сервіси лабораторії стек не чіпає.

## Що не змінюється

* Ollama і файрвол не чіпаються: шлюз тут — окремий клієнт поточної Ollama (правила Issue #8). Цільова схема на GPU VM — `deploy/ollama-gateway/compose.yaml` (`network_mode: host`).
* Авторизацію шлюзу не можна вимкнути цим стеком: `GATEWAY_ALLOW_ANONYMOUS` не задається, без токена Interpres-Atom не перекладає текст.
