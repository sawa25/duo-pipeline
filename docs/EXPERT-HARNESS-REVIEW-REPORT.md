# Экспертное ревью интеграции харнеса Antigravity CLI (`agy`, режим `expert`)

> **Основание:** аудит кода (`agy_transport.py`, `duo_pipeline.py`, `config.json`, `personas/expert.md`,
> `dashboard_data.py`, `audit_cmd.py`, `tests/unit/test_duo_expert.py`, доки) по запросу
> `docs/EXPERT-HARNESS-REVIEW-BRIEF.md`, сверенный с официальной документацией Antigravity CLI и
> **живыми пробами против реального `agy 1.5.30`** в изолированных `/tmp`-песочницах (12.12.2026).
>
> **Главный вывод.** Архитектурный выбор (тонкий транспортный адаптер `AgyClient` с контрактом `ClaudeGlm`,
> без ломки state-машины оркестратора) — сильный и правильный. Однако живые пробы вскрыли **5 БЛОКЕРОВ**,
> которые не проявились в коротком зелёном зонде (1 итерация без REVISE и без сбоев), но гарантированно
> сработают на реальных многоитерационных сериях. Кроме того, в `agy 1.5.30` есть нативные механизмы
> (`--settings`, `agy usage --json`, `--disable-slash-commands`, `transcript.jsonl`), позволяющие **убрать
> главные костыли** (`--dangerously-skip-permissions --mode plan`) и закрыть ограничения О2, О4 и О5.

---

## 1. Сводка находок

| # | Класс | Координаты | Суть |
|---|---|---|---|
| **F1** | **БЛОКЕР** | `agy_transport.py:518-524, 549` | `result.usage` и `result.duration_seconds` при `--conversation` **накопительные за всю сессию**, а не на вызов → квадратичный пересчёт токенов/стоимости (опровергает §3.1 брифа) |
| **F2** | **БЛОКЕР** | `agy_transport.py:485-509` | Упавшие/отклонённые инструменты в реальном `agy` приходят со `state: "ERROR"`, а не `"DONE"` → `tool_errors` всегда пуст, предупреждение не печатается, `tail_from` не сдвигается |
| **F3** | **БЛОКЕР** | `agy_transport.py:584-587` | Игнорируется `result.denied_actions`: отказ headless-разрешения (`status=SUCCESS`, `response=""`) превращается в 3 дорогих `stub`-ретрая или утечку преамбулы из `tail[-1]` |
| **F4** | **БЛОКЕР** | `config.json:43`, `duo_pipeline.py:182` | `--dangerously-skip-permissions --mode plan` — не права read-only, а `always-proceed` + инъекция системного промпта `/plan` (пишет `implementation_plan.md` в brain, подделывает `tool_uses ≥ 1`, конфликтует с `personas/expert.md`). Заменяется на `--settings` с жёстким `permissions.deny` |
| **F5** | **БЛОКЕР** | `duo_pipeline.py:2831-2839`, `agy_transport.py:269-282` | Повтор после `output_limit` сломан вдвойне: `_limit_retry_extra` читает claude-конфиг вместо `expert.reviewer.effort`, а `_target()` игнорирует `effort`-override для slug-ов со встроенным уровнем |
| **F6** | **СУЩЕСТВЕННОЕ** | `agy_transport.py:339, 411, 446, 462` | `proc.kill()` без `start_new_session=True` / `os.killpg` убивает только скрипт-обёртку, оставляя `agy` сиротой править дерево после `idle_kill`; в `verify_model=strict` нет `proc.wait()` |
| **F7** | **СУЩЕСТВЕННОЕ** | `agy_transport.py:284-297` | Не передаётся `--disable-slash-commands`: промпт, начинающийся с `/`, выполнится как slash-команда (а в `--input-format stream-json` уронит процесс с `exit=2`) |
| **F8** | **СУЩЕСТВЕННОЕ** | `agy_transport.py:588-596` | Детерминированные ошибки окружения (`authentication required`, `invalid model selection`) возвращаются как `"API Error: …"` вместо `EnvironmentProblem` → сжигают ретраи и `max_resumes` надзора |
| **F9** | **СУЩЕСТВЕННОЕ** | `duo_pipeline.py:4834-4843` | `_preflight_env` зовёт `self.t.preflight()`, игнорируя флаг `--executor-model`: может отказать по старой модели из конфига или пропустить несуществующую модель из флага |
| **F10** | **СУЩЕСТВЕННОЕ** | `agy_transport.py:57-74` | Парсер `parse_models` уязвим к шуму обёртки с 2+ пробелами (`[route]   ok`) или из одного слова (`ready`) — нужна валидация формата slug |
| **F11** | **СУЩЕСТВЕННОЕ** | `duo_pipeline.py:2875, 3068, 3044-3046` | Утечки claude-текстов в `expert`: `REVIEWER_STUB_RETRY_SUFFIX` упоминает несуществующий в `agy` инструмент `ExitPlanMode`, а halt по `output_limit` советует `effort.opus` / `CLAUDE_CODE_MAX_OUTPUT_TOKENS` |
| **F12** | **СУЩЕСТВЕННОЕ** | `agy_transport.py:544`, `duo_pipeline.py:3540-3586` | В `_usage.jsonl` поле `effort` всегда `""` для slug-ов со встроенным уровнем; в `_build_expert_prompt` статичная секция `<method>` стоит после динамического `<context_pack>` (ухудшает префиксный кэш между REVISE-итерациями) |
| **F13** | **СУЩЕСТВЕННОЕ** | `agy_transport.py:159-161, 420-425`, `duo_pipeline.py:6152, 8730` | Мелкие пробелы контракта: несинхронизированный доступ к `_no_effort`/`_*_warned`, сброс `last_activity` до `json.loads`, `review_once` без `_preflight_env`, `selftest` без ветки `expert` |
| **F14** | **ЭРРАТА** | `agy_transport.py:16,21`, `config.json:55`, `skill/SKILL.md:43`, `test_duo_expert.py:135`, `duo_pipeline.py:3551` | Устаревшие комментарии («у Claude передаётся `--effort`», «формат не проверен в бою»), след имени обёртки в тесте, опечатка в промпте (`меняющая оценка`), неполные моки в `test_duo_expert.py` |

