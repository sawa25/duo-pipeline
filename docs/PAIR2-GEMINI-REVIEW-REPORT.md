# Экспертное ревью: режимы `gemini` / `pair2`, расширение обёртки CLI (GLM-мост) и дашборд моделей

> **Предмет проверки:** незакоммиченные изменения в репозитории (`duo_pipeline.py`, `agy_transport.py`,
> `config.json`, `audit_cmd.py`, `reset_cmd.py`, `personas/gemini.md`, `personas/pair2.md`,
> `dashboard_agy_models.py`, `dashboard_quota_agy.py`, `dashboard_data.py`, `dashboard_cmd.py`,
> `dashboard_ui/*`, тесты) + машинный слой (обёртка CLI в `~/.local/bin/` и локальный мост
> `glm_bridge.py` в `~/.local/share/`), сверка с журналом реального прогона `glm-bridge.log` и прогон
> юнит-тестов (13.12.2026).
>
> **Общий вердикт.** Основная архитектура в репозитории сделана **аккуратно и чисто**: `AGY_MODES`,
> наследование `*.agy` от `expert.agy`, адаптация промптов под Gemini 4 (`personas/gemini.md`,
> `personas/pair2.md`, `_build_gemini_prompt` с `## Closing`), закрытие предыдущих блокеров из
> `EXPERT-HARNESS-REVIEW-REPORT.md` и нулевая утечка приватных данных в репозиторий — всё на высоком
> уровне. Главный источник рисков и «костылей» сосредоточен в **унаследованном коде трансляции
> `glm_bridge.py`** (3 блокера) и нескольких тонких стыках **дашборд ↔ конфиг ↔ `agy_transport`**
> (9 существенных находок).

---

## 1. Сводка находок

| # | Класс | Координаты | Суть |
|---|---|---|---|
| **B1** | **БЛОКЕР** | `glm_bridge.py:1128-1131` | Подстрока `"title generator"` ищется по **всему сырому телу запроса** (включая `task.md`, код и диффы) → любой запрос с этими словами подменяется 3-словным фейковым заголовком |
| **B2** | **БЛОКЕР** | `glm_bridge.py:660-758, 789-815, 1311-1341` | Костыль legacy-прокси: дублирует все 15 схем инструментов в `system` (+~3.4 тыс. токенов на старт) **и** безусловно парсит `<invoke>`/`<tool_call>`/`<bash>`/`Action:` из обычного текста, превращая примеры в документации/планах в **реальное выполнение команд** |
| **B3** | **БЛОКЕР** | `glm_bridge.py:1343-1350, 840-844` | При обрыве/битом JSON аргументов `tool_calls` (например, `finish_reason=length`) мост молча подставляет `args = {}` + дефолты и отправляет `agy` «валидный» `functionCall` с пустыми аргументами |
| **S1** | **СУЩЕСТВЕННОЕ** | `config.json:55-83`, `duo_pipeline.py:201-248` | Таблицы `prices` не объединяются между режимами: смена модели на дашборде (напр. GLM в `expert` или Carbon/Opus в `pair2`) даёт `$0` и `cost_known: false`; для `gemini4hydrogen` и `claudesonnet55` строк нет вообще |
| **S2** | **СУЩЕСТВЕННОЕ** | `dashboard_data.py:888` | `save_models()` вызывает `self.agy_families()` безусловно — при истёкшем кэше сохранение даже моделей `duo`/`pair` зависает до 90 с в ожидании `agy models` |
| **S3** | **СУЩЕСТВЕННОЕ** | `dashboard_data.py:585-600, 257-262`, `app.js:514, 532` | Ложная блокировка исполнителя: `used_keys` всегда блокирует `executor.effort` (даже для закреплённого slug со встроенным уровнем или GLM без уровней), а UI сливает `model`/`effort` в один `locked` (противоречит подсказке в `index.html:66-67` и API) |
| **S4** | **СУЩЕСТВЕННОЕ** | `agy_transport.py:441-449`, `dashboard_data.py:386-393` | Подстрока `norm("glm-5.3") in norm("glm-5.3-flash") == True`: `verify_model: strict` пропустит подмену `glm-5.3` → `glm-5.3-flash`, а дашборд не покажет `differs` при запуске `--executor-model glm-5.3-flash` |
| **S5** | **СУЩЕСТВЕННОЕ** | `agy_transport.py:61-64, 497-513, 950-961`, `duo_pipeline.py:2013` | На 429 у GLM вызывается бессмысленный `agy usage --json`; `QUOTA_RE` требует `[1308]` со скобками (не ловит сырой JSON `"code":"1308"` без фразы `usage limit reached`); фатальные ошибки моста (`ключ z.ai не найден`, `401`) не попадают в `ENV_ERROR_RE` |
| **S6** | **СУЩЕСТВЕННОЕ** | `glm_bridge.py:184-205, 224-270` | В `--rewrite-args` ошибка парсинга `--settings` молча стирает все `permissions.deny`; два `--settings` теряют первый; `_health()` принимает любой HTTP 200 JSON без проверки сигнатуры моста |
| **S7** | **СУЩЕСТВЕННОЕ** | `glm_bridge.py:81, 102, 326-376, 517, 1112` | Пробелы транслятора: отбрасывание `text_parts` рядом с `functionResponse`, игнор `id` в `functionCall`/`functionResponse`, нет фильтра `thought: True` в истории, `COMMON_DEFAULTS["Cwd"]` берёт `$HOME` демона, не поддерживается `Transfer-Encoding: chunked` |
| **S8** | **СУЩЕСТВЕННОЕ** | `app.js:519, 552`, `dashboard_data.py:343`, `dashboard_quota_agy.py:48` | Баги UI/дашборда: правка одного `effort` пишет «по умолчанию»; slug вместо имени семейства в user-конфиге даёт пустой `<select>` или 400 в `_check_agy_pairs`; таймаут `agy models` пишет `` `<cmd> usage` не ответил `` |
| **S9** | **СУЩЕСТВЕННОЕ** | обёртка CLI, строки 16–36 | Fail-closed проверка прокси (до 3× `curl api.ipify.org`) запускается даже на GLM-вызовах (где трафик идёт напрямую): либо документировать как осознанную защиту от фоновых запросов `agy`, либо ослабить/кэшировать |
| **E1** | **ЭРРАТА** | `agy_transport.py:1,15,323`, `audit_cmd.py:14`, `dashboard_data.py:383,794`, `agy_transport.py:479` | Комментарии/docstring перечисляют только `expert`/`gemini` без `pair2`; `quota_lines()` не учитывает `--executor-model`; не указано место бэкапа оригинальной обёртки |

