# Архитектура duo-pipeline: оркестратор и два харнеса (mermaid)

> companion-заметка к `docs/EXPERT-HARNESS-REVIEW-BRIEF.md`: та же архитектура в графическом виде —
> для доработки пайплайна (сильные/слабые места). Диаграммы — mermaid, рендерятся в GitHub и в
> markdown-предпросмотре. Профили запуска (`claude` под Z.AI, `agy` с обёрткой оператора) — имена машинного
> слоя, не кода: в `pair`/`duo` доступна маршрутизация участников по секции `routing`
> (`docs/CHEATSHEET-CONTROL.md`, «Маршрутизация харнессов») — участники смешанной серии получают
> собственные профили, модели и effort; режимы `expert/gemini/pair2` остаются цельными комплектами на `agy`.

## 1. Общая карта: кто где живёт

```mermaid
flowchart LR
    subgraph HUMAN["Человек / оператор"]
        CLI["duo init / run / status<br/>(bin/duo → python duo_pipeline.py)"]
        DASH["duo dashboard<br/>(просмотр серий, выбор моделей)"]
    end
    subgraph ORCH["Оркестратор — Python (stdlib, без зависимостей)"]
        P["duo_pipeline.py<br/>state-машина серии: plan → impl_pending → impl → done<br/>ретраи · лимиты · бюджет · эрраты · guard пустого ревью"]
        TR["agy_transport.py<br/>AgyClient — адаптер контракта"]
        CG["ClaudeGlm — адаптер контракта<br/>(в составе duo_pipeline.py)"]
    end
    subgraph GLM["харнес claude-glm (профиль ~/.claude-glm, ключ Z.AI)"]
        C1["claude CLI #1 — исполнитель<br/>--resume &lt;сессия&gt; · bypass"]
        C2["claude CLI #2 — ревьюер A<br/>--permission-mode plan"]
        C3["claude CLI #3 — ревьюер B / председатель"]
    end
    subgraph AGY["харнес agy (машинный слой: expert.agy.command — обёртка оператора)"]
        A1["agy CLI — исполнитель<br/>--conversation &lt;id&gt; · executor_args"]
        A2["agy CLI — проверяющий<br/>--settings permissions.deny (reviewer_access)"]
    end
    subgraph GLMM["модели Z.AI"]
        M1["glm-5.4 / 5.3 / 5.3-flash<br/>(алиасы opus/sonnet/haiku)"]
    end
    subgraph ANTIG["модели Antigravity (pair2: GLM под agy)"]
        M2["gemini-4-neon-high (уровень в slug)"]
        M3["claude-opus-5-5-medium (уровень в slug)"]
    end
    subgraph PROJ["Проект-потребитель (git)"]
        T["pipeline/&lt;task&gt;/<br/>task.md · plan_vN.md · state.json<br/>_usage.jsonl · orchestrator.log"]
        W["рабочее дерево кода<br/>(shared или .worktrees/&lt;task&gt;)"]
    end
    SUPERV["systemd-таймер duo supervise<br/>(2 мин: надзор, авто-resume transport/crash)"]

    CLI --> P
    DASH -.читает.-> T
    SUPERV -.перезапускает.-> P
    P -->|mode duo/pair/solo| CG
    P -->|mode expert / gemini / pair2| TR
    CG -->|"порождение процессов, stream-json"| C1 & C2 & C3
    TR -->|"порождение процессов, stream-json"| A1 & A2
    C1 & C2 & C3 --> M1
    A1 --> M2
    A2 --> M3
    A1 & C1 -->|правки| W
    C2 & C3 & A2 -.только чтение.-> W
    P -->|артефакты| T
```

Один прямоугольник CLI = **один процесс на вызов**, не постоянный демон: оркестратор поднимает и убивает их сам. В duo-режиме ревьюеры A/B и председатель работают параллельно (ThreadPoolExecutor); в pair и expert — по одному.

## 2. Сцепление: что между харнесами общее, а что различается

Оркестратор не знает харнесов — он знает контракт. Общее — верхняя полоса, адаптеры — посередине, специфика харнесов — снизу.

```mermaid
flowchart TB
    ORC["ОРКЕСТРАТОР: исполнители · ревьюеры · ретраи · лимит бюджета · errata_cross_check · anti-повторы · state.json"]
    CONTR["КОНТРАКТ АДАПТЕРА (идентичен обоим):<br/>call()→(text, session_id, cost) · take_call_stats() · take_call_meta() · usage_log · EnvironmentProblem/ClaudeTransportError"]
    subgraph GLMS["ClaudeGlm (claude)"]
        G1["алиасы профиля → ANTHROPIC_DEFAULT_*_MODEL<br/>(проверка model_expect, drift-предупреждение)"]
        G2["цена: отдаёт CLI (total_cost_usd)"]
        G3["сессия: --resume · лимит вывода: CLAUDE_CODE_MAX_OUTPUT_TOKENS=64000<br/>idle-watchdog: CLAUDE_STREAM_IDLE_TIMEOUT_MS"]
        G4["запреты: --disallowedTools (executor_deny)<br/>квота: распознаётся, ждёт сброса (quota.*)"]
        G5["аудит: duo audit разбирает сессии"]
    end
    subgraph AGYS["AgyClient (agy)"]
        Y1["slug-и из `agy models` · уровень в slug (gemini-…-high)<br/>verify_model: off/warn/strict"]
        Y2["цена: расчёт по expert.prices (cost_known)"]
        Y3["сессия: --conversation · idle: idle_min_sec<br/>лимита вывода НЕТ — повтор с effort ниже (output_limit)"]
        Y4["запреты: translate_deny (executor_deny → permissions.deny) · reviewer_access<br/>квота: снимок agy usage --json → остановка со временем сброса (--wait-quota)"]
        Y5["аудит: duo audit читает brain_dir agy<br/>(инструменты приводятся к правилам claude)"]
    end
    ORC --> CONTR
    CONTR --> GLMS
    CONTR --> AGYS
```