---

## 2. Детальный разбор находок

### F1. [БЛОКЕР] Накопительный `result.usage` и `result.duration_seconds` при `--conversation`

**Координаты:** `agy_transport.py:518-524, 549`; `docs/EXPERT-HARNESS-REVIEW-BRIEF.md:81` (§3.1).

**Что доказала живая проба (`agy 1.5.30`, три последовательных вызова одной conversation через `--conversation`):**

| Ход | `num_turns` | `step_update` (`DONE`) этого хода (`in / out / cache_read`) | `result.usage` (`in / out / cache_read`) | `result.duration_seconds` |
|---|---|---|---|---|
| 1 (`-p`) | 1 | `9156 / 2 / 0` | `9156 / 2 / 0` | `2.17 s` |
| 2 (`--conversation` + stdin) | 2 | `2264 / 2 / 7107` | `11420 / 4 / 7107` (**= ход 1 + ход 2**) | `8.12 s` |
| 3 (`--conversation` + `-p`) | 3 | `2335 / 2 / 7257` | `13755 / 6 / 14364` (**= ход 1 + 2 + 3**) | `33.07 s` (**от старта хода 1!**) |

**Сценарий отказа:**
1. Вход: реальная серия `expert` с 1–2 циклами REVISE (исполнитель вызывается 4–6 раз в одной `--conversation`).
2. Что делает код: `AgyClient._finish` берёт `res["usage"]` целиком на каждом вызове, умножает на `expert.prices`, пишет в `_usage.jsonl` и возвращает `cost` в `Executor._finalize`, который **прибавляет** его к `state.spent_usd`.
3. Что ломается:
   - Стоимость и токены исполнителя считаются **квадратично**: на $N$-м вызове в `spent_usd` и дашборде накоплено $N \cdot C_1 + (N-1) \cdot C_2 + \dots + C_N$ (при 5 вызовах пересчёт $\approx 3\times$–$4\times$). Даже в 2-ходовом зонде ($1.04) весь плановый ход исполнителя был посчитан **дважды**.
   - Как только оператор выставит числовой `expert.budget_usd`, длинная серия будет преждевременно убиваться по ложному `BudgetExhausted`.
   - Поле `duration_ms` в `_usage.jsonl` берётся из `result.duration_seconds`, которое включает **всю паузу между ходами** (например, 8 часов ожидания в `impl_pending` дадут `duration_ms = 28 800 000`).

**Как исправить:**
- В живой пробе подтверждено: при `--conversation` события `step_update` приходят **только для новых шагов текущего вызова** (`step_index: 5, 6, 7` на 3-м ходе), и сумма их `usage` (`run["steps_usage"]`) в точности равна дельте `result.usage(T) - result.usage(T-1)`.
- Предпочитать `steps_usage` (когда `run["steps_usage"]` непуст — особенно при `resume` или `num_turns > 1`), оставляя `result.usage` только как fallback для 1-го хода (`num_turns <= 1`), если шаги не прислали `usage`.
- Для `duration_ms` при `resume` / `num_turns > 1` использовать сумму `duration_seconds` шагов текущего вызова либо `wall_ms`.
- (Также подтверждено живой пробой: `input_tokens` в `agy` **не включает** `cache_read_tokens`, а `output_tokens` **уже включает** `thinking_tokens` — формула `cost_of` здесь верна, двойного счёта thinking нет.)

---

### F2. [БЛОКЕР] Ошибки и отказы инструментов приходят со `state == "ERROR"`, а не `"DONE"`

**Координаты:** `agy_transport.py:485-509`; `tests/unit/test_duo_expert.py:305-319`.

**Что доказала живая проба (`agy 1.5.30`):**
При любом отказе разрешения или ошибке инструмента `agy` шлёт два события:
```json
{"event":"step_update","step_update":{"step_index":2,"state":"ACTIVE","step_type":"tool","tool_name":"write_file",...}}
{"event":"step_update","step_update":{"step_index":2,"state":"ERROR","step_type":"tool","tool_name":"write_file","tool_info":{"name":"write_file","parameters":{...},"error":{"type":"TOOL_ERROR","message":"permission check failed..."}}}}
```
События со `state: "DONE"` для упавшего инструмента **не приходит никогда**.

**Сценарий отказа:**
1. Вход: проверяющий или исполнитель получает отказ инструмента (permission denied / tool error).
2. Что делает код: `agy_transport.py:485` проверяет `elif st == "tool" and state == "DONE" and idx not in run["tool_steps"]:`.
3. Что ломается:
   - `run["tool_errors"]` и `meta["tool_errors"]` **всегда пусты `[]`** — диагностика `"вызов(ов) инструментов с ошибкой/отказом"` (`agy_transport.py:580-583`) и маркер `— ОШИБКА/ОТКАЗ` в прогрессе (`agy_transport.py:508`) фактически мёртвый код.
   - `run["tail_from"]` не обновляется после упавшего вызова — промежуточная реплика модели («сейчас посмотрю файл…») до отклонённого инструмента остаётся в `meta["tail_msgs"]` и при пустом `result.response` возвращается как финальный ответ (`agy_transport.py:585`).
   - Юнит-тест `test_denied_tool_calls_are_not_counted_as_reads` (`tests/unit/test_duo_expert.py:305-319`) подставлял `state: "DONE"` с `tool_info.error`, поэтому дефект не поймал.