---

## 2. Детальный разбор находок

### B1. [БЛОКЕР] Ложный перехват `"title generator"` по всему JSON-телу запроса

**Координаты:** `glm_bridge.py:1127-1131`.

```python
text_low = body.decode(errors="replace").lower()
if "title generator" in text_low or "flash-lite" in path:
    self._title(gemini_req, is_stream)
    return
```

**Сценарий отказа:**
1. Вход: любая задача, файл кода, дифф или сообщение в истории беседы, содержащие фразу `"title generator"` (например, доработка самого `glm_bridge.py`, генератор заголовков/SEO/CMS, документация или тест).
2. Что делает код: `body` — это весь JSON запроса (включая `contents`, результаты `read_file` и `run_command`). Условие срабатывает, `self._title()` возвращает 3 первых слова текста с `finishReason: "STOP"` и 0 токенов, вообще не обращаясь к GLM.
3. Что ломается: ход исполнителя (и все последующие ходы в этой conversation, пока текст остаётся в истории!) молча превращаются в мусорный 3-словный ответ без вызовов инструментов.

**Как исправить:**
- Запрос заголовка от `agy` никогда не содержит `tools` (и обычно имеет 1 сообщение без `functionResponse`).
- Проверять: `if not gemini_req.get("tools") and ("flash-lite" in path or _is_title_system_prompt(gemini_req)):` — где `_is_title_system_prompt` ищет `"conversation title generator"` только в `systemInstruction` (или в единственном коротком user-сообщении без инструментов).

---

### B2. [БЛОКЕР] Legacy-костыль: дублирование схем в `system` + выполнение XML/ReAct из текста ответа

**Координаты:** `glm_bridge.py:660-758, 788-815, 852-863, 1311-1341`.

