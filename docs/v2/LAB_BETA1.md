# Лабораторне приймання 2.0 Beta 1

Перевіряється **повний шлях**, яким працює користувач:

```text
браузер → Interpres-Atom (:7862) → DocuTranslate → Ollama Gateway → Ollama
```

Пряме підключення DocuTranslate до Ollama (`tests/integration/test_docutranslate_live.py`) показує лише сумісність DocuTranslate і моделі. Воно обходить Interpres-Atom, спільну чергу й авторизацію, тому **не є прийманням**.

Лише синтетичні документи: тест створює їх сам. Токени не записуйте в Git, звіти чи знімки екрана.

## 1. Запуск стека

За `deploy/stack/README.md`, з усіма форматами і станом шлюзу на `127.0.0.1` цього хоста:

```bash
cd deploy/stack
export INTERPRES_DOCUTRANSLATE_FORMATS=docx,xlsx,pptx
docker compose build
docker compose -f compose.yaml -f compose.lab.yaml up -d
docker compose ps          # три сервіси healthy
```

Без Docker (окремі LXC/VM) потрібні ті самі три сервіси; шлюз — 0.2.0 або новіший.

## 2. Повний стек

На хості стека, у клоні репозиторію в окремому віртуальному середовищі. `httpx` потрібен лише тестам, тому в `requirements.txt` його немає:

```bash
python3 -m venv .venv-lab && . .venv-lab/bin/activate
pip install -r requirements.txt pytest httpx
```

```bash
export INTERPRES_IT_WEB_URL=http://127.0.0.1:7862
export INTERPRES_IT_GATEWAY_URL=http://127.0.0.1:11435
export INTERPRES_IT_GATEWAY_MONITOR_TOKEN="$(cat deploy/stack/secrets/gateway_monitor_token)"
python -m pytest -v -s tests/integration/test_full_stack.py
```

Очікувано: 9 passed, 1 skipped (три з них — список із 60 пунктів, [`LAB_DOCUTRANSLATE.md`](LAB_DOCUTRANSLATE.md)). Під час перевірки стеком не має користуватися ніхто інший, бо тест читає загальні лічильники шлюзу.

| Тест | Що доводить |
|---|---|
| `test_text` | текст перекладено, лічильник викликів шлюзу зріс |
| `test_document[docx/xlsx/pptx]` | документ перекладено через шлюз; структура, формули, числа, зображення й оформлення як в оригіналі. DOCX: кожне число написане точно як в оригіналі (`1 234`, `0.35`, `12.5`), одиниця може бути перекладена (`12.5 МПа`), але не змінена; без тексту XML дорівнює оригіналу |
| `test_everything_at_once_in_one_queue` | три документи і три тексти різних користувачів ідуть однією чергою, кожен отримує свій результат |
| `test_stop_frees_the_queue` | «Стоп» звільняє чергу і GPU |

## 3. Обходу шлюзу немає

Найсильніший доказ: без шлюзу не працює нічого.

```bash
(cd deploy/stack && docker compose stop ollama-gateway)
INTERPRES_IT_GATEWAY_DOWN=1 python -m pytest -v tests/integration/test_full_stack.py
(cd deploy/stack && docker compose -f compose.yaml -f compose.lab.yaml start ollama-gateway)
```

Очікувано: 1 passed, 9 skipped. Текст і всі документи отримують помилку, а Ollama не отримує жодного запиту (`journalctl -u ollama` або її журнал).

Неправильна основна адреса: задайте `INTERPRES_GATEWAY_URL=http://<ollama>:11434` і повторіть переклад тексту. Очікувано: «Шлюз мовної моделі не підтвердив свою справжність, текст не надіслано». Поверніть правильну адресу.

## 4. Що перевірити очима

1. Відкрити перекладені XLSX і PPTX у Microsoft Excel і PowerPoint: без повідомлення про відновлення файла, формули перераховуються (Ctrl+Alt+F9), результати ті самі.
2. Прочитати попередження біля результату: про тексти, залишені через формули, числа й одиниці.
3. Якість перекладу на своїх синтетичних прикладах.

## 5. Пам'ять

На копії середовища, не на робочому сервері (стек піднімається сам, з фейковою моделлю):

```bash
python3 tools/ram_load_check.py --rounds 3      # потрібен httpx, див. розділ 2
```

Під час розділу 2 стежте за `docker stats` (ліміт `interpres-atom` — 2 ГБ) і `input_memory` / `parse_memory` в `/admin/status`: після завершення обидва мають повернутися до 0.

## 6. Після перевірки

```bash
cd deploy/stack && docker compose up -d       # без compose.lab.yaml: порт шлюзу знову закрито
```

У звіт: SHA, версії DocuTranslate і моделі, підсумкові рядки тестів, максимальний RSS, знайдені відхилення. XLSX і PPTX вмикаються для користувачів лише після погодження власника.
