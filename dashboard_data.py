"""Данные дашборда `duo dashboard`: обзор серий, журнал вызовов, матрица моделей персонажей, блокировки.

Принципы (панель — НЕ часть пайплайна):
  * серии читаются только на чтение: state.json, orchestrator.log, transcripts/_usage.jsonl;
  * «жива ли серия» определяется по /proc/locks, а не пробой flock: оркестратор берёт `.lock` через
    LOCK_EX|LOCK_NB, и чужая проба LOCK_SH на микросекунды могла бы дать стартующему `run` ложное
    «уже выполняется». Нет /proc/locks (не Linux) — прежняя проба `lock_held` оркестратора;
  * единственная запись в данные — пользовательский слой конфига (`_user_config_path`, вне git): выбор
    моделей персонажей. Сохранение перепроверяет блокировки и пишет атомарно.

Модуль не импортирует duo_pipeline: рабочий модуль оркестратора (`core`) передаётся снаружи (так не
получается второй копии модуля, когда панель запущена как `duo_pipeline.py dashboard serve`).
"""

from __future__ import annotations

import copy
import json
import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path

from agy_transport import effort_embedded, same_model_name

AGY_MODES = ("expert", "gemini", "pair2")    # режимы на транспорте agy (= duo_pipeline.AGY_MODES; сверяет тест)
# серии, которые надзор может довести до конца сам (или которые идут прямо сейчас): их персонажи блокируются
ACTIVE_KINDS = ("running", "starting", "dead", "halted")
# серия стоит и ждёт человека — не блокирует, но при продолжении возьмёт новую модель (мягкое предупреждение)
SOFT_PHASES = ("impl_pending", "needs_human")
SOFT_MAX_AGE_SEC = 7 * 86400

PERSONA_RU = {"feynman": "Фейнман", "socrates": "Сократ", "torvalds": "Торвальдс", "meadows": "Медоуз"}
MODEL_ROLE_KEYS = ("models.executor", "models.chairman", "models.reviewer", "solo.model")
# режимы на agy: модель и уровень рассуждений каждой роли лежат в разделе режима (`pair2.reviewer.model`, …) и
# выбираются из списка `agy models`; у режимов duo/pair (claude CLI, алиасы GLM) — свои строки матрицы
AGY_ROLES = (("executor", "исполнитель"), ("reviewer", "проверяющий"))
AGY_FIELDS = ("model", "effort")


def agy_key(mode: str, role: str, field: str) -> str:
    return f"{mode}.{role}.{field}"


AGY_KEYS = tuple(agy_key(m, r, f) for m in AGY_MODES for r, _ in AGY_ROLES for f in AGY_FIELDS)

_SAVE_LOCK = threading.Lock()
_LEDGER_CACHE: dict[str, tuple[tuple[int, int], dict]] = {}


# --- пассивная проверка «серия жива» ------------------------------------------------------------------------


def lock_holder(task_dir: Path, proc_locks: str = "/proc/locks") -> tuple[bool | None, int | None]:
    """(жив, pid держателя) по /proc/locks, БЕЗ обращения к flock. Учитываются только исключительные (WRITE)
    блокировки FLOCK — именно их берёт оркестратор. (None, None) — пассивно определить нельзя.

    Ключ совпадения — (major, minor, inode) файла `.lock`. На некоторых ФС (btrfs) устройство в /proc/locks
    не совпадает со stat: тогда совпадение по одному inode принимается, только если у держателя этот файл
    действительно открыт (/proc/<pid>/fd)."""
    lock = Path(task_dir) / ".lock"
    try:
        st = os.stat(lock)
    except OSError:
        return False, None
    try:
        text = Path(proc_locks).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None, None
    want = (os.major(st.st_dev), os.minor(st.st_dev), st.st_ino)
    loose: list[int] = []
    for line in text.splitlines():
        parts = line.split()
        if "FLOCK" not in parts or "->" in parts:             # «->» — ожидающий, не держатель
            continue
        i = parts.index("FLOCK")
        try:
            if parts[i + 2] != "WRITE":
                continue
            pid = int(parts[i + 3])
            maj, mnr, ino = parts[i + 4].split(":")
            key = (int(maj, 16), int(mnr, 16), int(ino))
        except (IndexError, ValueError):
            continue
        if key == want:
            return True, pid
        if key[2] == want[2]:
            loose.append(pid)
    for pid in loose:
        try:
            fds = os.listdir(f"/proc/{pid}/fd")
        except OSError:
            continue
        for fd in fds:
            try:
                s = os.stat(f"/proc/{pid}/fd/{fd}")
            except OSError:
                continue
            if (s.st_dev, s.st_ino) == (st.st_dev, st.st_ino):
                return True, pid
    return False, None


# --- чтение файлов серии --------------------------------------------------------------------------------------


def tail_lines(path: Path, n: int = 30, max_bytes: int = 65536) -> list[str]:
    """Последние n непустых строк файла; читается только хвост (лог может быть мегабайтным)."""
    try:
        size = Path(path).stat().st_size
        with open(path, "rb") as f:
            f.seek(max(0, size - max_bytes))
            data = f.read()
    except OSError:
        return []
    lines = data.decode("utf-8", errors="replace").splitlines()
    if size > max_bytes and lines:
        lines = lines[1:]                                     # первая строка хвоста могла быть оборвана
    return [ln for ln in lines if ln.strip()][-n:]


def norm_model(name: str) -> str:
    """`glm-5.4[1m]` → `glm-5.4` (суффикс контекста — свойство профиля, не модели)."""
    return str(name or "").split("[")[0].strip()