**Две взаимосвязанные проблемы, перекочевавшие из демонстрационного прокси:**
1. **Опасное выполнение текста как команд (`parse_text_invocations`):**
   Даже когда GLM 5.3 / 5.4 работает с **нативными** OpenAI `tools` (и успешно вызывает их нативно — подтверждено логом `glm-bridge.log`), мост на каждом ответе прогоняет текстовый вывод через `parse_text_invocations()`, которая вырезает и превращает в **настоящие `functionCall`**:
   - `<invoke name="...">...</invoke>`
   - `<tool_call>...</tool_call>`
   - `<function=...>...</function>`
   - `<run_command>...</run_command>`, `<command>...</command>`, `<bash>...</bash>`, `<sh>...</sh>` (строка 735!)
   - `Action: <name>\nAction Input: ...` (строка 744!)

   **Сценарий отказа:** исполнитель GLM пишет план (`plan_v1.md`), отчёт или код, в котором цитирует пример `<bash>rm -rf /tmp/test</bash>` или `<tool_call>...</tool_call>` (или в ревью-режиме цитирует промпт/код самого моста). Мост вырезает этот фрагмент из ответа и отдаёт `agy` как `functionCall: run_command` — а у исполнителя включён `--dangerously-skip-permissions`!
2. **Лишний раздув промпта и путаница для модели (`build_openai_request:789-815`):**
   Мост сериализует `properties` всех 15 инструментов в `messages[0]["content"]` **поверх** нативного `openai_req["tools"]` и добавляет инструкцию *«or invoke using XML: `<invoke name=...>`»*.
   По реальному логу `glm-bridge.log`: после фикса `parametersJsonSchema` стартовый `promptTokenCount` (`msgs=2`) вырос с **7 947** до **14 768** токенов (+6 821 токен, из которых ~3 400 — чистый дубль JSON-схем в текстовом `system`-сообщении).

**Как исправить:**
- В штатном пути (когда `openai_req` содержит нативные `tools`) **не дописывать** `tools_text` с XML-инструкциями в `messages[0]` и **не вызывать** `parse_text_invocations` в `_stream`/`_sync`.
- Активировать `tools_text` + `parse_text_invocations` **только** если `_upstream` действительно перешёл в fallback `_drop_tools()` после HTTP 400.

---

### B3. [БЛОКЕР] Молчаливая подмена `args = {}` при обрыве или битом JSON в `tool_calls`

**Координаты:** `glm_bridge.py:1343-1350, 840-844`.

```python
try:
    args = json.loads(tc["arguments"]) if tc["arguments"] else {}
except json.JSONDecodeError:
    args = {}
calls.append({"functionCall": {"name": tc["name"], "args": coerce_tool_args(tc["name"], args, tool_schemas)}})
```

**Сценарий отказа:**
1. Вход: GLM генерирует большой вызов `write_file` или `edit_file`, упирается в потолок `max_tokens` (`finish_reason == "length"`) или выдаёт невалидный JSON (например, неэкранированная кавычка в строке).
2. Что делает код: `json.JSONDecodeError` проглатывается, `args` становится `{}`, `coerce_tool_args` досыпает `COMMON_DEFAULTS` (`Overwrite: False`, `WaitMsBeforeAsync: 5000`, `Cwd: $HOME`), и мост отправляет `agy` вызов `functionCall` с пустыми аргументами (причём с `finishReason: "MAX_TOKENS"` или `"STOP"`).
3. Что ломается: инструмент получает мусорный/пустой вызов вместо чёткого сигнала об усечении или ошибке парсинга аргументов (а если `tool_name` — инструмент без обязательных параметров, он вообще выполнится с дефолтами!).

**Как исправить:**
- При `json.JSONDecodeError` (или при `finish == "length"` для незавершённого `tool_calls`): не добавлять сломанный `functionCall`; записать в лог моста `ERROR malformed tool_call arguments`, а в ответ вернуть текст/ошибку (либо SSE `error` 502 / `finishReason: "MAX_TOKENS"` без `calls`), чтобы агент или оркестратор увидел обрыв, а не пустой вызов.

---

### S1. [СУЩЕСТВЕННОЕ] Фрагментация таблиц `prices` при свободном выборе моделей на дашборде

**Координаты:** `config.json:55-83`, `duo_pipeline.py:201-248, 408-425`, `agy_transport.py:870`.

