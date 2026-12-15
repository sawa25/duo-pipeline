"""Транспорт Antigravity CLI (`agy`) для режимов expert, gemini и pair2.

Режим expert (`run --mode expert`): исполнитель и проверяющий — модели из подписки Antigravity
(по умолчанию Gemini 4 Neon и Claude Opus 5.5), обе вызываются ОДНИМ CLI — `agy -p … --output-format
stream-json`. Режим gemini (`run --mode gemini`) — тот же транспорт, модели Gemini 4 Neon (исполнитель) и
Gemini 4 Carbon (проверяющий); режим pair2 (`run --mode pair2`) — исполнитель GLM 5.3 и проверяющий Gemini 4 Neon
(GLM — модели z.ai, которые на машине добавляет обёртка CLI; см. docs/PROJECT-SETUP.md, «GLM под agy»).
`AgyClient(core, cfg, mode)` берёт из конфига секцию с именем режима.
Весь серийный цикл (план → ревью → код → ревью) идёт через CLI; claude CLI не вызывается.

`AgyClient` повторяет контракт `ClaudeGlm` (оркестратор и DuoReviewer не знают, какой транспорт под
ними): `call(...) -> (text, session_id, cost)`, `reset_call_stats/take_call_stats` (guard пустого ревью),
`take_call_meta` (классификатор неполного отчёта), `usage_log` (журнал вызовов `_usage.jsonl` для дашборда).

Отличия от claude CLI, на которые рассчитан код (подтверждено живыми пробами agy 1.5.30, 13.12.2026):
  * `agy` не отдаёт цену — только токены; цена считается по таблице `expert.prices` — общему справочнику
    цен (у gemini/pair2 перед ним ставятся `<режим>.prices`); это прайс API — ориентир, а не расход подписки;
    бюджет серии по умолчанию не ограничивает;
  * счётчики `result.usage` / `result.duration_seconds` / `num_turns` при `--conversation` НАКОПИТЕЛЬНЫЕ
    за всю беседу (так сказано и в документации stream-json). Токены вызова — сумма `usage` шагов этого
    вызова (на resume события приходят только для новых шагов); `result.usage` — запасной путь;
  * модель задаётся slug-ом из `agy models`; конфиг хранит имя/фрагмент («Gemini 4 Neon»), slug выбирается
    при запуске и закрепляется в state (исполнитель живёт в одной conversation серии). У моделей уровень
    рассуждений зашит в slug (`gemini-4-neon-high`, `claude-opus-5-5-medium`) — `--effort` для них не
    передаётся; для slug без уровня передаётся, а если CLI его отвергает — повтор без него (один раз на slug);
  * права — через `--settings` (JSON только этой сессии, в настройки пользователя не пишется):
    `toolPermission: always-proceed` + `permissions.deny`. Явный deny отдаёт модели `TOOL_ERROR`, и ход
    продолжается; а запрос разрешения (Ask) в headless обрывает ход пустым `response` и `denied_actions`.
    `--mode plan` для проверяющего НЕ используется: он дописывает к промпту системную команду `/plan`;
  * `--disable-slash-commands` — всегда: промпт, начинающийся с `/`, иначе выполнится как команда CLI;
  * квота подписки читается из `agy usage --json` (проценты и время сброса по группам моделей), а не
    угадывается по тексту ошибок: исчерпание превращается в «API Error: 429 usage limit reached …»,
    которое пайплайн уже умеет разбирать (остановка с временем сброса, `--wait-quota`, надзор).

Модуль — только stdlib; исключения и константы берёт у `core` (модуль duo_pipeline), чтобы не плодить
циклический импорт.
"""

from __future__ import annotations

import json
import os
import queue
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

EFFORT_ORDER = ("low", "medium", "high", "xhigh", "max")
EFFORT_TOKENS = frozenset(EFFORT_ORDER)
# один аргумент argv на Linux ограничен 128 КиБ (MAX_ARG_STRLEN): длинный промпт идёт через stdin
LARGE_PROMPT_BYTES = 100_000
ERROR_STATUS_RE = re.compile(r"\b([45]\d\d)\b")
BRIEF_KEYS = ("CommandLine", "AbsolutePath", "TargetFile", "FilePath", "Path", "SearchPath", "Query", "Pattern", "Url")
# slug из `agy models`: строчные ASCII; всё остальное в stdout (статус обёртки, «…») — шум
SLUG_RE = re.compile(r"[a-z0-9][a-z0-9._-]*")
# детерминированные ошибки окружения/настроек: повтор бессмыслен, надзор такие остановки не возобновляет
ENV_ERROR_RE = re.compile(
    r"authentication required|not authenticated|not logged in|(?:please|must) (?:log ?in|sign in)|login required"
    r"|invalid model selection|unknown setting|invalid setting|settings error|flag provided but not defined"
    r"|unknown flag|unknown shorthand flag|--settings:"
    # метка ошибок настройки локального моста сторонних моделей (нет ключа, чужой токен, запрещённый upstream)
    r"|bridge configuration error", re.IGNORECASE)
# похоже на исчерпание квоты — тогда сверяемся с `agy usage --json`, а не гадаем по тексту
QUOTA_HINT_RE = re.compile(r"quota|exhaust|rate.?limit|usage limit|\b429\b|credits|too many requests", re.IGNORECASE)
# служебные инструменты агента (планирование, сообщения, подагенты): это не чтение репозитория и в счётчик
# «проверяющий что-то читал» (guard пустого ревью) не идут
NON_INSPECTION_TOOLS = frozenset({
    "manage_task", "update_steps", "send_message", "schedule", "ask_question", "define_subagent", "invoke_subagent",
    "manage_subagents", "run_workflow", "swarm", "finish", "wait", "wait_5_seconds", "command_status",
    "ask_permission", "ask_custom_permission"})

# Права проверяющего. Явный deny даёт модели TOOL_ERROR (ход продолжается); правила — по категориям agy
# (`command|read_file|write_file|read_url|execute_url|download_url|mcp`). Живая проба: рабочий набор
# инструментов модели — read_file / write_file / edit_file / run_command / search_web (поиска по коду и
# листинга каталогов у agy нет), правило write_file(*) закрывает и edit_file.
REVIEWER_DENY_BASE = ("write_file(*)", "read_url(*)", "execute_url(*)", "download_url(*)", "mcp(*)")
REVIEWER_DENY_FILES = ("command(*)", *REVIEWER_DENY_BASE)
# эвристика, а не гарантия: правило command(X) сверяется с НАЧАЛОМ команды, поэтому `find . -delete`,
# `sed -n … -i`, `awk`, запись через `>` и интерпретаторы его обходят. Второй контур — git-снимок до/после ревью.
REVIEWER_SHELL_MUTATORS = (
    "rm", "rmdir", "mv", "cp", "dd", "tee", "touch", "mkdir", "ln", "chmod", "chown", "truncate", "install", "patch",
    "sed -i", "perl -i", "python", "python3", "node", "bash", "sh", "make", "pip", "npm", "curl", "wget",
    "git add", "git commit", "git checkout", "git switch", "git restore", "git reset", "git clean", "git stash",
    "git merge", "git rebase", "git apply", "git push", "git pull", "git fetch", "git am", "git cherry-pick",
    "git revert", "git rm", "git mv", "git tag", "git branch", "git worktree", "git config")
