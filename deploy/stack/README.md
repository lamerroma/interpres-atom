# Interpres-Atom + Ollama Gateway у Docker Compose (лабораторія)

Два контейнери в одній мережі `backend`:

* `ollama-gateway` — спільна черга GPU; порт **не публікується**, доступний лише з контейнерів мережі;
* `interpres-atom` — вебінтерфейс на порту 7862; текст перекладає лише через шлюз (Bearer-токен), документи поки напряму на `base_url`.

Обидва: read-only FS, без swap (`memswap_limit = mem_limit`), без capabilities, tmpfs `/tmp`.
Записуваний лише том `interpres-data` (`/data`: `stats.db`, `translator_config.json`, глосарій, оголошення). Документи на диск не пишуться.

## Запуск

```bash
cd deploy/stack
./make-secrets.sh                      # токени в ./secrets (каталог 0700, у .gitignore); токени не друкуються
cp gateway.env.example gateway.env     # GATEWAY_OLLAMA_URL = поточна Ollama
docker compose build
docker compose run --rm --entrypoint python interpres-atom \
    -c "import shutil; shutil.copy('/app/translator_config.example.json', '/data/translator_config.json')"
docker compose run --rm interpres-atom --set-admin-password
docker compose up -d
```

Потім в адмінці задати `base_url` (для документів) і модель; модель має бути в `GATEWAY_ALLOWED_MODELS`.

Ротація токенів: `rm -r secrets && ./make-secrets.sh && docker compose up -d --force-recreate`.

Стан черги (агрегати, без міток користувачів):

```bash
docker compose exec ollama-gateway python -c "import urllib.request as u;r=u.Request('http://127.0.0.1:11435/gateway/v1/status',headers={'Authorization':'Bearer '+open('/run/secrets/gateway_monitor_token').read().strip()});print(u.urlopen(r).read().decode())"
```

## Що не змінюється

* Ollama і файрвол не чіпаються: шлюз тут — окремий клієнт поточної Ollama (правила Issue #8). Цільова схема на GPU VM — `deploy/ollama-gateway/compose.yaml` (`network_mode: host`).
* Авторизацію шлюзу не можна вимкнути цим стеком: `GATEWAY_ALLOW_ANONYMOUS` не задається, без токена Interpres-Atom не перекладає текст.