**Как исправить:**
```python
elif st == "tool" and state in ("DONE", "ERROR") and idx not in run["tool_steps"]:
    run["tool_steps"].add(idx)
    run["tail_from"] = len(run["order"])
    info = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
    terr = info.get("error") or ({"type": state, "message": "tool step ERROR"} if state == "ERROR" else None)
    if state == "DONE" and not terr:
        self._count_tool_use(name)
```
И обновить фикстуру в `test_denied_tool_calls_are_not_counted_as_reads`, чтобы тест проверял реальный `state: "ERROR"`.

---

### F3. [БЛОКЕР] `result.denied_actions` не обрабатывается — пустой `SUCCESS` сжигает 3 ретрая

**Координаты:** `agy_transport.py:570-587`.

**Что доказала живая проба (`agy 1.5.30`, Probe 3b):**
Когда в headless-режиме инструмент попадает под правило `Ask` (не покрыт `allow` и не в `deny`), `agy` завершает ход с `rc=0`, но с полем `denied_actions` и пустым `response`:
```json
{"event":"result","result":{"status":"SUCCESS","response":"","denied_actions":[{"action":"command","display_name":"Bash"}],...}}
```
и пишет в `stderr`:
```text
jetski: no output produced — a tool required the "command" permission that headless mode cannot prompt for, so it was auto-denied. Add an allow-rule under permissions.allow in settings.json...
```

**Сценарий отказа:**
1. Вход: любое нестандартное правило разрешений / новый инструмент / MCP / URL, попавший под `Ask` в headless-режиме (ровно то, что уже случилось на первом боевом запуске, §3.2 брифа!).
2. Что делает код: `status == "SUCCESS"` → `agy_transport.py:585` возвращает `""` (либо преамбулу из `tail[-1]` из-за F2!) и пишет `ledger("result")` с `"ok": true`.
3. Что ломается:
   - Оркестратор классифицирует пустой ответ как `stub` и делает **3 полных повтора** (`CHAIRMAN_MAX_ATTEMPTS`), каждый раз заново оплачивая полный контекст-пак Opus 5.5, хотя отказ детерминированный и повтором не лечится.
   - Оператор в логе видит загадочный `stub` / `review_incomplete`, а не конкретное `denied_actions` из `result` и подсказку из `stderr`.
   - У исполнителя пустой `SUCCESS` уходит в `EXECUTOR_ARTIFACT_CONTINUE_PROMPT` вместо немедленного сигнала о правах.

**Как исправить:**
В `AgyClient._finish` при `status == "SUCCESS"`:
- Сохранять `denied = res.get("denied_actions") or []` в `meta["denied_actions"]`.
- Если `denied` непусто и `not resp.strip()`: писать `ledger("denied")` (`ok: false`) и сразу поднимать `core.EnvironmentProblem` (или отдельный не-ретраимый `ClaudeTransportError` с явным перечнем `denied_actions` и хвостом `stderr`), чтобы остановить серию с точной причиной после 1-го вызова, а не 3-го.

---

### F4. [БЛОКЕР] Костыль `--dangerously-skip-permissions --mode plan` — не права read-only; есть нативная замена через `--settings`

**Координаты:** `config.json:43`, `duo_pipeline.py:182`, `docs/EXPERT-HARNESS-REVIEW-BRIEF.md` (§3.2, О8, Вопрос 1).

**Что доказали официальная документация (`docs/cli/modes.md:23,27,132`) и живые пробы (`agy 1.5.30`, Probes 1, 2A, 3, 4):**

1. **Что реально делает `--dangerously-skip-permissions --mode plan` (Probe 2A):**
   - В `init`-событии CLI буквально сообщает:
     ```json
     "permission_mode": "always-proceed",
     "expanded_commands": [{"name": "plan", "type": "system"}]
     ```
   - `--mode plan` **не ограничивает права CLI**: он просто **дописывает в начало промпта системную команду `/plan`** (инструкция «составь план реализации в `implementation_plan.md` и попроси подтверждения пользователя»).
   - `--dangerously-skip-permissions` (`always-proceed`) по спецификации **перекрывает все режимы выполнения** (`modes.md:27`). То есть на уровне permission engine у проверяющего **полные права на запись и произвольный bash**; в пробах §3.2 запись остановила только *поведенческая покорность* модели перед текстом `/plan`.
   - **Побочный эффект №1 (загрязнение промпта и риск `stub`):** в Probe 2A модель создала `~/.gemini/antigravity-cli/brain/<id>/implementation_plan.md` и ответила: *"Because `/plan` was invoked, I must obtain your explicit approval... I have written the plan in implementation_plan.md. Reply to confirm..."*. На реальном ревью эта системная инструкция прямо противоречит `personas/expert.md` («твоё последнее сообщение — полный `# rev —` отчёт с `VERDICT:`»).
   - **Побочный эффект №2 (обход guard пустого ревью):** в Probe 2A вызов `write_file(".../brain/.../implementation_plan.md")` завершился со `state: "DONE"`, что инкрементирует `tool_uses` (`agy_transport.py:493`) **даже без единого чтения файлов репозитория**!
   - **Побочный эффект №3 (несовместимость с `--disable-slash-commands`):** включение `--disable-slash-commands` (F7) конфликтует с механизмом расширения `/plan`.

2. **Почему в §3.2 отказ происходил в `request-review`, и как это решается чисто (Probes 1, 3, 4):**
   - В `agy` **принципиальная разница** между правилом `Ask` и правилом `Deny` в headless-режиме:
     - `Ask` (неразрешённое действие в `request-review`) → жёсткий обрыв хода с `response: ""` и `denied_actions`.
     - Явный **`Deny`** в `permissions.deny` → нормальный `TOOL_ERROR` обратно в модель; **модель продолжает ход**, переключается на разрешённые инструменты (`read_file`) и выдаёт полный текстовый ответ!
   - В `agy 1.5.30` есть флаг **`--settings <json-or-path>`** («Settings for this session only, never saved») — он не трогает глобальный `~/.gemini/antigravity-cli/settings.json` и не конфликтует между параллельными worktree-сериями.
   - **Подтверждено живой пробой Probe 4:**
     ```json
     {
       "agentMode": "",
       "toolPermission": "always-proceed",
       "permissions": {
         "deny": ["write_file(*)", "command(*)"]
       }
     }
     ```
     Результат Probe 4:
     - `write_file` → **жёсткий отказ CLI** (`Matches user-configured deny rule`) — файл не создан.
     - `edit_file` → **жёсткий отказ CLI** (`permission check failed for write_file ... Matches user-configured deny rule`) — файл не изменён.
     - `run_command` → **жёсткий отказ CLI** (`Matches user-configured deny rule`).
     - `read_file` → **успех (`DONE`)**; ход завершился со `status: "SUCCESS"` и полным текстом ответа (без `denied_actions` и без `/plan`!).