REVIEWER_DENY_SHELL = (*REVIEWER_DENY_BASE, *(f"command({m})" for m in REVIEWER_SHELL_MUTATORS))
REVIEWER_ACCESS = ("files", "shell", "none")
NATIVE_RULE_RE = re.compile(r"^(command|read_file|write_file|read_url|mcp|execute_url|download_url)\s*\(.*\)$")


def norm(s) -> str:
    """Имя модели без регистра и разделителей: `Claude Opus 5.5` и `claude-opus-5-5` → `claudeopus55`."""
    return re.sub(r"[^a-z0-9]+", "", str(s or "").lower())


def tokens(s) -> set[str]:
    return {t for t in re.split(r"[^a-z0-9]+", str(s or "").lower()) if t}


# метки режима рассуждений в имени модели: слот одной и той же модели, а не другая модель
MODE_TOKENS = EFFORT_TOKENS | {"thinking"}


def base_tokens(s) -> list[str]:
    """Токены имени модели по порядку, без уровней рассуждений: `gemini-4-neon-high` и «Gemini 4 Neon (High)» →
    [gemini, 4, neon]; `glm-5.3-flash` → [glm, 5, 3, flash]."""
    return [t for t in re.split(r"[^a-z0-9]+", str(s or "").lower()) if t and t not in MODE_TOKENS]


def same_model_name(a, b) -> bool:
    """Два имени — одна и та же модель (с точностью до уровня рассуждений и написания). Подстрока НЕ годится:
    `glm-5.3` входит в `glm-5.3-flash`, а это разные модели (и разные цены/лимиты)."""
    ta, tb = base_tokens(a), base_tokens(b)
    return bool(ta) and ta == tb


def parse_models(text: str) -> list[dict]:
    """Вывод `agy models`: строка = `slug<TAB или 2+ пробела>Отображаемое имя (уровень)`. Slug — строчные ASCII
    (`SLUG_RE`): всё прочее — шум stdout (обёртки CLI пишут туда статус маршрутизации вроде «[route] …», а
    «ready»/«ok» из одного слова иначе сошли бы за модель), многоточие-обрезка и пустые строки пропускаются.
    Если в выводе есть хоть одна двухколоночная строка, однословные строки отбрасываются целиком; без них
    (старый формат) однословная строка считается и slug-ом, и именем."""
    rows: list[tuple[dict, bool]] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        parts = re.split(r"\t|\s{2,}", line, maxsplit=1)
        slug = parts[0].strip()
        if not SLUG_RE.fullmatch(slug):
            continue
        two = len(parts) > 1 and bool(parts[1].strip())
        rows.append(({"slug": slug, "display": parts[1].strip() if two else slug}, two))
    if any(two for _, two in rows):
        rows = [r for r in rows if r[1]]
    return [m for m, _ in rows]


def slug_effort(m) -> str:
    """Уровень рассуждений, зашитый в slug/имя модели (`…-high`, «(Medium)»), либо ''."""
    slug = m["slug"] if isinstance(m, dict) else str(m)
    disp = m["display"] if isinstance(m, dict) else ""
    found = (tokens(slug) | tokens(disp)) & EFFORT_TOKENS
    return next(iter(sorted(found, key=EFFORT_ORDER.index)), "")


def pick_model(models: list[dict], want: str, effort: str) -> tuple[dict | None, list[dict]]:
    """Модель из списка по имени/фрагменту. Точное совпадение slug главнее; иначе кандидаты — те, чьё
    нормализованное имя содержит нормализованное `want`. Среди кандидатов с уровнем в slug: ровно запрошенный
    `effort`; нет такого — БЛИЖАЙШИЙ доступный (при равенстве — ниже, дешевле); без `effort` — вариант без
    уровня, затем medium. Кандидаты без уровней в slug (будущие модели) — первый по списку."""
    w = norm(want)
    if not w:
        return None, []
    for m in models:
        if norm(m["slug"]) == w:
            return m, [m]
    cands = [m for m in models if w in norm(m["slug"]) or w in norm(m["display"])]
    if not cands:
        return None, []
    levels = [(slug_effort(m), m) for m in cands]
    if effort in EFFORT_ORDER:
        for lv, m in levels:
            if lv == effort:
                return m, cands
        known = [(lv, m) for lv, m in levels if lv]
        if known:
            ei = EFFORT_ORDER.index(effort)
            best = min(known, key=lambda p: (abs(EFFORT_ORDER.index(p[0]) - ei), EFFORT_ORDER.index(p[0])))
            return best[1], cands
    else:
        for want_lv in ("", "medium"):
            for lv, m in levels:
                if lv == want_lv:
                    return m, cands
    return cands[0], cands


def effort_embedded(slug: str) -> bool:
    """Уровень рассуждений зашит в slug (`gemini-4-neon-high`) — отдельный `--effort` не нужен."""
    return bool(tokens(slug) & EFFORT_TOKENS)


def sibling_slug(models: list[dict], slug: str, effort: str) -> str | None:
    """Тот же модельный ряд с другим уровнем (`claude-opus-5-5-medium` → `claude-opus-5-5-low`), либо None."""
    base = tokens(slug) - EFFORT_TOKENS
    for m in models:
        if m["slug"] != slug and tokens(m["slug"]) - EFFORT_TOKENS == base and slug_effort(m["slug"]) == effort:
            return m["slug"]
    return None