**Сценарий отказа:**
1. Вход: пользователь открывает новую таблицу на вкладке «Модели персонажей» дашборда и выбирает `GLM 5.4` исполнителем в `expert`, либо `Gemini 4 Carbon` / `Claude Opus 5.5` проверяющим в `pair2`, либо `Gemini 4 Hydrogen` / `Claude Sonnet 5.5` в любом режиме.
2. Что делает код: `AgyClient._finish` ищет цену только в `self.exp["prices"]` текущего режима (`expert.prices` не знает GLM, `gemini.prices` не знает Claude и GLM, `pair2.prices` не знает Carbon и Opus, а Hydrogen и Sonnet 5.5 отсутствуют везде).
3. Что ломается: вызовы пишутся в `_usage.jsonl` с `cost_usd: 0`, `cost_known: false` и предупреждением в лог; статистика стоимости и `budget_usd` перестают отражать реальный порядок расхода.

**Как исправить:**
- В `DEFAULTS["expert"]["prices"]` держать единый полный справочник известных моделей `agy` (Neon, Carbon, Hydrogen, Opus 5.5, Sonnet 5.5, GLM 5.3 Flash, GLM 5.3, GLM 5.4 — с `glm53flash` строго до `glm53`), а в `expert_cfg(cfg, mode)` для `gemini`/`pair2` склеивать `[*(own_prices), *(expert_prices)]` (свои строки имеют приоритет, общие — fallback).

---

### S2. [СУЩЕСТВЕННОЕ] `save_models()` тормозит сохранение моделей `duo`/`pair` на `agy models`

**Координаты:** `dashboard_data.py:888-895`.

```python
families, why = self.agy_families()
todo: dict[str, str | None] = {}
for k, v in changes.items():
    if k in AGY_KEYS:
        bad = self._check_agy_value(k, v, families, why)
```

**Сценарий отказа:**
1. Вход: кэш `AgyModelsService` истёк (10 мин) или `agy`/прокси временно тормозит; пользователь на дашборде меняет модель для `duo`/`pair` (например, `models.feynman2`) и жмёт «Сохранить».
2. Что делает код: безусловно запускает `self.agy_families()` → `subprocess.run([..., "models"], timeout=90)`.
3. Что ломается: сохранение настроек `claude`-режимов блокируется до 90 с (пока таймаутится ненужный им `agy models`).

**Как исправить:** вызывать `self.agy_families()` лениво — только если `any(k in AGY_KEYS for k in changes)` (а ещё точнее — если среди `AGY_KEYS` есть непустая правка `model` или нужно проверить пару).

---

### S3. [СУЩЕСТВЕННОЕ] Ложная блокировка исполнителя и рассинхрон UI с бэкендом

**Координаты:** `dashboard_data.py:585-600, 257-262`, `dashboard_ui/app.js:514, 532`, `dashboard_ui/index.html:66-67`.

**Сценарий отказа:**
1. Вход: запущена серия `pair2` (или `expert` / `gemini`) с уже закреплённым `state.executor_model` (`glm-5.3` или `gemini-4-neon-high`).
2. Что делает код:
   - `used_keys` (`dashboard_data.py:598`) пропускает `<mode>.executor.model` (правильно: модель закреплена в `state`), но **всегда добавляет `<mode>.executor.effort`** в `hard` — даже для `gemini-4-neon-high` (где effort уже зашит в закреплённый slug и новый `effort` из конфига на эту серию не повлияет) и для `glm-5.3` (где effort вообще пуст).
   - `agy_rows` (`dashboard_data.py:257, 262`) объединяет `hard[mk]` и `hard[ek]` в один флаг `row.locked = bool(locked_by)`.
   - `app.js:514, 532` отключает **оба** `<select>` (`model` и `effort`) при `row.locked`.
3. Что ломается:
   - В UI нельзя сменить модель исполнителя для будущих серий во время идущей серии, хотя текст в `index.html:66-67` и бэкенд `save_models` разрешают менять `executor.model`!
   - Для закреплённых моделей со встроенным уровнем (`gemini-4-neon-high`) и для GLM блокировка `executor.effort` вообще ложная.

**Как исправить:**
- В `used_keys` блокировать `<mode>.executor.effort` только если `st.get("executor_model")` пуст **либо** у закреплённого slug нет встроенного уровня и это не GLM без уровней.
- В `agy_rows` передавать раздельные `model_locked` / `effort_locked` (и применять их к соответствующим `<select>` в `app.js`).