3. **Два чистых варианта замены `reviewer_args` (выбор зависит от того, нужны ли ревьюеру read-only команды shell):**
   - **Вариант A (максимально строгий, если Opus 5.5 хватает `read_file`/`grep_search`/`find_by_name`/`list_dir`):**
     ```json
     "reviewer_args": [
       "--disable-slash-commands",
       "--settings",
       "{\"agentMode\":\"\",\"toolPermission\":\"always-proceed\",\"permissions\":{\"deny\":[\"write_file(*)\",\"command(*)\",\"read_url(*)\",\"execute_url(*)\",\"mcp(*)\"]}}"
     ]
     ```
     *Плюсы:* 100% контрактовый read-only на уровне CLI (не зависит от модели, промпта и будущих версий `--mode plan`); согласуется с `personas/expert.md:40` («Тесты ты не запускаешь»).
     *Что проверить живой пробой на Opus 5.5:* действительно ли в `agy` для Opus 5.5 доступны `grep_search`/`find_by_name`/`list_dir` (в `init.tools` они есть, но в §3.2 Opus ходил через `run_command` за `cat`/`find`).
   - **Вариант B (если Opus 5.5 нужны `rg`/`find`/`git diff`/`git log`/`cat` через `run_command`):**
     ```json
     {
       "agentMode": "",
       "enableTerminalSandbox": true,
       "toolPermission": "always-proceed",
       "permissions": {
         "deny": [
           "write_file(*)",
           "read_url(*)", "execute_url(*)", "mcp(*)",
           "command(rm)", "command(mv)", "command(cp)", "command(dd)", "command(tee)",
           "command(touch)", "command(mkdir)", "command(chmod)", "command(chown)",
           "command(truncate)", "command(sed -i)", "command(perl -i)",
           "command(git add)", "command(git commit)", "command(git checkout)",
           "command(git switch)", "command(git reset)", "command(git clean)",
           "command(git restore)", "command(git push)", "command(git merge)",
           "command(git rebase)", "command(git apply)", "command(git stash)"
         ]
       }
     }
     ```
     *Плюсы:* жёсткий блок `write_file`/`edit_file` + kernel-изоляция sandbox (нет сети, скрыты `~/.ssh`, `.env`, `~/.config`) + отсутствие `/plan`-инъекции + отсутствие пустых `denied_actions` + `GitGuard.enforce_readonly` вторым контуром.
   - **Дополнительно:** для guard пустого ревью в `AgyClient._on_step` (в режиме `mode == "plan"`) стоит считать в `tool_uses` только инспекционные инструменты (или исключить `write_file`/`edit_file`/`ask_question`), чтобы артефактные записи не засчитывались как чтение кода.

---

### F5. [БЛОКЕР] Сломанный повтор после `output_limit` (и в `duo_pipeline.py`, и в `agy_transport.py`)

**Координаты:** `duo_pipeline.py:2831-2839, 3047-3053`; `agy_transport.py:269-282`.

**Сценарий отказа:**
1. Вход: проверяющий `expert` (`claude-opus-5-5-medium`, `expert.reviewer.effort = "medium"`) на большом плане/диффе упирается в `output_limit`.
2. Что делает код:
   - `DuoReviewer._limit_retry_extra(persona)` (`duo_pipeline.py:2831-2832`) вызывает `role_model(self.cfg, "reviewer", "expert")` и `role_effort(self.cfg, alias)` — это читает **настройки `claude` CLI** (`cfg["models"]["reviewer"]` → `"opus"`, `cfg["effort"]["opus"]` → `"high"`), а не `expert.reviewer.effort`! В итоге `lower_effort("high")` даёт `"medium"` (или даже `"high"`, если у claude было `"xhigh"` — **повышение** вместо понижения!).
   - Затем `AgyClient._target("reviewer", "", effort="low")` (`agy_transport.py:276-282`) зовёт `self.resolve("reviewer")` **без передачи `effort`**, получает `slug = "claude-opus-5-5-medium"` (по конфигу!), ставит `eff = "low"`, и на следующей строке **обнуляет `eff = ""`**, потому что `effort_embedded("claude-opus-5-5-medium") == True`!
3. Что ломается: повторный вызов уходит **на ту же самую модель `claude-opus-5-5-medium` с тем же effort**, бессмысленно сжигая дорогой вызов Opus 5.5, после чего серия падает в `halt review_incomplete` с неверной подсказкой про `effort.opus` и `CLAUDE_CODE_MAX_OUTPUT_TOKENS` (`duo_pipeline.py:3044-3046`).

**Как исправить:**
1. В `AgyClient.resolve(self, side: str, want: str = "", effort: str = "")` принимать override `effort` (приоритетнее `rs.get("effort")`).
2. В `AgyClient._target` при `not model`: вызывать `self.resolve(side, effort=effort)` — тогда `effort="low"` выберет slug `claude-opus-5-5-low`! (Если `model` уже закреплён, а `effort` передан и отличается от встроенного в slug — либо подобрать родственный slug того же семейства, либо передать `--effort` для моделей без суффикса).
3. В `DuoReviewer._limit_retry_extra`: при `self.__dict__.get("expert_mode")` брать `lower_effort(expert_cfg(self.cfg)["reviewer"].get("effort") or "")` и не добавлять `CLAUDE_CODE_MAX_OUTPUT_TOKENS`.
4. В тексте `ReviewIncompleteError` (`duo_pipeline.py:3042-3046`) для `expert` советовать понизить `expert.reviewer.effort`.

