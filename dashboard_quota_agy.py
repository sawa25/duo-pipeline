"""Квота подписки Antigravity для дашборда: окна «5 часов / неделя» по группам моделей и время их сброса.

Источник — `agy usage --json` (та же команда, что оркестратор вызывает в предполёте серий режимов expert/gemini/pair2):
проценты остатка и ISO-время сброса по группам моделей («Gemini Models» — Neon, Carbon, Hydrogen; «Claude and GPT
models» — Opus, Sonnet). Команда токенов не тратит и прав не требует, но может быть обёрнута машинной командой
(`expert.agy.command` слоёв конфига: прокси, проверка маршрута), поэтому она не быстрая и не должна вызываться
часто: успех живёт `refresh_sec` (по умолчанию 5 минут — окна на 5 часов и неделю меняются медленно), неудача —
`FAIL_TTL_SEC`, а параллельные опросы получают прошлый ответ, а не очередь процессов.

Остальное устроено как у квоты z.ai (`dashboard_quota.py`) — «чтобы не мешать панели»: ошибка — ЗНАЧЕНИЕ
(`state` + понятное сообщение), а не исключение; удачные данные до часа показываются как устаревшие; без CLI —
тихое состояние `no_cli`. Ответ содержит только проценты, имена групп/моделей и времена сброса.

Только stdlib; разбор вывода — общий с транспортом (`agy_transport.parse_usage`).
"""

from __future__ import annotations

import os
import shlex
import subprocess
import threading
import time

from agy_transport import parse_usage
from dashboard_quota import QuotaError, fmt_moment, resolve_tz

STALE_MAX_SEC = 3600
FAIL_TTL_SEC = 120
DEFAULTS = {"enabled": True, "refresh_sec": 300, "timeout_sec": 40}
# имя группы из `agy usage` → подпись плашки; незнакомая группа показывается под своим именем
GROUP_LABELS = {"gemini models": "Gemini", "claude and gpt models": "Claude и GPT"}
WINDOW_LABELS = {"5h": "5 часов", "weekly": "неделя"}
WINDOW_ORDER = {"5h": 0, "weekly": 1}
EXHAUSTED_FRACTION = 0.005               # остаток ≤ 0,5 % считается исчерпанным (как в транспорте)


def run_subprocess(argv: list[str], timeout: float) -> tuple[int, str, str]:
    """Запуск команды CLI (`usage`, `models`); сбой запуска превращается в QuotaError (state `no_cli` / `unavailable`)."""
    env = dict(os.environ)
    env["NO_COLOR"] = "1"
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=env, check=False)
    except FileNotFoundError as e:
        raise QuotaError("no_cli", f"команда `{argv[0]}` (expert.agy.command) не найдена — установи Antigravity CLI "
                                   "либо укажи команду в машинном слое конфига") from e
    except subprocess.TimeoutExpired as e:
        raise QuotaError("unavailable", f"`{shlex.join(argv)[:100]}` не ответил за {timeout:g} с") from e
    except OSError as e:
        raise QuotaError("unavailable", f"не удалось запустить `{argv[0]}`: {type(e).__name__}") from e
    return p.returncode, p.stdout or "", p.stderr or ""


_run = run_subprocess        # умолчание сервиса; тесты подменяют его (tests/conftest.py), чтобы не звать настоящий agy


def command_argv(cfg: dict | None, core=None) -> list[str]:
    """argv команды CLI из `expert.agy.command` (слои инструмента/машины/проекта; по умолчанию `agy`)."""
    cmd = ""
    try:
        if core is not None and hasattr(core, "expert_cfg"):
            cmd = str(core.expert_cfg(cfg or {})["agy"].get("command") or "")
        else:
            ag = ((cfg or {}).get("expert") or {}).get("agy") or {}
            cmd = str(ag.get("command") or "")
    except (AttributeError, KeyError, TypeError):
        cmd = ""
    raw = os.path.expanduser(cmd or "agy")
    try:
        parts = shlex.split(raw)
    except ValueError:
        parts = [raw]
    return parts or ["agy"]