---

### S4. [СУЩЕСТВЕННОЕ] Подстрочное сравнение путает `glm-5.3` и `glm-5.3-flash`

**Координаты:** `agy_transport.py:441-449`, `dashboard_data.py:386-393`.

```python
# agy_transport.py:442-443
a, b = norm(seen), norm(want)
if not a or not b or a == b or a in b or b in a:
    return True
```

**Сценарий отказа:**
1. Вход: запрошена модель `glm-5.3` (`norm == "glm53"`), а фактически отработала (или передана через `--executor-model`) `glm-5.3-flash` (`norm == "glm53flash"`).
2. Что делает код: `"glm53" in "glm53flash"` даёт `True`!
3. Что ломается:
   - `verify_model: strict` (и `warn`) в `agy_transport.py` **не замечает подмену** более мощной `glm-5.3` на дешёвую `glm-5.3-flash` (и наоборот!).
   - В дашборде `executor_info()` (`dashboard_data.py:393`: `c not in a`) показывает `differs: False`, скрывая от оператора, что серия `pair2` запущена на `glm-5.3-flash` вместо настроенной `GLM 5.3`.

**Как исправить:**
- В `_same_model` сравнивать не `a in b`, а равенство нормализованного slug/display либо совпадение множества токенов `tokens(seen) == tokens(want)` (с учётом таблицы `self._models`).
- В `dashboard_data.py:386-393` сравнивать базовые токены без effort-суффикса (`tokens(alias) - EFFORT_TOKENS == tokens(configured) - EFFORT_TOKENS`) — тогда `{"glm", "5", "3"} != {"glm", "5", "3", "flash"}`!

---

### S5. [СУЩЕСТВЕННОЕ] Шероховатости квоты и ошибок моста GLM

**Координаты:** `agy_transport.py:61-64, 497-513, 950-961`, `duo_pipeline.py:2013`.

1. **Лишний вызов `agy usage --json` при 429 от z.ai:**
   На `slug="glm-5.3"` при `429` срабатывает `QUOTA_HINT_RE`, и `_quota_text` запускает внешний процесс `<wrapper> usage --json` (с curl-префлайтом прокси!), хотя у GLM заведомо нет группы в `agy usage`. Если `slug.startswith("glm-")`, `agy usage` вызывать незачем (квота z.ai приходит прямо в тексте ошибки).
2. **Узкий regex `QUOTA_RE` для сырого JSON z.ai (`duo_pipeline.py:2013`):**
   `QUOTA_RE = re.compile(r"\[1308\]|usage limit reached", re.IGNORECASE)`. В `claude` CLI код приходил в квадратных скобках `[1308]`, а в сыром JSON z.ai через `glm_bridge.py` приходит `"code":"1308"`. Пока фраза `Usage limit reached` присутствует — сработает, но при смене формулировки или локали — пропустит. Стоит расширить до `\[1308\]|"code"\s*:\s*"?1308"?|usage limit reached`.
3. **Фатальные ошибки моста не в `ENV_ERROR_RE` (`agy_transport.py:61-64`):**
   Если в `~/.env` пропал `ZAI_API_KEY` (`ключ z.ai не найден`), сбился `bridge.token` (`401: нужен локальный токен моста`) или задан запрещённый `ZAI_BASE_URL` (`upstream-хост ... не из разрешённых`), `agy_transport._finish` вернёт `"API Error: …"` → серия потратит `executor_api_retries` и `max_resumes` надзора вместо немедленного `EnvironmentProblem`.

---

### S6. [СУЩЕСТВЕННОЕ] Хрупкость `--rewrite-args`, `settings_for_agy` и `_health` в `glm_bridge.py`

**Координаты:** `glm_bridge.py:184-205, 224-270`.

1. **Молчаливый сброс `permissions.deny` (`glm_bridge.py:235-236`):**
   ```python
   except (OSError, ValueError):
       base = {}
   ```
   Если переданный `--settings` (путь к файлу или JSON) не прочитался/не распарсился, мост молча подставляет пустой `{}` — **снимая все запреты `permissions.deny`** вместо отказа! Нужно возвращать ненулевой код выхода и сообщение в `stderr`.