---

### F6. [СУЩЕСТВЕННОЕ] `proc.kill()` не убивает дочерний `agy` под обёрткой; утечка зомби при `verify_model=strict`

**Координаты:** `agy_transport.py:339-343, 411, 446, 462`.

**Сценарий отказа:**
1. Вход: `expert.agy.command` указывает на скрипт-обёртку оператора (которая запускает `agy "$@"` без `exec`), срабатывает `idle_kill` (или `verify_model=strict`).
2. Что делает код: `subprocess.Popen(cmd, ...)` запущен в той же process group; `proc.kill()` шлёт `SIGKILL` только `proc.pid` (оболочке обёртки).
3. Что ломается:
   - Дочерний процесс `agy` **продолжает жить сиротой**, держит открытыми `stdout`/`stderr` и может **продолжать править файлы дерева** параллельно с запущенным оркестратором ретраем или ревьюером!
   - В ветке `verify_model=strict` (`agy_transport.py:460-465`) после `proc.kill()` сразу бросается `EnvironmentProblem` без `proc.wait()` — остаётся зомби-процесс и открытые дескрипторы.

**Как исправить:**
- Запускать `Popen(..., start_new_session=True)` и завести хелпер `_kill_tree(proc)` через `os.killpg(proc.pid, signal.SIGKILL)` с fallback на `proc.kill()`.
- В `_check_model(..., mode="strict")` звать `_kill_tree(proc)` и `proc.wait(timeout=5)` перед `raise`.

---

### F7. [СУЩЕСТВЕННОЕ] Отсутствует флаг `--disable-slash-commands`

**Координаты:** `agy_transport.py:284-297`.

**Сценарий отказа:**
1. Вход: промпт (например, кастомный `persona_file`, `review_once`, или будущий шаблон) начинается с `/...` (путь файла или строка вроде `/plan`, `/model`, `/usage`).
2. Что делает код: `_build_cmd` не передаёт `--disable-slash-commands`.
3. Что ломается: в режиме `-p` `agy` интерпретирует первую строку как slash-команду или скилл (`docs/settings.md:325`); в режиме `--input-format stream-json` (автоматически включается при промпте > 100 КБ) любая CLI slash-команда завершает процесс с `status=ERROR` и `exit=2` (`docs/cli/headless.md:378`).

**Как исправить:** после отказа от `--mode plan` (F4) добавлять `--disable-slash-commands` в `_build_cmd` всегда (проверено в Probe 5: работает с `-p` и с `--input-format stream-json`).

---

### F8. [СУЩЕСТВЕННОЕ] Ошибки авторизации и выбора модели попадают в ретраи вместо `EnvironmentProblem`

**Координаты:** `agy_transport.py:588-596`.

**Сценарий отказа:**
1. Вход: в headless-сессии истёк OAuth-токен (`error: "authentication required"` — `docs/cli/headless.md:28`) или передан неизвестный slug (`error: "invalid model selection …"` — `docs/cli/headless.md:493`) или ошибка `settings.json`.
2. Что делает код: `status == "ERROR"` → возвращает строку `"API Error: authentication required"`.
3. Что ломается: `classify_failure` возвращает `"api_error"` → проверяющий делает 3 повтора, исполнитель делает `executor_api_retries` повторов с паузами, затем серия встаёт с `halt.cause = transport` → **надзор (`supervise`) автоматически возобновляет её снова и снова**, пока не выжжет `max_resumes`, вместо немедленного `EnvironmentProblem` (который надзор не возобновляет).

**Как исправить:** в `_finish` (до формирования `"API Error: …"`) проверять `ENV_ERROR_RE = re.compile(r"authentication required|not authenticated|sign in|login|invalid model selection|settings error", re.I)` и поднимать `core.EnvironmentProblem(f"agy: {err[:240]}")`.

---

### F9. [СУЩЕСТВЕННОЕ] `_preflight_env` игнорирует `--executor-model`

**Координаты:** `duo_pipeline.py:4834-4843`; `agy_transport.py:244-255`.

**Сценарий отказа:**
1. Вход: оператор запускает `duo run --task X --mode expert --executor-model "Gemini 4 Carbon"`, при этом `expert.executor.model` в конфиге указывает на устаревшую/отсутствующую модель (или наоборот — во флаге опечатка).
2. Что делает код: `_preflight_env` вызывает `self.t.preflight()` без аргументов; `preflight()` проверяет `self.resolve("executor")` по конфигу, игнорируя `self.executor_model_flag` и уже закреплённый `st.get("executor_model")`.
3. Что ломается:
   - Валидный `--executor-model` падает на предполёте из-за неиспользуемого значения в конфиге.
   - При обоих валидных значениях в `orchestrator.log` пишутся противоречивые строки (`EXPERT: исполнитель: gemini-4-neon-high`, затем `МОДЕЛЬ: исполнитель серии закреплён на gemini-4-carbon-high`).

**Как исправить:** передавать в `preflight(executor_want=...)` значение `st.get("executor_model") or self.executor_model_flag or ""`.

---

### F10. [СУЩЕСТВЕННОЕ] Хрупкий парсер `parse_models` при постороннем stdout обёртки

**Координаты:** `agy_transport.py:57-74`; `docs/EXPERT-HARNESS-REVIEW-BRIEF.md` (§3.3, Вопрос 2).

