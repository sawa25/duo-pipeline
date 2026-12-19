"""Транспорт Codex CLI (`codex exec --json`): третий харнесс — проверяющий (reviewer/chairman) в сериях pair/duo.

Что здесь есть: чистый декодер потока событий (`StreamDecoder`), накопительный учёт токенов нитей (`UsageBook`) и
клиент `CodexClient` с тем же контрактом, что `ClaudeGlm`/`AgyClient`: `call(...) -> (text, session_id, cost)`,
`reset_call_stats/take_call_stats/take_call_meta`, `usage_log`, классы ошибок `core.EnvironmentProblem` /
`core.ClaudeTransportError`, продолжение сессии по `thread_id`, `list_models/resolve` (каталог моделей CLI без вызова
модели). Фабрика зарегистрирована в `routing.DRIVER_FACTORIES["codex"]`; к сериям допущен проверяющим
(`routing.PLAN_DRIVERS`, «волна 1»). Роль исполнителя не поддерживается — отказ по построению.

Формат потока снят живыми пробами Codex CLI 0.177.4 (docs/CODEX-WAVE0-REPORT.md, docs/CODEX-WAVE1-REPORT.md; фикстуры —
tests/fixtures/codex):
  * события — целые JSONL-строки: `thread.started{thread_id}`, `turn.started`, `item.started|completed{item}`,
    `error{message}`, `turn.completed{usage}`, `turn.failed{error{message}}`; типы items — `agent_message{text,phase}`
    (phase = commentary | final_answer), `command_execution{command,aggregated_output,exit_code,status}`, `error`.
    `item.updated` живьём НЕ наблюдался: декодер обрабатывает его осторожно (как незавершённость item, но не как
    сообщение), формат — гипотеза;
  * ОТВЕТОМ считается только сообщение с явным `phase == "final_answer"` в ходе, завершённом `turn.completed`.
    Промежуточный текст, код выхода процесса (0 бывает и без терминала, 1 — и у `turn.failed`, и у аварийного выхода
    обёртки), оборванная строка — НЕ успех;
  * `turn.completed.usage` НАКОПИТЕЛЕН по нити (четыре точки одной нити, живьём): вызов считает дельту
    нормализованного вектора токенов (`UsageBook`); цена — по таблице `codex.prices`, `cost_exact` — «арифметика точна
    при принятых гипотезах учёта», а не подтверждённый расход;
  * поток не называет фактическую модель и уровень рассуждений: `-m` всегда явный, флаги политики одобрений и effort
    передаются через `-c` (верхнеуровневый `-a` перед `exec` в пробе 9 предупреждение о политике нити не снял, а `-c
    approval_policy` снял — берём проверенное; `--ephemeral` не используется: возобновить такую нить не удалось — причина
    одной пробой не отделена от обрыва процесса). Применение флагов по потоку не наблюдаемо —
    `*_observed=false` в `take_call_meta()`;
  * строгость разбора (fail-closed): граница строки stdout — только `\n` (одинокий `\r` не делит поток на события);
    строка длиннее `MAX_LINE_CHARS`, начинающаяся с `{`, — `protocol_error` (потерянное событие могло аннулировать финал),
    иная — шум (`bad_json`); `thread_id` — UUID в нижнем регистре (как во всех полученных `thread.started`), иное — `protocol_error`; `item.*` без объекта
    `item` — `protocol_error`; поток, закрытый без терминала при живом процессе, не ждёт `TERMINAL_WAIT_SEC`;
  * обращения к инструментам (guard пустого ревью): подтверждённым чтением считается ЗАВЕРШЁННАЯ УСПЕШНАЯ команда —
    `command_execution` со `status == "completed"` и `exit_code == 0` (`INSPECTION_CONFIRMED=True`, волна 1); команда со
    `status == "failed"` (в т.ч. код ≠ 0) инспекцией не считается. Поток НЕДОСЧИТЫВАЕТ действия модели (отклонённая песочницей
    запись и `apply_patch` не дают item вовсе, операции «code mode» без `exec_command` невидимы), поэтому `tool_uses` — НИЖНЯЯ
    оценка: ошибка в безопасную сторону (ACCEPT без видимого чтения не принимается), но возможны ложные остановки;
  * размер ввода: CLI отклоняет `turn/start` длиннее `MAX_PROMPT_CHARS` символов ДО хода (rc 1, в stdout только
    `thread.started`, причина — в stderr): адаптер отказывает раньше, не запуская процесс.

Модуль — только stdlib; исключения и константы берёт у `core` (модуль duo_pipeline). Клиент принимает cfg как есть:
происхождение машинных параметров (`codex.command`, `codex.reviewer_args`) гарантирует путь
`DriverPool → routing.profile_cfg` (проектный слой на них не влияет).
"""

from __future__ import annotations

import io
import json
import math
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
import uuid
from collections import deque
from datetime import datetime
from pathlib import Path

import agy_transport as _agy

# завершённая успешная команда (status "completed", exit_code 0) засчитывается как «проверяющий что-то читал» (guard пустого
# ревью, волна 1: форма успешной команды получена живыми пробами — tests/fixtures/codex/tool_read_success). Смысл команды не
# разбирается: любая успешная команда = одно обращение к инструменту (как любой вызов инструмента у claude/agy). Сброшенный в
# False флаг возвращает поведение волны 0: tool_uses всегда 0 (guard останавливает любой ACCEPT) — выключатель на случай,
# если формат потока сменится
INSPECTION_CONFIRMED = True
# права проверяющего codex: чтение и shell-команды в `-s read-only` (запись и сеть блокирует песочница; чтение вне репозитория
# она НЕ ограничивает — проба волны 1). Значение входит в план прогона (`access.codex_reviewer`) и в промпт (`EXPERT_ACCESS_NOTES`)
REVIEWER_ACCESS = "shell"
# верхняя граница ввода (символы строки промпта): CLI 0.177.4 отклоняет `turn/start` длиннее 1 048 576 символов
# (`input_too_large`, rc 1, в stdout только `thread.started`) — проба 13 волны 1; адаптер не запускает процесс заведомо зря
MAX_PROMPT_CHARS = 1_048_576
# каталог моделей CLI (`debug models`: без вызова модели) — таймаут по умолчанию, секунд
MODELS_TIMEOUT_SEC = 60
# сколько ждать выхода процесса после терминального события, прежде чем убить дерево (ответ при этом принимается)
TERMINAL_WAIT_SEC = 30
# сколько ждать закрытия канала stdout после выхода процесса: читатель мог ещё не доставить хвост потока, а потомок,
# унаследовавший канал, может держать его открытым (тогда по истечении — убить остатки группы)
EXIT_DRAIN_SEC = 2.0
# очередь строк stdout ограничена: процесс, заливающий поток быстрее разбора, упирается в канал, а не копит память
OUT_QUEUE_MAX = 256
READ_CHUNK = 8192
# длина строки stdout (символы без завершающего `\n`, без strip) сверх предела — строка не читается: хвост до перевода строки отбрасывается (`bad_json += 1`); если строка похожа на
# событие (начинается с `{`), потерянное событие могло аннулировать финал или быть действием — это `protocol_error`
MAX_LINE_CHARS = 2_000_000
OUT_CHUNK = 65536
STDERR_LIMIT = 20000
MAX_UNKNOWN_EVENTS = 20
# предел памяти разбора при бесконечном потоке корректных событий: число различных id item и суммарный объём хранимых текстов
# сообщений; превышение — нарушение протокола (ответ принимать нельзя: часть потока не сохранена)
MAX_ID_CHARS = 256                   # длиннее — id item непригоден (память и диагностика); тип item длиннее MAX_NAME_CHARS — нарушение протокола
MAX_NAME_CHARS = 64
MAX_PHASE_CHARS = 32
MAX_STREAM_ITEMS = 100_000
MAX_STORED_CHARS = 16_000_000
DIAG_LIMIT = 8
DIAG_CHARS = 300
MAX_IDLE_SEC = 86400                 # потолок срока тишины (настройка/аргумент): сутки; бесконечность и нечисло отвергаются
TAIL_MSGS_MAX = 16                   # сколько последних неаннулированных сообщений хода кладётся в meta["tail_msgs"]
MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/+-]{0,99}")
EFFORT_RE = re.compile(r"[a-z][a-z0-9_-]{0,15}")
# идентификатор нити — UUID в нижнем регистре (таков он во всех полученных событиях thread.started живых проб); другой вид —
# нарушение протокола: РЕШЕНИЕ адаптера (fail-closed) — в `exec resume` не передаётся то, чей формат не наблюдался. Регистр не
# нормализуется (ключи блокировки, учёта и сравнения — строка как есть), поэтому верхний регистр не допускается вовсе
THREAD_ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
ERROR_STATUS_RE = re.compile(r"\b([45]\d\d)\b")
# аварийный вывод обёртки (fail-closed): строка вида `[имя] ABORT …`; ищем ПОСТРОЧНО (перед ней бывают другие строки)
ABORT_RE = re.compile(r"^\[[^\]\n]+\][ \t]+ABORT\b", re.MULTILINE)
ABORT_HEAD_MAX = 4096          # начало строки stderr, в котором ищется ABORT (шаблон может разорваться между порциями чтения)


def _abort_line(head: str, complete: bool) -> str:
    """Строка ABORT обёртки, если `head` — начало строки stderr под `ABORT_RE`; иначе «». `complete` — голова — вся строка: пока строка
    не кончилась, совпадение, упирающееся в конец головы, не подтверждено (`ABORT` мог оказаться началом слова `ABORTED`)."""
    m = ABORT_RE.match(head)
    if m and (complete or m.end() < len(head)):
        return head.split("\n", 1)[0]
    return ""