def _str(v) -> str:
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    if isinstance(v, dict):
        for k in ("message", "error", "detail"):
            if v.get(k):
                return str(v[k])
    try:
        return json.dumps(v, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(v)


def _usage_tokens(core, d) -> dict:
    d = d if isinstance(d, dict) else {}
    return {"in": core._int0(d.get("input_tokens")), "out": core._int0(d.get("output_tokens")),
            "cache_read": core._int0(d.get("cache_read_tokens")), "cache_write": 0,
            "thinking": core._int0(d.get("thinking_tokens"))}


def price_for(prices, slug: str, display: str = "") -> dict | None:
    """Строка таблицы цен для модели: первая, у которой нормализованный `match` входит в slug/имя."""
    key = norm(slug) + "|" + norm(display)
    for row in prices or []:
        if isinstance(row, dict) and norm(row.get("match")) and norm(row["match"]) in key:
            return row
    return None


def cost_of(tok: dict, row: dict | None) -> float | None:
    """USD за вызов по таблице (цены — за 1 млн токенов). Нет строки таблицы — None (цена неизвестна)."""
    if not row:
        return None
    try:
        pin, pout = float(row.get("in") or 0.0), float(row.get("out") or 0.0)
        pcr = float(row.get("cache_read") if row.get("cache_read") is not None else row.get("in") or 0.0)
        pcw = float(row.get("cache_write") if row.get("cache_write") is not None else row.get("in") or 0.0)
    except (TypeError, ValueError):
        return None
    return (tok["in"] * pin + tok["out"] * pout + tok["cache_read"] * pcr + tok["cache_write"] * pcw) / 1_000_000.0


def translate_deny(rules, base: str | Path) -> tuple[list[str], list[str]]:
    """Правила `executor_deny` (синтаксис claude CLI) → правила `permissions.deny` agy.

    `Bash(X:*)`/`Bash(X)` → `command(X)` (agy сверяет с НАЧАЛОМ команды: как префиксное правило claude);
    `Read(P)` → `read_file(P)`; `Edit|Write|MultiEdit|NotebookEdit(P)` → `write_file(P)`; `WebFetch(domain:D)` →
    `read_url(D)`. Путь — абсолютный (относительный считается от `base`, `./` и `~` раскрываются), хвост `/**` и
    `/*` снимается: правило каталога действует на всё внутри (проверено живой пробой), а glob в середине пути
    agy не понимает. Правила уже в нативном синтаксисе agy проходят как есть. Непереводимое — во втором списке
    (оркестратор предупреждает, а не молчит)."""
    out: list[str] = []
    skipped: list[str] = []

    def path_rule(action: str, arg: str | None) -> str | None:
        p = (arg or "").strip()
        if p in ("", "*", "**"):
            return f"{action}(*)"
        p = re.sub(r"(?:/\*\*|/\*)+$", "", p)
        if re.search(r"[*?\[]", p):
            return None
        p = os.path.expanduser(p)
        return f"{action}({os.path.normpath(p if os.path.isabs(p) else os.path.join(str(base), p))})"

    for raw in rules or []:
        r = str(raw).strip()
        if not r:
            continue
        if NATIVE_RULE_RE.match(r):
            out.append(r)
            continue
        m = re.fullmatch(r"([A-Za-z_]+)(?:\((.*)\))?", r)
        rule = None
        if m:
            tool, arg = m.group(1), m.group(2)
            if tool == "Bash":
                a = re.sub(r"(?:\s*:\*|\s+\*)$", "", (arg or "").strip())
                rule = "command(*)" if a in ("", "*") else (None if "*" in a else f"command({a})")
            elif tool == "Read":
                rule = path_rule("read_file", arg)
            elif tool in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
                rule = path_rule("write_file", arg)
            elif tool == "WebFetch":
                dom = re.sub(r"^domain:", "", (arg or "").strip())
                rule = f"read_url({dom})" if dom and "*" not in dom else ("read_url(*)" if not arg else None)
        if rule:
            out.append(rule)
        else:
            skipped.append(r)
    return list(dict.fromkeys(out)), skipped


def _iso_epoch(s: str) -> float | None:
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def parse_usage(stdout: str) -> list[dict] | None:
    """Вывод `agy usage --json` → группы моделей: [{name, models:[имена], buckets:[{window, remaining, reset_epoch,
    reset_iso, name}]}]. Обёртка CLI может печатать перед JSON свои строки — берётся первая строка-объект. None —
    разобрать нельзя (формат/сбой): квота тогда просто неизвестна."""
    doc = None
    for line in (stdout or "").splitlines():
        s = line.strip()
        if s.startswith("{"):
            try:
                doc = json.loads(s)
                break
            except json.JSONDecodeError:
                continue
    try:
        groups = doc["command"]["data"]["groups"]
    except (TypeError, KeyError):
        return None
    out: list[dict] = []
    for g in groups if isinstance(groups, list) else []:
        if not isinstance(g, dict):
            continue
        desc = str(g.get("description") or "")
        names = [x.strip() for x in desc.split(":", 1)[1].split(",")] if ":" in desc else []
        buckets = []
        for b in g.get("buckets") or []:
            if not isinstance(b, dict):
                continue
            try:
                rem = float(b.get("remaining_fraction"))
            except (TypeError, ValueError):
                continue
            buckets.append({"window": str(b.get("window") or ""), "name": str(b.get("name") or ""), "remaining": rem,
                            "reset_iso": str(b.get("reset_time") or ""), "reset_epoch": _iso_epoch(b.get("reset_time"))})
        out.append({"name": str(g.get("name") or ""), "models": [n for n in names if n], "buckets": buckets})
    return out


class AgyClient:
    """Транспорт режимов на agy (expert | gemini | pair2): см. docstring модуля. Потокобезопасен так же, как ClaudeGlm
    (статистика вызова — в threading.local, общие множества и кэши — под замками)."""

    def __init__(self, core, cfg: dict, mode: str = "expert", *, routed: bool = False):
        self.core = core
        self.cfg = cfg
        self.mode = mode if mode in core.AGY_MODES else "expert"   # expert | gemini | pair2: имя секции конфига (модели, цены)
        self.exp = core.expert_cfg(cfg, self.mode)
        if routed:
            # маршрутизация (routing.py): модель и effort каждого вызова приходят ЯВНО из плана прогона; дефолты секции
            # режима (executor/reviewer.model/effort) не должны подставляться молча (утечка чужой модели/уровня), а
            # пустое имя — отказ (pick_model → EnvironmentProblem). Права, команда, цены, квоты — как у expert
            self.exp = json.loads(json.dumps(self.exp))
            for side in ("executor", "reviewer"):
                if isinstance(self.exp.get(side), dict):
                    self.exp[side]["model"] = ""
                    self.exp[side]["effort"] = ""
        self.usage_log: Path | None = None
        self._tls = threading.local()
        self._usage_warned = False
        self._lock = threading.Lock()               # кэш `agy models`
        self._mx = threading.Lock()                 # множества предупреждений/отказов --effort, накопители usage
        self._models: list[dict] | None = None
        self._no_effort: set[str] = set()           # slug-и, отвергшие --effort (повтор без него)
        self._warned: set[str] = set()              # разовые предупреждения (цена, подмена модели, правила)
        self._cum: dict[str, dict] = {}             # conversation_id → накопленные токены (запасной путь учёта)

    # --- статистика обращений к инструментам (guard пустого ревью) — тот же контракт, что у ClaudeGlm ---

    def reset_call_stats(self) -> None:
        self._tls.stats = {"tool_uses": 0, "tools": {}}

    def take_call_stats(self) -> dict:
        s = getattr(self._tls, "stats", None) or {"tool_uses": 0, "tools": {}}
        return {"tool_uses": int(s["tool_uses"]), "tools": dict(s["tools"])}

    def _count_tool_use(self, name: str) -> None:
        s = getattr(self._tls, "stats", None)
        if s is None:
            self.reset_call_stats()
            s = self._tls.stats
        s["tool_uses"] += 1
        s["tools"][name] = s["tools"].get(name, 0) + 1

    def take_call_meta(self) -> dict:
        return dict(getattr(self._tls, "meta", None) or {})

    def _warn_once(self, key: str, msg: str) -> None:
        with self._mx:
            if key in self._warned:
                return
            self._warned.add(key)
        print(msg, flush=True)

    # --- запуск CLI и модели ---

    def argv0(self) -> list[str]:
        raw = os.path.expanduser(str(self.exp["agy"].get("command") or "agy"))
        try:
            parts = shlex.split(raw)
        except ValueError:
            parts = [raw]
        return parts or ["agy"]

    def env_problem(self) -> str | None:
        """None — CLI запустится; иначе — понятная причина (до первого вызова модели)."""
        name = self.argv0()[0]
        found = shutil.which(name)
        if not found:
            return (f"не найден `{name}` (expert.agy.command): установи Antigravity CLI и войди в аккаунт либо "
                    f"укажи команду/путь в машинном слое конфига")
        return None

    def _env(self) -> dict:
        env = dict(os.environ)
        env["NO_COLOR"] = "1"
        return env

    def list_models(self) -> list[dict]:
        with self._lock:
            if self._models is not None:
                return self._models
        core = self.core
        cmd = self.argv0() + ["models"]
        tmo = float(self.exp["agy"].get("models_timeout_sec") or 60)
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=tmo, env=self._env(), check=False)
        except FileNotFoundError as e:
            raise core.EnvironmentProblem(self.env_problem() or f"не удалось запустить `{cmd[0]}`: {e}") from e
        except subprocess.TimeoutExpired as e:
            raise core.EnvironmentProblem(f"`{' '.join(cmd)}` не ответил за {tmo:g} с") from e
        models = parse_models(p.stdout)
        if p.returncode != 0 or not models:
            tail = (p.stderr or p.stdout or "").strip()[:200]
            raise core.EnvironmentProblem(f"`{' '.join(cmd)}` не вернул список моделей (rc={p.returncode}): {tail}")
        with self._lock:
            self._models = models
        return models

    def resolve(self, side: str, want: str = "", effort: str = "") -> dict:
        """Модель роли (`executor`|`reviewer`) → {slug, display, effort, level, candidates}. `want` — переопределение
        имени (флаг `--executor-model`), `effort` — переопределение уровня (повтор после output_limit); `level` —
        уровень, который реально несёт выбранный slug (может отличаться от запрошенного: берётся ближайший).
        Не найдена — EnvironmentProblem со списком доступных slug-ов."""
        rs = self.exp["executor" if side == "executor" else "reviewer"]
        name = str(want or rs.get("model") or "")
        effort = str(effort or rs.get("effort") or "")
        models = self.list_models()
        entry, cands = pick_model(models, name, effort)
        if entry is None:
            avail = ", ".join(m["slug"] for m in models[:12])
            raise self.core.EnvironmentProblem(
                f"модель {name!r} ({self.mode}.{'executor' if side == 'executor' else 'reviewer'}.model) не найдена в "
                f"`agy models`; доступны: {avail}{', …' if len(models) > 12 else ''}")
        return {"slug": entry["slug"], "display": entry["display"], "effort": effort, "level": slug_effort(entry),
                "candidates": [c["slug"] for c in cands]}

    def preflight(self, executor_want: str = "") -> list[str]:
        """Предполётная проверка: CLI есть, обе модели разрешаются (исполнитель — по `executor_want`: закреплённый в
        серии slug или флаг `--executor-model`, иначе по конфигу). Возврат — строки для журнала; проблема —
        EnvironmentProblem (серия не меняется)."""
        problem = self.env_problem()
        if problem:
            raise self.core.EnvironmentProblem(problem)
        lines = []
        for side, label in (("executor", "исполнитель"), ("reviewer", "проверяющий")):
            r = self.resolve(side, executor_want if side == "executor" else "")
            extra = f" (кандидатов {len(r['candidates'])}: {', '.join(r['candidates'][:4])})" if len(r["candidates"]) > 1 else ""
            if r["effort"] and r["level"] and r["level"] != r["effort"]:
                extra += f" (уровень {r['effort']} недоступен — ближайший {r['level']})"
            lines.append(f"{label}: {r['slug']} — {r['display']}{extra}")
        return lines

    def _same_model(self, seen: str, want: str) -> bool:
        a, b = norm(seen), norm(want)
        if not a or not b or a == b or same_model_name(seen, want):
            return True
        for m in self._models or []:
            names = {norm(m["slug"]), norm(m["display"])}
            if a in names and b in names:
                return True
        return False

    # --- квота подписки (`agy usage --json`) ---

    def usage_snapshot(self) -> list[dict] | None:
        """Квота подписки по группам моделей; None — не удалось (нет команды/сбой/формат). Не бросает."""
        cmd = self.argv0() + ["usage", "--json"]
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, env=self._env(), check=False,
                               timeout=float(self.exp["agy"].get("usage_timeout_sec") or 20))
        except (OSError, subprocess.TimeoutExpired, ValueError):
            return None
        return parse_usage(p.stdout) if p.returncode == 0 else None

    @staticmethod
    def quota_group(groups: list[dict] | None, display: str, slug: str = "") -> dict | None:
        """Группа квоты, в которую входит модель (по имени без уровня: «Claude Opus 5.5 (Low)» → «Claude Opus 5.5»)."""
        base = norm(re.sub(r"\s*\([^)]*\)\s*$", "", display or ""))
        for g in groups or []:
            names = {norm(n) for n in g.get("models") or []}
            if (base and base in names) or (slug and norm(slug) in names):
                return g
        return None

    def quota_lines(self, executor_want: str = "") -> list[str]:
        """Строки для журнала предполёта: остатки по группам обеих ролей (исполнитель — по `executor_want`: закреплённый
        slug или флаг `--executor-model`, как в preflight); пусто — квота недоступна."""
        groups = self.usage_snapshot()
        if not groups:
            return []
        lines, seen = [], set()
        for side in ("executor", "reviewer"):
            try:
                r = self.resolve(side, executor_want if side == "executor" else "")
            except self.core.EnvironmentProblem:
                continue
            g = self.quota_group(groups, r["display"], r["slug"])
            if not g or g["name"] in seen:
                continue
            seen.add(g["name"])
            parts = []
            for b in g["buckets"]:
                mark = f"{b['remaining'] * 100:.0f}%"
                if b["remaining"] <= 0.005:
                    mark += f" — ИСЧЕРПАНО до {b['reset_iso']}" if b["reset_iso"] else " — ИСЧЕРПАНО (agy не назвал время сброса)"
                parts.append(f"{b['window']} {mark}")
            lines.append(f"квота «{g['name']}»: " + ", ".join(parts))
        return lines

    def _quota_text(self, slug: str, err: str, force: bool = False) -> str | None:
        """Ошибка вызова похожа на квоту → сверка с `agy usage --json`: исчерпанное окно группы модели даёт текст
        «API Error: 429 usage limit reached … reset at <ISO>» (его разбирает классификатор пайплайна); иначе None.
        `force` — не требовать намёка на квоту в тексте ошибки: настоящий CLI при исчерпании окна не обязан сказать
        об этом словами (падает без result-событием, молчит до отсечки по тишине, отдаёт ERROR без текста), а при
        исчерпанном окне группы любой вызов её модели заведомо не пройдёт — решает снимок `agy usage`, а не текст."""
        if not force and not QUOTA_HINT_RE.search(err or ""):
            return None
        if slug.lower().startswith("glm-"):
            # модели z.ai вне подписки Antigravity: в `agy usage` у них группы нет (зря гонять CLI с его
            # предполётом), а исчерпание квоты провайдер сообщает прямо в тексте ошибки (код 1308) — его разбирает
            # классификатор пайплайна
            return None
        groups = self.usage_snapshot()
        display = next((m["display"] for m in (self._models or []) if m["slug"] == slug), "")
        g = self.quota_group(groups, display, slug)
        if not g:
            return None
        dead = [b for b in g["buckets"] if b["remaining"] <= 0.005]
        if not dead:
            return None
        last = max(dead, key=lambda b: b["reset_epoch"] or 0.0)
        wins = ", ".join(b["window"] for b in dead)
        said = (err or "").strip()[:120] or "без пояснения"
        # у исчерпанного окна `5h` agy может не называть `reset_time` (замер 14.12.2026): метки нет — так и пишем,
        # а не «reset at » с пустотой; пайплайн остановится без времени сброса (решает человек)
        when = (f"Your limit will reset at {last['reset_iso']}" if last["reset_iso"]
                else "agy не назвал время сброса окна")
        return f"API Error: 429 usage limit reached ({g['name']}: окно {wins} исчерпано; agy: {said}). {when}"

    def _quota_exit(self, meta: dict, slug: str, err: str, conv: str | None, cost: float):
        """Неуспешный вызов (`status=ERROR`, падение без result-события, отсечка по тишине) при исчерпанном окне
        квоты группы модели — НЕ транспортный сбой: вместо исключения отдаётся текст «API Error: 429 usage limit
        reached … reset at …», по которому пайплайн останавливается со временем сброса (halt `transport`/`cause=quota`,
        без пауз-повторов и без расхода `max_resumes` надзора). None — квота в порядке/неизвестна: ошибка прежняя."""
        text = self._quota_text(slug, err, force=True)
        if not text:
            return None
        meta["is_error"] = True
        meta["api_error_status"] = 429
        return text, conv, cost

    # --- права и параметры вызова ---

    def _deny_rules(self, side: str, cwd) -> list[str]:
        """Правила `permissions.deny` для роли (см. docstring модуля). Пусто — `--settings` не передаётся."""
        ag = self.exp["agy"]
        core = self.core
        if side == "reviewer":
            access = str(ag.get("reviewer_access") or "files")
            if access == "none":
                return []
            base = REVIEWER_DENY_SHELL if access == "shell" else REVIEWER_DENY_FILES
            native, _ = translate_deny(ag.get("reviewer_deny") or [], cwd or Path.cwd())
            return list(dict.fromkeys([*base, *native]))
        common = core.executor_deny_rules(self.cfg)
        native, skipped = translate_deny([*common, *(ag.get("executor_deny") or [])], cwd or Path.cwd())
        for r in skipped:
            self._warn_once(f"deny:{r}", f"    ВНИМАНИЕ: правило executor_deny {r!r} не переводится в правила agy "
                                         f"(глоб в середине пути/неизвестный инструмент) — НЕ действует")
        return native

    def permission_summary(self, cwd=None) -> list[str]:
        """Строки для журнала предполёта: что запрещено исполнителю и проверяющему (и что не переведено)."""
        ag = self.exp["agy"]
        base = cwd or self.cfg.get("repo") or Path.cwd()
        lines = []
        rev = str(ag.get("reviewer_access") or "files")
        n = len(self._deny_rules("reviewer", base))
        lines.append({"files": f"проверяющий: только чтение файлов по пути (deny: {n} правил — команды, запись, веб, mcp)",
                      "shell": f"проверяющий: чтение + команды shell, мутации под эвристическим запретом (deny: {n} правил); "
                               f"возврат правок — git-снимок до/после ревью",
                      "none": "проверяющий: права не ограничиваются оркестратором (expert.agy.reviewer_access=none)"}[rev])
        common = self.core.executor_deny_rules(self.cfg)
        native, skipped = translate_deny([*common, *(ag.get("executor_deny") or [])], base)
        lines.append(f"исполнитель: {len(native)} запретов agy из executor_deny"
                     + (f"; не переведено {len(skipped)}: {', '.join(skipped)[:160]}" if skipped else ""))
        return lines

    def _settings_arg(self, side: str, cwd) -> str:
        deny = self._deny_rules(side, cwd)
        if not deny:
            return ""
        return json.dumps({"toolPermission": "always-proceed", "permissions": {"deny": deny}}, ensure_ascii=False)

    # --- вызов модели ---

    def _target(self, side: str, model: str, effort: str) -> tuple[str, str, str]:
        """(slug, значение --effort или "", эффективный уровень для журнала). Закреплённый slug берётся как есть,
        без него — по конфигу роли; override `effort` (повтор после output_limit) выбирает slug того же ряда с
        нужным уровнем, а для slug без уровня уходит флагом."""
        core = self.core
        rs = self.exp["executor" if side == "executor" else "reviewer"]
        override = effort if effort in core.EFFORT_LEVELS else ""
        if model:
            slug, eff = model, override or str(rs.get("effort") or "")
            if override and effort_embedded(slug) and slug_effort(slug) != override:
                sib = sibling_slug(self.list_models(), slug, override)
                if sib:
                    slug = sib
        else:
            r = self.resolve(side, effort=override)
            slug, eff = r["slug"], override or r["effort"]
        embedded = slug_effort(slug)
        with self._mx:
            rejected = slug in self._no_effort
        cli = "" if (eff not in core.EFFORT_LEVELS or embedded or rejected) else eff
        return slug, cli, embedded or cli

    def _build_cmd(self, slug: str, eff: str, side: str, resume: str | None, prompt: str, use_stdin: bool,
                   cwd=None) -> list[str]:
        ag = self.exp["agy"]
        cmd = self.argv0() + ["--model", slug]           # --model до -p: порядок закреплён тестом
        if eff:
            cmd += ["--effort", eff]
        cmd += [str(a) for a in (ag.get("executor_args" if side == "executor" else "reviewer_args") or [])]
        settings = self._settings_arg(side, cwd)
        if settings:
            cmd += ["--settings", settings]
        cmd.append("--disable-slash-commands")           # промпт с `/…` не должен выполниться как команда CLI
        if resume:
            cmd += ["--conversation", resume]
        cmd += ["--output-format", "stream-json"]
        if use_stdin:
            cmd += ["--input-format", "stream-json"]
        else:
            cmd += ["-p", prompt]
        return cmd

    def call(
        self,
        prompt: str,
        *,
        mode: str = "plan",                 # plan (проверяющий) | full (исполнитель)
        resume_session: str | None = None,
        timeout: int = 420,                 # секунды ТИШИНЫ (как у ClaudeGlm), не общее время
        cwd: Path | None = None,
        tag: str = "",
        role: str = "",                     # executor | reviewer | chairman
        persona: str = "",
        model: str = "",                    # закреплённый slug исполнителя
        effort: str = "",
        env_extra: dict | None = None,      # для совместимости с ClaudeGlm: agy переменных окружения не принимает
    ) -> tuple[str, str | None, float]:
        side = "executor" if (role == "executor" or (not role and mode == "full")) else "reviewer"
        # итог предыдущего вызова потока не просачивается в этот; attempt_* — ФАКТИЧЕСКИЕ slug и уровень попытки
        # (диспетчер маршрутизации пишет их в журнал вызовов; аддитивно, ход серии не затрагивает)
        self._tls.meta = {}
        slug, eff, level = self._target(side, model, effort)
        use_stdin = len(prompt.encode("utf-8")) > LARGE_PROMPT_BYTES
        idle = max(float(timeout or 0), float(self.exp["agy"].get("idle_min_sec") or 0))
        retried = False
        while True:
            cmd = self._build_cmd(slug, eff, side, resume_session, prompt, use_stdin, cwd)
            self._tls.meta = {"attempt_model": slug, "attempt_effort": level}
            try:
                run = self._stream(cmd, prompt=prompt if use_stdin else None, cwd=cwd, idle=idle, slug=slug)
            finally:
                m = getattr(self._tls, "meta", None)
                if isinstance(m, dict):
                    m["attempt_model"], m["attempt_effort"] = slug, level
            res = run["result"] or {}
            err = _str(res.get("error"))
            if (eff and not retried and str(res.get("status") or "") == "ERROR"
                    and re.search(r"effort", err, re.IGNORECASE)):
                # CLI отверг --effort для этой модели: не падать, а один раз повторить без него (slug запомнен)
                with self._mx:
                    self._no_effort.add(slug)
                print(f"    agy: модель {slug} не принимает --effort ({err[:100]}) — повтор без него", flush=True)
                eff, level, retried = "", "", True
                continue
            break
        return self._finish(run, slug=slug, eff=level, side=side, tag=tag, role=role, persona=persona,
                            mode=mode, resume=resume_session, idle=idle)

    @staticmethod
    def _kill_tree(proc) -> None:
        """Убить процесс CLI со всеми потомками (он запущен в своей сессии: pgid == pid). Обёртка оператора без
        `exec` иначе оставляет `agy` сиротой, и тот продолжает править дерево рядом с повтором/ревьюером."""
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.kill()
            except OSError:
                pass

    def _stream(self, cmd: list[str], *, prompt: str | None, cwd, idle: float, slug: str) -> dict:
        """Один запуск CLI: читает NDJSON-поток, считает инструменты, возвращает свод событий."""
        core = self.core
        try:
            proc = subprocess.Popen(
                cmd, cwd=cwd, env=self._env(), start_new_session=True,
                stdin=subprocess.PIPE if prompt is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
            )
        except FileNotFoundError as e:
            if str(e.filename) != str(cmd[0]):
                raise                                          # нет каталога cwd и т.п. — не «окружение agy»
            raise core.EnvironmentProblem(self.env_problem() or f"не удалось запустить `{cmd[0]}`: {e}") from e
        out_q: queue.Queue[str | None] = queue.Queue()
        err_buf: list[str] = []

        def reader():
            try:
                for line in proc.stdout:
                    out_q.put(line)
            finally:
                out_q.put(None)

        def err_reader():
            try:
                for line in proc.stderr:
                    if sum(map(len, err_buf)) < 20000:
                        err_buf.append(line)
            except (OSError, ValueError):
                pass

        def writer():
            try:
                msg = {"event": "user", "message": {"content": prompt}}
                proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
                proc.stdin.flush()
            except (OSError, ValueError):
                pass
            finally:
                try:
                    proc.stdin.close()                         # конец ввода — CLI завершит ход и выйдет
                except (OSError, ValueError):
                    pass

        threading.Thread(target=reader, daemon=True).start()
        err_thread = threading.Thread(target=err_reader, daemon=True)
        err_thread.start()
        if prompt is not None:
            threading.Thread(target=writer, daemon=True).start()

        run: dict = {"conv": None, "init_model": "", "result": None, "idle_killed": False, "rc": None,
                     "stderr": "", "steps_usage": {}, "texts": {}, "order": [], "tail_from": 0,
                     "tool_errors": [], "tool_steps": set(), "messages": 0}
        meta = {"stop_reason": None, "is_error": False, "api_error_status": None, "subtype": None,
                "terminal_reason": None, "num_turns": None, "thinking_chars": 0, "messages": 0,
                "thinking_tokens_peak": 0, "tail_msgs": [], "transport": "agy"}
        self._tls.meta = meta
        last_activity = call_started = last_print = time.time()

        def beat(now: float) -> None:
            nonlocal last_print
            if now - last_print < core.TRANSPORT_HEARTBEAT_SEC:
                return
            print(f"    … жду ответ модели (agy): без вывода {int(now - last_print)} с, "
                  f"тишина потока {int(now - last_activity)} с (отсечка по тишине {idle:g} с)", flush=True)
            last_print = now

        try:
            while True:
                try:
                    line = out_q.get(timeout=core.TRANSPORT_POLL_SEC)
                except queue.Empty:
                    if proc.poll() is not None:
                        break
                    now = time.time()
                    if now - last_activity > idle:
                        run["idle_killed"] = True
                        self._kill_tree(proc)
                        break
                    beat(now)
                    continue
                if line is None:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue                             # шум обёртки в stdout — не активность модели
                if not isinstance(ev, dict):
                    continue
                last_activity = time.time()
                beat(last_activity)
                name = ev.get("event")
                body = ev.get(name) if isinstance(ev.get(name), dict) else {}
                if ev.get("conversation_id") or body.get("conversation_id"):
                    run["conv"] = ev.get("conversation_id") or body.get("conversation_id")
                if name == "init":
                    run["init_model"] = _str(body.get("model"))
                    self._check_model(run["init_model"], slug, proc)
                elif name == "step_update":
                    last_print = self._on_step(body, run, meta, call_started, last_print)
                elif name == "result":
                    run["result"] = body
                    if body.get("conversation_id"):
                        run["conv"] = body["conversation_id"]
                    # результат хода получен; CLI в режиме -p завершится сам. В stdin-режиме закрытие ввода уже сделано
                    break
        except BaseException:
            self._kill_tree(proc)                            # Ctrl-C/SystemExit: процесс в своей сессии сам не получит сигнал
            raise
        try:
            run["rc"] = proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self._kill_tree(proc)
            try:
                run["rc"] = proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                run["rc"] = proc.poll()
        err_thread.join(timeout=2)                         # хвост stderr дочитывается после выхода процесса
        run["stderr"] = "".join(err_buf)
        run["started"], run["ended"] = call_started, time.time()
        return run

    def _check_model(self, seen: str, want: str, proc) -> None:
        """`init.model` против запрошенного slug. Режим expert.agy.verify_model: off | warn (по умолчанию) |
        strict (остановить процесс и отказать: «молчаливой подмены модели» быть не должно)."""
        mode = str(self.exp["agy"].get("verify_model") or "warn")
        if mode == "off" or not seen or self._same_model(seen, want):
            return
        msg = f"agy сообщает модель {seen!r}, запрошена {want!r}"
        if mode == "strict":
            self._kill_tree(proc)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            raise self.core.EnvironmentProblem(msg + " (expert.agy.verify_model=strict)")
        self._warn_once(f"model:{want}", f"    ВНИМАНИЕ: {msg} — проверь `agy models` (имя в init может быть другим форматом)")

    def _on_step(self, su: dict, run: dict, meta: dict, call_started: float, last_print: float) -> float:
        st, state = su.get("step_type"), su.get("state")
        idx = su.get("step_index")
        if isinstance(su.get("usage"), dict) and state == "DONE" and idx is not None:
            run["steps_usage"][idx] = su["usage"]
            meta["thinking_tokens_peak"] = max(int(meta.get("thinking_tokens_peak") or 0),
                                               self.core._int0(su["usage"].get("thinking_tokens")))
        if st == "agent_response":
            delta = su.get("text_delta") or ""
            if idx not in run["texts"]:
                run["texts"][idx] = ""
                run["order"].append(idx)
                run["messages"] += 1
                meta["messages"] += 1
            run["texts"][idx] += str(delta)
        elif st == "tool" and state in ("DONE", "ERROR") and idx not in run["tool_steps"]:
            # упавший/отклонённый инструмент приходит со state=ERROR (DONE для него не бывает — проба agy 1.5.30)
            run["tool_steps"].add(idx)
            run["tail_from"] = len(run["order"])             # всё до инструмента — реплики по ходу, не ответ
            info = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
            name = str(su.get("tool_name") or info.get("name") or "?")
            terr = info.get("error") or ({"message": "tool step ERROR"} if state == "ERROR" else None)
            if not terr and name not in NON_INSPECTION_TOOLS:
                # отказанный/упавший вызов (запрет правилом, запрос разрешения в headless) — НЕ чтение: иначе
                # проверяющий, которому всё запретили, прошёл бы guard пустого ревью и выдал ACCEPT вслепую
                self._count_tool_use(name)
            params = info.get("parameters") if isinstance(info.get("parameters"), dict) else {}
            brief = ""
            for k in BRIEF_KEYS:
                if params.get(k):
                    brief = str(params[k])
                    break
            if not brief:
                brief = next((str(v) for v in params.values() if isinstance(v, str) and v), "")
            if terr:
                run["tool_errors"].append(f"{name}: {_str(terr)[:160]}")
            el = int(time.time() - call_started)
            n_calls = self.take_call_stats()["tool_uses"]
            print(f"    · [{el // 60:02d}:{el % 60:02d} #{n_calls}] {name}({brief[:80]})"
                  f"{' — ОШИБКА/ОТКАЗ' if terr else ''}", flush=True)
            return time.time()
        return last_print

    def _call_tokens(self, run: dict, res: dict | None, conv: str | None, resume: str | None) -> tuple[dict, str]:
        """Токены ИМЕННО этого вызова. `result.usage` при `--conversation` накопительный за всю беседу, поэтому
        первичен счёт по шагам (на resume CLI присылает события только новых шагов); без шагов — разность
        `result.usage` с прежним накопленным значением этой беседы (если оно известно в процессе), иначе —
        накопленное как есть (источник `result_cumulative`: возможен пересчёт, журнал это помечает)."""
        core = self.core
        keys = ("input_tokens", "output_tokens", "thinking_tokens", "cache_read_tokens")
        res_usage = (res or {}).get("usage")
        cum = _usage_tokens(core, res_usage) if isinstance(res_usage, dict) and res_usage else None
        prev = None
        if conv:
            with self._mx:
                prev = self._cum.get(conv)
                if cum is not None:
                    self._cum[conv] = cum
        if run["steps_usage"]:
            raw = {k: sum(core._int0(u.get(k)) for u in run["steps_usage"].values()) for k in keys}
            return _usage_tokens(core, raw), "steps"
        if cum is None:
            return _usage_tokens(core, {}), "none"
        turns = core._int0((res or {}).get("num_turns"))
        if resume or turns > 1:
            if prev is not None and all(cum[k] >= prev[k] for k in ("in", "out", "cache_read", "thinking")):
                return {k: cum[k] - prev[k] for k in cum}, "result_delta"
            return cum, "result_cumulative"
        return cum, "result"

    def _finish(self, run: dict, *, slug: str, eff: str, side: str, tag: str, role: str, persona: str,
                mode: str, resume: str | None, idle: float) -> tuple[str, str | None, float]:
        core = self.core
        meta = getattr(self._tls, "meta", None) or {}
        res = run["result"]
        conv = run["conv"] or resume
        tok, usage_src = self._call_tokens(run, res, conv, resume)
        display = next((m["display"] for m in (self._models or []) if m["slug"] == slug), "")
        row = price_for(self.exp.get("prices"), slug, display)
        cost = cost_of(tok, row)
        if cost is None:
            cost = 0.0
            self._warn_once(f"price:{slug}",
                            f"    {self.mode}.prices: для {slug} нет строки таблицы цен — токены считаются, цена = $0 "
                            f"(добавь строку с match, входящим в имя модели)")
        started = float(run.get("started") or time.time())
        wall_ms = int((float(run.get("ended") or time.time()) - started) * 1000)
        # result.duration_seconds накопительный за беседу (включает паузы между ходами): берём не больше стенного
        dur_ms = int(float((res or {}).get("duration_seconds") or 0.0) * 1000)
        dur_ms = min(dur_ms, wall_ms) if dur_ms else wall_ms

        def ledger(outcome: str) -> None:
            """Строка журнала вызовов (`transcripts/_usage.jsonl`). Никогда не бросает: учёт не роняет серию."""
            if self.usage_log is None:
                return
            try:
                rec = {"v": 1, "ts": datetime.now().isoformat(timespec="seconds"), "epoch": round(started, 3),
                       "role": role, "persona": persona, "tag": tag, "alias": slug, "model": slug,
                       "effort": eff, "mode": mode, "transport": "agy",
                       "models": {slug: {"in": tok["in"], "out": tok["out"], "cache_read": tok["cache_read"],
                                         "cache_write": 0, "cost_usd": round(cost, 6),
                                         "thinking": tok["thinking"]}},
                       "cost_usd": round(cost, 6), "cost_known": row is not None, "usage_src": usage_src,
                       "duration_ms": dur_ms, "wall_ms": wall_ms, "num_turns": core._int0((res or {}).get("num_turns")),
                       "ok": outcome == "result", "outcome": outcome, "session_id": conv}
                err = core.append_usage_record(self.usage_log, rec)
            except Exception as e:                          # учёт не должен ронять серию
                err = f"{type(e).__name__}: {e}"
            if err and not self._usage_warned:
                self._usage_warned = True
                print(f"ЖУРНАЛ ВЫЗОВОВ: не пишется ({err}); на ход серии не влияет, дашборд не увидит токены",
                      file=sys.stderr, flush=True)

        stderr = run["stderr"].strip()
        if run["idle_killed"] and res is None:
            ledger("idle_kill")
            # CLI, упёршийся в исчерпанное окно квоты, может молча ждать сброса (или повторять запрос) — тишина до
            # отсечки; повторы по 30/60/120 с тут бесполезны: сверяемся со снимком квоты
            quota = self._quota_exit(meta, slug, f"тишина потока {idle:g} с (процесс убит по отсечке)", conv, cost)
            if quota:
                return quota
            raise core.ClaudeTransportError(
                f"таймаут неактивности {idle:g}s (нет событий stream-json от agy; процесс убит)",
                session_id=conv, cost=cost)
        if res is None:
            ledger("no_result")
            if ENV_ERROR_RE.search(stderr):
                # плохой флаг/настройка/вход в аккаунт: повтор упадёт так же — это окружение, а не транспорт
                raise core.EnvironmentProblem(f"agy отказал в запуске (rc={run['rc']}): {stderr[:300]}")
            quota = self._quota_exit(meta, slug, stderr, conv, cost)       # упал из-за квоты, не сказав об этом словами
            if quota:
                return quota
            raise core.ClaudeTransportError(f"agy завершился без result-события (rc={run['rc']}): {stderr[:300]}",
                                            session_id=conv, cost=cost)
        status = str(res.get("status") or "")
        resp = str(res.get("response") or "")
        err = _str(res.get("error")) or (stderr[:300] if status != "SUCCESS" else "")
        denied = [d for d in (res.get("denied_actions") or []) if isinstance(d, dict)]
        order = run["order"]
        tail = [run["texts"][i] for i in order[run["tail_from"]:] if run["texts"].get(i, "").strip()]
        meta["tail_msgs"] = tail
        meta.update({"subtype": status.lower(), "num_turns": res.get("num_turns"),
                     "stop_reason": "end_turn" if status == "SUCCESS" else status.lower(),
                     "tool_errors": list(run["tool_errors"])[:5], "denied_actions": denied[:5],
                     "conversation_id": conv, "tokens": tok, "cost_known": row is not None})
        if run["tool_errors"]:
            print(f"    agy: {len(run['tool_errors'])} вызов(ов) инструментов с ошибкой/отказом "
                  f"(первый: {run['tool_errors'][0]}); запреты по правилам — штатно, запросы разрешений — см. "
                  f"expert.agy.*_access/*_deny/*_args", flush=True)
        if status == "SUCCESS":
            if denied and not resp.strip():
                # запрос разрешения в headless не обслуживается: ход оборван пустым ответом. Повтор тот же и платный
                # (3 ретрая с полным контекстом) — останавливаем сразу и с точной причиной
                ledger("denied")
                what = ", ".join(str(d.get("action") or d.get("display_name") or "?") for d in denied[:5])
                raise core.EnvironmentProblem(
                    f"agy: ход оборван — инструмент запросил разрешение ({what}), а headless-режим его не выдаёт "
                    f"(denied_actions). Добавь правило разрешения в настройки agy либо поправь expert.agy.* "
                    f"(reviewer_access/executor_args). {stderr[:200]}")
            text = resp if resp.strip() else (tail[-1] if tail else "")
            ledger("result")
            return text, conv, cost
        if status == "ERROR":
            if resume and re.search(r"conversation|resume|not found", err, re.IGNORECASE) and not resp.strip():
                ledger("result_error")
                raise core.ClaudeTransportError(f"resume сессии не удался: {err[:200]}", session_id=conv, cost=cost)
            if ENV_ERROR_RE.search(err):
                ledger("env_error")
                raise core.EnvironmentProblem(f"agy: {err[:240]}")
            m = ERROR_STATUS_RE.search(err)
            meta["is_error"] = True
            meta["api_error_status"] = int(m.group(1)) if m else None
            ledger("result_error")
            quota = self._quota_exit(meta, slug, err, conv, cost)
            if quota:
                return quota
            return f"API Error: {err or 'agy вернул status=ERROR без текста ошибки'}", conv, cost
        if resp.strip():
            ledger("result")
            return resp, conv, cost
        ledger("result_error")
        quota = self._quota_exit(meta, slug, err, conv, cost)
        if quota:
            return quota
        hint = " (ждёт разрешения/ввода — см. expert.agy.executor_args/reviewer_access)" if status == "WAITING" else ""
        raise core.ClaudeTransportError(f"agy завершился со статусом {status}{hint}: {err[:200]}",
                                        session_id=conv, cost=cost)