**Сценарий отказа:**
1. Вход: скрипт-обёртка оператора печатает в `stdout` строку маршрутизации с 2+ пробелами (`"[route]   OK"`) или одиночное слово (`"ready"`, `"connected"`).
2. Что делает код: `re.split(r"\s{2,}|\t", line, maxsplit=1)` даёт `len(parts) == 2` для `"[route]   OK"` (проходит фильтр!) и `len(parts) == 1` без пробелов для `"ready"` (проходит фильтр!).
3. Что ломается: список моделей засоряется фантомными записями; при коротком `want` возможен ложный матч.

**Как исправить:**
В реальном `agy models` (при не-TTY stdout проверено: разделитель `\t`, диагностика `Fetching available models...` идёт в `stderr`) каждый slug строго соответствует `^[a-z0-9][a-z0-9._-]*$` (строчные ASCII, начинается с буквы/цифры, без `[...]`, пробелов и кириллицы).
Добавить строгую проверку `re.fullmatch(r"[a-z0-9][a-z0-9._-]*", slug)` и, если в выводе есть хотя бы одна 2-колоночная строка (`slug\tDisplay`), отбрасывать 1-колоночные строки целиком.

---

### F11. [СУЩЕСТВЕННОЕ] Утечки claude-специфики в сообщениях `expert`

**Координаты:** `duo_pipeline.py:2875, 3068, 3044-3046`.

- `REVIEWER_STUB_RETRY_SUFFIX` (`duo_pipeline.py:3068`, вызывается на классе `stub` в `_chairman_with_retry`) просит модель «не вызывать `ExitPlanMode`» — инструмента `ExitPlanMode` в `agy` нет. Для `expert` нужна нейтральная формулировка (аналогично уже сделанному `EXPERT_EMPTY_REVIEW_RETRY_SUFFIX`).
- Сообщение halt по `output_limit` (`duo_pipeline.py:3044-3046`) советует править `effort.opus: medium` и `CLAUDE_CODE_MAX_OUTPUT_TOKENS` в `claude_env_plan`, что в `expert` не работает (нужно советовать `expert.reviewer.effort`).

---

### F12. [СУЩЕСТВЕННОЕ] Потеря `effort` в `_usage.jsonl` и неоптимальный порядок секций в `_build_expert_prompt`

**Координаты:** `agy_transport.py:280-281, 544`; `duo_pipeline.py:3540-3586`.

1. **Учёт `effort` в `_usage.jsonl`:** для `gemini-4-neon-high` и `claude-opus-5-5-medium` метод `_target` возвращает `eff = ""` (чтобы не передавать `--effort`), и ровно это пустое `""` пишется в `rec["effort"]` в `_usage.jsonl` (`agy_transport.py:544`). В итоге аналитика по логам теряет фактический уровень рассуждений. Стоит разделять `cli_effort` (флаг командной строки) и `effective_effort` (для журнала).
2. **Порядок секций промпта для кэша:** в `_build_expert_prompt` (`duo_pipeline.py:3561-3586`) порядок сейчас:
   `<role>` → `<severity>` → `<task>` → `<context_pack>` (меняется каждый раунд!) → `<rejected>` (меняется каждый раунд!) → `<method phase="...">` (**статичен для фазы!**).
   Перенос `<method phase="...">` **до `<task>`** (сразу после `<severity>`) увеличивает неизменяемый префикс и между задачами (общий префикс `<role>+<severity>+<method>`), и между REVISE-итерациями одной задачи (`<role>+<severity>+<method>+<task>`).

---

### F13. [СУЩЕСТВЕННОЕ] Прочие пробелы контракта и обслуживания

- **Потокобезопасность (`agy_transport.py:159-161, 280, 327, 466, 530`):** docstring `AgyClient` обещает потокобезопасность, но `_no_effort`, `_price_warned`, `_model_warned` читаются и мутируются без `self._lock`.
- **`last_activity` до `json.loads` (`agy_transport.py:420-425`):** если обёртка/шум выплюнет не-JSON строки в stdout, таймер тишины сбросится. Лучше обновлять `last_activity` после валидного `json.loads`.
- **`Pipeline.review_once` (`duo_pipeline.py:6152`):** не вызывает `_preflight_env()` — при `duo review --task X` на серии `expert` с битым `agy` ошибка придёт не как аккуратный предполётный отказ.
- **`cmd_selftest` (`duo_pipeline.py:8730`):** жёстко создаёт `ClaudeGlm(cfg)` и не проверяет `expert`-стек; полезно добавить `duo selftest --mode expert` (preflight + пинг `agy` + проверка `personas/expert.md`).
- **`dashboard_data.py:376`:** `differs = bool(c) and c not in a` не заметит расхождение по `effort` (например, серия закреплена на `gemini-4-neon-high`, а в конфиге `Gemini 4 Neon` с `effort: low`).

---

### F14. [ЭРРАТА] Неточности в доках, комментариях и тестах

1. `agy_transport.py:16-17`, `config.json:55`, `duo_pipeline.py:15-16`: до сих пор написано «у Gemini уровень зашит в slug, у Claude передаётся `--effort`», хотя зонд и `agy models` показали, что у `claude-opus-5-5-low/medium/high` и `claude-sonnet-5-5-low/medium/high` уровень тоже зашит в slug.
2. `agy_transport.py:21` и `skill/SKILL.md:43`: до сих пор написано «формат потока `agy` в бою не проверялся» (устарело после зонда 12.12.2026).
3. `duo_pipeline.py:3551`: грамматическая опечатка в промпте проверяющего — `"меняющая оценка"` → `"меняющая оценку"`.
4. `tests/unit/test_duo_expert.py:135`: строка статуса маршрутизации обёртки содержала терминологию конкретной машины оператора — заменена на полностью обезличенный плейсхолдер (`"[route] wrapper is ready"`).
5. `tests/unit/test_duo_expert.py:305-319`: мок `test_denied_tool_calls_are_not_counted_as_reads` использует `state: "DONE"` вместо реального `state: "ERROR"` (маскировало F2).

---

## 3. Замена костылей и закрытие ограничений О1–О8 нативными средствами `agy`