def _num(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _zero_tokens() -> dict:
    return {"in": 0, "out": 0, "cache_read": 0, "cache_write": 0}


TOKEN_KEYS = ("in", "out", "cache_read", "cache_write")


def _add_tokens(dst: dict, src: dict) -> None:
    for k in TOKEN_KEYS:                                       # dst может содержать и нетокенные поля (model, calls…)
        dst[k] += int(_num(src.get(k)))


def read_ledger(path: Path) -> list[dict]:
    rows: list[dict] = []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue                                  # недописанная/битая строка — пропуск
                if isinstance(rec, dict):
                    rows.append(rec)
    except OSError:
        pass
    return rows


def aggregate_ledger(rows: list[dict]) -> dict:
    """Строки журнала вызовов → итоги: по моделям, по ролям/персонажам, суммы."""
    by_model: dict[str, dict] = {}
    by_role: dict[str, dict] = {}
    total = _zero_tokens()
    cost = 0.0
    wall = 0.0
    failed = 0
    first = last = None
    for r in rows:
        models = r.get("models") if isinstance(r.get("models"), dict) else {}
        role = str(r.get("persona") or r.get("role") or "?")
        main = norm_model(r.get("model") or r.get("alias") or "?")
        entries = {norm_model(k): v for k, v in models.items() if isinstance(v, dict)}
        if not entries:                                        # вызов без учёта токенов (обрыв): цена и счётчик
            entries = {main: {"cost_usd": r.get("cost_usd") or 0.0}}
        rec_cost = 0.0
        rec_tok = _zero_tokens()
        for m, d in entries.items():
            e = by_model.setdefault(m, {"model": m, "calls": 0, "failed": 0, "cost_usd": 0.0, "aliases": [],
                                        "roles": {}, **_zero_tokens()})
            e["calls"] += 1
            if not r.get("ok", True):
                e["failed"] += 1
            e["cost_usd"] += _num(d.get("cost_usd"))
            _add_tokens(e, d)
            if r.get("alias") and m == main and r["alias"] not in e["aliases"]:
                e["aliases"].append(r["alias"])
            e["roles"][role] = e["roles"].get(role, 0) + 1
            rec_cost += _num(d.get("cost_usd"))
            _add_tokens(rec_tok, d)
        ro = by_role.setdefault(role, {"role": role, "calls": 0, "failed": 0, "cost_usd": 0.0, "models": [],
                                       **_zero_tokens()})
        ro["calls"] += 1
        ro["failed"] += 0 if r.get("ok", True) else 1
        ro["cost_usd"] += rec_cost
        _add_tokens(ro, rec_tok)
        for m in entries:
            if m not in ro["models"]:
                ro["models"].append(m)
        _add_tokens(total, rec_tok)
        cost += _num(r.get("cost_usd")) or rec_cost
        wall += _num(r.get("wall_ms")) / 1000.0
        failed += 0 if r.get("ok", True) else 1
        ts = _num(r.get("epoch"))
        if ts:
            first = ts if first is None else min(first, ts)
            last = ts if last is None else max(last, ts)
    for e in by_model.values():
        e["cost_usd"] = round(e["cost_usd"], 4)
    for e in by_role.values():
        e["cost_usd"] = round(e["cost_usd"], 4)
    return {"calls": len(rows), "failed": failed, "cost_usd": round(cost, 4), "wall_sec": round(wall, 1),
            "tokens": total, "first_at": first, "last_at": last,
            "models": sorted(by_model.values(), key=lambda e: (-e["cost_usd"], e["model"])),
            "roles": sorted(by_role.values(), key=lambda e: (-e["cost_usd"], e["role"]))}


def ledger_summary(path: Path) -> dict | None:
    """Итоги журнала серии (None — журнала нет: серия начата до его появления). Кэш по (mtime, размер):
    панель опрашивает раз в несколько секунд, а журнал дописывается только по завершении вызова."""
    try:
        st = Path(path).stat()
    except OSError:
        return None
    key = (st.st_mtime_ns, st.st_size)
    hit = _LEDGER_CACHE.get(str(path))
    if hit and hit[0] == key:
        return hit[1]
    summ = aggregate_ledger(read_ledger(path))
    _LEDGER_CACHE[str(path)] = (key, summ)
    return summ


_MODELS_LINE = re.compile(
    r"^(?P<who>[^:]+):\s*(?P<alias>[^\s,→]+)(?:\s*→\s*(?P<model>[^,]+?))?(?:,\s*effort\s*(?P<effort>\w+))?\s*$")


def parse_models_log(path: Path) -> list[dict]:
    """Строки `МОДЕЛИ:` журнала серии → [{who, alias, model, effort}] без повторов. Это запасной источник для
    серий, начатых до журнала вызовов: токенов тут нет, только кто на какой модели работал."""
    out: list[dict] = []
    seen: set[tuple] = set()
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                i = line.find("МОДЕЛИ:")
                if i < 0:
                    continue
                for seg in line[i + len("МОДЕЛИ:"):].strip().split("; "):
                    m = _MODELS_LINE.match(seg.strip())
                    if not m:
                        continue
                    ent = {"who": m["who"].strip(), "alias": m["alias"], "model": norm_model(m["model"] or ""),
                           "effort": m["effort"] or ""}
                    key = (ent["who"], ent["alias"], ent["model"])
                    if key not in seen:
                        seen.add(key)
                        out.append(ent)
    except OSError:
        pass
    return out


def _parse_iso(s) -> float | None:
    try:
        return datetime.fromisoformat(str(s)).timestamp()
    except (TypeError, ValueError):
        return None


def _inflight(st: dict) -> dict | None:
    ex = st.get("inflight")
    if isinstance(ex, dict) and ex:
        return {"kind": "executor", "what": str(ex.get("step") or "?"), "since": str(ex.get("at") or "")}
    rv = st.get("inflight_review")
    if isinstance(rv, dict) and rv:
        return {"kind": "review", "what": str(rv.get("rev") or "?"), "since": str(rv.get("at") or "")}
    return None


# --- слои конфига и модели ------------------------------------------------------------------------------------


def alias_label(real: str, alias: str) -> str:
    return f"{norm_model(real) or alias} ({alias})" if real or alias else ""


class Data:
    """Чтение данных для панели. `core` — рабочий модуль duo_pipeline; `cfg` — cfg запуска (нужен `_config_path`)."""

    def __init__(self, core, cfg: dict, *, now=time.time, proc_locks: str = "/proc/locks", agy_models=None):
        self.core = core
        self.cfg = cfg
        self.agy_models = agy_models                           # сервис списка моделей agy (dashboard_agy_models) или None
        self.now = now
        self.proc_locks = proc_locks
        self._labels: dict[str, dict[str, str]] = {}           # claude_config_dir → {алиас: подпись} на время запроса

    # ----- проекты и серии -----------------------------------------------------------------------------

    def _config_path(self) -> Path:
        return Path(self.cfg.get("_config_path") or self.core.DEFAULT_CONFIG)

    def alive(self, task_dir: Path) -> tuple[bool, int | None]:
        alive, pid = lock_holder(task_dir, self.proc_locks)
        if alive is None:                                      # нет /proc/locks: прежняя проба оркестратора
            return bool(self.core.lock_held(task_dir)), None
        return alive, pid

    def _project_layer(self, repo: Path) -> dict:
        try:
            return self.core._read_json_layer(Path(repo) / ".duo" / "config.json") or {}
        except SystemExit:
            return {}

    def iter_series(self, errors: list | None = None):
        """(проект, cfg проекта, слой проекта, каталог серии, state, info classify_task, pid) по реестру.
        Проекты, которые не удалось прочитать, попадают в `errors` (если список передан)."""
        errors = [] if errors is None else errors
        for repo in self.core.load_projects():
            if not repo.is_dir():
                errors.append({"project": str(repo), "error": "каталога нет"})
                continue
            try:
                cfg_p = self.core.cfg_for_repo(self._config_path(), repo)
            except SystemExit as e:
                errors.append({"project": str(repo), "error": str(e)})
                continue
            layer = self._project_layer(repo)
            sup = self.core.sup_cfg(cfg_p)
            arts = repo / cfg_p.get("artifacts_dir", "pipeline")
            for sf in sorted(arts.glob("*/state.json")):
                td = sf.parent
                try:
                    st = self.core.load_json(sf)
                except (OSError, ValueError):
                    continue
                if not isinstance(st, dict):
                    continue
                alive, pid = self.alive(td)
                info = self.core.classify_task(td, now=self.now(), stale_sec=sup["stale_sec"],
                                               dead_max_age_sec=sup["dead_max_age_sec"], alive=alive)
                yield repo, cfg_p, layer, td, st, info, pid

    @staticmethod
    def series_mode(st: dict) -> tuple[str, bool]:
        mode = st.get("mode")
        if mode in ("solo", "pair", "duo", "expert", "gemini", "pair2"):
            return mode, False
        return ("solo" if st.get("phase") == "solo" else "duo"), True

    def _times(self, st: dict, info: dict, td: Path) -> dict:
        now = self.now()
        started = _parse_iso(st.get("created"))
        if started is None:
            try:
                started = (td / "state.json").stat().st_ctime
            except OSError:
                started = None
        live = info["kind"] in ("running", "starting")
        if live:
            end = now
        else:
            wi = self.core.waiting_info(st, now=now)
            end = (wi or {}).get("since") or float(st.get("state_updated_at") or 0.0) or None
        elapsed = max(0.0, end - started) if started and end else None
        return {"started_at": started, "end_at": end, "elapsed_sec": None if elapsed is None else round(elapsed),
                "live": live}

    def alias_labels(self, cfg: dict) -> dict[str, str]:
        key = str(cfg.get("claude_config_dir") or "")
        if key not in self._labels:
            self._labels[key] = {m["alias"]: m["label"] for m in self.available_models(cfg)}
        return self._labels[key]

    def executor_info(self, cfg_p: dict, st: dict, mode: str) -> dict | None:
        """Исполнитель серии: на чём она реально работает (закреплён в state при первом запуске) и чем это
        отличается от ТЕКУЩЕЙ настройки. Расхождение — обычно флаг `run --executor-model` (он перебивает конфиг
        на серию); у серий новее правки `executor_model_source` это сказано прямо, у старых — только сравнение."""
        alias = str(st.get("executor_model") or "")
        if not alias:
            return None
        if mode in AGY_MODES:
            # expert/gemini/pair2: закреплён slug из `agy models`, настройка — имя («Gemini 4 Neon», «GLM 5.3»): сравниваем
            # по токенам имени без уровней, а не подстрокой («glm-5.3» входит в «glm-5.3-flash» — это разные модели);
            # профиль claude и его подписи к agy не относятся
            ex_cfg = self.core.expert_cfg(cfg_p, mode)["executor"]
            configured = str(ex_cfg["model"] or "")
            want_eff = str(ex_cfg.get("effort") or "")
            # у моделей agy уровень рассуждений зашит в slug: смена <режим>.executor.effort после старта серии на
            # закреплённый slug не влияет — это расхождение тоже показываем
            m = re.search(r"(?:^|[^a-z0-9])(xhigh|high|medium|low|max)(?:$|[^a-z0-9])", alias.lower())
            effort_differs = bool(m and want_eff and m.group(1) != want_eff)
            return {"alias": alias, "label": alias, "source": str(st.get("executor_model_source") or ""),
                    "configured": configured, "configured_label": f"{configured} ({want_eff})" if want_eff else configured,
                    "differs": (bool(configured.strip()) and not same_model_name(alias, configured)) or effort_differs}
        if mode == "solo":
            configured = str((cfg_p.get("solo") or {}).get("model") or cfg_p.get("model") or "")
        else:
            configured = str(self.core.role_model(cfg_p, "executor") or "")
        labels = self.alias_labels(cfg_p)
        return {"alias": alias, "label": labels.get(alias, alias), "source": str(st.get("executor_model_source") or ""),
                "configured": configured, "configured_label": labels.get(configured, configured),
                "differs": bool(configured) and alias != configured}

    def series_row(self, repo: Path, cfg_p: dict, td: Path, st: dict, info: dict, pid: int | None,
                   *, detail: bool = False) -> dict:
        log_path = td / "orchestrator.log"
        tail = tail_lines(log_path, n=30 if detail else 1)
        try:
            log_age = max(0, int(self.now() - log_path.stat().st_mtime))
        except OSError:
            log_age = None
        mode, inferred = self.series_mode(st)
        led = ledger_summary(td / "transcripts" / self.core.USAGE_LOG_NAME)
        spent = float(st.get("spent_usd") or 0.0)
        if mode in AGY_MODES:                            # <режим>.budget_usd = null — без лимита (0 — «не показывать»)
            base = self.core.expert_cfg(cfg_p, mode).get("budget_usd")
            limit = (float(base) + float(st.get("budget_extra_usd") or 0.0)) if base else 0.0
        else:
            limit = float(cfg_p.get("limits", {}).get("budget_usd", 0) or 0) + float(st.get("budget_extra_usd") or 0.0)
        legacy = [] if led and led["calls"] else parse_models_log(log_path)
        coverage = None
        if led and spent > 0:
            coverage = round(min(1.0, led["cost_usd"] / spent), 3)
        halt = info.get("halt") if isinstance(info.get("halt"), dict) else None
        row = {
            "project": str(repo), "project_name": repo.name, "task": td.name, "mode": mode,
            "mode_inferred": inferred, "isolation": st.get("isolation") or "", "kind": info["kind"],
            "phase": st.get("phase", "?"), "alive": bool(info.get("alive")), "pid": pid,
            "last_line": tail[-1] if tail else "", "log_age_sec": log_age, "inflight": _inflight(st),
            "created": st.get("created"), **self._times(st, info, td),
            "spent_usd": round(spent, 4), "budget_usd": limit,
            "plan_iteration": st.get("plan_iteration", 0), "impl_iteration": st.get("impl_iteration", 0),
            "halt": {"kind": halt.get("kind"), "cause": halt.get("cause")} if halt else None,
            "executor_model": st.get("executor_model") or "",
            "executor": self.executor_info(cfg_p, st, mode),
            "usage": None if led is None else {
                "calls": led["calls"], "failed": led["failed"], "cost_usd": led["cost_usd"],
                "wall_sec": led["wall_sec"], "tokens": led["tokens"], "coverage": coverage,
                "models": [{k: e[k] for k in ("model", "aliases", "calls", "failed", "cost_usd", "in", "out",
                                              "cache_read", "cache_write")} for e in led["models"]]},
            "models_log": legacy,
        }
        if detail:
            row["log_tail"] = tail
            row["roles"] = [] if led is None else led["roles"]
            row["verdicts"] = [v for v in (st.get("verdicts") or []) if isinstance(v, dict)][-20:]
            row["stop_reason"] = str(st.get("stop_reason") or "")
        return row

    # ----- обзор -------------------------------------------------------------------------------------------

    def overview(self) -> dict:
        errors: list[dict] = []
        rows = [self.series_row(repo, cfg_p, td, st, info, pid)
                for repo, cfg_p, _layer, td, st, info, pid in self.iter_series(errors)]
        order = {"running": 0, "starting": 1, "dead": 2, "halted": 3}
        rows.sort(key=lambda r: (order.get(r["kind"], 9), -(r.get("end_at") or 0)))
        tok = _zero_tokens()
        for r in rows:
            if r["usage"]:
                _add_tokens(tok, r["usage"]["tokens"])
        return {"generated_at": self.now(), "series": rows, "errors": errors,
                "totals": {"series": len(rows), "running": sum(1 for r in rows if r["kind"] in ("running", "starting")),
                           "spent_usd": round(sum(r["spent_usd"] for r in rows), 4), "tokens": tok}}

    def series_detail(self, project: str, task: str) -> dict | None:
        for repo, cfg_p, _layer, td, st, info, pid in self.iter_series():
            if str(repo) == project and td.name == task:
                return self.series_row(repo, cfg_p, td, st, info, pid, detail=True)
        return None

    # ----- модели: слои, список, матрица -------------------------------------------------------------------

    def layers(self) -> tuple[dict, dict, dict]:
        """(cfg без пользовательского слоя, пользовательский слой как есть, cfg с ним). Битый пользовательский
        слой — SystemExit с путём (панель превращает его в понятное сообщение)."""
        core = self.core
        tool = copy.deepcopy(core.DEFAULTS)
        raw = core._read_json_layer(self._config_path())
        if raw:
            core.deep_merge(tool, raw)
        user = core._read_json_layer(core._user_config_path()) or {}
        merged = core.load_config(self._config_path(), repo=None)
        return tool, user, merged

    def available_models(self, merged: dict) -> list[dict]:
        core = self.core
        expect = merged.get("model_expect") if isinstance(merged.get("model_expect"), dict) else {}
        aliases: list[str] = [a for a in ("opus", "sonnet", "haiku") if a in expect]
        prof: dict[str, str] = {}
        try:
            env = core.load_json(Path(str(merged.get("claude_config_dir") or "")) / "settings.json").get("env") or {}
            for k, v in env.items():                           # читаются ТОЛЬКО переменные-алиасы моделей
                m = re.fullmatch(r"ANTHROPIC_DEFAULT_([A-Z0-9_]+)_MODEL", str(k))
                if m and isinstance(v, str) and v:
                    prof[m.group(1).lower()] = v
        except (OSError, ValueError, AttributeError):
            pass
        for a in [*expect, *prof]:
            if not str(a).startswith("_") and a not in aliases:
                aliases.append(a)
        out = []
        for a in aliases:
            real = prof.get(a) or ""
            want = str(expect.get(a) or "")
            shown = norm_model(real) or want or a
            out.append({"alias": a, "model": shown, "expected": want,
                        "drift": bool(real and want and norm_model(real) != want),
                        "label": f"{shown} ({a})"})
        return out

    def persona_names(self, merged: dict) -> list[str]:
        core = self.core
        names: list[str] = []
        for f in sorted((Path(core.SCRIPT_DIR) / "personas").glob("council-*.md")):
            names.append(f.stem[len("council-"):])
        duo = merged.get("duo") if isinstance(merged.get("duo"), dict) else {}
        names += [*(duo.get("members_plan") or []), *(duo.get("members_impl") or [])]
        pair = merged.get("pair") if isinstance(merged.get("pair"), dict) else {}
        names += [pair.get("reviewer_plan"), pair.get("reviewer_impl")]
        models = merged.get("models") if isinstance(merged.get("models"), dict) else {}
        names += [k for k in models if not str(k).startswith("_") and k not in ("executor", "reviewer", "chairman")]
        out: list[str] = []
        for n in names:
            if isinstance(n, str) and n and n not in out:
                out.append(n)
        return sorted(out)

    @staticmethod
    def persona_label(name: str) -> str:
        base = name.rstrip("0123456789")
        suffix = name[len(base):]
        ru = PERSONA_RU.get(base)
        return f"{ru}-{suffix}" if ru and suffix else (ru or name)

    @staticmethod
    def _get(d: dict, key: str):
        cur = d
        for part in key.split("."):
            if not isinstance(cur, dict):
                return None
            cur = cur.get(part)
        return cur

    def _personas_of(self, cfg: dict, mode: str) -> list[tuple[str, str]]:
        """[(персонаж, фаза)] режима по cfg: pair — по одному на план/код; duo — члены дуэта."""
        core = self.core
        if mode == "pair":
            pm = cfg.get("pair") or {}
            return [(pm.get("reviewer_plan") or core.DEFAULTS["pair"]["reviewer_plan"], "план"),
                    (pm.get("reviewer_impl") or core.DEFAULTS["pair"]["reviewer_impl"], "код")]
        if mode == "duo":
            d = cfg.get("duo") or {}
            return ([(n, "план") for n in d.get("members_plan") or []]
                    + [(n, "код") for n in d.get("members_impl") or []])
        return []

    def used_keys(self, cfg_p: dict, layer: dict, mode: str, st: dict, kind: str) -> set[str]:
        """Какие ключи настроек определяют модели этой серии при её (пере)запуске. Ключ, который серия берёт
        из СВОЕГО проектного слоя, сюда не входит: правка машинного слоя её не затронет."""
        own = layer.get("models") if isinstance(layer.get("models"), dict) else {}
        models = cfg_p.get("models") if isinstance(cfg_p.get("models"), dict) else {}
        keys: set[str] = set()
        for persona, _ph in self._personas_of(cfg_p, mode):
            if persona in own:
                continue
            keys.add(f"models.{persona}")
            if persona not in models and "reviewer" not in own:
                keys.add("models.reviewer")                      # персонаж берёт модель из общего ключа
        if mode == "duo" and "chairman" not in own:
            keys.add("models.chairman")
        if mode in AGY_MODES:
            # режимы agy: проверяющий берёт модель и уровень из конфига при каждом (пере)запуске процесса серии;
            # исполнитель — модель только пока не закреплена в state; уровень — пока не закреплён slug с уровнем,
            # зашитым в имя (`gemini-4-neon-high`: конфиг на него уже не влияет), а slug без уровня получает его
            # флагом на каждом вызове — тогда правка уровня действует на живую серию и блокируется
            sect = layer.get(mode) if isinstance(layer.get(mode), dict) else {}
            pinned = str(st.get("executor_model") or "")
            for role, _ru in AGY_ROLES:
                own_role = sect.get(role) if isinstance(sect.get(role), dict) else {}
                for field in AGY_FIELDS:
                    if field in own_role:
                        continue                                 # ключ у проекта свой
                    if role == "executor" and pinned and (field == "model" or (field == "effort" and effort_embedded(pinned))):
                        continue                                 # исполнитель закреплён: на эту серию ключ не влияет
                    keys.add(agy_key(mode, role, field))
        if mode not in AGY_MODES and kind in ("running", "starting", "dead") and not st.get("executor_model"):
            ownk = "solo.model" if mode == "solo" else "models.executor"
            sect = layer.get("solo") if mode == "solo" else own
            sub = "model" if mode == "solo" else "executor"
            if not (isinstance(sect, dict) and sub in sect):
                keys.add(ownk)                                   # исполнитель ещё не закреплён за серией
        return keys

    def is_hard_active(self, cfg_p: dict, kind: str, halt: dict | None) -> bool:
        """Серия, чьи персонажи блокируются: идёт сейчас (running/starting), умерла без остановки (dead — надзор
        перезапустит) либо остановлена так, что надзор возобновит её САМ (halt.kind из supervisor.auto_resume_kinds
        при включённом auto_resume). Остановка под решение человека (лимит, бюджет, эрраты, env) — не блокировка:
        она ждёт человека (мягкое предупреждение), иначе забытая серия держала бы настройки вечно."""
        if kind in ("running", "starting", "dead"):
            return True
        if kind != "halted":
            return False
        sup = self.core.sup_cfg(cfg_p)
        return bool(sup.get("auto_resume")) and str((halt or {}).get("kind")) in set(sup.get("auto_resume_kinds") or [])

    def activity(self, executors: list | None = None) -> tuple[dict[str, list[dict]], dict[str, list[dict]]]:
        """(жёсткие блокировки, мягкие предупреждения): ключ настройки → серии, которых он касается.
        Если передан список `executors`, в него добавляются НЕзавершённые серии, исполнитель которых закреплён
        не на том алиасе, что в текущей настройке (например, флагом запуска): правка настройки их не затронет."""
        hard: dict[str, list[dict]] = {}
        soft: dict[str, list[dict]] = {}
        now = self.now()
        for repo, cfg_p, layer, td, st, info, _pid in self.iter_series():
            kind, phase = info["kind"], st.get("phase")
            mode, _inf = self.series_mode(st)
            if executors is not None and kind != "done":
                ex = self.executor_info(cfg_p, st, mode)
                if ex and ex["differs"]:
                    executors.append({"project": repo.name, "project_path": str(repo), "task": td.name, "mode": mode,
                                      "kind": kind, **{k: ex[k] for k in ("alias", "label", "source", "configured",
                                                                          "configured_label")}})
            if self.is_hard_active(cfg_p, kind, info.get("halt")):
                target = hard
            elif kind in ("idle", "halted") and phase in SOFT_PHASES:
                wi = self.core.waiting_info(st, now=now)
                if not wi or now - wi["since"] > SOFT_MAX_AGE_SEC:
                    continue
                target = soft
            else:
                continue
            ent = {"project": repo.name, "project_path": str(repo), "task": td.name, "mode": mode,
                   "kind": kind, "phase": phase}
            for k in self.used_keys(cfg_p, layer, mode, st, kind):
                target.setdefault(k, []).append(ent)
        return hard, soft

    def _project_overrides(self) -> dict[str, list[dict]]:
        out: dict[str, list[dict]] = {}
        for repo in self.core.load_projects():
            if not repo.is_dir():
                continue
            layer = self._project_layer(repo)
            models = layer.get("models") if isinstance(layer.get("models"), dict) else {}
            for k, v in models.items():
                if not str(k).startswith("_") and isinstance(v, str):
                    out.setdefault(f"models.{k}", []).append({"project": repo.name, "value": v})
            solo = layer.get("solo") if isinstance(layer.get("solo"), dict) else {}
            if isinstance(solo.get("model"), str):
                out.setdefault("solo.model", []).append({"project": repo.name, "value": solo["model"]})
            for mode in AGY_MODES:
                sect = layer.get(mode) if isinstance(layer.get(mode), dict) else {}
                for role, _ru in AGY_ROLES:
                    own_role = sect.get(role) if isinstance(sect.get(role), dict) else {}
                    for field in AGY_FIELDS:
                        if isinstance(own_role.get(field), str):
                            out.setdefault(agy_key(mode, role, field), []).append(
                                {"project": repo.name, "value": own_role[field]})
        return out

    def rows_spec(self, merged: dict) -> list[dict]:
        """Строки матрицы без значений: ключ, подпись, режимы."""
        persona_use: dict[str, dict[str, list[str]]] = {}
        for mode in ("pair", "duo"):
            for persona, ph in self._personas_of(merged, mode):
                phases = persona_use.setdefault(persona, {}).setdefault(mode, [])
                if ph not in phases:
                    phases.append(ph)
        rows = [
            {"key": "solo.model", "kind": "executor", "label": "Исполнитель solo", "modes": {"solo": []},
             "note": "новые solo-серии; у начатой серии модель закреплена; флаг `run --executor-model` перебивает"},
            {"key": "models.executor", "kind": "executor", "label": "Исполнитель pair/duo",
             "modes": {"pair": [], "duo": []},
             "note": "новые серии; у начатой серии модель закреплена; флаг `run --executor-model` перебивает"},
            {"key": "models.chairman", "kind": "chairman", "label": "Председатель", "modes": {"duo": []},
             "note": "свод и триаж дуэта"},
        ]
        for name in self.persona_names(merged):
            rows.append({"key": f"models.{name}", "kind": "persona", "persona": name,
                         "label": f"{self.persona_label(name)} ({name})", "modes": persona_use.get(name, {}),
                         "note": ""})
        rows.append({"key": "models.reviewer", "kind": "default", "label": "Остальные ревьюеры (по умолчанию)",
                     "modes": {}, "note": "персонажи без собственной записи"})
        return rows

    def models(self) -> dict:
        core = self.core
        try:
            tool, user, merged = self.layers()
        except SystemExit as e:
            return {"error": str(e), "rows": [], "models": [], "modes": {}, "user_config": str(core._user_config_path())}
        avail = self.available_models(merged)
        by_alias = {m["alias"]: m for m in avail}
        pinned_other: list[dict] = []
        hard, soft = self.activity(pinned_other)
        over = self._project_overrides()
        user_models = user.get("models") if isinstance(user.get("models"), dict) else {}
        rows = []
        for spec in self.rows_spec(merged):
            key = spec["key"]
            user_v = self._get(user, key)
            tool_v = self._get(tool, key)
            if spec["kind"] == "persona":
                eff = core.role_model(merged, "reviewer", spec["persona"])
                inherited = tool_v or str(self._get(tool, "models.reviewer") or "")
                src = "пользователь" if user_v else ("инструмент" if tool_v else "по умолчанию (общий ключ)")
            else:
                eff = str(self._get(merged, key) or "")
                inherited = str(tool_v or "")
                src = "пользователь" if user_v else "инструмент"
            locked_by = hard.get(key, [])
            rows.append({
                **spec, "value": user_v if isinstance(user_v, str) else None,
                "effective": eff, "effective_label": by_alias.get(eff, {}).get("label") or eff,
                "inherited": inherited, "inherited_label": by_alias.get(inherited, {}).get("label") or inherited,
                "source": src, "effort": core.role_effort(merged, eff),
                "locked": bool(locked_by), "locked_by": locked_by, "soft": soft.get(key, []),
                "project_overrides": over.get(key, []),
            })
        return {"rows": rows, "models": avail, "modes": self.modes_view(merged, by_alias),
                "agy": self.agy_rows(tool, user, merged, hard, soft, over),
                "user_config": str(core._user_config_path()), "user_models": {k: v for k, v in user_models.items()
                                                                              if not str(k).startswith("_")},
                "drift": [m["label"] for m in avail if m["drift"]], "executor_pinned_other": pinned_other}

    @staticmethod
    def _union(*lists) -> list[dict]:
        seen, out = set(), []
        for lst in lists:
            for e in lst:
                key = (e.get("project_path"), e.get("task"))
                if key not in seen:
                    seen.add(key)
                    out.append(e)
        return out

    def agy_rows(self, tool: dict, user: dict, merged: dict, hard: dict, soft: dict, over: dict) -> list[dict]:
        """Строки выбора моделей для режимов на agy: по режиму — исполнитель и проверяющий (модель + уровень).
        Варианты моделей панель берёт отдельным запросом (`/api/agy/models`): `agy models` небыстрая команда."""
        core = self.core
        out = []
        for mode in AGY_MODES:
            eff, inh = core.expert_cfg(merged, mode), core.expert_cfg(tool, mode)
            rows = []
            for role, role_ru in AGY_ROLES:
                mk, ek = agy_key(mode, role, "model"), agy_key(mode, role, "effort")
                label = role_ru if role == "executor" else f"{role_ru} {eff['reviewer'].get('name') or ''}".strip()
                rows.append({
                    "mode": mode, "role": role, "label": label, "model_key": mk, "effort_key": ek,
                    "model_value": self._get(user, mk) if isinstance(self._get(user, mk), str) else None,
                    "effort_value": self._get(user, ek) if isinstance(self._get(user, ek), str) else None,
                    "effective_model": str(eff[role].get("model") or ""), "effective_effort": str(eff[role].get("effort") or ""),
                    "inherited_model": str(inh[role].get("model") or ""), "inherited_effort": str(inh[role].get("effort") or ""),
                    "model_locked_by": self._union(hard.get(mk, [])),
                    "effort_locked_by": self._union(hard.get(ek, [])),
                    "locked_by": self._union(hard.get(mk, []), hard.get(ek, [])),
                    "soft": self._union(soft.get(mk, []), soft.get(ek, [])),
                    "project_overrides": [*[{**o, "field": "модель"} for o in over.get(mk, [])],
                                          *[{**o, "field": "effort"} for o in over.get(ek, [])]]})
            for r in rows:                                       # блокировки по полям: модель и уровень замкнуты независимо
                r["model_locked"] = bool(r["model_locked_by"])
                r["effort_locked"] = bool(r["effort_locked_by"])
                r["locked"] = bool(r["locked_by"])
            out.append({"mode": mode, "rows": rows})
        return out

    def agy_families(self) -> tuple[list[dict] | None, str]:
        """(семейства моделей agy | None, причина недоступности). Берутся у сервиса списка; сбой не бросает."""
        if self.agy_models is None:
            return None, "список моделей agy не подключён к панели"
        try:
            res = self.agy_models.get()
        except Exception as e:                                   # noqa: BLE001 — список моделей панель не роняет
            return None, f"список моделей agy не получен: {type(e).__name__}"
        if res.get("ok") and res.get("families"):
            return res["families"], ""
        return None, str(res.get("message") or "список моделей agy недоступен")

    def modes_view(self, merged: dict, by_alias: dict) -> dict:
        """Состав режимов «кто на какой модели» — только для чтения (редактируются строки матрицы)."""
        core = self.core

        def ent(role: str, alias: str, key: str) -> dict:
            return {"role": role, "key": key, "alias": alias,
                    "label": by_alias.get(alias, {}).get("label") or alias,
                    "effort": core.role_effort(merged, alias)}

        solo_alias = str((merged.get("solo") or {}).get("model") or merged.get("model") or "")
        exec_alias = core.role_model(merged, "executor")
        out = {"solo": [ent("исполнитель", solo_alias, "solo.model")],
               "pair": [ent("исполнитель", exec_alias, "models.executor")],
               "duo": [ent("исполнитель", exec_alias, "models.executor")]}
        for mode in ("pair", "duo"):
            for persona, ph in self._personas_of(merged, mode):
                out[mode].append(ent(f"{self.persona_label(persona)}: {ph}", core.role_model(merged, "reviewer", persona),
                                     f"models.{persona}"))
        out["duo"].append(ent("председатель", core.role_model(merged, "chairman"), "models.chairman"))
        # expert/gemini/pair2 идут через agy: модели — имена из `agy models`, а не алиасы профиля claude; здесь только для
        # чтения (правится секция режима в конфиге — docs/CHEATSHEET-CONTROL.md, «Режим expert», «Режим gemini», «Режим pair2»)
        for mode in AGY_MODES:
            ex = core.expert_cfg(merged, mode)
            out[mode] = [
                {"role": "исполнитель (agy)", "key": f"{mode}.executor.model", "alias": "",
                 "label": str(ex["executor"].get("model") or "—"), "effort": str(ex["executor"].get("effort") or "")},
                {"role": f"проверяющий {ex['reviewer'].get('name') or mode} (agy)", "key": f"{mode}.reviewer.model",
                 "alias": "", "label": str(ex["reviewer"].get("model") or "—"),
                 "effort": str(ex["reviewer"].get("effort") or "")}]
        return out

    # ----- сохранение --------------------------------------------------------------------------------------

    def _check_agy_value(self, key: str, v, families: list[dict] | None, why: str) -> str:
        """Значение ключа `<режим>.<роль>.model|effort` допустимо? Пустая строка — да, иначе текст ошибки.
        Сброс к умолчанию (None) допустим всегда; имя модели — только из актуального списка `agy models`."""
        if v is None:
            return ""
        field = key.rsplit(".", 1)[1]
        if not isinstance(v, str):
            return f"{key}: ожидается строка либо null"
        if field == "effort":
            if v not in ("", *self.core.EFFORT_LEVELS):
                return f"{key}: уровень {v!r} неизвестен (допустимы {', '.join(self.core.EFFORT_LEVELS)} или пусто)"
            return ""
        if families is None:
            return f"{key}: выбор модели невозможен — {why}"
        from dashboard_agy_models import find_family
        if find_family(families, v) is None:
            return f"{key}: модель {v!r} нет в `agy models` ({', '.join(f['name'] for f in families[:12])})"
        return ""

    def _check_agy_pairs(self, todo: dict, tool: dict, user: dict, families: list[dict] | None) -> str:
        """Итоговая пара «модель + уровень» затронутой роли согласована: у модели без уровней (GLM) effort пуст.
        Без списка моделей (сброс к умолчанию, правка одного effort) пара не проверяется — её проверит предполёт серии."""
        if not families:
            return ""
        from dashboard_agy_models import find_family
        core = self.core
        pairs = {(k.split(".")[0], k.split(".")[1]) for k in todo if k in AGY_KEYS}
        for mode, role in sorted(pairs):
            base = core.expert_cfg(tool, mode)[role]

            def eff(field: str, mode=mode, role=role, base=base):
                key = agy_key(mode, role, field)
                v = todo[key] if key in todo else self._get(user, key)
                return base.get(field) if v is None else v
            model, effort = str(eff("model") or ""), str(eff("effort") or "")
            fam = find_family(families, model)
            if fam is None:
                return f"{mode}.{role}.model: модель {model!r} нет в `agy models`"
            if not fam["levels"] and effort:
                return (f"{mode}.{role}: у модели {fam['name']} нет уровней рассуждений — effort должен быть пустым, "
                        f"а не {effort!r}")
        return ""

    @staticmethod
    def _put(d: dict, path: list[str], v) -> None:
        """Записать (или удалить при None) значение по пути `a.b.c`; опустевшие секции не оставляем."""
        if v is None:
            chain, cur = [], d
            for part in path[:-1]:
                if not isinstance(cur.get(part), dict):
                    return
                chain.append((cur, part))
                cur = cur[part]
            cur.pop(path[-1], None)
            for parent, part in reversed(chain):
                if not parent[part]:
                    parent.pop(part, None)
            return
        cur = d
        for part in path[:-1]:
            if not isinstance(cur.get(part), dict):
                cur[part] = {}
            cur = cur[part]
        cur[path[-1]] = v

    def save_models(self, changes) -> tuple[int, dict]:
        """Применить {ключ: алиас|None}. Всё или ничего: любая ошибка/блокировка — файл не тронут.
        Коды: 200 — записано (или менять нечего); 400 — неверный запрос; 409 — серия использует персонажа;
        422 — пользовательский слой не читается. Чтение слоя, проверка блокировок и запись — под одним замком
        панели: две одновременные правки не затрут друг друга (запросы идут из разных потоков сервера)."""
        with _SAVE_LOCK:
            return self._save_models(changes)

    def _save_models(self, changes) -> tuple[int, dict]:
        core = self.core
        if not isinstance(changes, dict) or not changes:
            return 400, {"error": "ожидается непустой объект {ключ: алиас|null}"}
        try:
            tool, user, merged = self.layers()
        except SystemExit as e:
            return 422, {"error": f"{e}; панель файл не перезаписывает — исправьте или удалите его"}
        aliases = {m["alias"] for m in self.available_models(merged)}
        keys = {r["key"] for r in self.rows_spec(merged)}
        # `agy models` небыстрая команда: список нужен только правкам ключей agy (модели duo/pair её не ждут)
        families, why = self.agy_families() if any(k in AGY_KEYS for k in changes) else (None, "")
        todo: dict[str, str | None] = {}
        for k, v in changes.items():
            if k in AGY_KEYS:
                bad = self._check_agy_value(k, v, families, why)
                if bad:
                    return 400, {"error": bad}
            elif k not in keys:
                return 400, {"error": f"неизвестная настройка {k!r}"}
            elif v is not None and (not isinstance(v, str) or v not in aliases):
                return 400, {"error": f"{k}: модель {v!r} не из списка ({', '.join(sorted(aliases))})"}
            if self._get(user, k) != v:
                todo[k] = v
        if not todo:
            return 200, {"changed": [], "message": "изменений нет"}
        bad = self._check_agy_pairs(todo, tool, user, families)
        if bad:
            return 400, {"error": bad}
        hard, _soft = self.activity()
        blocked = {k: hard[k] for k in todo if hard.get(k)}
        if blocked:
            return 409, {"error": "серии используют эти настройки — изменение отложено до их завершения",
                         "locked": blocked}
        new = copy.deepcopy(user)
        for k, v in todo.items():
            self._put(new, k.split("."), v)
        path = core._user_config_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            core.save_json(path, new)
        except OSError as e:
            return 500, {"error": f"не удалось записать {path}: {e}"}
        return 200, {"changed": sorted(todo), "message": f"записано в {path}"}