RESUME_MISSING_RE = re.compile(r"no rollout found|thread/resume failed", re.IGNORECASE)
# детерминированные ошибки окружения/настроек: повтор бессмыслен (надзор такие остановки не возобновляет)
ENV_ERROR_RE = re.compile(
    r"not supported when using|invalid_enum_value|invalid value[:\s]|not logged in|login required|authentication"
    r"|unauthorized|\b(?:status|http|code|error)\D{0,12}401\b|\b401\s+unauthorized|unexpected argument|Usage: codex|unknown model"
    r"|model\b.{0,40}\bnot found|input_too_large|Input exceeds the maximum length",
    re.IGNORECASE)
# безвредные флаги, которые машинный слой вправе добавить проверяющему (оба принимает и `exec`, и `exec resume`);
# остальное — `-m`, `-c`, `-s`, `-a`, `-C`, `--json`, `-o`, `--dangerously-*`, `--color` (resume его не знает) — запрещено
ALLOWED_REVIEWER_FLAGS = ("--ignore-user-config", "--ignore-rules")
NON_ACTION_ITEMS = frozenset({"agent_message", "error", "reasoning"})
OPTIONAL_USAGE = {"cached_input_tokens": 1, "cache_write_input_tokens": 2, "reasoning_output_tokens": 4}
REQUIRED_USAGE = ("input_tokens", "output_tokens")
ZERO_VEC = (0, 0, 0, 0, 0)       # V = (in, cache_read, cache_write, out, thinking)
JSON_WS = " \t\r\n"                # пробелы JSON (RFC 8259): `str.strip()` снял бы и управляющие символы, делающие строку негодным JSON
MAX_TOKENS = 10 ** 15            # правдоподобный потолок счётчика токенов: больше — usage негоден (расчёт цены не должен падать)


SURROGATE_RE = re.compile("[\ud800-\udfff]")


def _clean(text: str) -> str:
    """Непарные суррогаты (JSON `"\\ud800"` их допускает) не кодируются в UTF-8: заменяются на U+FFFD единым правилом —
    для ответа, диагностики и ошибок, чтобы запись ответа в файл не падала на стороне вызывающего."""
    return SURROGATE_RE.sub("\ufffd", text)


def _clip(v, n: int = DIAG_CHARS) -> str:
    s = _clean(v) if isinstance(v, str) else _clean(json.dumps(v, ensure_ascii=False, default=str))
    return s if len(s) <= n else s[: n - 1] + "…"


def _say(msg: str, *, file=None) -> None:
    """Диагностический вывод транспорта: сломанный/закрытый поток вывода не должен ронять вызов и портить учёт."""
    try:
        print(msg, file=file, flush=True)
    except (OSError, ValueError):
        pass


class _DuplicateKey(ValueError):
    """Повторяющийся ключ объекта JSON: смысл события неоднозначен (json.loads молча берёт последнее значение)."""


class _AmbiguousIdentity(ValueError):
    """Непарный суррогат в идентифицирующем поле (`id`, `type`, `thread_id`): очистка свела бы разные значения к одному
    (`"\\ud800"` и `"\\ud801"` -> U+FFFD), и чужое завершение закрыло бы открытый item. Потери информации быть не должно."""


IDENTITY_KEYS = frozenset(("id", "type", "thread_id"))


def _no_duplicate_keys(pairs):
    """`object_pairs_hook`: отвергает повторяющиеся ключи и ОЧИЩАЕТ непарные суррогаты в ключах и строковых значениях объекта —
    на входе, поэтому тип события/item, статус, фаза, текст и сообщения об ошибках кодируются в UTF-8 везде, где бы ни
    всплыли (причина нарушения протокола, ключи unknown_events, meta, исключения). Читаются только значения ключей объектов.
    Исключение — идентифицирующие поля (`IDENTITY_KEYS`): там очистка необратима и склеила бы разные значения, поэтому
    непарный суррогат в них — `_AmbiguousIdentity` (нарушение протокола), а не молчаливая замена."""
    obj: dict = {}
    for k, v in pairs:
        k = _clean(k)
        if k in obj:
            raise _DuplicateKey(k)
        if isinstance(v, str):
            if k in IDENTITY_KEYS and SURROGATE_RE.search(v):
                raise _AmbiguousIdentity(k)
            v = _clean(v)
        obj[k] = v
    return obj


class _NonStandardJson(ValueError):
    """Нестандартная константа JSON (NaN/Infinity): строка — не событие, а шум."""


def _reject_constant(name: str):
    raise _NonStandardJson(f"недопустимая константа JSON: {name}")