Три из восьми ограничений в §4 брифа считались «непереносимыми», но **`agy 1.5.30` уже имеет для них нативные механизмы** (проверено живыми вызовами):

### 3.1. Права проверяющего (§3.2, О8) → `--settings` вместо `--dangerously-skip-permissions --mode plan`

Подробно разобрано в **F4**: сессионный `--settings <json>` задаёт жёсткий `permissions.deny` на уровне permission engine CLI (без сохранения в `settings.json`, без инъекции `/plan`, без пустых `denied_actions`).

### 3.2. `executor_deny` (О4) → трансляция в `--settings` (`permissions.deny`)

В брифе указано: *«у `agy` нет запрета инструментов (`--disallowedTools`)»*. Это не так: у `agy` есть **`--settings` с `permissions.deny`** (`docs/permissions.md:329-378`), работающий **в том числе поверх `--dangerously-skip-permissions` / `always-proceed`** (доказано в Probe 1 и Probe 4!).

| Правило Claude (`executor_deny`) | Нативное правило `agy` (`permissions.deny`) |
|---|---|
| `Bash(rm:*)` / `Bash(rm -rf:*)` | `command(rm)` / `command(rm -rf)` |
| `Bash(git push:*)` | `command(git push)` |
| `Read(.env)` | `read_file(.env)` |
| `Write(.env)` / `Edit(.env)` | `write_file(.env)` |
| произвольный паттерн bash | `command(regex:...)` |

Можно добавить отдельный ключ `expert.agy.executor_deny` (в нативном синтаксисе `agy`) и/или транслятор простых правил `Bash(...)`/`Read(...)`/`Write(...)` из общего `executor_deny` с предупреждением только на непереводимые правила. Вторым вариантом (для сложной логики) служат `PreToolUse`-хуки `agy` (`docs/hooks.md:289-352`), но `--settings` заметно проще и изолирован на один процесс.

### 3.3. Квота подписки Antigravity (О2) → `agy usage --json`

В `agy v1.5.22+` (установлена `v1.5.30`) есть штатная команда **`agy usage --json`** (0 LLM-токенов, мгновенный ответ, без Chrome CDP!). Живой вывод на текущей машине:
```json
{
  "command": {
    "name": "usage",
    "data": {
      "groups": [
        {
          "name": "Gemini Models",
          "buckets": [
            {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.8614, "reset_time": "2026-12-17T16:54:08Z"},
            {"id": "gemini-5h",     "window": "5h",     "remaining_fraction": 0.9501, "reset_time": "2026-12-12T20:05:23Z"}
          ]
        },
        {
          "name": "Claude and GPT models",
          "buckets": [
            {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 0.7274, "reset_time": "2026-12-19T16:46:49Z"},
            {"id": "3p-5h",     "window": "5h",     "remaining_fraction": 0.4549, "reset_time": "2026-12-12T21:46:49Z"}
          ]
        }
      ]
    }
  }
}
```
Это даёт сразу три вещи **без угадывания текстов ошибок**:
1. **Точное распознавание квоты при ошибке вызова:** если `agy` вернул `status=ERROR` (429 / resource exhausted / quota), `AgyClient` вызывает `agy usage --json` (1 быстрый вызов с таймаутом 10 с). Если для группы активной модели (Gemini → `Gemini Models`, Claude → `Claude and GPT models`) у любого бакета `remaining_fraction <= 0.0` (или `< 0.01`), это **достоверно квота**, а `reset_time` (ISO-8601 UTC) даёт точный `reset_at` для `QuotaExhaustedError`, `--wait-quota` и `supervise`!
2. **Предполётная проверка:** при `remaining_fraction == 0` можно не тратить запуск серии, а сразу сообщить время сброса.
3. **Дашборд:** провайдер квоты `agy` в `dashboard_quota.py` (через `agy usage --json`, без браузера и CDP) для отображения окон `5h` и `weekly` обеих групп моделей.

### 3.4. `duo audit` для `expert`-серий (О5) → нативный `transcript.jsonl`

В живой пробе проверено: `agy` сохраняет полный структурированный журнал каждой conversation по предсказуемому пути:
```text
~/.gemini/antigravity-cli/brain/<conversation_id>/.system_generated/logs/transcript.jsonl
```
(рядом лежит `transcript_full.jsonl` без обрезки длинных полей). Формат строк:
```json
{"step_index":1,"source":"MODEL","type":"PLANNER_RESPONSE","status":"DONE","created_at":"2026-12-12T18:20:14Z","model":"gemini-4-carbon-low","tool_calls":[{"name":"run_command","args":{"CommandLine":"..."}},{"name":"write_file","args":{"Path":"..."}}]}
```
Поддержать `mode == "expert"` в `audit_cmd.py` стоит ~40–50 строк:
- `find_session_files` при `mode == "expert"` ищет `~/.gemini/antigravity-cli/brain/{sid}/.system_generated/logs/transcript_full.jsonl` (fallback `transcript.jsonl`);
- `audit_files` читает `ev.get("tool_calls")` с маппингом `run_command` → `CommandLine`, `read_file`/`view_file` → `Path`/`AbsolutePath`, `write_file`/`edit_file`/`write_to_file`/`replace_file_content` → `Path`/`TargetFile` и `Content`/`Replacement`.
Обратите внимание на нюанс из живого транскрипта: строковые значения внутри `args` в `transcript.jsonl` могут быть дополнительно JSON-экранированы (`"\"git status\""`) — это нужно проверить при реализации адаптера.

---

## 4. Ответы на открытые вопросы (§5 брифа)

1. **Адекватность дефолта прав (§3.2).**
   Нет, `--dangerously-skip-permissions --mode plan` хрупок (см. **F4**: это `always-proceed` + промпт `/plan`, пишет `implementation_plan.md`, ломает учёт `tool_uses`). Надёжная замена — `--settings` с жёстким `permissions.deny` (вариант A или B из §3.1 выше).

