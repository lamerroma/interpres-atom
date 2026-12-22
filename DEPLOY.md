# Розгортання Interpres Atom (systemd, без Docker)

Перевірено на Debian 13 у контейнері Proxmox LXC. Ollama працює на окремому сервері з GPU.

## 1. Встановлення

```bash
apt install -y git python3 python3-venv
useradd --system --home-dir /opt/interpres-atom --shell /usr/sbin/nologin interpres
git clone https://github.com/lamerroma/interpres-atom.git /opt/interpres-atom
cd /opt/interpres-atom
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
chown -R interpres:interpres /opt/interpres-atom
```

## 2. Пароль адмін-панелі

Стандартного пароля немає: доки його не задано, `/admin` повертає 503.

```bash
cd /opt/interpres-atom
runuser -u interpres -- .venv/bin/python translate_server.py --set-admin-password
```

Пароль зберігається як scrypt-хеш у `translator_config.json` (права 600). Альтернатива — `INTERPRES_ADMIN_PASSWORD` у сервісі (має пріоритет). Після 10 невдалих спроб за 5 хв IP блокується на 5 хв. У мінімальному LXC немає `sudo`, тому використовуйте `runuser`.

## 3. Сервіс

```bash
cp deploy/interpres-atom.service /etc/systemd/system/
# за потреби змініть порт: Environment=INTERPRES_PORT=7860
systemctl daemon-reload
systemctl enable --now interpres-atom
systemctl status interpres-atom
```

Далі відкрийте `http://<сервер>:7860/admin` → «Налаштування» і вкажіть адресу Ollama (`http://<ollama-сервер>:11434/v1`) та модель.

Перевірка: `curl http://<сервер>:7860/health` (жива) і `curl "http://<сервер>:7860/health?deep=1"` (плюс доступність Ollama; 503, якщо Ollama недоступна).

## 4. Оновлення

```bash
cd /opt/interpres-atom
runuser -u interpres -- git pull
.venv/bin/pip install -r requirements.txt   # якщо змінились залежності
systemctl restart interpres-atom
```

`translator_config.json` не відстежується git (шаблон — `translator_config.example.json`). Якщо `git pull` скаржиться на локальні зміни в `translator_config.json` під час переходу на цю версію: `cp translator_config.json /root/config.bak && git checkout -- translator_config.json && git pull && cp /root/config.bak translator_config.json`.

## Змінні середовища