2. **Потеря первого `--settings` (`glm_bridge.py:255-266`):** если в `argv` оказалось два `--settings`, `raw` перезаписывается последним, а первый пропадает без слияния.
3. **Проверка `/health` (`glm_bridge.py:166-177, 184`):** `_health(PORT)` считает мост живым при любом HTTP 200 JSON на `127.0.0.1:<PORT>`, не проверяя `res.get("status") == "ok"` и `isinstance(res.get("models"), list)`. Если порт занят посторонним сервисом, `--ensure` вернёт успех, а вызовы упадут с 404.

---

### S7. [СУЩЕСТВЕННОЕ] Пробелы транслятора Gemini ↔ OpenAI в `glm_bridge.py`

**Координаты:** `glm_bridge.py:81, 102-116, 326-376, 517, 1112`.

1. **Потеря `text_parts` рядом с `functionResponse` (`glm_bridge.py:363-376`):** если в одном `user`-сообщении `agy` пришли и `functionResponse`, и `text` (например, инъекция системного уведомления), ветка `elif func_responses:` молча отбрасывает `text_parts`.
2. **Игнорирование `id` в `functionCall`/`functionResponse` (`glm_bridge.py:345-372`):** мост всегда генерирует синтетические `call_N_<name>` через FIFO-очередь по имени инструмента. Если `agy` передаёт `fc_data.get("id")` / `fr_data.get("id")`, при параллельных вызовах одного инструмента (`read_file` × 3) FIFO может перепутать соответствие ответов.
3. **Фильтрация `thought: True` в истории (`glm_bridge.py:339`):** `[p for p in parts if isinstance(p, dict) and "text" in p]` стоит дополнить `and not p.get("thought")`: сейчас `agy` не присылает `thought`-части обратно (проверено по дельте токенов в `glm-bridge.log`), но при изменении поведения CLI или `--conversation` рассуждения иначе склеятся в `assistant.content`.
4. **`COMMON_DEFAULTS["Cwd"]` (`glm_bridge.py:517`):** демон запущен с `cwd=str(HOME)` (`glm_bridge.py:200`), поэтому подстановка `os.getcwd()` даст `$HOME`, а не каталог проекта/worktree. Лучше вообще убрать `Cwd` из `COMMON_DEFAULTS`.
5. **Отсутствие поддержки `Transfer-Encoding: chunked` (`glm_bridge.py:1112`):** если клиент пришлёт запрос без `Content-Length` (chunked), `n == 0` и тело окажется пустым `b""`.
6. **Мелочи:** глобал `_active_model = ""` (строка 81) нигде не обновляется (мёртвый код); `_zai_cache` (строка 102) обновляется без `Lock` в многопоточном `ThreadingHTTPServer`.

---

### S8. [СУЩЕСТВЕННОЕ] Мелкие дефекты UI и сервисов дашборда

**Координаты:** `dashboard_ui/app.js:519, 552`, `dashboard_data.py:343-348`, `dashboard_quota_agy.py:48`.

1. **Ложная подпись «по умолчанию» (`app.js:552`):** `row.model_value ? "пользователь" : "по умолчанию"` — если пользователь сменил только `effort` (оставив модель по умолчанию), ячейка всё равно показывает «по умолчанию». Нужно: `(row.model_value !== null || row.effort_value !== null) ? "пользователь" : "по умолчанию"`.
2. **Пустой `<select>` при slug в user-конфиге (`app.js:519`):** если в `~/.config/duo-pipeline/config.json` вручную прописано `"model": "glm-5.3"` (а не `"GLM 5.3"`), `agyFamily(cur)` находит семейство, поэтому fallback-опция не добавляется, а `sel.value = cur` не совпадает с `<option value="GLM 5.3">` → выпадающий список отображается пустым. Нужно: `const mf = cur ? agyFamily(cur) : null; sel.value = cur == null ? DEFAULT_OPT : (mf ? mf.name : cur);`.
3. **400 при slug со встроенным уровнем в user-конфиге (`dashboard_data.py:343-345`):** если в конфиге вручную задан точный slug `"gemini-4-carbon-high"`, `find_family(families, "gemini-4-carbon-high")` возвращает `None` (ищет только по имени семейства `"Gemini 4 Carbon"`), и `_check_agy_pairs` отвергает правку `effort` с 400. Нужно также искать по значениям `fam["slugs"].values()`.
4. **Неверное имя подкоманды в ошибке таймаута (`dashboard_quota_agy.py:48`):** `run_subprocess` переиспользуется в `dashboard_agy_models.py`, но при `TimeoutExpired` всегда печатает `` `{argv[0]} usage` не ответил `` — даже когда вызывалась команда `models`! Нужно печатать `` `{' '.join(argv[:2])}` ``.