2. **Доверие к `agy models` через обёртку (§3.3).**
   Усилить `parse_models` валидацией slug (`^[a-z0-9][a-z0-9._-]*$`, см. **F10**). Дополнительно: сам `agy -p` в headless-режиме **не делает молчаливого fallback** при неизвестном `--model` — он падает с `exit=1` и `invalid model selection` (`docs/cli/headless.md:452`). Поэтому `verify_model: warn` (с исправлением F6 и F8) как страховки достаточно; для критичных серий можно включать `verify_model: strict` (после фикса `proc.wait()` в F6).

3. **`idle_min_sec: 1200`.**
   20 минут — заметно завышено для `agy`: в отличие от старых версий `claude` CLI, `agy` шлёт `step_update` события (`ACTIVE`/`DONE`) на каждый шаг и стримит `text_delta` по мере генерации. Если процесс реально завис на сети/авторизации до первого события, 20 минут потерянного времени на каждый ретрай превратятся в час простоя. Разумная нижняя граница для `agy` — **300–600 с** (5–10 мин), особенно если `timeouts.executor_sec` / `reviewer_sec` уже задают нужный потолок; при этом `idle_min_sec` лучше не форсировать выше явного таймаута в тестах/пингах (`selftest`), а задать отдельным дефолтом, скажем `420` или `600`.

4. **Effort-модель (slug-суффикс vs `--effort`).**
   Логика «сначала подобрать slug с нужным effort, и только если в slug уровня нет — передать `--effort`» — **архитектурно верная** и forward-compatible с будущими моделями без суффиксов. **Но** её нужно доделать в двух точках (см. **F5** и **F12**):
   - `resolve()` и `_target()` обязаны учитывать переданный override `effort` (для `output_limit`-ретраев);
   - в `_usage.jsonl` писать эффективный `effort`, а не пустую строку.

5. **О1/О2: цена и квота.**
   - **Квота (О2):** не нужно гадать тексты ошибок — использовать `agy usage --json` (см. §3.3), получая точный `remaining_fraction` и `reset_time` в UTC.
   - **Цена (О1):** поскольку `expert` работает по подписке (а `prices` — лишь ориентир), главная угроза сейчас не устаревшая таблица, а **квадратичный пересчёт F1** (погрешность в разы, а не на 10–20%). После фикса F1 имеет смысл добавить поле `prices_updated` (дата прайса) или просто помнить, что `budget_usd` в подписочном режиме лучше контролировать не только в $, но и по `remaining_fraction` из `agy usage --json`.

6. **REVISE-цикл и ретраи в бою.**
   **Да, обязательная «злая» проба нужна до коммита.** Именно REVISE-цикл мгновенно вскрыл бы F1 (квадратичный рост `spent_usd` и `duration_ms`), F5 (`output_limit` retry), а также поведение `personas/expert.md` с `<rejected>` и эрратами на 2-й итерации.

7. **`_no_effort` на процесс, не на серию.**
   Оставить в памяти процесса (только защитить `self._lock`, см. F13). В актуальном `agy 1.5.30` у всех основных моделей effort уже в slug, так что `_no_effort` почти не срабатывает; тащить кэш флагов CLI в `state.json` серии излишне (тем более что при обновлении `agy` флаг может заработать).

---

## 5. Качество `personas/expert.md` и `_build_expert_prompt`

- **Сильные стороны:** роль сухая, конкретная, без антипаттернов over-prompting («думай тщательно», «перепроверь себя»), хорошо разделена на `Role`, `Severity`, `Method plan`, `Method impl`; XML-теги чётко отделяют недоверенные данные (`<task>`, `<context_pack>`, `<rejected>`) от инструкций.
- **Точки улучшения:**
  1. **Кэш промпта (F12):** перенести `<method phase="...">` до `<task>` / `<context_pack>`, чтобы префикс был статичным на всех итерациях фазы.
  2. **Согласованность с правами:** в `Method impl` п. 4 сказано *«Тесты ты не запускаешь»*, что отлично сочетается с жёстким `permissions.deny` через `--settings` (F4).
  3. **Опечатка (F14):** `duo_pipeline.py:3551` — `"меняющая оценка"` → `"меняющая оценку"`.

---

## 6. Что ещё проверить живыми пробами (где пробы §3.2 были неполны)

Перед выходом в боевые серии рекомендуется прогнать 5 коротких живых проверок (все в `/tmp`-клоне):

1. **Opus 5.5 + `--settings` read-only (Вариант A vs Вариант B из F4):** проверить, как `claude-opus-5-5-medium` ведёт себя на реальном ревью при `deny: ["write_file(*)", "command(*)"]` (использует ли нативные `read_file`/`grep_search`/`find_by_name` без жалоб) vs `deny: ["write_file(*)", <mutating commands>]` + `enableTerminalSandbox: true`.
2. **«Злая» серия с принудительным REVISE:** исполнитель с 2–3 ходами в одной `--conversation` → проверить после фикса F1, что `spent_usd`, `_usage.jsonl` и `duration_ms` на ходах 2 и 3 отражают **дельту хода**, а не сумму с начала серии.
3. **Большой промпт > 100 КБ (`--input-format stream-json`):** проверить путь `use_stdin = True` с реальным `agy` + `--settings` + `--disable-slash-commands` (в зонде §3.1 промпт был коротким и этот путь не исполнялся; в Probe 5 проверен только короткий `stream-json` с `--conversation`).
4. **Отказ инструмента (`state: "ERROR"`) и `denied_actions`:** проверить, что после фиксов F2 + F3 отказ инструмента логируется с `— ОШИБКА/ОТКАЗ`, не засчитывается в `tool_uses`, а `denied_actions` при пустом `response` мгновенно останавливает серию без 3 платных ретраев.
5. **`idle_kill` через обёртку оператора:** запустить зависающий вызов с коротким `idle_min_sec`, убедиться после фикса F6, что `ps` не показывает осиротевший процесс `agy`.