| Змінна | Типово | Призначення |
|---|---|---|
| `INTERPRES_HOST` / `INTERPRES_PORT` | `0.0.0.0` / `7860` | Адреса і порт вебсервера |
| `INTERPRES_ADMIN_PASSWORD` | — | Пароль адмін-панелі (замість хешу в конфігу) |
| `INTERPRES_CONFIG_FILE` | `translator_config.json` | Шлях до конфігу |
| `INTERPRES_STATS_DB` | `stats.db` | База технічної статистики (без вмісту й імен файлів). Можна винести в окремий каталог із правом запису (каталог створюється, SQLite пише журнал поруч), тоді каталог коду лишається read-only |
| `INTERPRES_GATEWAY_URL` | — | Усі виклики моделі (текст, DocuTranslate і старі рушії документів) — через Ollama Gateway (`docs/v2/adapters/TEXT.md`, розділ 8). `INTERPRES_LLM_SLOTS` і `base_url` тоді не діють: черга одна, у шлюзі |
| `INTERPRES_GATEWAY_TOKEN` / `INTERPRES_GATEWAY_TOKEN_FILE` | — | Токен модуля для шлюзу (краще файл, `chmod 600`); не зберігати в конфігу чи Git |
| `INTERPRES_GATEWAY_QUEUE_TIMEOUT` | `900` | Скільки секунд виклик може чекати в черзі шлюзу |
| `INTERPRES_DOC_ENGINE` | `legacy` | `docutranslate` — DOCX через DocuTranslate і шлюз (`docs/v2/adapters/DOCUTRANSLATE.md`) |
| `INTERPRES_DOCUTRANSLATE_URL` | `http://127.0.0.1:8010` | Внутрішня адреса DocuTranslate (недоступна користувачам) |
| `INTERPRES_DOCUTRANSLATE_LLM_URL` | шлюз + `/v1` | Адреса шлюзу так, як її бачить DocuTranslate (окремий LXC/VM). Має закінчуватися на `/v1`; перед кожним документом перевіряється, що це той самий шлюз, інакше документ відхиляється |
| `INTERPRES_DOCUTRANSLATE_FORMATS` | `docx` | Формати для DocuTranslate |
| `INTERPRES_GATEWAY_DOC_TOKEN` / `_FILE` | токен тексту | Токен шлюзу для документів (клієнт лише `file`) |
| `INTERPRES_RESULT_TTL` | `900` | Скільки секунд результат перекладу живе в RAM |
| `INTERPRES_INPUT_MAX_MB` | `256` | Загальна квота RAM на всі файли, що приймаються або перекладаються; місце резервується до читання тіла запиту, понад квоту — 503 «спробуйте за кілька хвилин». `max_upload_mb` не може її перевищити |
| `INTERPRES_PARSE_MAX_MB` | `768` | Окрема квота RAM на розпаковані DOCX/XLSX/PPTX. Потреба оцінюється до відкриття файла рушієм (файл на 10 КБ може зайняти сотні МБ); тимчасово бракує — 503, документ не вміститься ніколи — 413 |
| `INTERPRES_UPLOAD_TIMEOUT` | `300` | За скільки секунд файл має надійти повністю (408), щоб завислі завантаження не тримали квоту |
| `INTERPRES_RESULT_MAX_MB` | `1024` | Загальний обсяг RAM для готових результатів (файл + перегляд); понад ліміт новий результат відхиляється |
| `INTERPRES_RESULT_MAX_MB_PER_USER` | `200` | Обсяг результатів на один браузер; найстаріші його результати видаляються першими |
| `INTERPRES_RESULT_MAX_PER_USER` | `10` | Кількість результатів на один браузер |
| `INTERPRES_LLM_SLOTS` | `1` | Одночасних запитів до моделі (GPU) |
| `INTERPRES_MAX_JOBS_PER_USER` | `3` | Активних перекладів на один браузер |
| `INTERPRES_MAX_JOBS` | `50` | Активних перекладів на весь сервер |
| `INTERPRES_GLOSSARY` | `1` | `0` вимикає глосарій |
| `INTERPRES_ANNOUNCEMENT_FILE` | `announcement.json` | Файл оголошення для користувачів |

## Керування

| Дія | Команда |
|---|---|
| Перезапуск | `systemctl restart interpres-atom` |
| Журнал | `journalctl -u interpres-atom -f` |
| Тести на сервері | `cd /opt/interpres-atom && .venv/bin/python -m pytest tests` |

## Конфіденційність

Документи обробляються в RAM і на диск не записуються; результат видаляється після завантаження/закриття сторінки або через `INTERPRES_RESULT_TTL`. На диску зберігаються лише конфіг, технічна статистика (без імен файлів, вмісту й тексту помилок, лише код помилки), оголошення і власний глосарій.

- **Завантаження.** Розмір запиту перевіряється до розбору multipart: за `Content-Length` одразу, для потокових запитів під час читання (`max_upload_mb` для файлів, 5 MB для глосарію). Завантажений файл тримається в пам'яті й не потрапляє у тимчасовий файл на диску.
- **RAM.** Вхідні файли обмежено `INTERPRES_INPUT_MAX_MB` (256), результати — `INTERPRES_RESULT_MAX_MB` (1024). Розпаковані документи Office мають окрему квоту `INTERPRES_PARSE_MAX_MB` (768), бо розмір файла нічого не каже про пам'ять на його розбір. Понад це — короткий пік під час передавання файла в DocuTranslate: до ~5,3 розміру файла (виміряно `tracemalloc` на файлах 30 МБ), одночасно лише для одного документа. Отже, орієнтир: три квоти + 6 × `max_upload_mb` + ~150 МБ процесу. Виміряти на своєму сервері: `python3 tools/ram_load_check.py`. Старі рушії PDF і TXT квотою розбору не охоплені й потребують додаткової пам'яті на розбір. `MemoryMax`/`mem_limit` ставте не менше цього значення.
- **Swap.** Вимкніть swap для контейнера (у Proxmox: Swap = 0 у ресурсах LXC) і перевірте: `swapon --show` має нічого не виводити, у `free -m` рядок Swap = 0. Юніт містить `MemorySwapMax=0` (діє на cgroup v2).
- **Журнали.** У журнал пишеться лише код помилки, тип винятку та місце в коді, без тексту винятку і без вмісту документа.
- Не робіть знімків/резервних копій контейнера з вмістом `/tmp` і не вмикайте core dumps.
