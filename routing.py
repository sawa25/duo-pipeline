"""Маршрутизация харнессов: разным участникам серии — разные модели из разных харнессов (claude CLI, agy и codex; codex — только
проверяющий).

Модуль подключается лениво (только если у серии есть `state.run_plan` либо в конфиге включён `routing`) и получает
`core` — модуль duo_pipeline — аргументом (как agy_transport): тесты грузят оркестратор через importlib.

Что здесь живёт:
  * конфиг: `routing` (targets → сценарии pair|duo → roles/personas; presets — именованные связки моделей над формой
    pair|duo, только машинный слой), `profiles` (машинный слой), проверки `routing_problems`/`profiles_problems` —
    ЛЕНИВЫЕ (load_config исключений не бросает);
  * происхождение: профили запуска routed-серий берутся ТОЛЬКО из снимка машинного слоя `cfg["_machine_launch"]`
    (core.machine_snapshot): проект не подменит claude_bin/claude_config_dir/expert.agy; проектные claude_env_* —
    лишь белый список числовых лимитов (`LIMIT_VARS`);
  * план прогона `state.run_plan` (version 1): неизменяемая таблица назначений «участник → цель/профиль/драйвер/
    модель/effort/стиль + разрешённая идентичность модели»; сборка (`build_plan`), разрешение идентичностей
    (`resolve_plan`), структурная проверка сохранённого (`validate_saved_plan`), дрейф при продолжении (`drift`),
    пересборка проверяющих (`rebuild_candidate`);
  * диспетчер `RoutedTransport` — тот же контракт, что ClaudeGlm/AgyClient (`call` + статистика/мета/журнал вызовов),
    маршрутизация по (role, persona) на драйверы из реестра `DRIVER_FACTORIES`.

В плане нет путей, окружения, команд и секретов: только имена профилей/драйверов, модели и уровни."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

PLAN_VERSION = 1
SCENARIOS = ("pair", "duo")
STYLES = ("persona", "expert", "gemini", "pair2")
ACCESS_LEVELS = ("files", "shell", "none")
BUILTIN_PROFILES = {"claude": "claude", "agy": "agy"}
# стандартные алиасы claude CLI: фактическую модель за ними выбирает сам CLI и она может измениться незаметно
STANDARD_CLAUDE_ALIASES = frozenset({"opus", "sonnet", "haiku", "best", "default", "opusplan"})
# проектный слой может наложить на claude-профиль ТОЛЬКО эти числовые лимиты (остальное — машинный слой)
LIMIT_VARS = {
    "claude_env_plan": ("CLAUDE_CODE_MAX_OUTPUT_TOKENS",),
    "claude_env_full": ("CLAUDE_STREAM_IDLE_TIMEOUT_MS", "CLAUDE_BYTE_STREAM_IDLE_TIMEOUT_MS"),
}
PROFILE_KEYS = {"claude": ("driver", "claude_config_dir", "claude_bin"), "agy": ("driver", "command"),
                "codex": ("driver", "command")}
# драйверы, допущенные к сериям (планам прогона и профилям). Реестр DRIVER_FACTORIES может быть шире; codex допущен
# («волна 1») ТОЛЬКО проверяющим (reviewer/chairman): роль исполнителя codex — отказ на всех уровнях
PLAN_DRIVERS = ("claude", "agy", "codex")
# драйверы, которым нельзя назначить роль исполнителя (одна сессия на серию, правки репозитория — вне объёма адаптера)
REVIEWER_ONLY_DRIVERS = ("codex",)
# стили промпта проверяющего pair по драйверам (style≠persona допустим не всем): agy — все, codex — только нейтральные
DRIVER_STYLES = {"agy": STYLES, "codex": ("persona", "expert")}
# профили «по умолчанию»: доступны без описания в машинном слое, пока там нет профиля с тем же именем (ранее допустимый
# именованный профиль `codex` с другим драйвером сохраняет прежний смысл — встроенный не перекрывает пользовательский)
DEFAULT_PROFILES = {"codex": "codex"}
# launch-ключи секции `codex`, которые routed-серии берут ТОЛЬКО из снимка машинного слоя (как expert.agy)
CODEX_LAUNCH_KEYS = ("command", "reviewer_args")
TARGET_KEYS = ("profile", "model", "effort", "style")
ROUTING_KEYS = ("version", "enabled", "targets", "presets", "council_presets", *SCENARIOS)
# именованные пресеты (`routing.presets`): имя над формой pair|duo, называющее связку моделей на ролях. Только машинный слой:
# load_config вырезает `routing.presets` проектного `.duo/config.json` и ставит этот служебный маркер (ошибка валидации)
PRESET_NAME_RE = re.compile(r"[a-z0-9_-]+")
PRESETS_PROJECT_KEY = "_routing_presets_project"
ROUTING_LOG_NAME = "_routing.jsonl"


# --- реестр драйверов -----------------------------------------------------------------------------------------


def _make_claude(core, pcfg: dict):
    return core.ClaudeGlm(pcfg)


def _make_agy(core, pcfg: dict):
    return _agy_transport(core).AgyClient(core, pcfg, "expert", routed=True)


def _codex_transport(core):
    """Модуль codex_transport (ленивый импорт соседнего модуля — как agy_transport)."""
    if str(core.SCRIPT_DIR) not in sys.path:
        sys.path.insert(0, str(core.SCRIPT_DIR))
    import codex_transport
    return codex_transport


def _make_codex(core, pcfg: dict):
    return _codex_transport(core).CodexClient(core, pcfg)


# драйвер → фабрика (core, cfg профиля) -> транспорт с контрактом call()/reset_call_stats/take_call_stats/take_call_meta.
# Новый харнесс — адаптер + фабрика здесь; тесты подменяют фабрики поддельными драйверами. К сериям допущены драйверы
# из PLAN_DRIVERS (codex — только проверяющим: REVIEWER_ONLY_DRIVERS)
DRIVER_FACTORIES = {"claude": _make_claude, "agy": _make_agy, "codex": _make_codex}


# --- снимок машинного слоя и профили ---------------------------------------------------------------------------


def machine_layer(core, cfg: dict) -> dict:
    """Параметры запуска из машинного слоя: снимок load_config; нет снимка (cfg собран вручную) — cfg целиком."""
    snap = cfg.get("_machine_launch")
    return snap if isinstance(snap, dict) else core.machine_snapshot(cfg)


def _non_empty_str(v) -> bool:
    return isinstance(v, str) and bool(v.strip())


def profiles_problems(core, cfg: dict) -> list[str]:
    """Проверка именованных профилей машинного слоя (ленивая; ошибка типа не бросается при load_config)."""
    profiles = machine_layer(core, cfg).get("profiles")
    if profiles in (None, {}):
        return []
    if not isinstance(profiles, dict):
        return [f"profiles должен быть объектом (получено {type(profiles).__name__})"]
    bad: list[str] = []
    for name, p in profiles.items():
        if name in BUILTIN_PROFILES:
            bad.append(f"profiles.{name}: имя зарезервировано встроенным профилем (claude, agy)")
            continue
        if not isinstance(p, dict):
            bad.append(f"profiles.{name} должен быть объектом")
            continue
        driver = p.get("driver")
        if isinstance(driver, str) and driver in DRIVER_FACTORIES and driver not in PLAN_DRIVERS:
            bad.append(f"profiles.{name}.driver: драйвер {driver} зарегистрирован, но к сериям не допущен; "
                       f"допустимы {'|'.join(PLAN_DRIVERS)}")
            continue
        if not isinstance(driver, str) or driver not in PROFILE_KEYS:
            bad.append(f"profiles.{name}.driver: ожидается {'|'.join(PROFILE_KEYS)}, получено {driver!r}")
            continue
        for k, v in p.items():
            if k not in PROFILE_KEYS[driver]:
                bad.append(f"profiles.{name}.{k}: неизвестный ключ для драйвера {driver} "
                           f"(допустимы {', '.join(PROFILE_KEYS[driver])}; env/нативные аргументы пока не поддерживаются)")
            elif k != "driver" and not _non_empty_str(v):
                bad.append(f"profiles.{name}.{k} должен быть непустой строкой")
    return bad


def known_profiles(core, cfg: dict) -> dict[str, str]:
    """Имя профиля → драйвер (встроенные + корректные именованные профили машинного слоя)."""
    out = dict(BUILTIN_PROFILES)
    profiles = machine_layer(core, cfg).get("profiles")
    profiles = profiles if isinstance(profiles, dict) else {}
    for name, p in profiles.items():
        if (name not in BUILTIN_PROFILES and isinstance(p, dict) and p.get("driver") in PROFILE_KEYS
                and all(k in PROFILE_KEYS[p["driver"]] for k in p)):
            out[str(name)] = p["driver"]
    for name, drv in DEFAULT_PROFILES.items():
        if name not in profiles:                # пользовательский профиль с тем же именем (даже некорректный) встроенный не подменяет
            out[name] = drv
    return out


def profile_driver(core, cfg: dict, name: str) -> str:
    kinds = known_profiles(core, cfg)
    if name not in kinds:
        raise core.RoutingError(f"профиль {name!r} не найден" + _ignored_hint(cfg))
    return kinds[name]


def _ignored_hint(cfg: dict) -> str:
    return (" (ключ `profiles` из проектного .duo/config.json игнорируется — профили задаются только в машинном "
            "слое конфига)" if cfg.get("_profiles_project_ignored") else "")


def scenario_personas(core, cfg: dict, scenario: str) -> list[str]:
    """Персоны сценария — как Pipeline._members по обеим фазам: duo — members_plan/impl, pair — reviewer_plan/impl."""
    if scenario == "duo":
        d = cfg.get("duo") if isinstance(cfg.get("duo"), dict) else {}
        names = [*(d.get("members_plan") or []), *(d.get("members_impl") or [])]
    else:
        pm = cfg.get("pair") if isinstance(cfg.get("pair"), dict) else {}
        names = [pm.get(k) or core.DEFAULTS["pair"][k] for k in ("reviewer_plan", "reviewer_impl")]
    return list(dict.fromkeys(str(n) for n in names))


def _profile_params(core, cfg: dict, name: str) -> dict:
    """Параметры профиля из снимка машинного слоя: {driver, claude_bin, claude_config_dir, agy, codex_command}."""
    m = machine_layer(core, cfg)
    driver = profile_driver(core, cfg, name)
    named = {}
    if name not in BUILTIN_PROFILES:
        profiles = m.get("profiles") if isinstance(m.get("profiles"), dict) else {}
        named = profiles.get(name) or {}         # встроенный профиль «по умолчанию» (codex) в машинном слое не описан
    out = {"driver": driver, "claude_bin": m.get("claude_bin"), "claude_config_dir": m.get("claude_config_dir"),
           "agy": copy.deepcopy(m.get("agy") or {}), "codex_command": None}
    if driver == "claude":
        if named.get("claude_config_dir"):
            out["claude_config_dir"] = os.path.expandvars(os.path.expanduser(str(named["claude_config_dir"])))
        if named.get("claude_bin"):
            out["claude_bin"] = str(named["claude_bin"])
    elif driver == "codex":
        if named.get("command"):
            out["codex_command"] = str(named["command"])
    elif named.get("command"):
        out["agy"]["command"] = str(named["command"])
    return out


def _limit_env(machine_env: dict, project_env, keys: tuple[str, ...]) -> tuple[dict, list[str]]:
    """env-словарь профиля: машинный + числовые лимиты из белого списка итогового cfg; прочее проектное — в заметки."""
    env = {k: v for k, v in (machine_env or {}).items() if not str(k).startswith("_")}
    notes: list[str] = []
    if isinstance(project_env, dict):
        for k, v in project_env.items():
            if str(k).startswith("_") or env.get(k) == v:
                continue
            if k in keys:
                if isinstance(v, (int, str)) and not isinstance(v, bool) and str(v).strip().isdigit() and int(str(v)) > 0:
                    env[k] = str(v)
                else:
                    notes.append(f"{k}={v!r}: лимит должен быть положительным целым — проектное значение не действует")
            else:
                notes.append(f"{k}: проектный env не действует для routed-серий (задаётся в машинном слое)")
    return env, notes


def profile_cfg(core, cfg: dict, name: str) -> tuple[dict, list[str]]:
    """Производный cfg профиля routed-серии + заметки о проектных значениях, которые не действуют.

    Копия итогового cfg, где launch-параметры (claude_bin, claude_config_dir, expert.agy, claude_env_plan/full) —
    из снимка машинного слоя (+ белый список лимитов), карта `effort` ПУСТА (effort каждого вызова приходит явно из
    плана), а именованный профиль переопределяет claude_config_dir/claude_bin либо command agy."""
    params = _profile_params(core, cfg, name)
    m = machine_layer(core, cfg)
    out = copy.deepcopy(cfg)
    notes: list[str] = []
    for key in ("claude_bin", "claude_config_dir"):
        val = params[key]
        if name in BUILTIN_PROFILES and cfg.get(key) != val and not (cfg.get(key) in (None, "") and val in (None, "")):
            notes.append(f"{key} из конфига проекта не действует для routed-серий (берётся из машинного слоя)")
        if val is None:
            out.pop(key, None)
        else:
            out[key] = val
    for key, keys in LIMIT_VARS.items():
        out[key], ns = _limit_env(m.get(key) or {}, cfg.get(key), keys)
        notes += [f"{key}.{n}" for n in ns]
    expert = out.get("expert") if isinstance(out.get("expert"), dict) else {}
    if name in BUILTIN_PROFILES and isinstance(cfg.get("expert"), dict) \
            and (cfg["expert"].get("agy") or {}) != params["agy"]:
        notes.append("expert.agy из конфига проекта не действует для routed-серий (берётся из машинного слоя)")
    expert["agy"] = params["agy"]
    out["expert"] = expert
    # секция codex: launch-ключи (command, reviewer_args) — из снимка машинного слоя (нет в снимке — умолчание адаптера); command
    # именованного профиля с драйвером codex (машинный слой) переопределяет codex.command; прочее (prices, idle_min_sec,
    # models_timeout_sec) — как в итоговом cfg
    codex = copy.deepcopy(out["codex"]) if isinstance(out.get("codex"), dict) else {}
    machine_codex = m.get("codex") if isinstance(m.get("codex"), dict) else {}
    if isinstance(cfg.get("codex"), dict) \
            and any(cfg["codex"].get(k) != machine_codex.get(k) for k in CODEX_LAUNCH_KEYS if k in cfg["codex"]):
        notes.append("codex.command/reviewer_args из конфига проекта не действуют для routed-серий (берутся из машинного слоя)")
    for key in CODEX_LAUNCH_KEYS:
        if key in machine_codex:
            codex[key] = copy.deepcopy(machine_codex[key])
        else:
            codex.pop(key, None)
    if params.get("codex_command"):
        codex["command"] = params["codex_command"]
    out["codex"] = codex
    out["effort"] = {}
    for sec in ("gemini", "pair2"):                       # режимные переопределения agy к routed не относятся
        if isinstance(out.get(sec), dict):
            out[sec] = {**out[sec], "agy": {}}
    if not _non_empty_str(out.get("model")):
        out["model"] = "sonnet"
    return out, list(dict.fromkeys(notes))


def claude_env_forbidden(pcfg: dict) -> list[str]:
    """claude_env_plan/full routed-профиля не вправе задавать каталог профиля CLI и ANTHROPIC_* — это идентичность
    профиля, а не лимиты (её задаёт settings.json каталога claude_config_dir)."""
    bad: list[str] = []
    for key in ("claude_env_plan", "claude_env_full"):
        env = pcfg.get(key)
        for k in (env if isinstance(env, dict) else {}):
            ks = str(k)
            if ks == "CLAUDE_CONFIG_DIR" or ks.startswith("ANTHROPIC_"):
                bad.append(f"{key}.{ks} запрещён в routed-профиле: каталог профиля и модели задаёт settings.json "
                           f"(claude_config_dir), а не окружение вызова")
    return bad


# --- проверка секции routing -----------------------------------------------------------------------------------


def _block_problems(core, cfg: dict, where: str, form: str, block: dict, targets, kinds: dict,
                    *, allow_personas: bool = True) -> list[str]:
    """Ошибки блока назначений формы `form` (pair|duo): слот сценария `routing.pair|duo` либо пресет `routing.presets.<имя>`.
    Правила общие: ключи roles/personas, обязательные роли формы, исполнитель не на reviewer-only драйвере, персоны формы,
    цели из routing.targets, у duo — стиль цели только persona. `allow_personas=False` (pair-пресет): ключ `personas` — ошибка."""
    bad: list[str] = []
    keys = ("roles", "personas") if allow_personas else ("roles",)
    for k in block:
        if k not in keys:
            bad.append(f"{where}.{k}: неизвестный ключ (допустимы {', '.join(keys)})")
    roles = block.get("roles")
    if not isinstance(roles, dict):
        bad.append(f"{where}.roles обязателен: {{executor, reviewer" + (", chairman" if form == "duo" else "") + "}")
        roles = {}
    for k in roles:
        if k not in ("executor", "reviewer", "chairman"):
            bad.append(f"{where}.roles.{k}: неизвестная роль (executor|reviewer|chairman)")
    need = ("executor", "reviewer", "chairman") if form == "duo" else ("executor", "reviewer")
    for role in need:
        if not _non_empty_str(roles.get(role)):
            bad.append(f"{where}.roles.{role} обязателен")
    used: dict[str, str] = {}
    for role in ("executor", "reviewer", "chairman"):
        tname = roles.get(role)
        if tname is None or not _non_empty_str(tname):
            continue
        if isinstance(targets, dict) and tname not in targets:
            bad.append(f"{where}.roles.{role}: цель {tname!r} не описана в routing.targets")
        else:
            used[f"roles.{role}"] = tname
            tgt = targets.get(tname) if isinstance(targets, dict) else None
            drv = kinds.get(tgt.get("profile")) if isinstance(tgt, dict) and isinstance(tgt.get("profile"), str) else None
            if role == "executor" and drv in REVIEWER_ONLY_DRIVERS:
                bad.append(f"{where}.roles.executor: цель {tname!r} на драйвере {drv} — роль исполнителя для {drv} "
                           f"не поддерживается (только проверяющий/председатель)")
    personas = block.get("personas", {}) if allow_personas else {}
    if not isinstance(personas, dict):
        bad.append(f"{where}.personas должен быть объектом {{персона: цель}}")
        personas = {}
    allowed = scenario_personas(core, cfg, form)
    for pname, tname in personas.items():
        if pname not in allowed:
            bad.append(f"{where}.personas.{pname}: такой персоны нет в сценарии (участники: {', '.join(allowed)})")
        elif not _non_empty_str(tname) or (isinstance(targets, dict) and tname not in targets):
            bad.append(f"{where}.personas.{pname}: цель {tname!r} не описана в routing.targets")
        else:
            used[f"personas.{pname}"] = tname
    if form == "duo":
        for slot, tname in used.items():
            if isinstance(targets, dict) and isinstance(targets.get(tname), dict) \
                    and targets[tname].get("style", "persona") != "persona":
                bad.append(f"{where}.{slot}: цель {tname!r} со style={targets[tname]['style']} — стиль допустим "
                           f"только у проверяющего сценария pair")
    return bad


# --- пресеты: имя над формой pair|duo, называющее связку моделей на ролях -----------------------------------------


def preset_form(block) -> str | None:
    """Форма пресета выводится из блока (отдельного ключа нет): есть `roles.chairman` — duo, иначе pair. None — блок не объект
    либо `roles` не объект (диагностику даёт вызывающий; исключений нет)."""
    roles = block.get("roles") if isinstance(block, dict) else None
    if not isinstance(roles, dict):
        return None
    return "duo" if "chairman" in roles else "pair"


def preset_names(cfg: dict) -> list[str]:
    """Имена пресетов машинного слоя (отсортированы); нет секции/ключа/не объект — пусто."""
    r = cfg.get("routing") if isinstance(cfg.get("routing"), dict) else {}
    p = r.get("presets")
    return sorted(str(k) for k in p) if isinstance(p, dict) else []


def project_presets_problem(cfg: dict) -> str:
    """Текст ошибки, если проектный `.duo/config.json` пытался задать `routing.presets` (load_config вырезал ключ и оставил
    маркер); пусто — не пытался. Маркер истинен по самому наличию ключа (в т.ч. `{}`, null, не объект)."""
    mark = cfg.get(PRESETS_PROJECT_KEY)
    if not mark:
        return ""
    names = mark.get("names") if isinstance(mark, dict) else None
    shown = f" (найдены: {', '.join(names)})" if names else ""
    return (f"routing.presets: пресеты — машинный слой (config.json инструмента или ${{XDG_CONFIG_HOME:-~/.config}}/duo-pipeline/"
            f"config.json); в проектном .duo/config.json они не действуют{shown} — перенеси их в машинный слой")


def _presets_problems(core, cfg: dict, r: dict, targets, kinds: dict) -> list[str]:
    """Ошибки `routing.presets` (и проектного маркера): объект; имена по шаблону; каждый блок — правилами блока сценария своей
    формы (pair-пресет без `personas`)."""
    bad: list[str] = []
    mark = project_presets_problem(cfg)
    if mark:
        bad.append(mark)
    if "presets" not in r:
        return bad
    presets = r["presets"]
    if not isinstance(presets, dict):
        return [*bad, f"routing.presets должен быть объектом {{имя: {{roles, personas}}}} (получено {type(presets).__name__})"]
    for name, block in presets.items():
        where = f"routing.presets.{name}"
        if not isinstance(name, str) or not PRESET_NAME_RE.fullmatch(name):
            bad.append(f"{where}: имя пресета должно быть непустой строкой из [a-z0-9_-]")
        if not isinstance(block, dict):
            bad.append(f"{where} должен быть объектом {{roles, personas}}")
            continue
        form = preset_form(block)
        if form is None:
            bad.append(f"{where}.roles обязателен: объект {{executor, reviewer[, chairman]}} (форма пресета: есть roles.chairman — duo, "
                       f"иначе pair)")
            continue
        if form == "pair" and "personas" in block:
            bad.append(f"{where}.personas: персоны допустимы только в duo-пресете — добавь roles.chairman (duo) либо убери "
                       f"personas (pair: проверяющий один)")
            block = {k: v for k, v in block.items() if k != "personas"}              # одна ошибка на ключ, не две
        bad += _block_problems(core, cfg, where, form, block, targets, kinds, allow_personas=form == "duo")
    return bad


# --- council_presets: пресеты консилиума по вектору (P5 задания council) ------------------------------------

COUNCIL_ROLES = ("council.a", "council.b", "council.synth")


def council_preset_names(cfg: dict) -> list[str]:
    """Имена council-пресетов машинного слоя (отсортированы)."""
    r = cfg.get("routing") if isinstance(cfg.get("routing"), dict) else {}
    p = r.get("council_presets")
    return sorted(str(k) for k in p) if isinstance(p, dict) else []


def _council_presets_problems(core, cfg: dict, r: dict, targets, kinds: dict) -> list[str]:
    """Ошибки `routing.council_presets`: три обязательные роли council.a/b/synth, все — из targets, исполнителем
    назначить нельзя (проверяющий читает, не пишет). Лишние роли — ошибка."""
    if "council_presets" not in r:
        return []
    cps = r["council_presets"]
    if not isinstance(cps, dict):
        return [f"routing.council_presets должен быть объектом {{имя: {{roles}}}} (получено {type(cps).__name__})"]
    bad: list[str] = []
    for name, block in cps.items():
        where = f"routing.council_presets.{name}"
        if not isinstance(name, str) or not PRESET_NAME_RE.fullmatch(name):
            bad.append(f"{where}: имя пресета должно быть непустой строкой из [a-z0-9_-]")
        if not isinstance(block, dict):
            bad.append(f"{where} должен быть объектом {{roles}}")
            continue
        for k in block:
            if k != "roles":
                bad.append(f"{where}.{k}: неизвестный ключ (допустим только roles)")
        roles = block.get("roles")
        if not isinstance(roles, dict):
            bad.append(f"{where}.roles обязателен: {{council.a, council.b, council.synth}}")
            continue
        for k in roles:
            if k not in COUNCIL_ROLES:
                bad.append(f"{where}.roles.{k}: неизвестная роль (допустимы {', '.join(COUNCIL_ROLES)})")
        for role in COUNCIL_ROLES:
            tname = roles.get(role)
            if not _non_empty_str(tname):
                bad.append(f"{where}.roles.{role} обязателен")
            elif isinstance(targets, dict) and tname not in targets:
                bad.append(f"{where}.roles.{role}: цель {tname!r} не описана в routing.targets")
            elif isinstance(targets, dict):
                tgt = targets.get(tname)
                drv = kinds.get(tgt.get("profile")) if isinstance(tgt, dict) and isinstance(tgt.get("profile"), str) else None
                if drv in REVIEWER_ONLY_DRIVERS and role != "council.synth":
                    pass  # codex допустим: он работает как проверяющий (read-only)
    return bad


def council_preset_lookup(cfg: dict, name) -> tuple[dict | None, str]:
    """Council-пресет `name`: (блок с roles, "") либо (None, причина отказа). Без валидации targets
    (делает routing_problems); здесь — enabled/секция/имя/структура."""
    r = cfg.get("routing") if isinstance(cfg.get("routing"), dict) else {}
    if not r:
        return None, (f"council-пресет {name!r}: секция routing не задана — council-пресеты описываются в машинном "
                      f"слое (routing.targets + routing.council_presets)")
    if r.get("enabled") is False:
        return None, f"council-пресет {name!r}: routing.enabled=false — маршрутизация выключена"
    avail = council_preset_names(cfg)
    if not isinstance(name, str) or not PRESET_NAME_RE.fullmatch(name) or name not in avail:
        listed = f"доступны: {', '.join(avail)}" if avail else "в routing.council_presets пресетов нет"
        return None, (f"council-пресет {name!r} не найден ({listed}). Пример для docs/CHEATSHEET-CONTROL.md: "
                      f"routing.council_presets.councilastra: {{\"roles\": {{\"council.a\": \"astra\", "
                      f"\"council.b\": \"neon\", \"council.synth\": \"astra\"}}}}")
    block = r["council_presets"][name]
    if not isinstance(block, dict) or not isinstance(block.get("roles"), dict):
        return None, f"council-пресет {name!r}: блок должен быть объектом с roles ({{council.a, council.b, council.synth}})"
    roles = block["roles"]
    missing = [r for r in COUNCIL_ROLES if not _non_empty_str(roles.get(r))]
    if missing:
        return None, f"council-пресет {name!r}: не заданы роли {', '.join(missing)}"
    extra = [k for k in roles if k not in COUNCIL_ROLES]
    if extra:
        return None, f"council-пресет {name!r}: лишние роли {', '.join(extra)} (допустимы {', '.join(COUNCIL_ROLES)})"
    return block, ""


def council_assignments(core, cfg: dict, preset_name: str) -> dict:
    """Назначения council-пресета: {council.a: {target, profile, driver, model, effort}, ...}.
    Конфиг уже проверен. Для создания DriverPool и вызовов."""
    block, why = council_preset_lookup(cfg, preset_name)
    if block is None:
        raise ValueError(why)
    r = cfg["routing"]
    targets = r["targets"]
    kinds = known_profiles(core, cfg)
    asg: dict[str, dict] = {}
    for role in COUNCIL_ROLES:
        tname = block["roles"][role]
        t = targets[tname]
        driver = kinds[t["profile"]]
        eff = str(t.get("effort") or "")
        asg[role] = {"target": tname, "profile": t["profile"], "driver": driver,
                     "model": str(t["model"]), "effort": eff}
    return asg


def preset_lookup(cfg: dict, name) -> tuple[str | None, str]:
    """Пресет `name` в конфиге: (форма pair|duo, "") либо (None, причина отказа). Без обращения к моделям. Первым проверяется
    проектный слой (пресеты — только машинный слой), затем секция/enabled/имя/блок; полную валидацию делает routing_problems."""
    mark = project_presets_problem(cfg)
    if mark:
        return None, mark
    r = cfg.get("routing") if "routing" in cfg else {}
    if not isinstance(r, dict) or not r:
        return None, (f"пресет {name!r}: секция routing не задана — пресеты описываются в машинном слое "
                      f"(routing.targets + routing.presets)")
    if r.get("enabled") is False:
        return None, f"пресет {name!r}: routing.enabled=false — маршрутизация выключена"
    avail = preset_names(cfg)
    if not isinstance(name, str) or not PRESET_NAME_RE.fullmatch(name) or name not in avail:
        listed = f"доступны: {', '.join(avail)}" if avail else "в routing.presets пресетов нет"
        return None, f"пресет {name!r} не найден ({listed})"
    block = r["presets"][name]
    form = preset_form(block)
    if form is None:
        return None, f"пресет {name!r}: блок должен быть объектом с roles (объект {{executor, reviewer[, chairman]}})"
    return form, ""


def routing_problems(core, cfg: dict) -> list[str]:
    """Ошибки секции `routing` (все списком; ленивая проверка — load_config исключений не бросает)."""
    r = cfg.get("routing")
    if not isinstance(r, dict):
        return [f"routing должен быть объектом (получено {type(r).__name__})"]
    bad: list[str] = []
    v = r.get("version")
    if type(v) is not int or v != PLAN_VERSION:
        bad.append(f"routing.version: ожидается целое число {PLAN_VERSION}, получено {v!r}")
    if "enabled" in r and not isinstance(r["enabled"], bool):
        bad.append(f"routing.enabled: ожидается true|false, получено {r['enabled']!r}")
    for k in r:
        if k == "solo":
            bad.append("routing.solo: solo пока не поддерживается (нет ревью и персон)")
        elif k not in ROUTING_KEYS:
            bad.append(f"routing.{k}: неизвестный ключ (допустимы {', '.join(ROUTING_KEYS)})")
    bad += profiles_problems(core, cfg)
    kinds = known_profiles(core, cfg)
    targets = r.get("targets")
    tgt_ok: dict[str, dict] = {}
    if not isinstance(targets, dict) or not targets:
        bad.append("routing.targets должен быть непустым объектом {имя: {profile, model, effort, style}}")
    else:
        for name, t in targets.items():
            where = f"routing.targets.{name}"
            if not isinstance(t, dict):
                bad.append(f"{where} должен быть объектом")
                continue
            ok = True
            for k in t:
                if k not in TARGET_KEYS:
                    bad.append(f"{where}.{k}: неизвестный ключ (допустимы {', '.join(TARGET_KEYS)})")
                    ok = False
            prof = t.get("profile")
            if not _non_empty_str(prof):
                bad.append(f"{where}.profile обязателен (непустая строка)")
                ok = False
            elif prof not in kinds:
                bad.append(f"{where}.profile: профиль {prof!r} не найден (есть: {', '.join(sorted(kinds))})"
                           + _ignored_hint(cfg))
                ok = False
            if not _non_empty_str(t.get("model")):
                bad.append(f"{where}.model обязателен (непустая строка)")
                ok = False
            eff = t.get("effort", "")
            if eff not in ("", *core.EFFORT_LEVELS) or not isinstance(eff, str):
                bad.append(f"{where}.effort: допустимы {', '.join(core.EFFORT_LEVELS)} либо пусто, получено {eff!r}")
                ok = False
            style = t.get("style", "persona")
            if style not in STYLES:
                bad.append(f"{where}.style: допустимы {', '.join(STYLES)}, получено {style!r}")
                ok = False
            elif style != "persona" and ok and style not in DRIVER_STYLES.get(kinds.get(prof), ()):
                if kinds.get(prof) in DRIVER_STYLES:
                    bad.append(f"{where}.style={style}: для драйвера {kinds[prof]} допустимы стили "
                               f"{'|'.join(DRIVER_STYLES[kinds[prof]])}")
                else:
                    bad.append(f"{where}.style={style}: стиль промпта допустим только для драйвера agy")
                ok = False
            if ok:
                tgt_ok[str(name)] = t
    for sc in SCENARIOS:
        if sc not in r:
            continue
        block = r[sc]
        where = f"routing.{sc}"
        if not isinstance(block, dict):
            bad.append(f"{where} должен быть объектом {{roles, personas}}")
            continue
        bad += _block_problems(core, cfg, where, sc, block, targets, kinds)
    bad += _presets_problems(core, cfg, r, targets, kinds)
    bad += _council_presets_problems(core, cfg, r, targets, kinds)
    return bad


def decide(core, cfg: dict, mode: str, preset: str | None = None) -> tuple[str, list[str]]:
    """Маршрут НОВОЙ серии режима `mode`: ("off", []) — прежние правила; ("note", [строка]) — секция валидна, но блока
    сценария нет (прежние правила + строка в лог); ("on", []) — маршрутизация; ("error", [проблемы]) — отказ
    предполёта. Выбор маршрута и проверка конфигурации — разные шаги: ошибка в секции НЕ превращается в legacy.
    `preset` (имя; `""` — тоже запрошен): пресет задан явно — никакого отката на прежние правила: пустой/выключенный routing,
    ошибки секции, неизвестное имя и форма пресета, не совпавшая с `mode`, — отказ; иначе ("on", []) (блок берёт build_plan).
    Проектный `routing.presets` (маркер load_config) — отказ для любой новой серии pair|duo."""
    if preset is not None:
        if mode not in SCENARIOS:
            return "error", [f"пресет {preset!r} применим только к форме pair|duo (режим {mode})"]
        form, why = preset_lookup(cfg, preset)
        if why:
            return "error", [why]
        problems = routing_problems(core, cfg)
        if problems:
            return "error", problems
        if form != mode:
            return "error", [f"пресет {preset!r} имеет форму {form}, а режим серии {mode}"]
        return "on", []
    if mode not in SCENARIOS:
        return "off", []
    mark = project_presets_problem(cfg)
    if mark:
        return "error", [mark]
    r = cfg["routing"] if "routing" in cfg else {}          # ключа нет (cfg из теста/старый) — как пустая секция
    if not isinstance(r, dict):
        return "error", [f"routing должен быть объектом (получено {type(r).__name__})"]
    if not r:
        return "off", []
    if r.get("enabled") is False:
        return "off", []
    problems = routing_problems(core, cfg)
    if problems:
        return "error", problems
    if not isinstance(r.get(mode), dict):
        return "note", [f"routing: для сценария {mode} назначений нет — серия идёт по прежним правилам"]
    return "on", []


# --- сборка и разрешение плана ---------------------------------------------------------------------------------


def assignment_key_order(personas: list[str]) -> list[str]:
    return ["executor", "chairman", *(f"reviewer:{p}" for p in personas)]


def build_plan(core, cfg: dict, scenario: str, *, executor_flag: str = "", now: str | None = None,
               preset: str | None = None) -> dict:
    """План прогона в памяти (без разрешения идентичностей — это resolve_plan). Конфиг уже проверен routing_problems.
    `preset` — имя пресета: блок берётся из `routing.presets[имя]` (форма обязана совпасть со `scenario`), а имя пишется в план
    (информационное поле `preset`; scenario остаётся pair|duo). Без пресета — блок слота `routing.<scenario>`."""
    r = cfg["routing"]
    block = r["presets"][preset] if preset is not None else r[scenario]
    roles = block["roles"]
    pmap = block.get("personas") or {}
    targets = r["targets"]
    kinds = known_profiles(core, cfg)

    def make(key: str, tname: str, *, flag: str = "") -> dict:
        t = targets[tname]
        driver = kinds[t["profile"]]
        # codex-проверяющему pair без явного стиля — нейтральный `expert` (промпт по образцу agy-экспертов, без словаря claude CLI)
        style = t.get("style") or ("expert" if driver == "codex" else "persona")
        if not (key.startswith("reviewer:") and scenario == "pair" and driver in DRIVER_STYLES):
            style = "persona"                               # исполнитель/председатель/duo: промпт-стиль персоны
        model = flag or str(t["model"])
        requested = str(t.get("effort") or "")
        effort = requested
        if driver == "claude" and not effort:
            effort = core.role_effort(cfg, model)
        return {"target": tname, "profile": t["profile"], "driver": driver, "model": model, "effort": effort,
                "requested_effort": requested, "style": style, "source": "flag" if flag else "config"}

    personas = scenario_personas(core, cfg, scenario)
    chair = roles.get("chairman") or roles["reviewer"]
    asg: dict[str, dict] = {"executor": make("executor", roles["executor"], flag=executor_flag),
                            "chairman": make("chairman", chair)}
    for p in personas:
        asg[f"reviewer:{p}"] = make(f"reviewer:{p}", pmap.get(p) or roles["reviewer"])
    agy_review = any(a["driver"] == "agy" for k, a in asg.items() if k != "executor")
    access: dict = {}
    if agy_review:
        level = str(machine_layer(core, cfg).get("agy", {}).get("reviewer_access") or "files")
        access["agy_reviewer"] = level if level in ACCESS_LEVELS else "files"
    if any(a["driver"] == "codex" for k, a in asg.items() if k != "executor"):
        access["codex_reviewer"] = _codex_transport(core).REVIEWER_ACCESS      # константа адаптера: не настраивается
    plan = {"version": PLAN_VERSION, "scenario": scenario, "created": now or datetime.now().isoformat(timespec="seconds"),
            "templates": {"prompt_rev": core.PROMPT_TEMPLATE_REV}, "access": access, "assignments": asg}
    if preset is not None:
        plan["preset"] = preset
    return plan


def claude_identity(core, pcfg: dict, model: str) -> tuple[dict | None, str]:
    """Идентичность claude-назначения: (resolved, "") либо (None, причина отказа).
    (а) алиас с привязкой ANTHROPIC_DEFAULT_<АЛИАС>_MODEL в settings.json профиля → реальная модель;
    (б) явный идентификатор (не стандартный алиас CLI) → он сам;
    (в) стандартный алиас без привязки → отказ (фактическую модель выбирает CLI и она может смениться незаметно).
    Процессный ANTHROPIC_DEFAULT_<АЛИАС>_MODEL, не совпадающий с привязкой профиля, — отказ."""
    real = core.profile_model(pcfg, model)
    env_name = f"ANTHROPIC_DEFAULT_{model.upper()}_MODEL"
    env_val = os.environ.get(env_name)
    if env_val and env_val != real:
        return None, (f"переменная окружения процесса {env_name}={env_val!r} не совпадает с привязкой алиаса в профиле "
                      f"({real!r}): модель зависела бы от окружения запуска — убери переменную либо согласуй её с "
                      f"settings.json профиля")
    if real:
        return {"model": real, "mapped": True, "explicit": False}, ""
    base = re.sub(r"\[[^\]]*\]$", "", model).strip().lower()
    if base in STANDARD_CLAUDE_ALIASES:
        return None, (f"алиас {model!r} не привязан в профиле claude (нет {env_name} в settings.json): фактическую "
                      f"модель выберет сам CLI, и она может измениться незаметно. Задай явный идентификатор модели "
                      f"в цели либо привяжи алиас в профиле")
    return {"model": model, "mapped": False, "explicit": True}, ""


class DriverPool:
    """Драйверы профилей: создаются лениво под замком по реестру DRIVER_FACTORIES и кэшируются. Один пул — и для
    разрешения плана (предполёт), и для диспетчера вызовов."""

    def __init__(self, core, cfg: dict):
        self.core, self.cfg = core, cfg
        self._lock = threading.Lock()
        self._drivers: dict[str, object] = {}
        self._cfgs: dict[str, dict] = {}
        self._usage_log = None
        self.notes: dict[str, list[str]] = {}

    def cfg_for(self, profile: str) -> dict:
        with self._lock:
            return self._cfg_locked(profile)

    def _cfg_locked(self, profile: str) -> dict:
        if profile not in self._cfgs:
            self._cfgs[profile], self.notes[profile] = profile_cfg(self.core, self.cfg, profile)
        return self._cfgs[profile]

    def driver(self, profile: str):
        with self._lock:
            d = self._drivers.get(profile)
            if d is None:
                kind = profile_driver(self.core, self.cfg, profile)
                factory = DRIVER_FACTORIES.get(kind)
                if factory is None:
                    raise self.core.RoutingError(f"нет драйвера {kind!r} для профиля {profile!r}")
                d = factory(self.core, self._cfg_locked(profile))
                if self._usage_log is not None:
                    d.usage_log = self._usage_log
                self._drivers[profile] = d
            return d

    def drivers(self) -> list:
        with self._lock:
            return list(self._drivers.values())

    @property
    def usage_log(self):
        return self._usage_log

    @usage_log.setter
    def usage_log(self, path) -> None:
        with self._lock:
            self._usage_log = path
            drivers = list(self._drivers.values())
        for d in drivers:
            d.usage_log = path


def resolve_plan(core, cfg: dict, plan: dict, pool: DriverPool) -> None:
    """Заполнить `resolved` у всех назначений и закрепить эффективный effort (на месте). Отказ любого назначения —
    RoutingError со ВСЕМИ причинами (state к этому моменту не тронут). Ленивого разрешения позже нет."""
    problems: list[str] = []
    for key, a in plan["assignments"].items():
        try:
            pcfg = pool.cfg_for(a["profile"])
            if a["driver"] == "claude":
                bad = claude_env_forbidden(pcfg)
                if bad:
                    problems += [f"{key}: {b}" for b in bad]
                    continue
                ident, why = claude_identity(core, pcfg, a["model"])
                if ident is None:
                    problems.append(f"{key}: {why}")
                    continue
                a["resolved"] = ident
            else:
                drv = pool.driver(a["profile"])
                side = "executor" if key == "executor" else "reviewer"
                r = drv.resolve(side, a["model"], a.get("requested_effort") or "")
                slug = str(r.get("slug") or "")
                if not slug:
                    problems.append(f"{key}: модель {a['model']!r} не разрешилась в slug")
                    continue
                level = str(r.get("level") or "")
                level = level if level in core.EFFORT_LEVELS else ""
                a["resolved"] = {"model": slug, "display": str(r.get("display") or slug), "level": level}
                a["effort"] = level or str(a.get("requested_effort") or "")
        except core.EnvironmentProblem as e:
            problems.append(f"{key}: {e}")
    if problems:
        raise core.RoutingError("; ".join(problems))


def env_problems(core, plan: dict, pool: DriverPool) -> list[str]:
    """Окружение по профилям плана: claude — исполняемый файл/интерпретатор, agy — команда. Без вызова моделей."""
    out: list[str] = []
    for prof in dict.fromkeys(a["profile"] for a in plan["assignments"].values()):
        kind = next(a["driver"] for a in plan["assignments"].values() if a["profile"] == prof)
        try:
            if kind == "claude":
                why = core.claude_env_problem(pool.cfg_for(prof))
            else:
                why = pool.driver(prof).env_problem()
        except core.EnvironmentProblem as e:
            why = str(e)
        if why:
            out.append(f"профиль {prof} ({kind}): {why}")
    return out


# --- сохранённый план: структура и дрейф -----------------------------------------------------------------------


def _int_strict(v) -> bool:
    return type(v) is int


def validate_saved_plan(core, plan, state: dict) -> list[str]:
    """Структурная проверка сохранённого плана (без драйверов и без обращений к окружению). Полнота персон сценария
    НЕ проверяется: новая персона — предмет дрейфа и `--rebuild-routing`, а не повреждения плана."""
    if not isinstance(plan, dict):
        return ["run_plan должен быть объектом"]
    bad: list[str] = []
    if not _int_strict(plan.get("version")) or plan.get("version") != PLAN_VERSION:
        bad.append(f"версия плана {plan.get('version')!r} не поддерживается (ожидается {PLAN_VERSION})")
        return bad
    sc = plan.get("scenario")
    if sc not in SCENARIOS:
        bad.append(f"scenario: ожидается pair|duo, получено {sc!r}")
    elif sc != state.get("mode"):
        bad.append(f"scenario {sc!r} не совпадает с mode серии {state.get('mode')!r}")
    asg = plan.get("assignments")
    if not isinstance(asg, dict):
        return [*bad, "assignments должен быть объектом"]
    for need in ("executor", "chairman"):
        if need not in asg:
            bad.append(f"нет назначения {need!r}")
    revs = [k for k in asg if str(k).startswith("reviewer:") and len(str(k)) > len("reviewer:")]
    if not revs:
        bad.append("нет ни одного назначения reviewer:<персона>")
    agy_review = False
    codex_review = False
    for key, a in asg.items():
        key = str(key)
        if key not in ("executor", "chairman") and key not in revs:
            bad.append(f"недопустимый ключ назначения {key!r}")
            continue
        if not isinstance(a, dict):
            bad.append(f"{key}: назначение должно быть объектом")
            continue
        for f in ("target", "profile", "model"):
            if not _non_empty_str(a.get(f)):
                bad.append(f"{key}.{f}: ожидается непустая строка, получено {a.get(f)!r}")
        driver = a.get("driver")
        if driver not in PLAN_DRIVERS:
            why = ("зарегистрирован, но к сериям не допущен" if isinstance(driver, str) and driver in DRIVER_FACTORIES
                   else "неизвестный драйвер")
            bad.append(f"{key}.driver: {why} {driver!r}")
            continue
        eff = a.get("effort", "")
        if not isinstance(eff, str) or eff not in ("", *core.EFFORT_LEVELS):
            bad.append(f"{key}.effort: недопустимое значение {eff!r}")
        if key == "executor" and driver in REVIEWER_ONLY_DRIVERS:
            bad.append(f"{key}.driver: роль исполнителя для {driver} не поддерживается (только проверяющий/председатель)")
            continue
        style = a.get("style", "persona")
        if style not in STYLES:
            bad.append(f"{key}.style: недопустимое значение {style!r}")
        elif style != "persona" and not (key.startswith("reviewer:") and style in DRIVER_STYLES.get(driver, ())
                                         and sc == "pair"):
            bad.append(f"{key}.style={style}: стиль допустим только у проверяющего (agy; codex — persona|expert) в сценарии pair")
        res = a.get("resolved")
        if not isinstance(res, dict):
            bad.append(f"{key}.resolved: нет разрешённой идентичности модели")
            continue
        if not _non_empty_str(res.get("model")):
            bad.append(f"{key}.resolved.model: ожидается непустая строка")
        if driver in ("agy", "codex"):
            if key != "executor":
                agy_review = agy_review or driver == "agy"
                codex_review = codex_review or driver == "codex"
            if not _non_empty_str(res.get("display")):
                bad.append(f"{key}.resolved.display: ожидается непустая строка")
            level = res.get("level", "")
            if not isinstance(level, str) or level not in ("", *core.EFFORT_LEVELS):
                bad.append(f"{key}.resolved.level: недопустимое значение {level!r}")
            elif driver == "codex" and not level:
                bad.append(f"{key}.resolved.level: у codex уровень рассуждений закрепляется всегда (effort передаётся явно)")
            elif level and eff != level:
                bad.append(f"{key}: effort {eff!r} не согласован с уровнем slug {level!r}")
        else:
            m, e = res.get("mapped"), res.get("explicit")
            if not (isinstance(m, bool) and isinstance(e, bool)):
                bad.append(f"{key}.resolved: mapped/explicit должны быть булевыми")
            elif m == e:
                bad.append(f"{key}.resolved: ровно один из mapped/explicit должен быть истинным")
    access = plan.get("access")
    if not isinstance(access, dict):
        bad.append("access должен быть объектом")
    else:
        if agy_review and access.get("agy_reviewer") not in ACCESS_LEVELS:
            bad.append(f"access.agy_reviewer: ожидается {'|'.join(ACCESS_LEVELS)}, получено {access.get('agy_reviewer')!r}")
        if codex_review and access.get("codex_reviewer") not in ACCESS_LEVELS:
            bad.append(f"access.codex_reviewer: ожидается {'|'.join(ACCESS_LEVELS)}, получено {access.get('codex_reviewer')!r}")
    tpl = plan.get("templates")
    if not isinstance(tpl, dict) or not _int_strict(tpl.get("prompt_rev")):
        bad.append("templates.prompt_rev должен быть целым числом")
    ex = asg.get("executor")
    pinned = state.get("executor_model")
    if pinned and isinstance(ex, dict) and isinstance(ex.get("resolved"), dict):
        want = ex.get("model") if ex.get("driver") == "claude" else ex["resolved"].get("model")
        if pinned != want:
            bad.append(f"executor_model серии {pinned!r} не совпадает с исполнителем плана ({want!r})")
    return bad


def _agy_transport(core):
    """Модуль agy_transport (ленивый импорт соседнего модуля — как в Pipeline.__init__)."""
    if str(core.SCRIPT_DIR) not in sys.path:
        sys.path.insert(0, str(core.SCRIPT_DIR))
    import agy_transport
    return agy_transport


def drift(core, cfg: dict, plan: dict, pool: DriverPool) -> list[dict]:
    """Расхождения сохранённого плана с текущим окружением: [{key, role, text}], role — executor|reviewers.
    Профиль исчез/сменил драйвер; claude — идентичность {model, mapped, explicit} не совпала (привязка алиаса
    изменилась/пропала, конфликт процессного ANTHROPIC_DEFAULT_*); agy — закреплённый slug пропал из `agy models` либо
    сменил уровень (появление новых slug не дрейф); codex — закреплённый slug пропал из `codex debug models` либо перестал
    поддерживать закреплённый уровень; смена политики доступа; в сценарии появились персоны без назначения."""
    out: list[dict] = []

    def add(key: str, text: str) -> None:
        out.append({"key": key, "role": "executor" if key == "executor" else "reviewers", "text": f"{key}: {text}"})

    kinds = known_profiles(core, cfg)
    for key, a in plan["assignments"].items():
        prof = a["profile"]
        if prof not in kinds:
            add(key, f"профиль {prof!r} исчез из конфигурации" + _ignored_hint(cfg))
            continue
        if kinds[prof] != a["driver"]:
            add(key, f"профиль {prof!r} теперь драйвер {kinds[prof]} (было {a['driver']})")
            continue
        saved = a["resolved"]
        try:
            if a["driver"] == "claude":
                pcfg = pool.cfg_for(prof)
                bad = claude_env_forbidden(pcfg)
                if bad:
                    add(key, bad[0])
                    continue
                cur, why = claude_identity(core, pcfg, a["model"])
                if cur is None:
                    add(key, f"{why} (в плане было: {saved.get('model')})")
                elif cur != {"model": saved.get("model"), "mapped": saved.get("mapped"),
                             "explicit": saved.get("explicit")}:
                    add(key, f"модель алиаса {a['model']!r} изменилась: было {saved.get('model')!r}, "
                             f"стало {cur['model']!r}")
            elif a["driver"] == "codex":
                found = next((m for m in pool.driver(prof).list_models() if m["slug"] == saved["model"]), None)
                level = saved.get("level") or ""
                if found is None:
                    add(key, f"закреплённая модель {saved['model']!r} пропала из `codex debug models`")
                elif not found["levels"]:
                    add(key, f"каталог не перечисляет уровни рассуждений модели {saved['model']!r}: закреплённый уровень "
                             f"{level or '—'} подтвердить нельзя")
                elif level not in found["levels"]:
                    add(key, f"модель {saved['model']!r} больше не поддерживает закреплённый уровень {level or '—'} "
                             f"(поддерживаются: {', '.join(found['levels'])})")
            else:
                models = pool.driver(prof).list_models()
                slug_effort = _agy_transport(core).slug_effort
                found = next((m for m in models if m["slug"] == saved["model"]), None)
                if found is None:
                    add(key, f"закреплённая модель {saved['model']!r} пропала из `agy models`")
                elif (slug_effort(found) or "") != (saved.get("level") or ""):
                    add(key, f"уровень модели {saved['model']!r}: было {saved.get('level') or '—'}, "
                             f"стало {slug_effort(found) or '—'}")
        except core.EnvironmentProblem as e:
            add(key, f"не удалось проверить: {e}")
    plan_access = (plan.get("access") or {}).get("agy_reviewer")
    if plan_access:
        cur_access = str(machine_layer(core, cfg).get("agy", {}).get("reviewer_access") or "files")
        if cur_access != plan_access:
            add("access", f"права проверяющего agy изменились: было {plan_access}, стало {cur_access}")
    plan_codex = (plan.get("access") or {}).get("codex_reviewer")
    if plan_codex:
        cur_codex = _codex_transport(core).REVIEWER_ACCESS
        if cur_codex != plan_codex:
            add("access", f"права проверяющего codex изменились: было {plan_codex}, стало {cur_codex}")
    for p in scenario_personas(core, cfg, plan["scenario"]):
        if f"reviewer:{p}" not in plan["assignments"]:
            add(f"reviewer:{p}", "персона сценария без назначения в плане (появилась после старта серии)")
    return out


def drift_text(items: list[dict], task: str) -> str:
    """Сообщение отказа при дрейфе: различает исполнителя и проверяющих/председателя."""
    ex = [i["text"] for i in items if i["role"] == "executor"]
    rv = [i["text"] for i in items if i["role"] != "executor"]
    parts = []
    if ex:
        parts.append("ИСПОЛНИТЕЛЬ: " + "; ".join(ex) + ". Верни окружение исполнителя либо начни новую серию "
                     "(`--rebuild-routing` исполнителя не меняет — его сессия закреплена)")
    if rv:
        parts.append("ПРОВЕРЯЮЩИЕ/ПРЕДСЕДАТЕЛЬ: " + "; ".join(rv) + f". Принять текущее окружение: "
                     f"`run --task {task} --resume --rebuild-routing`")
    return " | ".join(parts)


def rebuild_candidate(core, cfg: dict, saved: dict, pool: DriverPool, *, preset: str | None = None) -> dict:
    """Кандидат нового плана для `--rebuild-routing`: проверяющие и председатель — из ТЕКУЩЕГО конфига (секция уже
    проверена; серия на пресете — из ТЕКУЩЕГО блока закреплённого пресета `preset`), исполнитель переносится как есть (его
    сессия закреплена; ни пересборки, ни перерезолва). Идентичности кандидата разрешаются здесь же (RoutingError — state не тронут)."""
    cand = build_plan(core, cfg, saved["scenario"], preset=preset)
    cand["assignments"]["executor"] = copy.deepcopy(saved["assignments"]["executor"])
    todo = {k: a for k, a in cand["assignments"].items() if k != "executor"}
    tmp = {"assignments": todo}
    resolve_plan(core, cfg, tmp, pool)
    cand["created"] = saved.get("created") or cand["created"]
    return cand


def flag_matches(plan: dict, flag: str) -> bool:
    """`--executor-model` совпал с закреплённым исполнителем плана: claude — тот же алиас/идентификатор; agy — имя
    назначения, slug или отображаемое имя (без регистра и разделителей)."""
    ex = plan["assignments"]["executor"]
    if ex["driver"] == "claude":
        return flag == ex["model"]
    n = lambda s: re.sub(r"[^a-z0-9]+", "", str(s or "").lower())  # noqa: E731
    res = ex.get("resolved") or {}
    return n(flag) in {n(ex["model"]), n(res.get("model")), n(res.get("display"))}


def assignment_for(plan: dict, role: str, persona: str = "") -> str:
    """Ключ назначения для вызова: executor | chairman | reviewer:<persona>; иначе пустая строка."""
    if role == "executor":
        return "executor"
    if role == "chairman" and not persona:
        return "chairman"
    if role == "reviewer" and persona:
        return f"reviewer:{persona}"
    return ""


def summary_lines(plan: dict, state: dict | None = None) -> list[str]:
    """Строки «роль: цель → модель (драйвер, effort)» для журнала/status."""
    out: list[str] = []
    for key, a in plan.get("assignments", {}).items():
        res = a.get("resolved") if isinstance(a.get("resolved"), dict) else {}
        real = res.get("model") or a.get("model")
        model = a.get("model") if real == a.get("model") else f"{a.get('model')} → {real}"
        eff = f", effort {a['effort']}" if a.get("effort") else ""
        style = f", стиль {a['style']}" if a.get("style") not in (None, "persona") else ""
        label = {"executor": "исполнитель", "chairman": "председатель"}.get(key, key.replace("reviewer:", "ревьюер "))
        out.append(f"{label}: {a.get('target')} [{a.get('profile')}/{a.get('driver')}] {model}{eff}{style}")
    return out


def executor_driver(plan) -> str | None:
    """Драйвер исполнителя из плана (None — плана нет/он неполон)."""
    try:
        d = plan["assignments"]["executor"]["driver"]
    except (KeyError, TypeError):
        return None
    return d if isinstance(d, str) else None


# --- диспетчер -------------------------------------------------------------------------------------------------


class RoutedTransport:
    """Транспорт routed-серии: тот же контракт, что у ClaudeGlm/AgyClient; вызов уходит на драйвер профиля назначения
    участника (по (role, persona)); модель и effort — только из плана, без тихих подстановок."""

    def __init__(self, core, cfg: dict, plan: dict, pool: DriverPool | None = None):
        self.core, self.cfg, self.plan = core, cfg, plan
        self.pool = pool or DriverPool(core, cfg)
        self._tls = threading.local()
        self._jlock = threading.Lock()
        self.routing_log: Path | None = None

    # журнал вызовов драйверов пробрасывается всем (и создаваемым позже) драйверам
    @property
    def usage_log(self):
        return self.pool.usage_log

    @usage_log.setter
    def usage_log(self, path) -> None:
        self.pool.usage_log = path

    def reset_call_stats(self) -> None:
        for d in self.pool.drivers():
            d.reset_call_stats()

    def take_call_stats(self) -> dict:
        total = {"tool_uses": 0, "tools": {}}
        for d in self.pool.drivers():
            s = d.take_call_stats()
            total["tool_uses"] += int(s.get("tool_uses") or 0)
            for k, n in (s.get("tools") or {}).items():
                total["tools"][k] = total["tools"].get(k, 0) + n
        return total

    def take_call_meta(self) -> dict:
        d = getattr(self._tls, "driver", None)
        return d.take_call_meta() if d is not None else {}

    def _journal(self, rec: dict) -> None:
        path = self.routing_log
        if path is None:
            return
        try:
            line = (json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8")
            with self._jlock:
                path.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
                try:
                    os.write(fd, line)               # одной записью: параллельные участники не склеивают строк
                finally:
                    os.close(fd)
        except Exception:                            # журнал не должен менять ход серии
            pass

    def call(self, prompt: str, *, mode: str = "plan", resume_session: str | None = None, timeout: int = 420,
             cwd: Path | None = None, tag: str = "", role: str = "", persona: str = "", model: str = "",
             effort: str = "", env_extra: dict | None = None) -> tuple[str, str | None, float]:
        core = self.core
        key = assignment_for(self.plan, role, persona)
        asg = (self.plan.get("assignments") or {}).get(key) if key else None
        if not isinstance(asg, dict):
            raise core.RoutingError(
                f"маршрутизация: нет назначения для вызова (role={role!r}, persona={persona!r}); в плане: "
                f"{', '.join((self.plan.get('assignments') or {}).keys())}")
        res = asg.get("resolved")
        if not isinstance(res, dict) or not _non_empty_str(res.get("model")):
            raise core.RoutingError(f"маршрутизация: у назначения {key} нет разрешённой модели (план не разрешён)")
        drv = self.pool.driver(asg["profile"])
        use_model = asg["model"] if asg["driver"] == "claude" else res["model"]
        eff = effort if effort in core.EFFORT_LEVELS else str(asg.get("effort") or "")
        kwargs: dict = {"mode": mode, "resume_session": resume_session, "timeout": timeout, "cwd": cwd, "tag": tag,
                        "role": role, "persona": persona, "model": use_model, "effort": eff}
        if asg["driver"] == "claude":
            kwargs["env_extra"] = env_extra          # agy переменных окружения не принимает
        self._tls.driver = drv
        t0, started = time.time(), datetime.now().isoformat(timespec="milliseconds")
        ok, err_type, sid = False, None, None
        try:
            text, sid, cost = drv.call(prompt, **kwargs)
            ok = not core.is_api_error_text(text)
            err_type = None if ok else "api_error"
            return text, sid, cost
        except BaseException as e:
            err_type = type(e).__name__
            sid = getattr(e, "session_id", None)
            raise
        finally:
            meta = drv.take_call_meta() or {}
            self._journal({
                "v": 1, "ts_start": started, "ts_end": datetime.now().isoformat(timespec="milliseconds"),
                "epoch_start": round(t0, 3), "epoch_end": round(time.time(), 3), "key": key,
                "target": asg.get("target"), "profile": asg.get("profile"), "driver": asg.get("driver"),
                "model": meta.get("attempt_model"), "effort": meta.get("attempt_effort"),
                "planned_model": res.get("model"), "tag": tag, "session_id": sid, "ok": ok, "error_type": err_type})