---

### S9. [СУЩЕСТВЕННОЕ] Связанность GLM-вызовов с preflight-проверкой прокси в обёртке CLI

**Координаты:** `~/.local/bin/<wrapper>`, строки 16–36 vs 51–79.

Сейчас проверка активности TUN-сервиса и 1–3 синхронных `curl` к `api.ipify.org` (таймаут до 18 с + `sleep`) выполняются **на каждый вызов обёртки**, включая `--model glm-*` (где LLM-трафик идёт напрямую к z.ai, а не через прокси).
- Если это **осознанный fail-closed** (потому что сам бинарник `agy` даже при `modelProvider: "gemini"` может делать фоновые запросы к инфраструктуре Google), это разумно — но стоит явно зафиксировать комментарием в обёртке и учесть, что временная недоступность `api.ipify.org` уронит и `pair2`-исполнителя.
- Если же `api.ipify.org` проверяется только для маршрута, имеет смысл кэшировать успешную проверку IP на 60–120 с (или держать её только при старте сервиса), чтобы не платить внешним HTTP-запросом на каждый шаг серии и каждый вызов `agy models`/`agy usage`.

---

### E1. [ЭРРАТА] Мелкие неточности в комментариях и предполёте

1. `agy_transport.py:1, 15-16, 323`, `audit_cmd.py:14`, `dashboard_data.py:383, 794`: комментарии/docstrings перечисляют `expert` и `gemini`, забыв дописать `pair2` (в логике `AGY_MODES` всё корректно).
2. `agy_transport.py:473-495`: `quota_lines()` вызывает `self.resolve(side)` без `executor_want` — при разовом запуске с `--executor-model` в предполёте печатается квота модели из конфига, а не из флага.
3. В отчёте исполнителя упомянуто *«оригинал сохранён в бэкап»*, но рядом с обёрткой в `~/.local/bin/` файла бэкапа нет — стоит уточнить, где он лежит, чтобы не потерять при откате.

---

## 3. Что сделано особенно хорошо (подтверждено кодом и логом)

- **Чистота репозитория:** полный скан отслеживаемых и неотслеживаемых файлов не выявил ни одного приватного IP, e-mail, домашнего пути или имени машинной обёртки.
- **Учёт токенов и кэша в мосте (`glm_bridge.py:988-1006`):** проверено по реальному `glm-bridge.log`: `promptTokenCount: 61794`, `cachedContentTokenCount: 61440` (**99.4% кэш-хит на z.ai**), `thoughtsTokenCount` и `candidatesTokenCount` складываются точно (`58492 + 321 + 1844 = 60657 = totalTokenCount`), `MAX_TOKENS_CAP = 32768` работает корректно, автозавершение по простою (`1809s > 1800s`) подтверждено.
- **Фикс `parametersJsonSchema` (`glm_bridge.py:438-447`):** решён аккуратно, с поддержкой обоих форматов (`parametersJsonSchema` и `parameters`) и рекурсивным `_convert_schema`.
- **Промпты проверяющих (`personas/gemini.md`, `personas/pair2.md`) и `_build_gemini_prompt`:** продуманная адаптация под Gemini 4 Carbon / Neon (статичный префикс для кэша, положительная рамка, `## Closing` в `<final_constraints>` в самом конце, проверка честности отчёта и заглушек GLM).
- **Предыдущие замечания из `EXPERT-HARNESS-REVIEW-REPORT.md`:** все ключевые блокеры (кумулятивный `result.usage`, `state: "ERROR"`, `denied_actions`, замена `--mode plan` на `--settings` + `reviewer_access: "files"`, `--disable-slash-commands`, `output_limit` retry через `sibling_slug`, `start_new_session` + `os.killpg`, `agy usage --json`, `audit_cmd.py` по `transcript_full.jsonl`) реализованы добротно и покрыты тестами.

---

## 4. Рекомендуемый порядок исправлений