**«Налаживать взаимодействие» = точки конфигурирования** (входы адаптеров):

- claude: `claude_config_dir`, `models.*`, `effort.*`, `claude_env_plan/full`, `executor_deny`, `pair/duo-персоны`;
- agy: `expert.agy.command` (обёртка — в машинном слое), `expert.executor/reviewer.model+effort`, `executor_args/reviewer_args`, `idle_min_sec`, `verify_model`, `prices`, `budget_usd`, `reviewer_access`;
- общий: `timeouts.*`, `limits.*` (кроме budget в expert), `review.*`, `git.*`.

## 3. Кэш промпта: где он работает и на чём основан

```mermaid
flowchart TB
    subgraph ONECALL["Один вызов ревьюера (обе системы)"]
        PREFIX["СТАТИЧНЫЙ ПРЕФИКС (кэшируется)<br/>роль · классы находок · формат отчёта"]
        DATA["ПЕРЕМЕННАЯ ЧАСТЬ (каждая итерация новая)<br/>задание · контекст-пак/дифф · анти-повторы · эрраты"]
    end
    subgraph GLMC["claude (кэш подтверждён)"]
        K1["prompt caching Z.AI<br/>префикс > 1024 токенов (кратен 1024)"]
    end
    subgraph AGYC["agy (кэш НЕ измерялся — О6)"]
        K2["механизм кэша Antigravity неизвестен;<br/>на него работают те же решения: статичный префикс<br/>_build_expert_prompt + фиксированные reviewer_args"]
    end
    subgraph TURNS["Между вызовами серии"]
        S1["executor: одна сессия (resume/conversation)<br/>полн. контекст на стороне CLI — это «сессионный кэш»"]
        S2["reviewer: одноразовые вызовы<br/>тепло — только префикс между итерациями"]
    end
    PREFIX --> K1
    PREFIX --> K2
    ONECALL --> S1 & S2
```

Факты из зонда: `cache_read` в usage agy ненулевой и растёт между повторными вызовами ревьюера (8693 → 42014 → 67547), т.е. какой-то кэш там точно работает; но процент попаданий не мерился. Обратите внимание на **анти-кэш**: обёртка `agy` на машине оператора — shell-скрипт с прекомпиляцией и проверками маршрута; она не влияет на кэш (CLI-бинарь один и тот же), но её stdout-шум уже раз попал в парсер `agy models` — держите её вывод чистым.

## 4. Сильные и слабые места (зеркалит огр 3. крат)

Зелёным = доказано (зонд/полевые волны), красным = открытые ограничения/вопросы (см. EXPERT-HARNESS-REVIEW-BRIEF.md §4–5).

```mermaid
flowchart LR
    subgraph STRONG["СИЛЬНОЕ"]
        s1["harness-агностичность: контракт один —<br/>все доработки оркестратора достаются обоим харнесам"]
        s2["fail-safe дизайн: остановка = halt с машинной записью,<br/>серия не портится; зондовая смерть (пустой result.response) прошла штатно"]
        s3["двойная защита ревью: guard пустого ревью (инструмент-факт)<br/>+ enforce_readonly (git-снапшот)"]
        s4["одна сессия исполнителя на серию<br/>(resume/conversation) — контекст и деньги не теряются"]
        s5["учёт: _usage.jsonl построчно на вызов (токены/цена/исход)<br/>дашборд одинаков для обоих харнесов"]
    end
    subgraph WEAK["СЛАБОЕ / ОТКРЫТОЕ"]
        w1["О1: цена agy — таблица, может устареть молча"]
        w2["О2 закрыта (691f193): квота по снимку agy usage,<br/>в т.ч. без слов «quota» — остановка со временем сброса"]
        w3["О3: нет лимита вывода у agy — один повтор с effort ниже,<br/>затем halt review_incomplete"]
        w4["О4/О5 закрыты: executor_deny переводится в permissions.deny,<br/>duo audit читает brain_dir agy"]
        w5["О6: кэш agy не измерялся (процент попаданий неизвестен)"]
        w6["О7: REVISE-итерация в expert в бою не проверена<br/>(ACCEPT на 1-й итерации; замена проверяющего — проверена)"]
        w7["О8 закрыта: --mode plan не используется,<br/>права — нативные permissions.deny (reviewer_access)"]
    end
    STRONG ~~~ WEAK
```

Три вывода для доработки:
1. Самая доходная доработка сейчас — не в оркестраторе, а в наблюдаемости agy: собрать реальные форматы ошибок (5xx, обрыв стрима) → тогда О3 закроется точным классификатором, как это было с GLM в волнах Н38–Н46.
2. Не углублять сцепление харнесов между собой: они не связаны напрямую и не должны (любой «мост» сломает главную сильную сторону). Взаимодействие — только через артефакты `pipeline/<task>/` и (для смешанных серий) через диспетчер `routing`.
3. Для REVISE-циклов в expert: сначала одна «злая» серия (исполнитель намеренно ошибается) — дешёвый способ прогнать непроверенные пути ревью без ожидания боевого сбоя.
