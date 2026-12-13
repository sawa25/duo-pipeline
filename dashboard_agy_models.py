"""Список моделей Antigravity CLI для дашборда: из чего выбирать модели персонажей режимов expert / gemini / pair2.

Источник — `agy models` (та же команда, что оркестратор вызывает в предполёте серий): строки `slug<TAB>Имя (Уровень)`.
В список входит всё, что вернул CLI: встроенные модели Gemini/Claude и пользовательские — GLM, если обёртка CLI на
машине их добавляет (docs/PROJECT-SETUP.md, «GLM под agy»). Дашборд ничего не знает про конкретные модели: набор
определяется выводом CLI.

Варианты одной модели с разным уровнем рассуждений (`gemini-4-neon-low|medium|high|xhigh`) сворачиваются в
СЕМЕЙСТВО «Gemini 4 Neon» с набором уровней: в конфиге хранится имя семейства (его разрешает `pick_model`) и отдельно
effort. Модель без уровней в имени (GLM) — семейство с пустым списком уровней: effort для неё должен быть пустым.

Команда может идти через машинную обёртку (маршрут, проверка прокси) и быть небыстрой, поэтому успех живёт `ttl_sec`
(по умолчанию 10 минут), неудача — `FAIL_TTL_SEC`, параллельные запросы получают прошлый ответ, а не очередь процессов.
Как и у панелей квоты, сбой — ЗНАЧЕНИЕ (`state` + сообщение), не исключение: остальная панель от него не зависит.
Только stdlib; разбор вывода — общий с транспортом (`agy_transport.parse_models`).
"""

from __future__ import annotations

import re
import threading
import time

from agy_transport import EFFORT_ORDER, norm, parse_models, slug_effort
from dashboard_quota import QuotaError
from dashboard_quota_agy import command_argv, run_subprocess

TTL_SEC = 600
STALE_MAX_SEC = 6 * 3600
FAIL_TTL_SEC = 60
TIMEOUT_SEC = 90
LEVEL_SUFFIX_RE = re.compile(r"\s*\(\s*(?:low|medium|high|xhigh|max)\s*\)\s*$", re.IGNORECASE)
# префикс slug → подпись группы в выпадающем списке; незнакомый префикс — «Другие»
PROVIDER_LABELS = (("gemini", "Gemini"), ("claude", "Claude"), ("glm", "GLM (z.ai)"))

_run = run_subprocess        # умолчание сервиса; тесты подменяют его (tests/conftest.py), чтобы не звать настоящий agy


def provider_of(slug: str) -> str:
    for prefix, label in PROVIDER_LABELS:
        if slug.startswith(prefix):
            return label
    return "Другие"


def group_families(models: list[dict]) -> list[dict]:
    """Строки `parse_models` → семейства: {name, provider, levels, slugs{уровень|"" → slug}}. Порядок — по первому
    появлению в выводе CLI (встроенные модели выше пользовательских, как их показывает сам CLI)."""
    out: dict[str, dict] = {}
    for m in models:
        slug, display = m["slug"], m["display"]
        level = slug_effort(m)
        name = LEVEL_SUFFIX_RE.sub("", display).strip() or slug
        fam = out.setdefault(norm(name), {"name": name, "provider": provider_of(slug), "levels": [], "slugs": {}})
        fam["slugs"].setdefault(level, slug)
        if level and level not in fam["levels"]:
            fam["levels"].append(level)
    for fam in out.values():
        fam["levels"].sort(key=EFFORT_ORDER.index)
    return list(out.values())


def find_family(families: list[dict], name: str) -> dict | None:
    """Семейство по имени из конфига (без регистра и разделителей); не нашлось — по точному slug одного из вариантов
    (в пользовательском конфиге могли вписать `gemini-4-carbon-high`, а не имя семейства «Gemini 4 Carbon»)."""
    key = norm(name)
    if not key:
        return None
    by_name = next((f for f in families if norm(f["name"]) == key), None)
    if by_name is not None:
        return by_name
    return next((f for f in families if key in {norm(s) for s in f["slugs"].values()}), None)


class AgyModelsService:
    """`get()` — словарь для /api/agy/models; никогда не бросает исключений."""

    def __init__(self, cfg: dict | None = None, *, core=None, runner=None, now=time.time, ttl_sec: float = TTL_SEC):
        self.argv = command_argv(cfg, core)
        self.runner = runner or _run
        self.now = now
        self.ttl = float(ttl_sec)
        self._lock = threading.Lock()
        self._busy = threading.Lock()
        self._result: dict | None = None
        self._result_at = 0.0
        self._result_ttl = 0.0
        self._last_ok: dict | None = None

    def _payload(self, families: list[dict], fetched_at: float, error: QuotaError | None) -> dict:
        return {"ok": bool(families), "state": error.state if error else "ok", "message": error.message if error else "",
                "stale": bool(error and families), "fetched_at": fetched_at, "families": families}

    def _fetch(self) -> list[dict]:
        rc, out, err = self.runner(self.argv + ["models"], float(TIMEOUT_SEC))
        models = parse_models(out) if rc == 0 else []
        if not models:
            tail = " ".join((err or out or "").split())[:160]
            raise QuotaError("unavailable", f"`{self.argv[0]} models` не вернул список моделей (rc={rc})"
                                            + (f": {tail}" if tail else ""))
        return group_families(models)

    def _refresh(self) -> dict:
        now = self.now()
        try:
            res = self._payload(self._fetch(), now, None)
        except QuotaError as e:
            return self._failure(e, now)
        except Exception as e:                           # не должно случаться; панель из-за списка моделей падать не вправе
            return self._failure(QuotaError("unavailable", f"внутренняя ошибка разбора списка: {type(e).__name__}"), now)
        with self._lock:
            self._last_ok = res
            self._result, self._result_at, self._result_ttl = res, now, self.ttl
        return res

    def _failure(self, err: QuotaError, now: float) -> dict:
        with self._lock:
            last = self._last_ok
            if last and now - last["fetched_at"] <= STALE_MAX_SEC:
                res = self._payload(last["families"], last["fetched_at"], err)
            else:
                res = self._payload([], now, err)
            self._result, self._result_at, self._result_ttl = res, now, min(self.ttl, FAIL_TTL_SEC)
        return res

    def get(self) -> dict:
        now = self.now()
        with self._lock:
            hit = self._result if self._result and now - self._result_at < self._result_ttl else None
            stale = self._result
        if hit is not None:
            return hit
        if not self._busy.acquire(blocking=False):      # кто-то уже опрашивает: не копим очередь процессов
            return stale or {"ok": False, "state": "loading", "message": "запрос списка моделей идёт…",
                             "stale": False, "fetched_at": None, "families": []}
        try:
            return self._refresh()
        finally:
            self._busy.release()