def _present(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= MAX_TOKENS


class StreamDecoder:
    """Чистый разбор потока `codex exec --json` (без процессов): `feed(line) -> bool` — достигнут терминал
    (`turn.completed` | `turn.failed` | нарушение протокола), дальше события не читаются.

    Инварианты «не принимать ложных финалов»: оборванная/неразобравшаяся строка — не событие (D1); строгий автомат
    thread.started → turn.started → … → turn.completed (D2); финал — только `phase == "final_answer"`, не аннулированный
    последующим действием модели (D3, D7, D9); нет терминала — исход `no_terminal` независимо от кода выхода (D8).
    Приоритет исходов (`outcome`): protocol_error > turn.failed > no_terminal > no_final > success."""

    def __init__(self, requested: str | None = None) -> None:
        self.requested = requested or None          # thread_id при resume (иначе None)
        self.events = 0                             # число корректных JSON-объектов (активность потока)
        self.last_event = ""
        self.thread_id: str | None = None
        self.thread_observed: list[str] = []
        self.thread_started = False
        self.turn_started = False
        self.terminal: str | None = None            # completed | failed | protocol_error
        self.protocol_reason = ""
        self.usage = None
        self.failed_message = ""
        self.last_error = ""                        # сообщение ПОСЛЕДНЕГО верхнеуровневого `error` (резерв для turn.failed)
        self.noise_lines = 0
        self.bad_json = 0
        self.unknown_events: dict[str, int] = {}
        self.diagnostics: deque[str] = deque(maxlen=DIAG_LIMIT)
        self._msgs: dict[str, dict] = {}            # id -> {text, phase, seq}; порядок вставки — по ПОСЛЕДНЕМУ событию id
        self._chars = 0                             # суммарная длина хранимых текстов сообщений (предел MAX_STORED_CHARS)
        self._seq = 0                               # номер события-сообщения/действия
        self._action_seq = -1                       # номер последнего действия модели: сообщения до него — не финал
        self.message_before_turn = 0
        self.open_items: dict[str, str] = {}
        self._types: dict[str, str] = {}            # id -> тип item, под которым id уже встречался (id не переиспользуется между типами)
        self.commands_completed = 0
        self.commands_failed = 0
        self.commands_ok = 0                        # status "completed" И exit_code == 0: подтверждённое чтение (INSPECTION_CONFIRMED)
        self.commands_before_turn = 0               # такие же команды ДО turn.started: чтением хода не считаются
        self.command_results: list[dict] = []       # {"status", "exit_code"} завершённых команд (первые DIAG_LIMIT)
        self.commands_dropped = 0                   # завершённых команд сверх DIAG_LIMIT (их результат не сохранён)
        self.writes = 0
        self.other_items: dict[str, int] = {}
        self.tool_errors: list[str] = []
        self._counted: set[str] = set()              # id уже учтённых действий (их число ограничено MAX_STREAM_ITEMS через _types)

    # --- вспомогательное ---

    def _unknown(self, name: str) -> None:
        name = name[:2 * MAX_NAME_CHARS]
        if name in self.unknown_events or len(self.unknown_events) < MAX_UNKNOWN_EVENTS:
            self.unknown_events[name] = self.unknown_events.get(name, 0) + 1

    def _violation(self, reason: str) -> bool:
        self.terminal = "protocol_error"
        self.protocol_reason = _clip(reason, 600)      # причина может нести значения из потока (ключи, id): в исключение — ограниченной длины
        return True

    # --- вход ---

    def feed(self, line: str) -> bool:
        if self.terminal is not None:
            return True
        raw = line or ""
        body = raw[:-1] if raw.endswith("\n") else raw       # ЕДИНИЦА длины — символы строки без завершающего LF, без strip
        if len(body) > MAX_LINE_CHARS:                      # одинаково для прямого разбора и для читателя процесса
            head = body.lstrip(JSON_WS)
            return self.feed_oversize(not head or head[0] == "{")
        s = raw.strip(JSON_WS)
        if not s:
            return False
        if not s.startswith("{"):
            self.noise_lines += 1                   # шум обёртки/текст: не событие и не активность
            return False
        try:
            ev = json.loads(s, parse_constant=_reject_constant, object_pairs_hook=_no_duplicate_keys)   # NaN/Infinity — не JSON
        except (json.JSONDecodeError, _NonStandardJson):
            self.bad_json += 1                      # синтаксис: оборванная посреди JSON строка, нестандартная константа
            return False
        except _DuplicateKey as e:
            self.bad_json += 1
            return self._violation(f"событие с повторяющимся ключом JSON {str(e)!r}: смысл неоднозначен")
        except _AmbiguousIdentity as e:
            self.bad_json += 1
            return self._violation(f"непарный суррогат в поле {str(e)!r}: идентификатор или тип события неоднозначен")
        except (ValueError, RecursionError):
            # декодер отказал по ЛИМИТУ ресурсов (вложенность, длина целого), а не из-за синтаксиса: строка с `{…` могла
            # быть действием или заменой сообщения — потерянное событие, как и слишком длинная строка
            self.bad_json += 1
            return self._violation("событие не разобрано из-за предела декодера JSON (вложенность/длина числа)")
        if not isinstance(ev, dict):
            self.noise_lines += 1
            return False
        self.events += 1
        typ = ev.get("type")
        if not isinstance(typ, str):
            self.last_event = "?"
            self._unknown("<type не строка>")
            return False
        self.last_event = typ[:2 * MAX_NAME_CHARS]          # в исключения/диагностику — не больше имени, достаточного для опознания
        if typ == "thread.started":
            return self._on_thread(ev)
        if typ == "turn.started":
            if not self.thread_started:
                return self._violation("turn.started до thread.started")
            if self.turn_started:
                return self._violation("повторный turn.started")
            self.turn_started = True
            return False
        if typ == "turn.completed":
            return self._on_completed(ev)
        if typ == "turn.failed":
            return self._on_failed(ev)
        if typ == "error":
            text = ev.get("message")
            self.diagnostics.append(_clip(text))
            if isinstance(text, str) and text.strip():
                self.last_error = text
            return False
        if typ in ("item.started", "item.updated", "item.completed"):
            return self._on_item(typ, ev.get("item"))
        self._unknown(typ)
        return False

    def _on_thread(self, ev: dict) -> bool:
        tid = ev.get("thread_id")
        valid = isinstance(tid, str) and bool(THREAD_ID_RE.fullmatch(tid))     # годен и для `exec resume <id>`
        if valid and len(self.thread_observed) < 5:
            self.thread_observed.append(tid)
        if self.thread_started:
            return self._violation("повторный thread.started")
        if not valid:
            return self._violation("thread.started без пригодного thread_id")
        if self.requested and tid != self.requested:
            return self._violation("resume: thread.started с чужим thread_id")
        self.thread_started = True
        self.thread_id = tid
        return False

    def _on_completed(self, ev: dict) -> bool:
        if not self.thread_started:
            return self._violation("turn.completed без thread.started")
        if not self.turn_started:
            return self._violation("turn.completed без turn.started")
        if self.open_items:
            kinds = ", ".join(sorted(set(self.open_items.values())))
            return self._violation(f"незавершённый item при turn.completed ({kinds})")
        self.terminal = "completed"
        usage = ev.get("usage")
        self.usage = usage if isinstance(usage, dict) else None
        return True

    def _on_failed(self, ev: dict) -> bool:
        err = ev.get("error")
        msg = err.get("message") if isinstance(err, dict) else err
        if not isinstance(msg, str) or not msg.strip():
            msg = self.last_error or "turn.failed без текста ошибки"
        self.failed_message = _clean(msg)
        self.terminal = "failed"
        return True

    def feed_oversize(self, jsonlike: bool = True) -> bool:
        """Строка stdout длиннее `MAX_LINE_CHARS`: не активность и не прочитанное событие. Строка, похожая на событие
        (`{…`), могла быть действием или заменой сообщения — принять финал, не увидев её, нельзя: `protocol_error`.
        Остальное (шум обёртки) — только `bad_json`."""
        self.bad_json += 1
        if self.terminal is not None:
            return True
        if jsonlike:
            return self._violation(f"строка потока длиннее {MAX_LINE_CHARS} символов: событие не прочитано")
        return False

    def _on_item(self, typ: str, item) -> bool:
        """Разбор `item.*`. True — нарушение протокола: любое item.* без объекта item, item.started/updated без пригодного
        id (завершение не отследить), несовпадение типа открытого item с его updated/completed."""
        opens = typ != "item.completed"
        if not isinstance(item, dict):
            # тип и id неизвестны: начатое действие не отследить, а завершённое могло быть действием модели
            return self._violation(f"{typ} без объекта item: тип и завершение item установить нельзя")
        itype = item.get("type")
        if not isinstance(itype, str):
            # тип участвует в проверке «тот же item»: общее имя для отсутствующих/нестроковых типов склеило бы их друг с другом и
            # со строкой «?» — открытый и завершённый item нельзя было бы сопоставить
            return self._violation(f"{typ}: у item нет строкового type")
        if len(itype) > MAX_NAME_CHARS:
            # усечение склеило бы разные типы с общим началом: отклоняется целиком
            return self._violation(f"{typ}: тип item длиннее {MAX_NAME_CHARS} символов")
        name = itype
        iid = item.get("id")
        iid = iid if isinstance(iid, str) and iid.strip() else None
        if iid is not None and len(iid) > MAX_ID_CHARS:
            return self._violation(f"{typ} ({name}): id item длиннее {MAX_ID_CHARS} символов")
        # незавершённость отслеживается у ВСЕХ типов: `turn.completed` при открытом item — нарушение протокола
        if opens and iid is None:
            return self._violation(f"{typ} ({name}) без id: завершение item отследить нельзя")
        if iid is not None:
            was = self.open_items.get(iid)
            if was is not None and was != name:
                return self._violation(f"{typ}: item {iid!r} открыт как {was}, пришёл как {name}")
            seen = self._types.setdefault(iid, name)
            if len(self._types) > MAX_STREAM_ITEMS:
                return self._violation(f"в потоке больше {MAX_STREAM_ITEMS} различных item: разбор остановлен (предел памяти)")
            if seen != name:
                # id не переиспользуется между типами: завершённый item другого типа под прежним id мог бы молча оставить
                # в силе финал, который на самом деле заменён (формат живыми пробами не подтверждён — fail-closed)
                return self._violation(f"{typ}: id {iid!r} уже был у item типа {seen}, пришёл как {name}")
            if opens:
                self.open_items[iid] = name
            else:
                self.open_items.pop(iid, None)
        if name in NON_ACTION_ITEMS:
            if name == "agent_message":
                if typ != "item.completed":
                    self._unknown(f"{typ}:agent_message")      # формат неподтверждён: не финал и не замена записи
                elif not self.turn_started:
                    self.message_before_turn += 1              # сообщение до turn.started — не кандидат на финал
                elif iid is not None:
                    text = item.get("text")
                    phase = item.get("phase")
                    text = _clean(text) if isinstance(text, str) else ""
                    old = self._msgs.pop(iid, None)            # замена того же id — в конец (порядок по последнему событию)
                    self._chars += len(text) - (len(old["text"]) if old else 0)
                    if self._chars > MAX_STORED_CHARS:
                        return self._violation(f"суммарный текст сообщений превысил {MAX_STORED_CHARS} символов (предел памяти)")
                    self._seq += 1
                    self._msgs[iid] = {"text": text, "phase": phase[:MAX_PHASE_CHARS] if isinstance(phase, str) else None,
                                       "seq": self._seq}
                else:
                    # сообщение нельзя сопоставить с прежними (могло заменить финал): принять старый финал нельзя
                    return self._violation("item.completed/agent_message без пригодного id: сообщение сопоставить нельзя")
            elif name == "error" and typ == "item.completed":
                self.diagnostics.append(_clip(item.get("message")))
            return False
        # действие модели (команда, правка файла, mcp…): ранее полученные сообщения больше не финал
        self._seq += 1
        self._action_seq = self._seq
        if typ != "item.completed":
            return False
        if iid is not None:                              # без id дедупликации нет (и ключей в памяти нет): событие считается как есть
            if iid in self._counted:
                return False
            self._counted.add(iid)
        if name == "command_execution":
            status, code = item.get("status"), item.get("exit_code")
            if len(self.command_results) < DIAG_LIMIT:
                self.command_results.append({"status": status[:MAX_NAME_CHARS] if isinstance(status, str) else None,
                                             "exit_code": code if isinstance(code, int) and not isinstance(code, bool) else None})
            else:
                self.commands_dropped += 1
            if status == "completed":
                self.commands_completed += 1
                if isinstance(code, int) and not isinstance(code, bool):
                    if code != 0:
                        self.commands_failed += 1
                    elif self.turn_started:
                        self.commands_ok += 1      # код ОБЯЗАН быть целым нулём: отсутствующий/дробный/булев — не подтверждение
                    else:
                        self.commands_before_turn += 1   # команда ДО turn.started — не чтение проверяемого хода (как и сообщение до хода)
            else:
                self.commands_failed += 1
                if len(self.tool_errors) < DIAG_LIMIT:
                    self.tool_errors.append(_clip(f"{item.get('command')}: {status or '?'}", 160))
        else:
            slot = name if (name in self.other_items or len(self.other_items) < MAX_UNKNOWN_EVENTS) else "<прочие>"
            self.other_items[slot] = self.other_items.get(slot, 0) + 1     # число различных типов ограничено
            if name == "file_change":
                self.writes += 1
        return False

    # --- итог ---

    @property
    def messages(self) -> list[dict]:
        """Сообщения хода по порядку последних событий: {id, text, phase, invalidated} (после действия модели — аннулированы)."""
        return [{"id": i, "text": m["text"], "phase": m["phase"], "invalidated": m["seq"] < self._action_seq}
                for i, m in self._msgs.items()]

    def _is_final(self, m: dict) -> bool:
        return m["phase"] == "final_answer" and m["seq"] > self._action_seq and bool(m["text"].strip())

    def final_message(self) -> dict | None:
        for i, m in reversed(self._msgs.items()):
            if self._is_final(m):
                return {"id": i, "text": m["text"], "phase": m["phase"], "invalidated": False}
        return None

    def final_count(self) -> int:
        return sum(1 for m in self._msgs.values() if self._is_final(m))

    def outcome(self) -> str:
        """protocol_error | turn_failed | no_terminal | no_final | success."""
        if self.terminal == "protocol_error":
            return "protocol_error"
        if self.terminal == "failed":
            return "turn_failed"
        if self.terminal != "completed":
            return "no_terminal"
        if not (self.thread_id and self.turn_started and self.final_message()):
            return "no_final"
        return "success"


class UsageBook:
    """Накопительный учёт токенов нитей. `turn.completed.usage` у codex накопителен за нить, поэтому токены вызова —
    дельта нормализованного вектора V = (in, cache_read, cache_write, out, thinking) =
    (input − cached − cache_write, cached, cache_write, output, reasoning) против базы нити в этом процессе.

    Сегмент — свежая нить | `reset` | старт без базы; внутри сегмента Σ начислений по каждой категории равна V последнего
    накопленного значения (телескопирование), а при неизменной тарифной строке — и Σ стоимости. Вызовы `partial/none/
    failed` начисляют 0: их токены попадают в следующую полную дельту (`result_delta_gap`, `cost_exact=false`);
    смена тарифной строки между вызовами нити — `result_delta_tariff` (`cost_exact=false`).

    Два шага: `preview` — ЧИСТЫЙ расчёт (базу не меняет), `commit` — единственная мутация, вызывается ПОСЛЕ записи журнала. Всё,
    что прервало вызов до `commit`, оставляет базу прежней (откатывать нечего): вызывающий лишь помечает нить разрывом
    (`mark_gap`), и токены хода войдут в следующую дельту. Потоками не защищён — вызывающий держит свой замок."""

    def __init__(self) -> None:
        self._base: dict[str, dict] = {}

    def base(self, thread: str | None) -> tuple | None:
        b = self._base.get(thread or "")
        return b["v"] if b else None

    def mark_gap(self, thread: str | None) -> None:
        """Вызов без достоверного usage на нити с известной базой: следующая дельта неточна по владельцу расхода."""
        b = self._base.get(thread or "")
        if b:
            b["gap"] = True

    def commit(self, thread: str | None, entry: dict | None) -> None:
        """Применить итог `preview`: новая запись базы либо (None — начисления нет) пометка разрыва."""
        if entry is None:
            self.mark_gap(thread)
        else:
            self._base[thread or ""] = entry

    def settle(self, thread: str | None, usage, *, resume: bool, tariff: str = "") -> tuple[tuple, str, bool]:
        """`preview` + `commit` одним шагом (для случаев, где публиковать нечего, и для тестов)."""
        vec, src, exact, entry = self.preview(thread, usage, resume=resume, tariff=tariff)
        self.commit(thread, entry)
        return vec, src, exact

    def preview(self, thread: str | None, usage, *, resume: bool, tariff: str = "") -> tuple[tuple, str, bool, dict | None]:
        """(начисление V, usage_src, cost_exact, новая запись базы | None). usage_src ∈ none | partial | result | result_delta |
        result_delta_gap | result_delta_tariff | result_reset | result_cumulative. `tariff` — отпечаток тарифной строки
        вызова: смена строки между вызовами одной нити делает дельту неточной по деньгам (`result_delta_tariff`).
        Запись None — база не сдвигается (начисления нет), нить помечается разрывом."""
        if not isinstance(usage, dict) or not usage:
            return ZERO_VEC, "none", False, None
        base = self._base.get(thread or "") if resume else None
        raw = {k: usage.get(k) for k in (*REQUIRED_USAGE, *OPTIONAL_USAGE)}
        partial = (ZERO_VEC, "partial", False, None)
        if any(not _present(raw[k]) for k in REQUIRED_USAGE):
            return partial
        for key, idx in OPTIONAL_USAGE.items():
            if key in usage and usage[key] is not None and not _present(usage[key]):
                return partial                         # ключ есть, но значение негодно (строка, bool, отрицательное…)
            if base is not None and not _present(raw[key]) and base["v"][idx] != 0:
                return partial                         # необязательный ключ пропал при ненулевой базе
        cached = raw["cached_input_tokens"] if _present(raw["cached_input_tokens"]) else 0
        cwrite = raw["cache_write_input_tokens"] if _present(raw["cache_write_input_tokens"]) else 0
        think = raw["reasoning_output_tokens"] if _present(raw["reasoning_output_tokens"]) else 0
        if raw["input_tokens"] < cached + cwrite or think > raw["output_tokens"]:
            return partial                             # несогласованный usage: гипотезы учёта нарушены
        v = (raw["input_tokens"] - cached - cwrite, cached, cwrite, raw["output_tokens"], think)
        entry = {"v": v, "gap": False, "tariff": tariff}
        if not resume:
            return v, "result", True, entry
        if base is None:
            return v, "result_cumulative", False, entry         # рестарт процесса: накопленное как есть (оценка завышена)
        if all(v[i] >= base["v"][i] for i in range(5)):
            delta = tuple(v[i] - base["v"][i] for i in range(5))
            if delta[4] > delta[3]:
                return partial                         # гипотеза «reasoning входит в output» нарушена для ЭТОГО хода: база не
                                                       # сдвигается, токены хода войдут в следующую полную дельту (Σ сохраняется)
            if base["gap"]:
                return delta, "result_delta_gap", False, entry
            if base.get("tariff", "") != tariff:
                return delta, "result_delta_tariff", False, entry
            return delta, "result_delta", True, entry
        return v, "result_reset", False, entry


def _kill_tree(proc) -> None:
    """Убить процесс CLI со всеми потомками (запущен в своей сессии: pgid == pid)."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass


def _norm(s) -> str:
    """Сравнение имён моделей без регистра и разделителей (`GPT-6.3-Astra` == `gpt-6.3-astra`); буквы и цифры любого алфавита
    сохраняются: лишняя нелатинская буква в имени цели — другое имя, а не «разделитель» (иначе опечатка молча закрепила бы чужую модель)."""
    return "".join(ch for ch in str(s or "").casefold() if ch.isalnum())


def parse_catalog(text: str) -> list[dict]:
    """Вывод `codex debug models` (JSON `{"models": [...]}`; перед объектом допустим посторонний текст) → список
    [{slug, display, default, levels, visibility}] только пригодных записей (slug по MODEL_RE; повтор slug — первая запись).
    Негодный/пустой вывод — пустой список (решает вызывающий)."""
    start = text.find("{")
    if start < 0:
        return []
    try:
        data, _end = json.JSONDecoder().raw_decode(text[start:])
    except ValueError:
        return []
    raw = data.get("models") if isinstance(data, dict) else None
    out: list[dict] = []
    seen: set[str] = set()
    for m in raw if isinstance(raw, list) else []:
        slug = m.get("slug") if isinstance(m, dict) else None
        if not isinstance(slug, str) or not MODEL_RE.fullmatch(slug) or slug in seen:
            continue
        seen.add(slug)
        levels = []
        for lv in m.get("supported_reasoning_levels") if isinstance(m.get("supported_reasoning_levels"), list) else []:
            name = lv.get("effort") if isinstance(lv, dict) else lv
            if isinstance(name, str) and EFFORT_RE.fullmatch(name) and name not in levels:
                levels.append(name)
        display = m.get("display_name")
        default = m.get("default_reasoning_level")
        vis = m.get("visibility")
        out.append({"slug": slug, "display": display if isinstance(display, str) and display.strip() else slug,
                    "default": default if isinstance(default, str) else "", "levels": levels,
                    "visibility": vis if isinstance(vis, str) else ""})
    return out


def reviewer_args_problem(args) -> str | None:
    """None — список `codex.reviewer_args` допустим (закрытый список безвредных флагов); иначе причина."""
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        return "codex.reviewer_args должен быть списком строк"
    for a in args:
        if a not in ALLOWED_REVIEWER_FLAGS:
            return (f"codex.reviewer_args: аргумент {a!r} не разрешён (допустимы {', '.join(ALLOWED_REVIEWER_FLAGS)}; "
                    f"модель, песочница, одобрения и формат вывода задаёт адаптер)")
    return None


def _wait_exit(proc, out_q: queue.Queue, limit: float) -> int:
    """Ждёт выхода процесса, вычитывая и ОТБРАСЫВАЯ очередь stdout: после терминала события не нужны, но читатель не должен
    упираться в полную очередь — иначе процесс, печатающий хвост вывода, повис бы на заполненном канале до срока и был бы убит
    (искажённый `rc_kind`, удлинённый вызов). `subprocess.TimeoutExpired` — как у `Popen.wait`."""
    end = time.monotonic() + limit
    while True:
        rc = proc.poll()
        if rc is not None:
            return rc
        left = end - time.monotonic()
        if left <= 0:
            raise subprocess.TimeoutExpired(proc.args, limit)
        try:
            out_q.get(timeout=min(0.01, left))
        except queue.Empty:
            pass


class CodexClient:
    """Транспорт codex (проверяющий): см. docstring модуля. Потокобезопасен так же, как AgyClient: статистика и итог
    вызова — в threading.local, база накопительного usage, кэш каталога моделей и множество нитей «в работе» — под замком."""

    def __init__(self, core, cfg: dict) -> None:
        self.core = core
        self.cfg = cfg
        base = json.loads(json.dumps(core.DEFAULTS.get("codex") or {}))
        sec = cfg.get("codex") if isinstance(cfg, dict) and isinstance(cfg.get("codex"), dict) else {}
        base.update(json.loads(json.dumps(sec)))
        self.cx = base
        self.usage_log: Path | None = None
        self._tls = threading.local()
        self._usage_warned = False
        self._mx = threading.Lock()
        self._warned: set[str] = set()
        self._inflight: dict[str, tuple] = {}       # нить -> (токен вызова, поток-владелец): параллельный resume отвергается
        self._book = UsageBook()
        self._models: list[dict] | None = None      # каталог моделей CLI: кэш на жизнь клиента (процесса предполёта)

    # --- статистика обращений к инструментам (guard пустого ревью) ---

    def reset_call_stats(self) -> None:
        self._tls.stats = {"tool_uses": 0, "tools": {}}

    def take_call_stats(self) -> dict:
        """{tool_uses, tools}: накоплено с последнего `reset_call_stats` ПРИНЯТЫМИ вызовами (исход success) — завершённые
        успешные команды (`INSPECTION_CONFIRMED`). Нижняя оценка: см. docstring модуля."""
        s = getattr(self._tls, "stats", None) or {"tool_uses": 0, "tools": {}}
        return {"tool_uses": int(s["tool_uses"]), "tools": dict(s["tools"])}

    def _count_tools(self, n: int) -> None:
        """Начислить `n` подтверждённых команд (принятый вызов). Выключенный `INSPECTION_CONFIRMED` не начисляет ничего."""
        if not INSPECTION_CONFIRMED or n <= 0:
            return
        s = getattr(self._tls, "stats", None)
        if s is None:
            self.reset_call_stats()
            s = self._tls.stats
        s["tool_uses"] += n
        s["tools"]["command_execution"] = s["tools"].get("command_execution", 0) + n

    def take_call_meta(self) -> dict:
        return dict(getattr(self._tls, "meta", None) or {})

    def _warn_once(self, key: str, msg: str) -> None:
        with self._mx:
            if key in self._warned:
                return
            self._warned.add(key)
        _say(msg)

    # --- запуск CLI ---

    def argv0(self) -> list[str]:
        raw = os.path.expanduser(str(self.cx.get("command") or "codex"))
        try:
            parts = shlex.split(raw)
        except ValueError:
            parts = [raw]
        return parts or ["codex"]

    def _reviewer_args(self):
        """Значение `codex.reviewer_args` как есть (None — не задано); негодный тип валидатор отвергает, не маскируя."""
        value = self.cx.get("reviewer_args")
        return [] if value is None else value

    def _command_problem(self) -> str | None:
        """Ключ `codex.command` задан (не None), но не годится: пустая/пробельная строка молча запустила бы стандартный `codex`
        мимо машинного слоя (ошибка конфигурации не должна превращаться в запуск другого CLI). Не задан — берётся умолчание."""
        value = self.cx.get("command")
        if value is not None and not (isinstance(value, str) and value.strip()):
            return "codex.command должна быть непустой строкой (пустая команда не заменяется умолчанием: не задавай ключ, чтобы взять его)"
        return None

    def env_problem(self) -> str | None:
        """None — CLI запустится; иначе — понятная причина (до первого вызова модели)."""
        bad = self._command_problem() or reviewer_args_problem(self._reviewer_args())
        if bad:
            return bad
        name = self.argv0()[0]
        if not shutil.which(name):
            return (f"не найден `{name}` (codex.command): установи Codex CLI и войди в аккаунт либо укажи команду/путь "
                    f"в машинном слое конфига")
        return None

    def _env(self) -> dict:
        env = dict(os.environ)
        env["NO_COLOR"] = "1"
        return env

    # --- каталог моделей и разрешение идентичности (без вызова модели) ---

    def list_models(self) -> list[dict]:
        """Каталог моделей CLI: `<command> debug models` (не вызов модели; без `--bundled` — свежий каталог аккаунта).
        [{slug, display, default, levels, visibility}]. Кэшируется на жизнь клиента: гарантия обнаружения смены каталога —
        на момент ПЕРВОГО обращения процесса (каждый `run --resume` — новый процесс). Сбой/пусто — EnvironmentProblem."""
        with self._mx:
            if self._models is not None:
                return list(self._models)
        core = self.core
        bad = self._command_problem()
        if bad:
            raise core.EnvironmentProblem(bad)
        cmd = self.argv0() + ["debug", "models"]
        tmo = self._seconds("codex.models_timeout_sec", self.cx.get("models_timeout_sec")) or float(MODELS_TIMEOUT_SEC)
        try:
            p = subprocess.run(cmd, capture_output=True, timeout=tmo, env=self._env(), check=False, stdin=subprocess.DEVNULL)
        except FileNotFoundError as e:
            raise core.EnvironmentProblem(self.env_problem() or f"не удалось запустить `{cmd[0]}`: {e}") from e
        except subprocess.TimeoutExpired as e:
            raise core.EnvironmentProblem(f"`{' '.join(cmd)}` не ответил за {tmo:g} с") from e
        except (OSError, ValueError) as e:
            raise core.EnvironmentProblem(f"codex: не удалось запустить `{' '.join(cmd)}`: {e}") from e
        out = p.stdout.decode("utf-8", "replace")
        err = p.stderr.decode("utf-8", "replace")
        models = parse_catalog(out)
        if p.returncode != 0 or not models:
            abort = next((ln for ln in err.splitlines() if ABORT_RE.match(ln)), "")
            if abort:
                raise core.EnvironmentProblem(f"обёртка codex отказала в запуске: {_clip(abort.strip(), 240)}")
            tail = _clip((err or out).strip(), 200)
            raise core.EnvironmentProblem(f"`{' '.join(cmd)}` не вернул каталог моделей (rc={p.returncode}): {tail}")
        with self._mx:
            self._models = models
        return list(models)

    def resolve(self, side: str, want: str = "", effort: str = "") -> dict:
        """Модель проверяющего → {slug, display, level}. Исполнитель — отказ. Модель обязана быть в каталоге (slug либо
        отображаемое имя без регистра и разделителей; скрытые модели допустимы). Уровень рассуждений ВСЕГДА закрепляется
        явно: не задан — уровень модели по умолчанию (не `model_reasoning_effort` из пользовательского config.toml CLI);
        задан, но модель его не поддерживает — отказ со списком поддерживаемых."""
        core = self.core
        if side == "executor":
            raise core.EnvironmentProblem("codex: роль исполнителя не поддерживается (только проверяющий, read-only)")
        name = str(want or "").strip()
        if not name or len(name) > 100 or re.search(r"[\x00-\x1f\x7f]", name):            # имя из каталога может быть и отображаемым (с пробелом)
            raise core.EnvironmentProblem(f"codex: модель {name!r} не задана или недопустима")
        effort = str(effort or "").strip()
        if effort and not EFFORT_RE.fullmatch(effort):
            raise core.EnvironmentProblem(f"codex: уровень рассуждений {effort!r} недопустим")
        models = self.list_models()
        key = _norm(name)
        entry = next((m for m in models if m["slug"] == name), None) \
            or next((m for m in models if key and key in (_norm(m["slug"]), _norm(m["display"]))), None)
        if entry is None:
            avail = ", ".join(m["slug"] for m in models if m["visibility"] != "hide")
            raise core.EnvironmentProblem(f"codex: модель {name!r} не найдена в `debug models`; доступны: {avail}")
        levels = entry["levels"]
        level = effort or entry["default"]
        if not levels:                              # fail-closed: закрепляемый уровень без перечня поддерживаемых подтвердить нельзя
            raise core.EnvironmentProblem(
                f"codex: каталог не перечисляет уровни рассуждений модели {entry['slug']}: закрепляемый уровень подтвердить нельзя")
        if level and level not in levels:
            what = f"не поддерживает уровень {level!r}" if effort else \
                f"имеет уровень по умолчанию {level!r}, которого нет среди поддерживаемых"
            raise core.EnvironmentProblem(f"codex: модель {entry['slug']} {what} (поддерживаются: {', '.join(levels)})")
        if level not in core.EFFORT_LEVELS:
            what = f"уровень {level!r} не входит в допустимые" if effort else \
                f"у модели нет допустимого уровня рассуждений по умолчанию ({level or '—'})"
            raise core.EnvironmentProblem(
                f"codex: {entry['slug']}: {what}; задай effort цели из списка: {', '.join(core.EFFORT_LEVELS)}")
        return {"slug": entry["slug"], "display": entry["display"], "level": level}

    def permission_summary(self, cwd=None) -> list[str]:
        """Строки для журнала предполёта: что разрешает адаптер проверяющему (без отдельных настроек)."""
        return ["проверяющий: чтение и shell-команды в `-s read-only` с `approval_policy=never` (запись и сеть блокирует "
                "песочница); чтение вне репозитория песочницей НЕ ограничено — читать только репозиторий велит промпт"]

    def _precheck(self, side: str, model: str, effort: str, resume: str | None) -> None:
        core = self.core
        if side == "executor":
            raise core.EnvironmentProblem("codex: роль исполнителя не поддерживается (только проверяющий, read-only)")
        if not MODEL_RE.fullmatch(model or ""):
            raise core.EnvironmentProblem(
                f"codex: модель {model!r} не задана или недопустима (молчаливый дефолт CLI не используется; "
                f"допустимы буквы, цифры и . _ : / + -)")
        if effort and not EFFORT_RE.fullmatch(effort):
            raise core.EnvironmentProblem(f"codex: уровень рассуждений {effort!r} недопустим")
        if resume is not None and not THREAD_ID_RE.fullmatch(resume):
            raise core.EnvironmentProblem(f"codex: идентификатор нити {resume!r} недопустим")
        bad = self._command_problem() or reviewer_args_problem(self._reviewer_args())
        if bad:
            raise core.EnvironmentProblem(bad)

    def _build_cmd(self, model: str, effort: str, resume: str | None, cwd: Path) -> list[str]:
        cmd = self.argv0() + ["-s", "read-only", "-C", str(cwd), "exec"]
        if resume:
            cmd += ["resume", resume]
        cmd += ["--json", "--skip-git-repo-check", "-m", model, "-c", 'approval_policy="never"']
        if effort:
            cmd += ["-c", f'model_reasoning_effort="{effort}"']
        cmd += [str(a) for a in self._reviewer_args()]
        cmd.append("-")
        return cmd

    # --- вызов ---

    def call(
        self,
        prompt: str,
        *,
        mode: str = "plan",                 # plan (проверяющий) | full (исполнитель — не поддерживается)
        resume_session: str | None = None,  # thread_id нити codex
        timeout: int = 420,                 # секунды ТИШИНЫ (как у ClaudeGlm), не общее время
        cwd: Path | None = None,
        tag: str = "",
        role: str = "",
        persona: str = "",
        model: str = "",
        effort: str = "",
        env_extra: dict | None = None,      # для совместимости с ClaudeGlm: codex переменных окружения не принимает
    ) -> tuple[str, str | None, float]:
        side = "executor" if (role == "executor" or (not role and mode == "full")) else "reviewer"
        # ранний отказ (до запуска процесса) не пишет строку журнала — как у AgyClient, — но meta уже имеет нулевой учёт;
        # meta заводится ДО любых проверок аргументов: прежний вызов не должен «просвечивать» через take_call_meta()
        meta = {"attempt_model": model if isinstance(model, str) else "", "attempt_effort": effort if isinstance(effort, str) else "",
                "transport": "codex", "process_started": False,
                "cost_usd": 0.0, "cost_exact": False, "cost_known": False, "usage_src": "none"}
        self._tls.meta = meta                # attempt_* заполняются ДО запуска: диспетчер читает их и при исключении
        for arg, value in (("model", model), ("effort", effort), ("resume_session", resume_session)):
            if value is not None and not isinstance(value, str):
                raise self.core.EnvironmentProblem(f"codex: аргумент {arg} должен быть строкой, получено {type(value).__name__}")
        model = (model or "").strip()
        effort = (effort or "").strip()
        meta["attempt_model"], meta["attempt_effort"] = model, effort
        resume = resume_session or None
        if not isinstance(prompt, str):
            raise self.core.EnvironmentProblem(f"codex: prompt должен быть строкой, получено {type(prompt).__name__}")
        try:
            data = prompt.encode("utf-8")                     # строго: подмена символов («?») тихо изменила бы задание
        except UnicodeEncodeError as e:
            raise self.core.EnvironmentProblem(
                f"codex: промпт не кодируется в UTF-8 (позиция {e.start}): передать задание без искажений нельзя") from e
        if len(prompt) > MAX_PROMPT_CHARS:
            # CLI отклонит такой ввод до хода (rc 1, в stdout только thread.started); повтор того же промпта бессмыслен —
            # отказ детерминирован и до запуска процесса (сократи контекст-пак/задание)
            raise self.core.EnvironmentProblem(
                f"codex: промпт {len(prompt)} символов превышает предел ввода CLI ({MAX_PROMPT_CHARS}): сократи задание "
                f"или контекст-пак (review.context)")
        self._precheck(side, model, effort, resume)
        if cwd is not None and not isinstance(cwd, (str, os.PathLike)):         # целое число `os.stat` принял бы за дескриптор файла; `0`/`[]` — не «не задан»
            raise self.core.EnvironmentProblem(f"codex: cwd должен быть путём, получено {type(cwd).__name__}")
        try:
            if cwd:
                os.stat(cwd)                                        # ИСХОДНЫЙ путь должен существовать как есть: `missing/..` или `файл/..` realpath молча свернул бы в соседний каталог
            cwd_path = Path(os.path.realpath(cwd)) if cwd else Path.cwd()     # физический путь: `link/..` ОС понимает так же; `-C` и cwd — один путь
        except ValueError as e:                                             # встроенный NUL и т. п.
            raise self.core.EnvironmentProblem(f"codex: недопустимый аргумент командной строки: cwd ({e})") from e
        idle = max(self._seconds("timeout", timeout), self._seconds("codex.idle_min_sec", self.cx.get("idle_min_sec")))
        if idle <= 0:
            raise self.core.EnvironmentProblem(
                "codex: срок тишины не задан (timeout и codex.idle_min_sec нулевые): отсечка по тишине обязательна")
        token = object()                                   # владелец регистрации нити: освобождается только собственная запись
        state = {"published": False}                       # итог вызова опубликован (журнал, база, meta): после этого ошибки — штатные исходы
        try:
            if resume:
                with self._mx:
                    held = self._inflight.get(resume)
                    if held is not None and held[1].is_alive():
                        raise self.core.EnvironmentProblem("codex: параллельный resume той же нити не поддерживается")
                    self._inflight[resume] = (token, threading.current_thread())     # прежний владелец завершился — нить принимается
            cmd = self._build_cmd(model, effort, resume, cwd_path)
            run = self._stream(cmd, prompt=data, cwd=cwd_path, idle=idle, resume=resume)
            return self._finish(run, model=model, effort=effort, tag=tag, role=role, persona=persona, mode=mode,
                                resume=resume, idle=idle, state=state)
        except BaseException:
            if not state["published"] and meta.get("process_started"):
                # прерывание/посторонняя ошибка ДО публикации итога: база не сдвигалась (`commit` — последний шаг), откатывать нечего;
                # нить помечается разрывом — токены хода войдут в следующую дельту (`result_delta_gap`), meta не показывает успех
                self._invalidate_meta(meta)
                self._gap_if_started(meta, resume)
            raise
        finally:
            self._release(resume, token)

    def _release(self, resume: str | None, token: object) -> None:
        """Освобождает ТОЛЬКО собственную регистрацию нити; повторный вызов безвреден (запись уже снята либо принадлежит другому)."""
        if resume:
            with self._mx:
                held = self._inflight.get(resume)
                if held is not None and held[0] is token:
                    del self._inflight[resume]

    @staticmethod
    def _invalidate_meta(meta: dict) -> None:
        """Вызов оборван до публикации итога: результата и учёта нет, исход — `interrupted`."""
        meta.update({"stop_reason": "error", "subtype": "interrupted", "terminal_reason": "interrupted", "text_source": None,
                     "tokens": {"in": 0, "cache_read": 0, "cache_write": 0, "out": 0, "thinking": 0},
                     "thinking_tokens_peak": 0, "usage_src": "none", "cost_exact": False, "cost_usd": 0.0})

    def _gap_if_started(self, meta: dict, resume: str | None) -> None:
        if resume and meta.get("process_started"):
            with self._mx:
                self._book.mark_gap(resume)

    def _seconds(self, name: str, value) -> float:
        """Срок в секундах (настройка проекта / аргумент вызова): конечное число 0..MAX_IDLE_SEC; иначе — ошибка окружения ДО
        запуска процесса (нечисло ломало бы вызов ValueError, бесконечность — отключала бы отсечку по тишине)."""
        if value is None or value == "":
            return 0.0
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            raise self.core.EnvironmentProblem(f"codex: {name} должен быть числом секунд, получено {type(value).__name__}")
        try:
            shown = _clip(repr(value), 60)
        except ValueError:                                    # int сверх лимита десятичного представления (4300 цифр)
            shown = f"<целое из {value.bit_length()} бит>"
        try:
            sec = float(value)
        except (ValueError, OverflowError):                   # «abc», а также целое, не представимое во float (10**400)
            sec = float("nan")
        if not math.isfinite(sec) or sec < 0 or sec > MAX_IDLE_SEC:
            raise self.core.EnvironmentProblem(
                f"codex: {name}={shown} недопустимо (нужно конечное число секунд от 0 до {MAX_IDLE_SEC})")
        return sec

    def _stream(self, cmd: list[str], *, prompt: bytes, cwd: Path, idle: float, resume: str | None) -> dict:
        """Один запуск CLI: читает JSONL-поток через декодер, возвращает свод."""
        core = self.core
        wall_started, t0 = time.time(), time.monotonic()
        stop = threading.Event()                               # всё, что нужно для защиты, готово ДО запуска процесса
        run: dict = {"dec": None, "idle_killed": False, "killed_after_terminal": False, "killed_protocol": False,
                     "killed_eof": False, "pipe_held": False, "rc": None, "stderr": "",
                     "stdin": "incomplete", "stdin_error": ""}
        try:
            proc = subprocess.Popen(
                cmd, cwd=cwd, env=self._env(), start_new_session=True,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,     # байты: строки делим сами (только LF)
            )
        except ValueError as e:                                # встроенный NUL в команде/аргументе и т. п.: Popen отказывает до запуска
            raise core.EnvironmentProblem(f"codex: процесс не запущен, недопустимый аргумент командной строки ({e})") from e
        except OSError as e:
            if e.filename is None or str(e.filename) != str(cmd[0]):
                raise                                          # нет каталога cwd и т.п. — не «окружение codex»
            if isinstance(e, FileNotFoundError):
                raise core.EnvironmentProblem(self.env_problem() or f"не удалось запустить `{cmd[0]}`: {e}") from e
            raise core.EnvironmentProblem(f"codex.command: не удалось запустить `{cmd[0]}`: {e.strerror or e}") from e
        # ВЕСЬ период после успешного Popen под защитой: любой сбой (запуск нити, KeyboardInterrupt, ошибка чтения) убивает
        # группу процесса — он в своей сессии и сам не умрёт — и останавливает уже запущенные нити
        try:
            try:
                self._tls.meta["process_started"] = True
            except (AttributeError, KeyError, TypeError):
                pass
            out_q: queue.Queue = queue.Queue(maxsize=OUT_QUEUE_MAX)
            err_buf: list[str] = []
            raw_out = io.TextIOWrapper(proc.stdout, encoding="utf-8", errors="surrogateescape", newline="\n")   # LF — граница строки;
            # повреждённые байты становятся непарными суррогатами: хук разбора различает их в id/type (иначе U+FFFD склеил бы разные id)
            raw_err = io.TextIOWrapper(proc.stderr, encoding="utf-8", errors="replace", newline="\n")   # строки (CR не делит)
            oversize_json, oversize_noise = object(), object()   # маркеры строки длиннее MAX_LINE_CHARS (событие / шум)

            def put(item) -> None:
                while not stop.is_set():
                    try:
                        out_q.put(item, timeout=0.5)
                        return
                    except queue.Full:
                        continue

            def reader():
                # читаем порциями: строка без перевода строки не копится в памяти дольше MAX_LINE_CHARS
                buf: list[str] = []
                size = 0
                dropping = False
                blank = False            # сверхдлинная строка, пока состоящая из одних пробелов: ждём первый видимый символ
                try:
                    while not stop.is_set():
                        chunk = raw_out.readline(OUT_CHUNK)
                        if not chunk:
                            break
                        ended = chunk.endswith("\n")
                        if dropping:
                            if blank:
                                head = chunk.lstrip(JSON_WS)
                                if head or ended:                   # класс строки определён (как в feed) либо строка кончилась пустой
                                    blank = False
                                    put(oversize_noise if head and head[0] != "{" else oversize_json)
                            dropping = not ended
                            blank = blank and dropping
                            continue
                        buf.append(chunk)
                        size += len(chunk)
                        if size - (1 if ended else 0) > MAX_LINE_CHARS:      # длина без завершающего LF — как в feed
                            head = "".join(buf).lstrip(JSON_WS)         # как в feed: первый непробельный символ ВСЕЙ строки,
                            buf, size, dropping = [], 0, not ended      # а не первой порции
                            if head or ended:                           # пустая строка целиком — как в feed, считаем событием
                                put(oversize_noise if head and head[0] != "{" else oversize_json)
                            else:
                                blank = True                            # видимого символа ещё не было: ждём его в хвосте строки
                        elif ended:
                            put("".join(buf))
                            buf, size = [], 0
                    if buf and not dropping:
                        put("".join(buf))                      # последняя строка без перевода строки на EOF
                    if blank:
                        put(oversize_json)                     # сверхдлинная пробельная строка на EOF без видимого символа
                except (OSError, ValueError):
                    pass
                finally:
                    put(None)

            abort_box: list[str] = []                           # первая строка ABORT обёртки: ищется по ВСЕМУ stderr, а не по сохранённой части

            def err_reader():
                got = 0
                head, head_done = "", False                     # начало текущей строки; шаблон ABORT может разорваться между порциями
                try:
                    while True:
                        chunk = raw_err.readline(READ_CHUNK)    # ограниченными порциями: строка без конца не копится
                        if not chunk:
                            if head and not head_done and not abort_box:
                                found = _abort_line(head, len(head) < ABORT_HEAD_MAX)     # поток кончился посреди строки
                                if found:
                                    abort_box.append(found)
                            break
                        ended = chunk.endswith("\n")             # граница строки — LF, как у `^` в регулярном выражении
                        if not head_done and not abort_box:
                            head += chunk[: ABORT_HEAD_MAX - len(head)]
                            if ended or len(head) >= ABORT_HEAD_MAX:
                                found = _abort_line(head, ended and len(head) < ABORT_HEAD_MAX)
                                if found:
                                    abort_box.append(found)
                                head_done = True
                        if ended:                               # продолжение длинной строки — не начало строки
                            head, head_done = "", False
                        if got < STDERR_LIMIT:
                            part = chunk[: STDERR_LIMIT - got]
                            err_buf.append(part)
                            got += len(part)
                except (OSError, ValueError):
                    pass

            wstate = {"state": "incomplete", "error": ""}        # ok — промпт записан и сброшен ЦЕЛИКОМ

            def writer():
                # запись промпта — в своей нити: процесс, не читающий stdin, не должен блокировать отсечку по тишине;
                # итог записи сохраняется: ответ на НЕПОЛНО переданное задание успехом не считается
                try:
                    proc.stdin.write(prompt)
                    proc.stdin.flush()
                    wstate["state"] = "ok"
                except (OSError, ValueError) as e:
                    wstate["state"], wstate["error"] = "error", type(e).__name__
                finally:
                    try:
                        proc.stdin.close()
                    except (OSError, ValueError):
                        pass

            threading.Thread(target=reader, daemon=True).start()
            err_thread = threading.Thread(target=err_reader, daemon=True)
            err_thread.start()
            writer_thread = threading.Thread(target=writer, daemon=True)
            writer_thread.start()

            dec = StreamDecoder(resume)
            run["dec"] = dec
            last_activity = last_print = t0
            exited_at: float | None = None

            def beat(now: float) -> None:
                nonlocal last_print
                if now - last_print < core.TRANSPORT_HEARTBEAT_SEC:
                    return
                _say(f"    … жду ответ модели (codex): без вывода {int(now - last_print)} с, "
                     f"тишина потока {int(now - last_activity)} с (отсечка по тишине {idle:g} с)")
                last_print = now

            empty = object()
            while True:
                if exited_at is not None:
                    wait = min(core.TRANSPORT_POLL_SEC, 0.25)
                else:        # ожидание не длиннее остатка срока тишины: отсечка не опаздывает на целый оборот опроса
                    wait = min(core.TRANSPORT_POLL_SEC, max(0.01, idle - (time.monotonic() - last_activity)))
                try:
                    line = out_q.get(timeout=wait)
                except queue.Empty:
                    line = empty
                now = time.monotonic()
                if line is None:
                    break
                if line is oversize_json or line is oversize_noise:
                    if dec.feed_oversize(line is oversize_json):
                        break
                elif line is not empty:
                    before = dec.events
                    done = dec.feed(line)
                    if dec.events != before:
                        last_activity = now                    # активность — только корректный JSON-объект
                        beat(now)
                    if done:
                        break
                else:
                    beat(now)
                # оба срока проверяются на КАЖДОМ обороте, независимо от заполненности очереди: непрерывный шум не
                # продлевает ни жизнь молчащего процесса, ни дочитывание канала после выхода процесса
                if exited_at is None and proc.poll() is not None:
                    exited_at = now
                if exited_at is not None:
                    if now - exited_at > EXIT_DRAIN_SEC:
                        run["pipe_held"] = True                # канал не закрылся за EXIT_DRAIN_SEC: его держит потомок либо хвост не разобран
                        break
                elif now - last_activity > idle:
                    run["idle_killed"] = True
                    _kill_tree(proc)
                    break
            if dec.terminal == "protocol_error":
                run["killed_protocol"] = True
                _kill_tree(proc)
            if run["pipe_held"]:
                _kill_tree(proc)                               # остатки группы, державшие канал, не оставляем сиротами
            terminal = dec.terminal in ("completed", "failed")

            try:
                # терминал есть — процессу дают спокойно завершиться; нет (поток закрыт без терминала при живом процессе) —
                # событий больше не будет, ждём недолго (хвост stderr, код выхода) и убиваем: срок тишины не растягивается
                run["rc"] = _wait_exit(proc, out_q, TERMINAL_WAIT_SEC if terminal else EXIT_DRAIN_SEC)
            except subprocess.TimeoutExpired:
                if terminal:
                    run["killed_after_terminal"] = True
                else:
                    run["killed_eof"] = True
                _kill_tree(proc)
                try:
                    run["rc"] = proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    run["rc"] = proc.poll()
        except BaseException:
            _kill_tree(proc)                                   # Ctrl-C/SystemExit, сбой запуска нити или чтения
            try:
                proc.wait(timeout=5)                           # не оставляем зомби
            except (subprocess.TimeoutExpired, OSError):
                pass
            raise
        finally:
            stop.set()
        _kill_tree(proc)                                       # потомки, унаследовавшие каналы, не переживают вызов
        err_thread.join(timeout=2)
        writer_thread.join(timeout=2)                          # группа убита: запись, ещё висевшая на канале, получает EPIPE
        run["stdin"], run["stdin_error"] = wstate["state"], wstate["error"]    # не успела завершиться — остаётся incomplete
        run["stderr"] = "".join(err_buf)
        run["abort_line"] = abort_box[0] if abort_box else ""
        run["started"], run["wall_s"] = wall_started, time.monotonic() - t0
        return run

    # --- итог вызова ---

    @staticmethod
    def _rc_kind(run: dict) -> str:
        if run["idle_killed"]:
            return "killed_idle"
        if run["killed_protocol"]:
            return "killed_protocol"
        if run["killed_after_terminal"]:
            return "killed_after_terminal"
        if run["killed_eof"]:
            return "killed_eof"                        # stdout закрыт без терминала, процесс жив и убит
        if run["pipe_held"]:
            return "pipe_held"                         # процесс вышел, канал не закрылся за EXIT_DRAIN_SEC (убиты остатки группы)
        rc = run["rc"]
        if rc is None:
            return "unknown"
        if rc == 0:
            return "clean"
        return "signal" if rc < 0 else "exit_nonzero"

    def _finish(self, run: dict, *, model: str, effort: str, tag: str, role: str, persona: str, mode: str,
                resume: str | None, idle: float, state: dict | None = None) -> tuple[str, str | None, float]:
        core = self.core
        dec: StreamDecoder = run["dec"]
        meta = getattr(self._tls, "meta", None)
        if not isinstance(meta, dict):
            meta = self._tls.meta = {}
        outcome = dec.outcome()
        stderr = run["stderr"].strip()                     # для показа и поиска ошибок; ABORT — `run["abort_line"]`, найденная по строкам исходного stderr (якорь `^`)
        rc = run["rc"]
        # при нарушении протокола полученные id — только в meta.thread_observed: идентификатор вызова — запрошенный (resume) или None
        sid = resume if outcome == "protocol_error" else (dec.thread_id or resume)
        # токены ЭТОГО вызова: полный согласованный usage начисляется и при `no_final` (ход завершён корректно, токены
        # потрачены); при protocol_error/turn.failed/нет терминала — 0 и «разрыв» на нити с базой
        thread = sid
        row = _agy.price_for(self.cx.get("prices") if isinstance(self.cx.get("prices"), list) else [], model, "")
        tariff = json.dumps(row, sort_keys=True, ensure_ascii=False, default=str) if row else ""
        call_id = uuid.uuid4().hex                         # опознаёт запись этого вызова в журнале (для сверки журнала с meta)
        if outcome in ("success", "no_final"):
            with self._mx:
                vec, usage_src, exact, entry = self._book.preview(thread, dec.usage, resume=bool(resume), tariff=tariff)
        else:
            vec, usage_src, exact, entry = ZERO_VEC, "none", False, None     # база не сдвигается: нить помечается разрывом
        tok = {"in": vec[0], "cache_read": vec[1], "cache_write": vec[2], "out": vec[3], "thinking": vec[4]}
        cost = _agy.cost_of(tok, row)
        if cost is None:
            cost = 0.0
            self._warn_once(f"price:{model}",
                            f"    codex.prices: для {model} нет строки таблицы цен — токены считаются, цена = $0 "
                            f"(добавь строку с match, входящим в имя модели)")
        cost_known = row is not None
        exact = bool(exact and cost_known)
        started = float(run.get("started") or time.time())
        wall_ms = int(float(run.get("wall_s") or 0.0) * 1000)
        final = dec.final_message()
        msgs = dec.messages                                # один проход: материализация O(n) не повторяется
        kind = self._rc_kind(run)
        final_meta = {                                     # в `meta` попадает ТОЛЬКО в `publish` — после журнала и `commit` базы
            "stop_reason": "end_turn" if outcome == "success" else "error", "is_error": False, "api_error_status": None,
            "subtype": outcome, "terminal_reason": outcome, "num_turns": 1,
            "messages": len(msgs), "thinking_chars": 0, "thinking_tokens_peak": tok["thinking"],
            "tail_msgs": [m["text"] for m in msgs if not m["invalidated"] and m["text"].strip()][-TAIL_MSGS_MAX:],
            "tokens": tok, "thread_id": sid, "thread_observed": list(dec.thread_observed),
            "text_source": "final_answer" if (final and outcome == "success") else None,
            "final_messages": dec.final_count(),
            "noise_lines": dec.noise_lines, "bad_json": dec.bad_json, "unknown_events": dict(dec.unknown_events),
            "diagnostics": list(dec.diagnostics), "tool_errors": list(dec.tool_errors)[:5],
            "commands_completed": dec.commands_completed, "commands_failed": dec.commands_failed,
            "commands_ok": dec.commands_ok,
            "commands": list(dec.command_results), "commands_dropped": dec.commands_dropped,
            "writes": dec.writes, "other_items": dict(dec.other_items), "message_before_turn": dec.message_before_turn,
            "commands_before_turn": dec.commands_before_turn,
            "rc": rc, "rc_kind": kind, "killed_after_terminal": run["killed_after_terminal"],
            "killed_eof": run["killed_eof"], "pipe_held": run["pipe_held"], "stdin": run["stdin"], "call_id": call_id,
            "usage_src": usage_src, "cost_exact": exact, "cost_known": cost_known, "cost_usd": cost,
            "model_observed": False, "effort_observed": False, "approval_observed": False,
        }
        if dec.protocol_reason:
            final_meta["protocol_reason"] = dec.protocol_reason

        def publish(name: str) -> None:
            """Публикация итога вызова: строка журнала (`transcripts/_usage.jsonl`) → `commit` базы → `meta`. Журнал и учёт
            не бросают (сбой записи — предупреждение), прерывание где-либо до конца оставляет вызов неопубликованным: `call`
            пометит нить разрывом. Единственное известное окно — прерывание между записью журнала и `commit`: ход попадёт
            в журнал, а следующая дельта (`result_delta_gap`, `cost_exact=false`) посчитает его ещё раз."""
            if self.usage_log is not None:
                try:
                    rec = {"v": 1, "call_id": call_id, "ts": datetime.now().isoformat(timespec="seconds"), "epoch": round(started, 3),
                           "role": role, "persona": persona, "tag": tag, "alias": model, "model": model,
                           "effort": effort, "mode": mode, "transport": "codex",
                           "models": {model: {"in": tok["in"], "out": tok["out"], "cache_read": tok["cache_read"],
                                              "cache_write": tok["cache_write"], "cost_usd": cost,
                                              "thinking": tok["thinking"]}},
                           "cost_usd": cost, "cost_known": cost_known, "cost_exact": exact,
                           "usage_src": usage_src, "duration_ms": wall_ms, "wall_ms": wall_ms, "num_turns": 1,
                           "ok": name == "result", "outcome": name, "session_id": sid, "rc": rc, "rc_kind": kind}
                    err = core.append_usage_record(self.usage_log, rec)
                except Exception as e:                          # учёт не должен ронять серию
                    err = f"{type(e).__name__}: {e}"
                if err:
                    with self._mx:
                        first = not self._usage_warned
                        self._usage_warned = True
                    if first:
                        _say(f"ЖУРНАЛ ВЫЗОВОВ: не пишется ({err}); на ход серии не влияет, дашборд не увидит токены", file=sys.stderr)
            with self._mx:
                self._book.commit(thread, entry)
            meta.update(final_meta)
            if state is not None:
                state["published"] = True                       # дальше — только штатные `raise`/`return` итога

        # 1. нарушение протокола потока
        if outcome == "protocol_error":
            publish("protocol_error")
            raise core.ClaudeTransportError(
                f"codex: нарушение протокола потока: {dec.protocol_reason}",
                session_id=resume, cost=cost)                  # запрошенный id (resume) либо None; полученные — в meta
        # 2. turn.failed
        if outcome == "turn_failed":
            err = dec.failed_message
            if ENV_ERROR_RE.search(err):
                publish("env_error")
                raise core.EnvironmentProblem(f"codex: {_clip(err, 240)}")
            if resume and RESUME_MISSING_RE.search(err):
                publish("resume_failed")
                raise core.ClaudeTransportError(f"resume сессии не удался: {_clip(err, 200)}", session_id=sid, cost=cost)
            m = ERROR_STATUS_RE.search(err)
            final_meta["is_error"] = True
            final_meta["api_error_status"] = int(m.group(1)) if m else None
            publish("turn_failed")
            return f"API Error: {_clip(err, 600)}", sid, cost
        # 3. нет терминала
        if outcome == "no_terminal":
            if run["idle_killed"]:
                publish("idle_kill")
                raise core.ClaudeTransportError(
                    f"таймаут неактивности {idle:g}s (нет событий потока от codex; процесс убит)", session_id=sid, cost=cost)
            abort_line = run.get("abort_line", "")
            if abort_line:
                publish("env_error")
                raise core.EnvironmentProblem(f"обёртка codex отказала в запуске: {_clip(abort_line.strip(), 240)}")
            shown = stderr or dec.last_error               # пустой stderr: причина — в верхнеуровневом событии `error`
            if ENV_ERROR_RE.search(shown):
                publish("env_error")
                raise core.EnvironmentProblem(f"codex отказал в запуске (rc={rc}): {_clip(shown, 300)}")
            if resume and RESUME_MISSING_RE.search(shown):
                publish("resume_failed")
                raise core.ClaudeTransportError(f"resume сессии не удался: {_clip(shown, 200)}", session_id=sid, cost=cost)
            publish("no_terminal")
            raise core.ClaudeTransportError(
                f"codex завершился без turn.completed/turn.failed (rc={rc}, последнее событие "
                f"{dec.last_event or 'нет'}): {_clip(shown, 200)}", session_id=sid, cost=cost)
        # 4. ход завершён без явного финала
        if outcome == "no_final":
            publish("no_final")
            raise core.ClaudeTransportError(
                "turn.completed без финального сообщения (phase=final_answer): промежуточный текст и код выхода "
                "ответом не считаются", session_id=sid, cost=cost)
        # 5. успех возможен только при ПОЛНОСТЬЮ переданном задании: ответ на обрезанный промпт — не ревью задачи
        if run["stdin"] != "ok":
            final_meta.update({"stop_reason": "error", "subtype": "stdin_incomplete", "terminal_reason": "stdin_incomplete",
                               "text_source": None, "stdin_error": run["stdin_error"]})
            publish("stdin_incomplete")
            raise core.ClaudeTransportError(
                f"codex: промпт передан в stdin не полностью ({run['stdin_error'] or 'запись не завершена'}); ответ на "
                f"неполное задание не принимается", session_id=sid, cost=cost)
        publish("result")
        self._count_tools(dec.commands_ok)             # только ПРИНЯТЫЙ ответ: команды отброшенных попыток чтением не считаются
        return final["text"], sid, cost
