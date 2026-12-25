# Interpres-Atom + Ollama Gateway + Polyglot + DocuTranslate у Docker Compose (лабораторія)

Чотири контейнери:

* `interpres-atom` — вебінтерфейс на порту 7862 (мережі `front` і `backend`); текст — через Polyglot, DOCX — через DocuTranslate, решта форматів — старими рушіями, але їхні виклики моделі теж ідуть через шлюз;
* `ollama-gateway` — спільна черга GPU (`backend` + `egress` до Ollama); порт не публікується;
* `polyglot` — рушій тексту, лише в `backend`; порт не публікується;
* `docutranslate` — лише в `backend` (внутрішня мережа без виходу назовні: ні CDN, ні інших адрес); порт не публікується.

Усі: read-only FS, без swap (`memswap_limit = mem_limit`), без capabilities, без core dump.
DocuTranslate пише лише в tmpfs `/tmp` (файли завдання до release), його журнали не зберігаються (`logging: none`, бо помилки моделі можуть цитувати текст).
Записуваний диск — лише том `interpres-data` (`/data`: `stats.db`, `translator_config.json`, глосарій, оголошення). Документи на диск не пишуться.

Токени (`make-secrets.sh`): `interpres` — `text` і `file` (старі рушії документів), `docutranslate` — лише `file`, `polyglot` — лише `text`.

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

Потім в адмінці перевірити модель документів і типову модель тексту; обидві мають бути в `GATEWAY_ALLOWED_MODELS`. `base_url` у режимі шлюзу для викликів моделі не використовується.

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

## Polyglot: переклад тексту

Основний рушій тексту, розділ «Текст». Опис і лабораторний сценарій: [`docs/v2/adapters/POLYGLOT.md`](../../docs/v2/adapters/POLYGLOT.md). Контейнер `polyglot` — лише в `backend`, без виходу назовні, порт не публікується; токен шлюзу дозволяє тільки `text`.

Моделі мають бути в Ollama і в `GATEWAY_ALLOWED_MODELS` (`gateway.env`): типова `hf.co/tencent/Hy-MT3-7B-GGUF:Q8_0`, альтернатива `rinex20/translategemma3:12b`; після зміни: `docker compose up -d ollama-gateway`. Автоматично моделі не завантажуються. Типову модель тексту змінюють в адмінці.

Оновлення наявного стека:

```bash
ls secrets/polyglot_gateway_token || { rm -r secrets && ./make-secrets.sh; }   # старі секрети не мали цього токена
docker compose up -d --build --force-recreate
```

`compose.polyglot.yaml` більше не потрібен; стара команда з ним теж працює. `interpres-atom` і `polyglot` оновлюйте разом.

## Резервна копія

Налаштування, власний глосарій і оголошення: `/admin`, розділ «Журнал і копія». Пароля й токенів у цьому файлі немає.

Усі дані разом зі статистикою й журналом (архів містить хеш пароля та IP-адреси, зберігайте його як секрет). Замість `interpres` вкажіть назву проєкту Compose, якщо запускаєте з `-p`:

```bash
docker compose stop interpres-atom
docker run --rm -v interpres_interpres-data:/data --entrypoint tar \
    interpres/interpres-atom:2.0.0-beta.1 -cf - -C /data . > interpres-data.tar
chmod 600 interpres-data.tar
docker compose start interpres-atom
```

## Відкат

* Лише DOCX через DocuTranslate (XLSX/PPTX — старим рушієм): `INTERPRES_DOCUTRANSLATE_FORMATS=docx docker compose up -d interpres-atom`.
* Усі документи знову старим рушієм: `INTERPRES_DOC_ENGINE=legacy docker compose up -d interpres-atom`.
* Попередня версія стека: `git checkout <попередній SHA>` і та сама команда `up -d --build --force-recreate`, якою її запускали. Дані в `interpres-data` сумісні: зайвий ключ `polyglot_model` стара версія не читає.
* Увесь стек: `docker compose down` (том `interpres-data` лишається; `down -v` видаляє статистику й конфіг). v1 і поточні сервіси лабораторії стек не чіпає.

## Що не змінюється

* Ollama і файрвол не чіпаються: шлюз тут — окремий клієнт поточної Ollama (правила Issue #8). Цільова схема на GPU VM — `deploy/ollama-gateway/compose.yaml` (`network_mode: host`).
* Авторизацію шлюзу не можна вимкнути цим стеком: `GATEWAY_ALLOW_ANONYMOUS` не задається, без токена Interpres-Atom не перекладає текст.