1. **Сначала (до коммита / боевых серий `pair2`):** закрыть **B1** (сузить перехват `"title generator"`), **B2** (убрать дубль схем в `system` и `parse_text_invocations` при нативных `tools`) и **B3** (не отдавать пустой `functionCall` при битом JSON / `length`) в `glm_bridge.py` + прогнать короткую живую пробу `pair2` (включая задачу со словами `"title generator"` и кодовым блоком `<bash>...</bash>` в ответе).
2. **В той же итерации (по репо):** закрыть **S1** (общий справочник `prices`), **S2** (ленивый `agy_families()` в `save_models`), **S4** (точное сравнение `glm-5.3` vs `glm-5.3-flash` в `_same_model` и `executor_info`), **S5** (не звать `agy usage` на GLM, расширить `QUOTA_RE` и `ENV_ERROR_RE`) и **S8** (мелкие фиксы UI/таймаута).
3. **Следом:** разделить блокировку `model` / `effort` на дашборде (**S3**), усилить `--rewrite-args`/`_health` и транслятор в `glm_bridge.py` (**S6**, **S7**).

---

## 5. Ответ исполнителя: что исправлено, с чем не согласен (13.12.2026)

| # | Решение | Как |
|---|---|---|
| B1 | исправлено | перехват заголовка только для запросов **без `tools`** (признак `flash-lite` в пути либо фраза в `systemInstruction`/первом сообщении); задача с «title generator» в тексте проходит к модели (проверено живой пробой) |
| B2 | исправлено | схемы инструментов текстом и разбор `<invoke>`/`<bash>`/`Action:` — только в запасном пути после HTTP 400; на нативном пути текст ответа не трогается (живая проба: `<bash>ls</bash>` в ответе остался текстом) |
| B3 | исправлено | оборванные по `length` или не-JSON аргументы → SSE-ошибка/HTTP 502 с причиной в журнале моста, пустой `functionCall` больше не уходит |
| S1 | исправлено | `expert.prices` — общий справочник (+GLM, `glm53flash` до `glm53`); у `gemini`/`pair2` свои строки перед ним (`expert_cfg`); для Hydrogen и Sonnet 5.5 строк **нет намеренно** — прайс не подтверждён, выдумывать цену хуже, чем честный $0 с предупреждением |
| S2 | исправлено | `agy models` запрашивается только если среди правок есть ключи agy |
| S3 | исправлено частично | блокировки раздельные (`model_locked`/`effort_locked`), UI гасит поля независимо; `executor.effort` свободен у закреплённого slug **со встроенным уровнем**. Не согласен снимать блокировку у slug без уровня (GLM, Claude): там уровень передаётся флагом на каждом вызове, и смена настройки действительно влияет на живую серию |
| S4 | исправлено | `same_model_name`: токены имени без уровней, в `_same_model` и в плашке расхождения; `glm-5.3` ≠ `glm-5.3-flash` |
| S5 | исправлено | GLM не вызывает `agy usage`; `QUOTA_RE` ловит `"code":"1308"`; ошибки настройки моста помечены `bridge configuration error` и входят в `ENV_ERROR_RE` |
| S6 | исправлено | нечитаемый `--settings` → отказ (rc=2, пустой stdout, обёртка прерывает запуск); несколько `--settings` сливаются; `/health` проверяется по подписи |
| S7 | исправлено | текст рядом с `functionResponse`, `id` вызова/ответа, фильтр `thought`, `Cwd` убран из умолчаний, chunked-тела, мёртвая переменная, замок кэша ключа |
| S8 | исправлено | подпись «пользователь» учитывает effort; slug в конфиге находит семейство (`find_family`, список в UI); сообщение таймаута называет реальную команду |
| S9 | не менял поведение | проверка маршрута остаётся на каждый вызов: сам `agy` и при GLM-запуске открывает соединения к Google (видно в журнале маршрутизации), кэшировать страховку нельзя; решение зафиксировано комментарием в обёртке |
| E1 | исправлено | `pair2` добавлен в docstring/комментарии, `quota_lines` следует закреплённому исполнителю/флагу; место резервной копии исходной обёртки названо в чате (в публичный репозиторий пути машины не попадают) |

Каждая правка репозитория закрыта тестом; ключевые проверены мутацией (возврат прежнего кода роняет тест).