def interpret(groups: list[dict], tz, now: float) -> list[dict]:
    """Группы из `parse_usage` → плашки: у каждого окна процент ИСПОЛЬЗОВАННОГО (как у z.ai), время сброса в поясе tz."""
    out: list[dict] = []
    for g in groups:
        windows = []
        for b in sorted(g.get("buckets") or [], key=lambda x: (WINDOW_ORDER.get(x["window"], 9), x["window"])):
            rem = max(0.0, min(1.0, float(b["remaining"])))
            reset_at = b.get("reset_epoch")
            windows.append({"key": b["window"], "label": WINDOW_LABELS.get(b["window"], b["window"] or "окно"),
                            "percent": round(100.0 * (1.0 - rem), 1), "remaining_percent": round(100.0 * rem, 1),
                            "exhausted": rem <= EXHAUSTED_FRACTION, "reset_at": reset_at,
                            "reset_local": fmt_moment(reset_at, tz, now) if reset_at else ""})
        if not windows:
            continue
        name = str(g.get("name") or "")
        out.append({"name": name, "label": GROUP_LABELS.get(name.lower(), name or "группа"),
                    "models": list(g.get("models") or []), "windows": windows})
    out.sort(key=lambda g: (0 if g["label"] == "Gemini" else 1, g["label"]))
    return out


class AgyQuotaService:
    """`get()` — готовый к выдаче словарь для /api/quota/agy; никогда не бросает исключений."""

    def __init__(self, cfg: dict | None = None, *, core=None, runner=None, now=time.time):
        dash = (cfg or {}).get("dashboard")
        q = dash.get("quota") if isinstance(dash, dict) and isinstance(dash.get("quota"), dict) else {}
        own = q.get("agy") if isinstance(q.get("agy"), dict) else {}
        self.conf = {**DEFAULTS, **{k: v for k, v in own.items() if not str(k).startswith("_")}}
        tzname = str(q.get("timezone") or "Europe/Moscow")
        try:
            self.tz, self.tz_label = resolve_tz(tzname)
        except ValueError:
            tzname = "Europe/Moscow"
            self.tz, self.tz_label = resolve_tz(tzname)
        self.tzname = tzname
        self.argv = command_argv(cfg, core)
        self.runner = runner or _run
        self.now = now
        self._lock = threading.Lock()                   # состояние кэша
        self._busy = threading.Lock()                   # один запуск CLI за раз
        self._result: dict | None = None
        self._result_at = 0.0
        self._result_ttl = 0.0
        self._last_ok: dict | None = None               # последние удачные группы: показываются как устаревшие

    def _payload(self, groups: list[dict], fetched_at: float, error: QuotaError | None) -> dict:
        return {"enabled": True, "ok": bool(groups), "state": error.state if error else "ok",
                "message": error.message if error else "", "stale": bool(error and groups), "fetched_at": fetched_at,
                "tz": self.tzname, "tz_label": self.tz_label, "groups": groups}

    def _fetch(self, now: float) -> list[dict]:
        rc, out, err = self.runner(self.argv + ["usage", "--json"], float(self.conf["timeout_sec"]))
        groups = parse_usage(out) if rc == 0 else None
        if groups is None:
            tail = " ".join((err or out or "").split())[:160]
            raise QuotaError("unavailable", f"`{self.argv[0]} usage --json` не вернул квоту (rc={rc})"
                                            + (f": {tail}" if tail else ""))
        cards = interpret(groups, self.tz, now)
        if not cards:
            raise QuotaError("unavailable", "`usage --json` вернул пустой список лимитов")
        return cards

    def _refresh(self) -> dict:
        now = self.now()
        try:
            groups = self._fetch(now)
        except QuotaError as e:
            return self._failure(e, now)
        except Exception as e:                           # не должно случаться; панель из-за квоты падать не вправе
            return self._failure(QuotaError("unavailable", f"внутренняя ошибка разбора квоты: {type(e).__name__}"), now)
        res = self._payload(groups, now, None)
        with self._lock:
            self._last_ok = res
            self._result, self._result_at = res, now
            self._result_ttl = max(5.0, float(self.conf["refresh_sec"]))
        return res

    def _failure(self, err: QuotaError, now: float) -> dict:
        with self._lock:
            last = self._last_ok
            if last and now - last["fetched_at"] <= STALE_MAX_SEC:
                res = self._payload(last["groups"], last["fetched_at"], err)
            else:
                res = self._payload([], now, err)
            self._result, self._result_at = res, now
            self._result_ttl = min(float(self.conf["refresh_sec"]), FAIL_TTL_SEC)
        return res

    def get(self) -> dict:
        if not self.conf["enabled"]:
            return {"enabled": False}
        now = self.now()
        with self._lock:
            hit = self._result if self._result and now - self._result_at < self._result_ttl else None
            stale = self._result
        if hit is not None:
            return hit
        if not self._busy.acquire(blocking=False):      # кто-то уже опрашивает: не копим очередь процессов
            return stale or {"enabled": True, "ok": False, "state": "loading", "message": "запрос квоты идёт…",
                             "stale": False, "groups": [], "fetched_at": None, "tz": self.tzname,
                             "tz_label": self.tz_label}
        try:
            return self._refresh()
        finally:
            self._busy.release()
