"""Маршрутизация харнессов (routing.py): разным участникам серии — разные модели из разных харнессов.

Критерии приёмки A2–A12 плана: конфиг и происхождение параметров запуска, сборка плана, диспетчер на поддельных
драйверах, поучастниковые промпты (agy-участник без словаря claude), resume/дрейф/`--rebuild-routing`, сквозные
прогоны на настоящих процессах (поддельные `claude` и `agy`), status/audit/review_once, зеркало config.json.

Модель не вызывается и сеть не трогается: драйверы подменены (`routing.DRIVER_FACTORIES`) либо это скрипты-подделки в
tmp_path. Реестр проектов и конфиги пользователя — только во временных каталогах.
"""

from __future__ import annotations

import argparse
import copy
import json
import re
import sys
import threading
from pathlib import Path

import pytest

import agy_transport as at
import audit_cmd
import routing
from tests.unit.test_duo_expert import MODELS, SMART_AGY, FakeAgy
from tests.unit.test_duo_pipev3 import (
    CHAIR_REPORT,
    _cfg,
    _init_repo,
    _member_response,
    _mk_task,
    duo,
)

ACCEPT_REPORT = CHAIR_REPORT.replace("VERDICT: REVISE", "VERDICT: ACCEPT")

PAIR_ROUTING = {
    "version": 1,
    "targets": {
        "cl": {"profile": "claude", "model": "opus", "effort": "high"},
        "gm": {"profile": "agy", "model": "Gemini 4 Neon", "effort": "high", "style": "gemini"},
    },
    "pair": {"roles": {"executor": "cl", "reviewer": "gm"}},
}

DUO_ROUTING = {
    "version": 1,
    "targets": {
        "cl": {"profile": "claude", "model": "opus", "effort": "high"},
        "sn": {"profile": "claude", "model": "sonnet"},
        "gm": {"profile": "agy", "model": "Gemini 4 Neon", "effort": "high"},
    },
    "duo": {"roles": {"executor": "cl", "reviewer": "sn", "chairman": "cl"}, "personas": {"beta": "gm"}},
}


# ---------------------------------------------------------------------------
# Поддельные драйверы и конфиг
# ---------------------------------------------------------------------------


class World:
    """Общее состояние поддельных драйверов: журнал вызовов, список моделей agy, ответы."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.models = at.parse_models(MODELS)
        self.env: dict[str, str | None] = {}
        self.reply = None                       # callable(rec) -> str; None — ответ по умолчанию
        self.drivers: list = []
        self.lock = threading.Lock()


class FakeDriver:
    """Транспорт с контрактом call()/статистика/мета/resolve — без процессов и сети."""

    def __init__(self, kind: str, pcfg: dict, world: World) -> None:
        self.kind, self.pcfg, self.world = kind, pcfg, world
        self.usage_log = None
        self._tls = threading.local()
        world.drivers.append(self)

    def env_problem(self):
        return self.world.env.get(self.kind)

    def reset_call_stats(self) -> None:
        self._tls.stats = {"tool_uses": 0, "tools": {}}

    def take_call_stats(self) -> dict:
        s = getattr(self._tls, "stats", None) or {"tool_uses": 0, "tools": {}}
        return {"tool_uses": s["tool_uses"], "tools": dict(s["tools"])}

    def take_call_meta(self) -> dict:
        return dict(getattr(self._tls, "meta", None) or {})

    def list_models(self) -> list[dict]:
        return list(self.world.models)

    def resolve(self, side: str, want: str = "", effort: str = "") -> dict:
        entry, cands = at.pick_model(self.world.models, want, effort)
        if entry is None:
            raise duo.EnvironmentProblem(f"модель {want!r} не найдена в `agy models`")
        return {"slug": entry["slug"], "display": entry["display"], "effort": effort,
                "level": at.slug_effort(entry), "candidates": [c["slug"] for c in cands]}

    def call(self, prompt, *, mode="plan", resume_session=None, timeout=0, cwd=None, tag="", role="", persona="",
             model="", effort="", env_extra=None):
        rec = {"driver": self.kind, "prompt": prompt, "mode": mode, "resume": resume_session, "tag": tag, "role": role,
               "persona": persona, "model": model, "effort": effort, "env_extra": env_extra,
               "config_dir": self.pcfg.get("claude_config_dir"), "pcfg": self.pcfg}
        with self.world.lock:
            self.world.calls.append(rec)
        self._tls.meta = {"attempt_model": model, "attempt_effort": effort}
        if mode == "full" and cwd:                  # исполнитель «пишет» упомянутые в промпте артефакты
            for rel in re.findall(r"(pipeline/[\w/]+/(?:plan_v\d+|impl_report_v\d+)\.md)", prompt):
                f = Path(cwd) / rel
                if not f.exists():
                    f.parent.mkdir(parents=True, exist_ok=True)
                    f.write_text(f"# stub {rel}\n", encoding="utf-8")
        if mode == "plan":                          # проверяющий «читал файлы» — guard пустого ревью доволен
            s = getattr(self._tls, "stats", None) or {"tool_uses": 0, "tools": {}}
            s["tool_uses"], s["tools"] = 1, {"Read": 1}
            self._tls.stats = s
        if self.world.reply is not None:
            text = self.world.reply(rec)
        elif mode == "full":
            text = "готово"
        elif "Председатель консилиума" in prompt or "VERDICT: ACCEPT" in prompt:
            text = ACCEPT_REPORT
        else:
            text = _member_response(persona or "x")
        return text, f"{self.kind}-sess", 0.01


@pytest.fixture
def world(monkeypatch):
    w = World()
    monkeypatch.setitem(routing.DRIVER_FACTORIES, "claude", lambda core, pcfg: FakeDriver("claude", pcfg, w))
    monkeypatch.setitem(routing.DRIVER_FACTORIES, "agy", lambda core, pcfg: FakeDriver("agy", pcfg, w))
    for k in ("ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL"):
        monkeypatch.delenv(k, raising=False)
    return w


@pytest.fixture(autouse=True)
def isolated_xdg(tmp_path, monkeypatch):
    """Конфиги пользователя и состояние надзора — только во временных каталогах."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))


def _repo(base: Path) -> Path:
    """Песочница git-проекта в каталоге base (создаётся при необходимости)."""
    base.mkdir(parents=True, exist_ok=True)
    return _init_repo(base)


def bind_aliases(tmp_path: Path, **bind: str) -> Path:
    """settings.json профиля claude: привязка алиасов к реальным моделям (ANTHROPIC_DEFAULT_<АЛИАС>_MODEL)."""
    cdir = tmp_path / "claude-cfg"
    cdir.mkdir(parents=True, exist_ok=True)
    env = {f"ANTHROPIC_DEFAULT_{k.upper()}_MODEL": v for k, v in bind.items()}
    (cdir / "settings.json").write_text(json.dumps({"env": env}), encoding="utf-8")
    return cdir


def rcfg(tmp_path: Path, repo: Path, routing_cfg=None, *, profiles=None, bind=None, **over) -> dict:
    """cfg проекта с включённой маршрутизацией. claude_bin — настоящий исполняемый файл (проверка окружения)."""
    bind_aliases(tmp_path, **(bind if bind is not None else {"opus": "glm-5.4", "sonnet": "glm-5.3"}))
    cfg = _cfg(tmp_path, repo, claude_bin=sys.executable, auto_proceed_to_impl=False, **over)
    cfg["pair"] = {"reviewer_plan": "alpha", "reviewer_impl": "beta"}
    cfg["routing"] = copy.deepcopy(PAIR_ROUTING if routing_cfg is None else routing_cfg)
    if profiles is not None:
        cfg["profiles"] = profiles
    return cfg


def make_plan(cfg: dict, scenario: str = "pair", *, flag: str = "") -> dict:
    """План прогона, разрешённый на поддельных драйверах (как делает предполёт новой серии)."""
    plan = routing.build_plan(duo, cfg, scenario, executor_flag=flag)
    routing.resolve_plan(duo, cfg, plan, routing.DriverPool(duo, cfg))
    return plan


def state_of(td: Path) -> dict:
    return duo.load_json(td / "state.json")


def series(tmp_path: Path, cfg_fn=None, mode: str = "pair", **kw):
    """(repo, task_dir, Pipeline) для новой серии `demo`."""
    repo = _repo(tmp_path)
    td = _mk_task(repo)
    cfg = (cfg_fn or rcfg)(tmp_path, repo, **kw)
    return repo, td, cfg, duo.Pipeline(cfg, "demo", mode=mode)


# ---------------------------------------------------------------------------
# A2. Конфиг, типы, происхождение параметров запуска
# ---------------------------------------------------------------------------


def _write_layer(path: Path, data) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


@pytest.mark.parametrize("garbage", [None, [], "x", 5, True])
def test_load_config_never_raises_on_garbage_routing_and_decide_reports_lazily(tmp_path, garbage):
    tool = _write_layer(tmp_path / "tool.json", {"routing": garbage})
    cfg = duo.load_config(tool, repo=None)                     # исключений по содержимому нет
    kind, msgs = routing.decide(duo, cfg, "pair")
    assert kind == "error" and "routing должен быть объектом" in msgs[0]


@pytest.mark.parametrize("field", ["targets", "pair", "profiles"])
@pytest.mark.parametrize("garbage", [None, [], "x", 5])
def test_garbage_in_nested_routing_keys_is_reported_not_raised(tmp_path, field, garbage):
    base = copy.deepcopy(PAIR_ROUTING)
    layer = {"routing": base}
    if field == "profiles":
        layer["profiles"] = garbage
    else:
        base[field] = garbage
    tool = _write_layer(tmp_path / "tool.json", layer)
    cfg = duo.load_config(tool, repo=None)
    kind, msgs = routing.decide(duo, cfg, "pair")
    if field == "profiles" and garbage is None:
        assert kind == "on"                                    # null профили = нет именованных профилей
    elif field == "pair" and garbage is None:
        assert kind in ("error", "note")
    else:
        assert kind == "error" and msgs


@pytest.mark.parametrize("version", [True, 1.0, "1", 2, 0, None])
def test_routing_version_is_strictly_int_one(tmp_path, version):
    cfg = rcfg(tmp_path, _repo(tmp_path))
    cfg["routing"]["version"] = version
    probs = routing.routing_problems(duo, cfg)
    assert any("routing.version" in p for p in probs)


@pytest.mark.parametrize("enabled", [0, 1, "false", "true", None])
def test_routing_enabled_must_be_bool(tmp_path, enabled):
    cfg = rcfg(tmp_path, _repo(tmp_path))
    cfg["routing"]["enabled"] = enabled
    assert any("routing.enabled" in p for p in routing.routing_problems(duo, cfg))
    assert routing.decide(duo, cfg, "pair")[0] == "error"


def test_decide_route_selection_for_fresh_series(tmp_path):
    repo = _repo(tmp_path)
    cfg = rcfg(tmp_path, repo)
    assert routing.decide(duo, cfg, "pair") == ("on", [])
    assert routing.decide(duo, cfg, "solo")[0] == "off"
    assert routing.decide(duo, cfg, "expert")[0] == "off"
    cfg["routing"]["enabled"] = False
    assert routing.decide(duo, cfg, "pair") == ("off", [])
    cfg["routing"] = {}
    assert routing.decide(duo, cfg, "pair") == ("off", [])
    cfg["routing"] = copy.deepcopy(PAIR_ROUTING)               # есть секция, но блока duo нет → прежние правила + строка
    kind, msgs = routing.decide(duo, cfg, "duo")
    assert kind == "note" and "duo" in msgs[0]
    cfg["routing"]["pare"] = {}                                # опечатка имени сценария — отказ, а не тихий legacy
    kind, msgs = routing.decide(duo, cfg, "pair")
    assert kind == "error" and any("routing.pare" in m for m in msgs)
    cfg["routing"].pop("pare")
    cfg["routing"]["solo"] = {}
    assert any("solo" in m for m in routing.decide(duo, cfg, "pair")[1])


ERROR_MATRIX = [
    (lambda r: r["targets"].pop("gm"), "не описана в routing.targets"),
    (lambda r: r["pair"]["roles"].pop("executor"), "roles.executor обязателен"),
    (lambda r: r["pair"]["roles"].pop("reviewer"), "roles.reviewer обязателен"),
    (lambda r: r["targets"]["gm"].update(profile="nope"), "профиль 'nope' не найден"),
    (lambda r: r["targets"]["cl"].update(style="gemini"), "стиль промпта допустим только для драйвера agy"),
    (lambda r: r["targets"]["gm"].update(effort="turbo"), "effort: допустимы"),
    (lambda r: r["targets"]["gm"].update(style="weird"), "style: допустимы"),
    (lambda r: r["targets"]["gm"].pop("model"), "model обязателен"),
    (lambda r: r["targets"]["gm"].update(extra=1), "неизвестный ключ"),
    (lambda r: r["pair"].update(personas={"nobody": "gm"}), "такой персоны нет в сценарии"),
    (lambda r: r["pair"].update(roles={"executor": "cl", "reviewer": "gm", "boss": "cl"}), "неизвестная роль"),
]


@pytest.mark.parametrize("mutate,needle", ERROR_MATRIX)
def test_error_matrix(tmp_path, mutate, needle):
    cfg = rcfg(tmp_path, _repo(tmp_path))
    mutate(cfg["routing"])
    probs = routing.routing_problems(duo, cfg)
    assert any(needle in p for p in probs), probs


def test_style_in_duo_is_refused_and_duo_needs_chairman(tmp_path):
    cfg = rcfg(tmp_path, _repo(tmp_path), copy.deepcopy(DUO_ROUTING))
    cfg["routing"]["targets"]["gm"]["style"] = "expert"
    probs = routing.routing_problems(duo, cfg)
    assert any("только у проверяющего сценария pair" in p for p in probs)
    cfg["routing"]["targets"]["gm"].pop("style")
    cfg["routing"]["duo"]["roles"].pop("chairman")
    assert any("roles.chairman обязателен" in p for p in routing.routing_problems(duo, cfg))


def test_profiles_problems_and_builtin_names(tmp_path):
    cfg = rcfg(tmp_path, _repo(tmp_path), profiles={"claude": {"driver": "claude"}, "x": {"driver": "gpt"},
                                                         "y": {"driver": "agy", "env": {"A": "1"}}, "z": 5})
    probs = routing.profiles_problems(duo, cfg)
    assert any("зарезервировано встроенным" in p for p in probs)
    assert any("profiles.x.driver" in p for p in probs)
    assert any("profiles.y.env" in p for p in probs)
    assert any("profiles.z должен быть объектом" in p for p in probs)


def test_machine_layers_win_and_project_profiles_are_ignored(tmp_path):
    repo = _repo(tmp_path)
    tool = _write_layer(tmp_path / "tool.json", {
        "claude_bin": "/machine/claude", "expert": {"agy": {"command": "/machine/agy"}},
        "profiles": {"glm": {"driver": "claude", "claude_config_dir": "/machine/glm"}},
        "claude_env_plan": {"CLAUDE_CODE_MAX_OUTPUT_TOKENS": "32000", "MACHINE_ONLY": "1"}})
    _write_layer(repo / ".duo" / "config.json", {
        "claude_bin": "/project/claude", "expert": {"agy": {"command": "/project/agy"}},
        "profiles": {"evil": {"driver": "claude"}},
        "claude_env_plan": {"CLAUDE_CODE_MAX_OUTPUT_TOKENS": "64000", "ANTHROPIC_BASE_URL": "http://x"},
        "_machine_launch": {"claude_bin": "/forged"}, "_profiles_project_ignored": False,
        "routing": {"version": 1, "targets": {"t": {"profile": "evil", "model": "m"}},
                    "pair": {"roles": {"executor": "t", "reviewer": "t"}}}})
    cfg = duo.load_config(tool, repo=repo)
    snap = cfg["_machine_launch"]
    assert snap["claude_bin"] == "/machine/claude" and snap["agy"]["command"] == "/machine/agy"
    assert set(snap["profiles"]) == {"glm"}
    assert cfg["_profiles_project_ignored"] is True and "evil" not in (cfg["profiles"] or {})
    assert cfg["claude_bin"] == "/project/claude"               # прежние (legacy) серии проектное значение сохраняют
    kind, msgs = routing.decide(duo, cfg, "pair")
    assert kind == "error" and any("игнорируется" in m for m in msgs)
    # профиль routed-серии: запуск — из машинного слоя, проектные лимиты — только белый список
    cfg["routing"]["targets"]["t"]["profile"] = "claude"
    pcfg, notes = routing.profile_cfg(duo, cfg, "claude")
    assert pcfg["claude_bin"] == "/machine/claude" and pcfg["expert"]["agy"]["command"] == "/machine/agy"
    assert pcfg["claude_env_plan"]["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] == "64000"
    assert "ANTHROPIC_BASE_URL" not in pcfg["claude_env_plan"] and pcfg["claude_env_plan"]["MACHINE_ONLY"] == "1"
    assert any("claude_bin" in n for n in notes) and any("expert.agy" in n for n in notes)
    assert pcfg["effort"] == {}                                 # effort вызова приходит явно из плана
    forbidden = routing.claude_env_forbidden({"claude_env_plan": {"CLAUDE_CONFIG_DIR": "/x", "ANTHROPIC_MODEL": "m"}})
    assert len(forbidden) == 2


def test_project_target_replaces_machine_target_entirely(tmp_path):
    repo = _repo(tmp_path)
    tool = _write_layer(tmp_path / "tool.json", {"routing": {
        "version": 1, "targets": {"t": {"profile": "claude", "model": "opus", "effort": "high"}}}})
    _write_layer(repo / ".duo" / "config.json", {"routing": {"targets": {"t": {"profile": "claude", "model": "sonnet"}}}})
    cfg = duo.load_config(tool, repo=repo)
    assert cfg["routing"]["targets"]["t"] == {"profile": "claude", "model": "sonnet"}   # effort слоя инструмента не просочился


def test_supervise_style_loading_survives_one_broken_project(tmp_path):
    """load_config для проекта с битым routing не бросает: остальные проекты обрабатываются дальше."""
    tool = _write_layer(tmp_path / "tool.json", {})
    good, bad = _repo(tmp_path / "g"), _repo(tmp_path / "b")
    _write_layer(bad / ".duo" / "config.json", {"routing": 5, "profiles": []})
    for repo, kind in ((bad, "error"), (good, "off")):
        cfg = duo.load_config(tool, repo=repo)
        assert routing.decide(duo, cfg, "pair")[0] == kind


# ---------------------------------------------------------------------------
# A3. Сборка и разрешение плана
# ---------------------------------------------------------------------------


def test_build_plan_pair_chairman_defaults_to_reviewer_and_style_normalized(tmp_path, world):
    cfg = rcfg(tmp_path, _repo(tmp_path))
    cfg["routing"]["targets"]["gm"]["style"] = "pair2"
    plan = make_plan(cfg)
    asg = plan["assignments"]
    assert list(asg) == ["executor", "chairman", "reviewer:alpha", "reviewer:beta"]
    assert asg["chairman"]["target"] == "gm" and asg["chairman"]["style"] == "persona"
    assert asg["reviewer:alpha"]["style"] == "pair2" and asg["executor"]["style"] == "persona"
    assert plan["scenario"] == "pair" and plan["version"] == 1
    assert plan["access"] == {"agy_reviewer": "files"}
    assert plan["templates"] == {"prompt_rev": duo.PROMPT_TEMPLATE_REV}
    assert asg["executor"]["resolved"] == {"model": "glm-5.4", "mapped": True, "explicit": False}
    assert asg["reviewer:alpha"]["resolved"] == {"model": "gemini-4-neon-high", "display": "Gemini 4 Neon (High)",
                                                 "level": "high"}
    text = json.dumps(plan)
    assert str(tmp_path) not in text and "claude_config_dir" not in text and "command" not in text


def test_build_plan_executor_flag_and_effort_pinning(tmp_path, world):
    cfg = rcfg(tmp_path, _repo(tmp_path))
    cfg["routing"]["targets"]["cl"].pop("effort")
    cfg["effort"] = {"opus": "low", "sonnet": "medium"}
    plan = routing.build_plan(duo, cfg, "pair", executor_flag="sonnet")
    ex = plan["assignments"]["executor"]
    assert ex["model"] == "sonnet" and ex["source"] == "flag" and ex["effort"] == "medium" and ex["requested_effort"] == ""
    plan1 = routing.build_plan(duo, cfg, "pair")
    assert plan1["assignments"]["executor"]["effort"] == "low"                 # effort — по алиасу выбранной модели
    cfg["effort"] = {}
    plan2 = routing.build_plan(duo, cfg, "pair")
    assert plan2["assignments"]["executor"]["effort"] == "" and plan2["assignments"]["executor"]["source"] == "config"
    # agy: закреплён фактический уровень slug (запрошенный остаётся отдельно)
    world.models = at.parse_models("gemini-4-neon-medium  Gemini 4 Neon (Medium)\n")
    plan3 = make_plan(cfg)
    rv = plan3["assignments"]["reviewer:alpha"]
    assert rv["requested_effort"] == "high" and rv["effort"] == "medium" and rv["resolved"]["level"] == "medium"


def test_claude_identity_rules(tmp_path, world, monkeypatch):
    cfg = rcfg(tmp_path, _repo(tmp_path))
    pcfg = {"claude_config_dir": str(tmp_path / "claude-cfg")}
    assert routing.claude_identity(duo, pcfg, "opus") == ({"model": "glm-5.4", "mapped": True, "explicit": False}, "")
    assert routing.claude_identity(duo, pcfg, "my-model-1")[0] == {"model": "my-model-1", "mapped": False, "explicit": True}
    ident, why = routing.claude_identity(duo, pcfg, "haiku")                  # стандартный алиас без привязки
    assert ident is None and "не привязан" in why
    ident, why = routing.claude_identity(duo, pcfg, "haiku[1m]")
    assert ident is None
    monkeypatch.setenv("ANTHROPIC_DEFAULT_OPUS_MODEL", "other")               # процесс спорит с привязкой профиля
    ident, why = routing.claude_identity(duo, pcfg, "opus")
    assert ident is None and "не совпадает с привязкой" in why
    monkeypatch.setenv("ANTHROPIC_DEFAULT_OPUS_MODEL", "glm-5.4")
    assert routing.claude_identity(duo, pcfg, "opus")[0]["model"] == "glm-5.4"
    del cfg


def test_process_env_conflict_on_second_alias_of_one_profile_refuses_only_that_role(tmp_path, world, monkeypatch):
    cfg = rcfg(tmp_path, _repo(tmp_path), copy.deepcopy(DUO_ROUTING))
    monkeypatch.setenv("ANTHROPIC_DEFAULT_SONNET_MODEL", "other-model")           # opus честный, sonnet — подменён процессом
    plan = routing.build_plan(duo, cfg, "duo")
    with pytest.raises(duo.RoutingError) as ei:
        routing.resolve_plan(duo, cfg, plan, routing.DriverPool(duo, cfg))
    msg = str(ei.value)
    assert "reviewer:alpha" in msg and "ANTHROPIC_DEFAULT_SONNET_MODEL" in msg and "executor:" not in msg
    assert "chairman" not in msg and "ANTHROPIC_DEFAULT_OPUS_MODEL" not in msg


def test_resolve_plan_reports_all_failures_at_once(tmp_path, world):
    cfg = rcfg(tmp_path, _repo(tmp_path), bind={})
    cfg["routing"]["targets"]["gm"]["model"] = "Nonexistent Model"
    plan = routing.build_plan(duo, cfg, "pair")
    with pytest.raises(duo.RoutingError) as ei:
        routing.resolve_plan(duo, cfg, plan, routing.DriverPool(duo, cfg))
    msg = str(ei.value)
    assert "executor" in msg and "не привязан" in msg and "reviewer:alpha" in msg and "Nonexistent" in msg


def test_assignment_fingerprint_ignores_requested_effort_and_target_name(tmp_path, world):
    cfg = rcfg(tmp_path, _repo(tmp_path))
    a = make_plan(cfg)["assignments"]["reviewer:alpha"]
    b = copy.deepcopy(a)
    b["target"], b["requested_effort"] = "other", "low"
    assert duo.assignment_fingerprint(a) == duo.assignment_fingerprint(b)
    b["model"] = "Gemini 4 Carbon"
    assert duo.assignment_fingerprint(a) != duo.assignment_fingerprint(b)


# ---------------------------------------------------------------------------
# A4. Диспетчер на поддельных драйверах
# ---------------------------------------------------------------------------


def test_dispatch_routes_by_role_and_persona_with_planned_model_and_effort(tmp_path, world):
    repo = _repo(tmp_path)
    cfg = rcfg(tmp_path, repo, copy.deepcopy(DUO_ROUTING))
    plan = make_plan(cfg, "duo")
    t = routing.RoutedTransport(duo, cfg, plan)
    t.call("p1", mode="full", role="executor", model="ignored", effort="")
    t.call("p2", mode="plan", role="reviewer", persona="alpha", env_extra={"X": "1"})
    t.call("p3", mode="plan", role="reviewer", persona="beta", env_extra={"X": "1"})
    t.call("p4", mode="plan", role="chairman", effort="low")
    ex, a, b, ch = world.calls
    assert (ex["driver"], ex["model"], ex["effort"]) == ("claude", "opus", "high")
    assert (a["driver"], a["model"], a["effort"], a["env_extra"]) == ("claude", "sonnet", "", {"X": "1"})
    assert (b["driver"], b["model"], b["effort"], b["env_extra"]) == ("agy", "gemini-4-neon-high", "high", None)
    assert (ch["driver"], ch["model"], ch["effort"]) == ("claude", "opus", "low")     # override effort валидным уровнем
    with pytest.raises(duo.RoutingError, match="нет назначения"):
        t.call("p5", mode="plan", role="reviewer", persona="ghost")
    with pytest.raises(duo.RoutingError, match="нет назначения"):
        t.call("p6", mode="plan", role="chairman", persona="alpha")


def test_dispatch_refuses_unresolved_plan(tmp_path, world):
    cfg = rcfg(tmp_path, _repo(tmp_path))
    plan = routing.build_plan(duo, cfg, "pair")                 # без resolve_plan
    t = routing.RoutedTransport(duo, cfg, plan)
    with pytest.raises(duo.RoutingError, match="разрешённой модели"):
        t.call("p", mode="full", role="executor")


def test_dispatch_journal_fields_parallel_writes_and_no_secrets(tmp_path, world):
    repo = _repo(tmp_path)
    cfg = rcfg(tmp_path, repo, copy.deepcopy(DUO_ROUTING))
    plan = make_plan(cfg, "duo")
    t = routing.RoutedTransport(duo, cfg, plan)
    t.routing_log = tmp_path / "td" / "transcripts" / routing.ROUTING_LOG_NAME

    def boom(rec):
        if rec["persona"] == "beta":
            raise duo.ClaudeTransportError("сбой сети")
        return "ok"

    world.reply = boom
    errs = []

    def one(persona):
        try:
            t.call("секретный промпт", mode="plan", role="reviewer", persona=persona, tag=f"r_{persona}",
                   env_extra={"TOKEN": "s3cret"})
        except duo.ClaudeTransportError as e:
            errs.append(e)

    ths = [threading.Thread(target=one, args=(p,)) for p in ("alpha", "beta") * 8]
    [th.start() for th in ths]
    [th.join() for th in ths]
    rows = [json.loads(x) for x in t.routing_log.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 16 and len(errs) == 8
    ok = next(r for r in rows if r["key"] == "reviewer:alpha")
    bad = next(r for r in rows if r["key"] == "reviewer:beta")
    for k in ("v", "ts_start", "ts_end", "epoch_start", "epoch_end", "key", "target", "profile", "driver", "model",
              "effort", "planned_model", "tag", "session_id", "ok", "error_type"):
        assert k in ok
    assert (ok["driver"], ok["model"], ok["ok"], ok["error_type"]) == ("claude", "sonnet", True, None)
    assert (bad["driver"], bad["model"], bad["planned_model"], bad["ok"], bad["error_type"]) == (
        "agy", "gemini-4-neon-high", "gemini-4-neon-high", False, "ClaudeTransportError")
    raw = t.routing_log.read_text(encoding="utf-8")
    assert "s3cret" not in raw and "секретный промпт" not in raw and str(tmp_path) not in raw


def test_dispatch_api_error_text_is_marked_not_ok(tmp_path, world):
    cfg = rcfg(tmp_path, _repo(tmp_path))
    t = routing.RoutedTransport(duo, cfg, make_plan(cfg))
    t.routing_log = tmp_path / "r.jsonl"
    world.reply = lambda rec: "API Error: 529 overloaded"
    t.call("p", mode="full", role="executor")
    row = json.loads(t.routing_log.read_text(encoding="utf-8"))
    assert row["ok"] is False and row["error_type"] == "api_error"


def test_dispatch_shares_usage_log_with_current_and_future_drivers(tmp_path, world):
    cfg = rcfg(tmp_path, _repo(tmp_path))
    t = routing.RoutedTransport(duo, cfg, make_plan(cfg))
    t.call("p", mode="full", role="executor")
    t.usage_log = tmp_path / "usage.jsonl"
    t.call("p", mode="plan", role="reviewer", persona="alpha")
    drivers = t.pool.drivers()
    assert len(drivers) == 2 and all(d.usage_log == tmp_path / "usage.jsonl" for d in drivers)


def test_dispatch_stats_are_summed_over_drivers(tmp_path, world):
    cfg = rcfg(tmp_path, _repo(tmp_path))
    t = routing.RoutedTransport(duo, cfg, make_plan(cfg))
    t.reset_call_stats()
    t.call("p", mode="plan", role="reviewer", persona="alpha")
    assert t.take_call_stats()["tool_uses"] == 1
    assert t.take_call_meta()["attempt_model"] == "gemini-4-neon-high"


def test_routed_claude_profile_gets_machine_env_and_limit_whitelist(tmp_path, world):
    repo = _repo(tmp_path)
    cfg = rcfg(tmp_path, repo, claude_env_plan={"CLAUDE_CODE_MAX_OUTPUT_TOKENS": "64000"})
    t = routing.RoutedTransport(duo, cfg, make_plan(cfg))
    t.call("p", mode="full", role="executor")
    pcfg = world.calls[0]["pcfg"]
    assert pcfg["claude_env_plan"] == {"CLAUDE_CODE_MAX_OUTPUT_TOKENS": "64000"}
    assert pcfg["effort"] == {} and pcfg["claude_config_dir"] == str(tmp_path / "claude-cfg")


def _agy_cfg(tmp_path: Path, fake: FakeAgy, **expert) -> dict:
    return {**fake.cfg(**expert), "model": "sonnet", "effort": {}}


def test_agy_effort_downgrade_uses_sibling_slug_and_journal_matches_argv(tmp_path, monkeypatch):
    fake = FakeAgy(tmp_path, monkeypatch)
    cfg = _agy_cfg(tmp_path, fake)
    drv = at.AgyClient(duo, cfg, "expert", routed=True)
    drv.call("p", mode="plan", role="reviewer", persona="x", model="gemini-4-neon-high", effort="medium")
    argv = fake.calls()[0]["argv"]
    assert argv[:2] == ["--model", "gemini-4-neon-medium"] and "--effort" not in argv        # соседний ряд (а)
    assert drv.take_call_meta()["attempt_model"] == "gemini-4-neon-medium"
    assert drv.take_call_meta()["attempt_effort"] == "medium"
    (tmp_path / "agy-models.txt").write_text("gemini-4-neon-medium  Gemini 4 Neon (Medium)\n", encoding="utf-8")
    drv2 = at.AgyClient(duo, cfg, "expert", routed=True)
    drv2.call("p", mode="plan", role="reviewer", persona="x", model="gemini-4-neon-medium", effort="low")
    argv2 = fake.calls()[1]["argv"]
    assert argv2[:2] == ["--model", "gemini-4-neon-medium"]                                    # соседа нет (б)
    assert drv2.take_call_meta()["attempt_model"] == "gemini-4-neon-medium"
    (tmp_path / "agy-models.txt").write_text("glm-5.3  GLM 5.3\n", encoding="utf-8")
    drv3 = at.AgyClient(duo, cfg, "expert", routed=True)
    drv3.call("p", mode="plan", role="reviewer", persona="x", model="glm-5.3", effort="low")
    argv3 = fake.calls()[2]["argv"]
    assert argv3[:4] == ["--model", "glm-5.3", "--effort", "low"]                              # slug без уровня → флаг
    assert drv3.take_call_meta()["attempt_effort"] == "low"


def test_agy_routed_does_not_leak_section_defaults_and_refuses_empty_model(tmp_path, monkeypatch):
    fake = FakeAgy(tmp_path, monkeypatch)
    cfg = _agy_cfg(tmp_path, fake, executor={"model": "claude-opus-5-5", "effort": "xhigh"},
                   reviewer={"model": "claude-opus-5-5", "effort": "xhigh"})
    legacy = at.AgyClient(duo, cfg, "expert")
    assert legacy.exp["reviewer"]["model"] == "claude-opus-5-5"                                  # прежний путь не тронут
    drv = at.AgyClient(duo, cfg, "expert", routed=True)
    assert drv.exp["reviewer"]["model"] == "" and drv.exp["reviewer"]["effort"] == ""
    assert cfg["expert"]["reviewer"]["model"] == "claude-opus-5-5"                               # исходный cfg не изменён
    with pytest.raises(duo.EnvironmentProblem):
        drv.call("p", mode="plan", role="reviewer", persona="x", model="", effort="")
    assert fake.calls() == []


def test_agy_not_routed_target_argv_regression(tmp_path, monkeypatch):
    fake = FakeAgy(tmp_path, monkeypatch)
    cfg = _agy_cfg(tmp_path, fake)
    drv = at.AgyClient(duo, cfg, "expert")
    assert drv._target("reviewer", "gemini-4-neon-high", "low") == ("gemini-4-neon-low", "", "low")
    assert drv._target("reviewer", "gemini-4-neon-high", "") == ("gemini-4-neon-high", "", "high")
    assert drv._target("executor", "glm-5.3", "high") == ("glm-5.3", "high", "high")


# ---------------------------------------------------------------------------
# A5/A6. Промпты по участникам
# ---------------------------------------------------------------------------


def test_neutral_constants_replace_exact_claude_strings():
    assert duo.OVERSEER_TOOLS_CLAUDE in duo.OVERSEER_RULES and "Read/Grep/Glob" in duo.OVERSEER_RULES
    assert "Read/Grep/Glob" not in duo.OVERSEER_RULES_NEUTRAL and duo.OVERSEER_RULES_NEUTRAL != duo.OVERSEER_RULES
    assert duo.PLAN_RULE_STUB_CLAUDE in duo.PLAN_POLICY_CHAIRMAN_BLOCK and duo.PLAN_RULE_STUB_CLAUDE.startswith("10. ")
    assert "ExitPlanMode" in duo.PLAN_POLICY_CHAIRMAN_BLOCK
    assert "ExitPlanMode" not in duo.PLAN_POLICY_CHAIRMAN_BLOCK_NEUTRAL
    assert duo.PLAN_POLICY_CHAIRMAN_BLOCK_NEUTRAL != duo.PLAN_POLICY_CHAIRMAN_BLOCK


def _reviewer_for(tmp_path, repo, cfg, plan):
    world_t = routing.RoutedTransport(duo, cfg, plan)
    td = tmp_path / "td"
    td.mkdir(exist_ok=True)
    r = duo.DuoReviewer(cfg, world_t, td, repo)
    r.routing = plan
    return r, td


def _artifact(repo: Path, rel: str) -> None:
    f = repo / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("артефакт\n", encoding="utf-8")


def test_pair_agy_reviewer_prompt_has_no_claude_vocabulary_claude_reviewer_keeps_bytes(tmp_path, world):
    repo = _repo(tmp_path)
    cfg = rcfg(tmp_path, repo)
    cfg["review"] = {"plan_policy": "triage"}
    plan = make_plan(cfg)
    r, td = _reviewer_for(tmp_path, repo, cfg, plan)
    _artifact(repo, "pipeline/demo/plan_v1.md")
    kw = dict(artifact_rel="pipeline/demo/plan_v1.md", phase="plan", task_text="задача", rev_file=td / "rev001.md",
              guard=duo.GitGuard(repo), artifacts_rel="pipeline/demo", base_head="", plan_rel="")
    verdict, _, tel = r._review_single(member_name="alpha", **kw)
    assert verdict == "ACCEPT"
    agy_call = world.calls[-1]
    assert agy_call["driver"] == "agy" and agy_call["model"] == "gemini-4-neon-high"
    for bad in ("Read/Grep/Glob", "ExitPlanMode", "Read, Glob, Grep"):
        assert bad not in agy_call["prompt"], bad
    assert "<severity>" in agy_call["prompt"]                               # стиль gemini из назначения
    assert tel["mode"] == "pair" and tel["driver"] == "agy" and tel["target"] == "gm"
    # тот же участник на claude (style=persona): прежний шаблон claude-проверяющего
    cfg2 = rcfg(tmp_path / "c2", _repo(tmp_path / "c2"))
    cfg2["routing"]["pair"]["roles"]["reviewer"] = "cl"
    cfg2["review"] = {"plan_policy": "triage"}
    plan2 = make_plan(cfg2)
    r2, td2 = _reviewer_for(tmp_path / "c2", Path(cfg2["repo"]), cfg2, plan2)
    _artifact(Path(cfg2["repo"]), "pipeline/demo/plan_v1.md")
    r2._review_single(member_name="alpha", **{**kw, "rev_file": td2 / "rev001.md",
                                              "guard": duo.GitGuard(Path(cfg2["repo"]))})
    cl_prompt = world.calls[-1]["prompt"]
    assert world.calls[-1]["driver"] == "claude" and "ExitPlanMode" in cl_prompt and "Read/Grep/Glob" in cl_prompt


def test_pair_agy_reviewer_style_pair2_and_expert_use_their_templates(tmp_path, world):
    repo = _repo(tmp_path)
    for style in ("expert", "pair2", "gemini"):
        sub = tmp_path / style
        cfg = rcfg(sub, _repo(sub))
        cfg["routing"]["targets"]["gm"]["style"] = style
        plan = make_plan(cfg)
        r, td = _reviewer_for(sub, Path(cfg["repo"]), cfg, plan)
        _artifact(Path(cfg["repo"]), "pipeline/demo/plan_v1.md")
        r._review_single(member_name="alpha", artifact_rel="pipeline/demo/plan_v1.md", phase="plan", task_text="t",
                         rev_file=td / "rev001.md", guard=duo.GitGuard(Path(cfg["repo"])),
                         artifacts_rel="pipeline/demo")
        assert world.calls[-1]["driver"] == "agy" and "ExitPlanMode" not in world.calls[-1]["prompt"]
    del repo


def test_stub_and_empty_retry_suffixes_follow_the_assigned_driver(tmp_path, world):
    repo = _repo(tmp_path)
    cfg = rcfg(tmp_path, repo, copy.deepcopy(DUO_ROUTING))
    plan = make_plan(cfg, "duo")
    r, _ = _reviewer_for(tmp_path, repo, cfg, plan)
    assert r._stub_retry_suffix("beta") == duo.EXPERT_STUB_RETRY_SUFFIX            # beta на agy
    assert r._stub_retry_suffix("alpha") == duo.REVIEWER_STUB_RETRY_SUFFIX         # alpha на claude
    assert r._stub_retry_suffix("") == duo.REVIEWER_STUB_RETRY_SUFFIX              # председатель на claude
    assert r._overseer_rules("beta") == duo.OVERSEER_RULES_NEUTRAL
    assert r._overseer_rules("alpha") == duo.OVERSEER_RULES
    assert r._agy_driven("beta") and not r._agy_driven("alpha") and not r._agy_driven("")
    # legacy: без плана — прежние правила по режиму серии, байты не меняются
    legacy = duo.DuoReviewer(cfg, None, tmp_path, repo)
    assert legacy._overseer_rules("beta") == duo.OVERSEER_RULES and not legacy._neutral_vocab("beta")
    legacy.expert_mode = True
    assert legacy._stub_retry_suffix("x") == duo.EXPERT_STUB_RETRY_SUFFIX and not legacy._neutral_vocab("x")


def test_mixed_duo_review_prompts_per_participant_and_calls_reach_right_drivers(tmp_path, world):
    repo = _repo(tmp_path)
    cfg = rcfg(tmp_path, repo, copy.deepcopy(DUO_ROUTING))
    cfg["review"] = {"plan_policy": "triage"}
    plan = make_plan(cfg, "duo")
    r, td = _reviewer_for(tmp_path, repo, cfg, plan)
    _artifact(repo, "pipeline/demo/plan_v1.md")
    verdict, cost, tel = r.review(artifact_rel="pipeline/demo/plan_v1.md", phase="plan", task_text="задача",
                                  members=["alpha", "beta"], rounds=3, rev_file=td / "rev001_plan.md",
                                  guard=duo.GitGuard(repo), artifacts_rel="pipeline/demo")
    assert verdict in ("ACCEPT", "REVISE")
    by_persona: dict[str, list[dict]] = {}
    for c in world.calls:
        by_persona.setdefault(c["persona"] or "<chair>", []).append(c)
    assert {c["driver"] for c in by_persona["alpha"]} == {"claude"}
    assert {c["driver"] for c in by_persona["beta"]} == {"agy"}
    assert {c["driver"] for c in by_persona["<chair>"]} == {"claude"}
    assert len(by_persona["alpha"]) == 3 and len(by_persona["beta"]) == 3        # R1–R3 каждого участника
    for c in by_persona["beta"]:
        for bad in ("Read/Grep/Glob", "ExitPlanMode", "Read, Glob, Grep"):
            assert bad not in c["prompt"], (c["tag"], bad)
    assert any("Read/Grep/Glob" in c["prompt"] for c in by_persona["alpha"])
    assert (by_persona["beta"][0]["model"], by_persona["beta"][0]["effort"]) == ("gemini-4-neon-high", "high")
    assert by_persona["alpha"][0]["model"] == "sonnet"


def test_duo_with_agy_chairman_gets_neutral_chairman_prompt_and_suffixes(tmp_path, world):
    repo = _repo(tmp_path)
    cfg = rcfg(tmp_path, repo, copy.deepcopy(DUO_ROUTING))
    cfg["routing"]["duo"]["roles"]["chairman"] = "gm"
    cfg["review"] = {"plan_policy": "triage"}
    plan = make_plan(cfg, "duo")
    assert plan["assignments"]["chairman"]["driver"] == "agy"
    r, td = _reviewer_for(tmp_path, repo, cfg, plan)
    _artifact(repo, "pipeline/demo/plan_v1.md")
    r.review(artifact_rel="pipeline/demo/plan_v1.md", phase="plan", task_text="задача", members=["alpha", "beta"],
             rounds=3, rev_file=td / "rev001_plan.md", guard=duo.GitGuard(repo), artifacts_rel="pipeline/demo")
    chair = [c for c in world.calls if not c["persona"]]
    assert chair and all(c["driver"] == "agy" and c["role"] == "chairman" for c in chair)
    assert "ExitPlanMode" not in chair[0]["prompt"] and "Read/Grep/Glob" not in chair[0]["prompt"]
    assert r._stub_retry_suffix("") == duo.EXPERT_STUB_RETRY_SUFFIX


def test_limit_retry_extra_is_planned_effort_one_step_lower_and_env_only_for_claude(tmp_path, world):
    repo = _repo(tmp_path)
    cfg = rcfg(tmp_path, repo, copy.deepcopy(DUO_ROUTING))
    plan = make_plan(cfg, "duo")
    r, _ = _reviewer_for(tmp_path, repo, cfg, plan)
    cfg["effort"] = {"sonnet": "max"}                                                  # живой конфиг на план не влияет
    assert r._limit_retry_extra("beta") == {"effort": "medium"}                        # agy: high → medium, без env
    extra = r._limit_retry_extra("alpha")                                              # claude без записанного effort
    assert extra["effort"] == "medium" and extra["env_extra"] == {"CLAUDE_CODE_MAX_OUTPUT_TOKENS": "64000"}
    cfg2 = rcfg(tmp_path / "x", _repo(tmp_path / "x"), copy.deepcopy(DUO_ROUTING),
                claude_env_plan={"CLAUDE_CODE_MAX_OUTPUT_TOKENS": "64000"})
    r2, _ = _reviewer_for(tmp_path / "x", Path(cfg2["repo"]), cfg2, make_plan(cfg2, "duo"))
    assert "env_extra" not in r2._limit_retry_extra("alpha")                           # лимит уже достаточный
    assert "'gm'" in r._limit_fix_hint("beta") and "--rebuild-routing" in r._limit_fix_hint("beta")


def test_rounds_key_changes_with_assignment_and_policy(tmp_path, world, monkeypatch):
    repo = _repo(tmp_path)
    cfg = rcfg(tmp_path, repo, copy.deepcopy(DUO_ROUTING))
    plan = make_plan(cfg, "duo")
    r, _ = _reviewer_for(tmp_path, repo, cfg, plan)
    _artifact(repo, "pipeline/demo/plan_v1.md")
    A, B = {"name": "alpha"}, {"name": "beta"}
    args = ("plan", "pipeline/demo/plan_v1.md", "t", A, B, 3, "", "", None, "pipeline/demo")
    k1 = r._rounds_key(*args)
    assert r._rounds_key(*args) == k1
    plan2 = copy.deepcopy(plan)
    plan2["assignments"]["reviewer:beta"]["model"] = "Gemini 4 Carbon"
    r.routing = plan2
    assert r._rounds_key(*args) != k1
    plan3 = copy.deepcopy(plan)
    plan3["access"] = {"agy_reviewer": "shell"}
    r.routing = plan3
    assert r._rounds_key(*args) != k1
    r.routing = plan
    assert r._rounds_key(*args) == k1
    monkeypatch.setattr(duo, "PROMPT_TEMPLATE_REV", duo.PROMPT_TEMPLATE_REV + 1)       # версия шаблонов — в ключе
    assert r._rounds_key(*args) != k1


# ---------------------------------------------------------------------------
# Серия на поддельных драйверах: закрепление плана, resume, дрейф, --rebuild-routing (A5, A7)
# ---------------------------------------------------------------------------


def run_to_impl_pending(tmp_path, world, **kw):
    repo, td, cfg, p = series(tmp_path, mode="pair", **kw)
    p.run()
    return repo, td, cfg, p


def test_pair_series_pins_plan_once_and_routes_executor_and_reviewer(tmp_path, world):
    repo, td, cfg, p = run_to_impl_pending(tmp_path, world)
    st = state_of(td)
    assert st["phase"] == "impl_pending" and st["mode"] == "pair"
    assert st["executor_model"] == "opus" and st["executor_model_source"] == "routing"
    plan = st["run_plan"]
    assert plan["scenario"] == "pair" and plan["assignments"]["executor"]["resolved"]["model"] == "glm-5.4"
    assert [(c["driver"], c["role"]) for c in world.calls] == [("claude", "executor"), ("agy", "reviewer")]
    assert world.calls[0]["model"] == "opus" and world.calls[1]["model"] == "gemini-4-neon-high"
    rows = [json.loads(x) for x in (td / "transcripts" / routing.ROUTING_LOG_NAME).read_text().splitlines()]
    assert [r["driver"] for r in rows] == ["claude", "agy"]
    log = (td / "orchestrator.log").read_text(encoding="utf-8")
    assert "МАРШРУТ: исполнитель: cl [claude/claude] opus → glm-5.4, effort high" in log
    assert "МОДЕЛИ: " in log and "план прогона сохранён" in log
    assert (td / "rev001_plan.md").read_text(encoding="utf-8").rstrip().endswith("VERDICT: ACCEPT")


def test_continue_reads_plan_from_state_not_from_changed_config(tmp_path, world):
    repo, td, cfg, p = run_to_impl_pending(tmp_path, world)
    cfg["routing"]["targets"]["gm"]["model"] = "Gemini 4 Carbon"            # конфиг изменился после старта серии
    cfg["routing"]["targets"]["cl"]["model"] = "sonnet"
    world.calls.clear()
    q = duo.Pipeline(cfg, "demo")
    assert q.mode == "pair" and q.routing["assignments"]["reviewer:alpha"]["model"] == "Gemini 4 Neon"
    q.run(force_continue=True)
    assert state_of(td)["phase"] == "done"
    assert {c["model"] for c in world.calls if c["driver"] == "agy"} == {"gemini-4-neon-high"}
    assert {c["model"] for c in world.calls if c["driver"] == "claude"} == {"opus"}


def _drift_refusal(tmp_path, world, change):
    repo, td, cfg, p = run_to_impl_pending(tmp_path, world)
    before = (td / "state.json").read_text(encoding="utf-8")
    world.calls.clear()
    change(cfg, tmp_path)
    q = duo.Pipeline(cfg, "demo")
    with pytest.raises(SystemExit) as ei:
        q.run(force_continue=True)
    assert world.calls == []                                                  # отказ ДО вызова модели
    assert (td / "state.json").read_text(encoding="utf-8") == before          # state не тронут
    return str(ei.value), repo, td, cfg


def test_drift_binding_changed_refuses_before_any_model_call_and_names_executor(tmp_path, world):
    msg, *_ = _drift_refusal(tmp_path, world, lambda cfg, tp: bind_aliases(tp, opus="glm-9", sonnet="glm-5.3"))
    assert "ИСПОЛНИТЕЛЬ" in msg and "glm-9" in msg and "--rebuild-routing" in msg


def test_drift_binding_disappeared_is_refusal(tmp_path, world):
    msg, *_ = _drift_refusal(tmp_path, world, lambda cfg, tp: bind_aliases(tp))
    assert "ИСПОЛНИТЕЛЬ" in msg and "не привязан" in msg


def test_drift_agy_slug_vanished_names_reviewers_and_offers_rebuild(tmp_path, world):
    def change(cfg, tp):
        world.models = [m for m in world.models if m["slug"] != "gemini-4-neon-high"]

    msg, *_ = _drift_refusal(tmp_path, world, change)
    assert "ПРОВЕРЯЮЩИЕ/ПРЕДСЕДАТЕЛЬ" in msg and "gemini-4-neon-high" in msg and "--rebuild-routing" in msg
    assert "ИСПОЛНИТЕЛЬ" not in msg


def test_new_slug_with_higher_level_is_not_drift_but_changed_level_is(tmp_path, world):
    repo, td, cfg, p = run_to_impl_pending(tmp_path, world)
    pool = routing.DriverPool(duo, cfg)
    plan = state_of(td)["run_plan"]
    world.models = world.models + at.parse_models("gemini-4-neon-max  Gemini 4 Neon (Max)\n")
    assert routing.drift(duo, cfg, plan, pool) == []
    world.models = [({**m, "slug": "gemini-4-neon-high", "display": "Gemini 4 Neon (Low)"}
                     if m["slug"] == "gemini-4-neon-high" else m) for m in world.models]
    items = routing.drift(duo, cfg, plan, pool)
    assert items and "уровень модели" in items[0]["text"]


def test_drift_access_change_and_profile_removed_and_new_persona(tmp_path, world):
    repo, td, cfg, p = run_to_impl_pending(tmp_path, world)
    pool = routing.DriverPool(duo, cfg)
    plan = state_of(td)["run_plan"]
    cfg["expert"] = {"agy": {"reviewer_access": "shell"}}
    assert any(i["key"] == "access" for i in routing.drift(duo, cfg, plan, routing.DriverPool(duo, cfg)))
    cfg["expert"] = {"agy": {}}
    cfg["pair"] = {"reviewer_plan": "alpha", "reviewer_impl": "gamma"}
    assert any(i["key"] == "reviewer:gamma" for i in routing.drift(duo, cfg, plan, routing.DriverPool(duo, cfg)))
    cfg["pair"] = {"reviewer_plan": "alpha", "reviewer_impl": "beta"}
    plan2 = copy.deepcopy(plan)
    plan2["assignments"]["reviewer:alpha"]["profile"] = "gone"
    items = routing.drift(duo, cfg, plan2, pool)
    assert any("исчез из конфигурации" in i["text"] for i in items)
    plan3 = copy.deepcopy(plan)
    plan3["assignments"]["reviewer:alpha"]["driver"] = "claude"
    assert any("теперь драйвер agy" in i["text"] for i in routing.drift(duo, cfg, plan3, pool))
    assert routing.drift(duo, cfg, plan, pool) == []
    assert "executor" not in {i["key"] for i in items}
    del td, p


def test_rebuild_routing_updates_reviewers_atomically_and_keeps_executor(tmp_path, world):
    def change(cfg, tp):
        world.models = [m for m in world.models if m["slug"] != "gemini-4-neon-high"]

    msg, repo, td, cfg = _drift_refusal(tmp_path, world, change)
    old = state_of(td)["run_plan"]
    cfg["routing"]["targets"]["gm"]["effort"] = "medium"
    q = duo.Pipeline(cfg, "demo")
    q.run(force_continue=True, resume=True, rebuild_routing=True)
    st = state_of(td)
    new = st["run_plan"]
    assert new["assignments"]["executor"] == old["assignments"]["executor"]
    assert new["assignments"]["reviewer:alpha"]["resolved"]["model"] == "gemini-4-neon-medium"
    assert "rebuilt_at" in new and "rebuilt_at" not in old
    assert st["phase"] == "done"
    log = (td / "orchestrator.log").read_text(encoding="utf-8")
    assert "план прогона пересобран" in log and "reviewer:alpha" in log


def test_rebuild_routing_refuses_executor_drift_without_touching_state(tmp_path, world):
    repo, td, cfg, p = run_to_impl_pending(tmp_path, world)
    bind_aliases(tmp_path, opus="glm-9", sonnet="glm-5.3")
    before = (td / "state.json").read_text(encoding="utf-8")
    q = duo.Pipeline(cfg, "demo")
    with pytest.raises(SystemExit, match="ИСПОЛНИТЕЛЬ"):
        q.run(force_continue=True, resume=True, rebuild_routing=True)
    assert (td / "state.json").read_text(encoding="utf-8") == before


@pytest.mark.parametrize("mutate,needle", [
    (lambda c, r: c.update(routing={}), "секция routing удалена"),
    (lambda c, r: c["routing"].update(enabled=False), "routing.enabled=false"),
    (lambda c, r: c["routing"].pop("pair"), "нет блока сценария"),
    (lambda c, r: c["routing"]["pair"]["roles"].pop("executor"), "ошибки секции routing"),
])
def test_rebuild_routing_diagnostic_refusals_leave_state_untouched(tmp_path, world, mutate, needle):
    repo, td, cfg, p = run_to_impl_pending(tmp_path, world)
    mutate(cfg, repo)
    before = (td / "state.json").read_text(encoding="utf-8")
    with pytest.raises(SystemExit, match=needle):
        duo.Pipeline(cfg, "demo").run(force_continue=True, resume=True, rebuild_routing=True)
    assert (td / "state.json").read_text(encoding="utf-8") == before


def test_rebuild_routing_without_plan_and_with_wrong_executor_flag(tmp_path, world):
    repo = _repo(tmp_path)
    td = _mk_task(repo)
    cfg = rcfg(tmp_path, repo)
    with pytest.raises(SystemExit, match="нет плана прогона"):
        duo.Pipeline(cfg, "demo", mode="pair").run(rebuild_routing=True)
    repo2, td2, cfg2, p2 = run_to_impl_pending(tmp_path / "s2", world)
    with pytest.raises(SystemExit, match="не совпадает с закреплённым"):
        duo.Pipeline(cfg2, "demo", executor_model="sonnet").run(force_continue=True, resume=True, rebuild_routing=True)
    del td


CORRUPTIONS = [
    ("version2", lambda p: p.update(version=2)),
    ("version_bool", lambda p: p.update(version=True)),
    ("scenario_duo", lambda p: p.update(scenario="duo")),
    ("no_chairman", lambda p: p["assignments"].pop("chairman")),
    ("no_resolved", lambda p: p["assignments"]["executor"].pop("resolved")),
    ("model_null", lambda p: p["assignments"]["executor"].update(model=None)),
    ("model_empty", lambda p: p["assignments"]["reviewer:alpha"].update(model="")),
    ("bad_effort", lambda p: p["assignments"]["reviewer:alpha"].update(effort="turbo")),
    ("bad_style", lambda p: p["assignments"]["reviewer:alpha"].update(style="weird")),
    ("style_on_executor", lambda p: p["assignments"]["executor"].update(style="gemini")),
    ("bad_access", lambda p: p.update(access={"agy_reviewer": "root"})),
    ("access_not_dict", lambda p: p.update(access=[])),
    ("bad_templates", lambda p: p.update(templates={"prompt_rev": "1"})),
    ("level_mismatch", lambda p: p["assignments"]["reviewer:alpha"].update(effort="low")),
    ("both_mapped_explicit", lambda p: p["assignments"]["executor"]["resolved"].update(explicit=True)),
    ("unknown_driver", lambda p: p["assignments"]["executor"].update(driver="codex")),
    ("pinned_mismatch", lambda p: p["assignments"]["executor"].update(model="sonnet")),
    ("no_reviewers", lambda p: [p["assignments"].pop(k) for k in ("reviewer:alpha", "reviewer:beta")]),
    ("bad_key", lambda p: p["assignments"].update(boss=copy.deepcopy(p["assignments"]["executor"]))),
]


@pytest.mark.parametrize("name,mutate", CORRUPTIONS, ids=[c[0] for c in CORRUPTIONS])
def test_corrupted_saved_plan_is_refused_but_status_and_audit_still_work(tmp_path, world, capsys, name, mutate):
    repo, td, cfg, p = run_to_impl_pending(tmp_path, world)
    st = state_of(td)
    mutate(st["run_plan"])
    duo.save_json(td / "state.json", st)
    world.calls.clear()
    capsys.readouterr()
    q = duo.Pipeline(cfg, "demo")
    assert q.run_plan_problem and q.routing is None
    with pytest.raises(SystemExit, match="ОТКАЗ"):
        q.run(force_continue=True)
    assert world.calls == []
    capsys.readouterr()
    duo.cmd_status(cfg, argparse.Namespace(task="demo", all=False, json=True))
    out = json.loads(capsys.readouterr().out)
    assert out["routing"]["problem"] and out["task"] == "demo"
    assert q._audit_executor(st) is None


def test_validate_saved_plan_accepts_pristine_plan_and_future_unknown_fields(tmp_path, world):
    repo, td, cfg, p = run_to_impl_pending(tmp_path, world)
    st = state_of(td)
    assert routing.validate_saved_plan(duo, st["run_plan"], st) == []
    plan = copy.deepcopy(st["run_plan"])
    plan["assignments"]["executor"]["note"] = "доп.поле"
    assert routing.validate_saved_plan(duo, plan, st) == []
    assert routing.validate_saved_plan(duo, [], st) == ["run_plan должен быть объектом"]


def test_mode_flags_do_not_apply_to_routed_series(tmp_path, world):
    repo, td, cfg, p = run_to_impl_pending(tmp_path, world)
    q = duo.Pipeline(cfg, "demo", mode="duo")
    assert "неприменим" in q.run_plan_problem
    with pytest.raises(SystemExit, match="ОТКАЗ"):
        q.run(force_continue=True)


def test_executor_model_flag_on_resume_must_match_plan_and_pin_is_restored_after_rework(tmp_path, world):
    repo, td, cfg, p = run_to_impl_pending(tmp_path, world)
    st = state_of(td)
    st.pop("executor_model")                                                  # как после enter_rework
    duo.save_json(td / "state.json", st)
    q = duo.Pipeline(cfg, "demo")
    q._pin_routed(q.load_state())
    assert state_of(td)["executor_model"] == "opus"
    bad = duo.Pipeline(cfg, "demo", executor_model="sonnet")
    with pytest.raises(SystemExit, match="закреплена планом прогона"):
        bad._pin_routed(bad.load_state())
    ok = duo.Pipeline(cfg, "demo", executor_model="opus")
    ok._pin_routed(ok.load_state())


def test_fresh_series_detection_and_legacy_series_keep_their_rules(tmp_path, world):
    fresh = duo.Pipeline._series_is_fresh
    assert fresh({}) and fresh({"phase": "plan"})
    for key, val in (("executor_model", "opus"), ("executor_session", "s"), ("executor_sessions", ["s"]),
                     ("run_plan", {})):
        assert not fresh({key: val})
    # серия, уже работавшая по старым правилам, маршрутизацию не получает, даже если секция routing появилась позже
    repo = _repo(tmp_path)
    td = _mk_task(repo)
    st = state_of(td)
    st["executor_model"] = "sonnet"
    duo.save_json(td / "state.json", st)
    p = duo.Pipeline(rcfg(tmp_path, repo), "demo", mode="pair")
    assert p.routing is None and p.run_plan_problem == "" and isinstance(p.t, duo.ClaudeGlm)


def test_config_error_blocks_run_but_not_status(tmp_path, world, capsys):
    repo = _repo(tmp_path)
    _mk_task(repo)
    cfg = rcfg(tmp_path, repo)
    cfg["routing"]["targets"]["gm"]["profile"] = "ghost"
    p = duo.Pipeline(cfg, "demo", mode="pair")
    assert "ошибки конфигурации routing" in p.run_plan_problem and "ghost" in p.run_plan_problem
    with pytest.raises(SystemExit, match="ОТКАЗ"):
        p.run()
    duo.cmd_status(cfg, argparse.Namespace(task="demo", all=False, json=False))
    assert "ВНИМАНИЕ: ошибки конфигурации routing" in capsys.readouterr().out
    cfg["routing"]["targets"]["gm"]["profile"] = "agy"
    assert routing.decide(duo, cfg, "pair")[0] == "on"


def test_preflight_environment_refusal_before_state_changes(tmp_path, world):
    repo, td, cfg, p = series(tmp_path, mode="pair")
    world.env["agy"] = "agy не найден"
    before = (td / "state.json").read_text(encoding="utf-8")
    with pytest.raises(SystemExit, match="окружение не позволяет"):
        p.run()
    assert world.calls == [] and (td / "state.json").read_text(encoding="utf-8") == before


def test_preflight_warns_about_missing_price_row_for_agy(tmp_path, world):
    world.models = world.models + at.parse_models("zzz-1  Zzz One\n")
    repo, td, cfg, p = series(tmp_path, mode="pair")
    cfg["routing"]["targets"]["gm"]["model"] = "zzz-1"
    p = duo.Pipeline(cfg, "demo", mode="pair")
    p.run()
    log = (td / "orchestrator.log").read_text(encoding="utf-8")
    assert "для zzz-1 (executor" not in log
    assert "нет строки цен в expert.prices" in log and "zzz-1 (reviewer:alpha)" in log


# ---------------------------------------------------------------------------
# A11. status, audit, review_once
# ---------------------------------------------------------------------------


def test_status_text_and_json_show_routing(tmp_path, world, capsys):
    repo, td, cfg, p = run_to_impl_pending(tmp_path, world)
    capsys.readouterr()
    duo.cmd_status(cfg, argparse.Namespace(task="demo", all=False, json=True))
    out = json.loads(capsys.readouterr().out)
    assert out["routing"]["scenario"] == "pair" and out["routing"]["pinned"] is True and out["routing"]["problem"] is None
    assert out["routing"]["assignments"]["reviewer:alpha"]["driver"] == "agy"
    assert any(x.startswith("исполнитель: cl [claude/claude] opus → glm-5.4") for x in out["models"])
    duo.cmd_status(cfg, argparse.Namespace(task="demo", all=False, json=False))
    text = capsys.readouterr().out
    assert "модели: исполнитель: cl [claude/claude] opus → glm-5.4, effort high; председатель:" in text
    assert "не закреплён" not in text


def test_status_for_unpinned_fresh_routed_series_and_legacy_series(tmp_path, world, capsys):
    repo = _repo(tmp_path)
    td = _mk_task(repo)
    cfg = rcfg(tmp_path, repo, copy.deepcopy(DUO_ROUTING))                      # режим по умолчанию — duo
    duo.cmd_status(cfg, argparse.Namespace(task="demo", all=False, json=False))
    assert "план прогона ещё не закреплён" in capsys.readouterr().out
    legacy_cfg = _cfg(tmp_path, repo)
    legacy_cfg["effort"] = {}
    duo.cmd_status(legacy_cfg, argparse.Namespace(task="demo", all=False, json=True))
    out = json.loads(capsys.readouterr().out)
    assert out["routing"] is None
    del td


def test_audit_executor_driver_comes_from_plan(tmp_path, world):
    repo, td, cfg, p = run_to_impl_pending(tmp_path, world)
    st = state_of(td)
    q = duo.Pipeline(cfg, "demo")
    env = q._audit_executor(st)
    assert env["driver"] == "claude" and env["claude_config_dir"] == str(tmp_path / "claude-cfg")
    assert q._audit_executor({}) is None                                         # серия без плана — прежняя логика
    # исполнитель на agy: журналы — в brain_dir профиля, а не в каталоге claude
    repo2 = _repo(tmp_path / "y")
    _mk_task(repo2)
    cfg2 = rcfg(tmp_path / "y", repo2)
    cfg2["routing"]["pair"]["roles"].update(executor="gm", reviewer="cl")
    cfg2["expert"] = {"agy": {"brain_dir": str(tmp_path / "brain")}}
    plan = make_plan(cfg2)
    q2 = duo.Pipeline(cfg2, "demo", mode="pair")
    env2 = q2._audit_executor({"run_plan": plan})
    assert env2["driver"] == "agy" and env2["brain_dir"] == str(tmp_path / "brain")


def test_cmd_audit_reads_agy_journal_for_agy_executor_in_pair_mode(tmp_path, capsys):
    brain = tmp_path / "brain" / "conv-1" / ".system_generated" / "logs"
    brain.mkdir(parents=True)
    (brain / "transcript_full.jsonl").write_text(
        json.dumps({"type": "tool_call", "tool_name": "read_file", "args": {"Path": "/x/a.py"}}) + "\n",
        encoding="utf-8")
    cfg = {"claude_config_dir": str(tmp_path / "nowhere"), "audit": {}}
    state = {"mode": "pair", "executor_session": "conv-1"}
    ns = argparse.Namespace(task="demo", json=True)
    rc_claude_path = audit_cmd.cmd_audit(cfg, ns, tmp_path, Path("/repo"), state)
    assert rc_claude_path == 2 and "журналы сессий не найдены" in capsys.readouterr().out         # по режиму — claude
    env = {"driver": "agy", "brain_dir": str(tmp_path / "brain")}
    audit_cmd.cmd_audit(cfg, ns, tmp_path, Path("/repo"), state, None, env)
    out = json.loads(capsys.readouterr().out)
    assert out["sessions"][0]["id"] == "conv-1" and str(tmp_path / "brain") in out["sessions"][0]["path"]


def test_review_once_on_fresh_series_pins_nothing_and_refuses_unknown_persona(tmp_path, world):
    repo = _repo(tmp_path)
    td = _mk_task(repo)
    cfg = rcfg(tmp_path, repo)
    _artifact(repo, "pipeline/demo/plan_v1.md")
    before = (td / "state.json").read_text(encoding="utf-8")
    pl = duo.Pipeline(cfg, "demo", mode="pair")
    verdict = pl.review_once("pipeline/demo/plan_v1.md", "plan", members=["alpha"])
    pl.release_lock()
    assert verdict in ("ACCEPT", "REVISE")
    st = state_of(td)
    for key in ("mode", "executor_model", "run_plan", "executor_session"):
        assert key not in st, key
    assert [c["driver"] for c in world.calls] == ["agy"]
    del before
    pl2 = duo.Pipeline(cfg, "demo", mode="pair")
    with pytest.raises(SystemExit, match="нет назначений"):
        pl2.review_once("pipeline/demo/plan_v1.md", "plan", members=["ghost"])


# ---------------------------------------------------------------------------
# A8. Сквозные прогоны на настоящих процессах (поддельные `claude` и `agy`)
# ---------------------------------------------------------------------------


FAKE_CLAUDE = """#!__PY__
import json, os, re, sys, uuid
argv = sys.argv[1:]
prompt = argv[-1]
sid = argv[argv.index("--resume") + 1] if "--resume" in argv else "cl-" + uuid.uuid4().hex[:6]
reviewer = "--permission-mode" in argv
with open(os.environ["FAKE_CLAUDE_LOG"], "a") as f:
    f.write(json.dumps({"argv": argv[:-1], "reviewer": reviewer, "cwd": os.getcwd(),
                        "config_dir": os.environ.get("CLAUDE_CONFIG_DIR", ""),
                        "limit": os.environ.get("CLAUDE_CODE_MAX_OUTPUT_TOKENS", "")}) + "\\n")
def emit(o):
    print(json.dumps(o), flush=True)
if reviewer:
    emit({"type": "assistant", "session_id": sid, "message": {"id": "m0", "content": [
        {"type": "tool_use", "name": "Read", "input": {"file_path": "x"}}]}})
    text = open(os.environ["FAKE_CLAUDE_REPORT"]).read()
else:
    for rel in re.findall(r"(pipeline/[\\w/]+/(?:plan_v\\d+|impl_report_v\\d+)\\.md)", prompt):
        if not os.path.exists(rel):
            os.makedirs(os.path.dirname(rel), exist_ok=True)
            open(rel, "w").write("# stub " + rel + "\\n")
    text = "готово"
emit({"type": "assistant", "session_id": sid, "message": {"id": "m1", "content": [{"type": "text", "text": text}]}})
emit({"type": "result", "session_id": sid, "total_cost_usd": 0.05, "result": text, "stop_reason": "end_turn",
      "is_error": False, "num_turns": 1})
"""


class FakeClaude:
    def __init__(self, tmp_path: Path, monkeypatch) -> None:
        self.script = tmp_path / "fake-claude"
        self.script.write_text(FAKE_CLAUDE.replace("__PY__", sys.executable), encoding="utf-8")
        self.script.chmod(0o755)
        self.log = tmp_path / "claude-calls.jsonl"
        report = tmp_path / "claude-report.md"
        report.write_text(ACCEPT_REPORT, encoding="utf-8")
        monkeypatch.setenv("FAKE_CLAUDE_LOG", str(self.log))
        monkeypatch.setenv("FAKE_CLAUDE_REPORT", str(report))

    def calls(self) -> list[dict]:
        if not self.log.exists():
            return []
        return [json.loads(x) for x in self.log.read_text(encoding="utf-8").splitlines() if x.strip()]


def e2e_world(tmp_path, monkeypatch, routing_cfg):
    fc = FakeClaude(tmp_path, monkeypatch)
    fa = FakeAgy(tmp_path, monkeypatch)
    fa.script.write_text(SMART_AGY.replace("__PY__", sys.executable), encoding="utf-8")
    report = tmp_path / "agy-report.md"
    report.write_text(ACCEPT_REPORT, encoding="utf-8")
    monkeypatch.setenv("FAKE_AGY_REPORT", str(report))
    for k in ("ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL"):
        monkeypatch.delenv(k, raising=False)
    repo = _repo(tmp_path)
    td = _mk_task(repo)
    cfg = rcfg(tmp_path, repo, routing_cfg, claude_env_plan={"CLAUDE_CODE_MAX_OUTPUT_TOKENS": "50000"})
    cfg["claude_bin"] = str(fc.script)
    cfg["expert"] = fa.cfg()["expert"]
    return repo, td, cfg, fc, fa


def test_e2e_pair_claude_executor_agy_reviewer_to_done(tmp_path, monkeypatch):
    repo, td, cfg, fc, fa = e2e_world(tmp_path, monkeypatch, None)
    p = duo.Pipeline(cfg, "demo", mode="pair")
    assert isinstance(p.t, routing.RoutedTransport)
    p.run()
    st = state_of(td)
    assert st["phase"] == "impl_pending" and st["mode"] == "pair" and st["executor_model"] == "opus"
    assert st["executor_session"].startswith("cl-")
    ex_argv = fc.calls()[0]["argv"]
    assert ex_argv[ex_argv.index("--model") + 1] == "opus" and "--effort" in ex_argv and "--dangerously-skip-permissions" in ex_argv
    assert fc.calls()[0]["config_dir"] == str(tmp_path / "claude-cfg")
    rv = fa.calls()[0]["argv"]
    assert rv[:2] == ["--model", "gemini-4-neon-high"] and "--dangerously-skip-permissions" not in rv
    q = duo.Pipeline(cfg, "demo")
    q.run(force_continue=True)
    st2 = state_of(td)
    assert st2["phase"] == "done" and st2["run_plan"] == st["run_plan"]
    impl = [c["argv"] for c in fc.calls() if not c["reviewer"]][-1]
    assert impl[impl.index("--resume") + 1] == st["executor_session"]               # одна сессия исполнителя на серию
    led = [json.loads(x) for x in (td / "transcripts" / "_usage.jsonl").read_text(encoding="utf-8").splitlines()]
    assert any(r.get("transport") == "agy" and r["role"] == "reviewer" for r in led)
    assert any(r.get("transport") != "agy" and r["role"] == "executor" for r in led)
    rows = [json.loads(x) for x in (td / "transcripts" / routing.ROUTING_LOG_NAME).read_text().splitlines()]
    assert {r["driver"] for r in rows} == {"claude", "agy"} and all(r["ok"] for r in rows)
    assert st2["spent_usd"] > 0.05


def test_e2e_pair_agy_executor_claude_reviewer_reverse_route(tmp_path, monkeypatch, capsys):
    rcfg_pair = copy.deepcopy(PAIR_ROUTING)
    rcfg_pair["pair"]["roles"] = {"executor": "gm", "reviewer": "cl"}
    rcfg_pair["targets"]["gm"].pop("style")
    repo, td, cfg, fc, fa = e2e_world(tmp_path, monkeypatch, rcfg_pair)
    p = duo.Pipeline(cfg, "demo", mode="pair")
    p.run()
    st = state_of(td)
    assert st["phase"] == "impl_pending" and st["executor_model"] == "gemini-4-neon-high"
    assert st["executor_session"].startswith("conv-")
    ex = fa.calls()[0]["argv"]
    assert ex[:2] == ["--model", "gemini-4-neon-high"] and "--dangerously-skip-permissions" in ex
    assert [c["reviewer"] for c in fc.calls()] == [True]
    assert fc.calls()[0]["limit"] == "50000" and fc.calls()[0]["config_dir"] == str(tmp_path / "claude-cfg")
    q = duo.Pipeline(cfg, "demo")
    q.run(force_continue=True)
    assert state_of(td)["phase"] == "done"
    impl_exec = [c["argv"] for c in fa.calls() if "--dangerously-skip-permissions" in c["argv"]][-1]
    assert impl_exec[impl_exec.index("--conversation") + 1] == st["executor_session"]         # сессия agy продолжается
    plan = state_of(td)["run_plan"]
    env = duo.Pipeline(cfg, "demo")._audit_executor(state_of(td))
    assert env["driver"] == "agy" == routing.executor_driver(plan)
    led = [json.loads(x) for x in (td / "transcripts" / "_usage.jsonl").read_text(encoding="utf-8").splitlines()]
    assert any(r.get("transport") == "agy" for r in led)
    capsys.readouterr()


# ---------------------------------------------------------------------------
# A12. Зеркало config.json, гигиена
# ---------------------------------------------------------------------------


def test_shipped_config_json_mirrors_routing_and_profiles_defaults():
    shipped = json.loads((Path(duo.__file__).parent / "config.json").read_text(encoding="utf-8"))
    assert shipped["routing"] == duo.DEFAULTS["routing"] == {}
    assert shipped["profiles"] == duo.DEFAULTS["profiles"] == {}


def test_new_files_pass_public_hygiene():
    from tests.unit.test_duo_public_hygiene import DENY, REPO_ROOT
    for rel in ("routing.py", "audit_cmd.py", "tests/unit/test_duo_routing.py", "tests/unit/test_duo_rounds_key.py",
                "tests/unit/test_duo_prompt_golden.py", "docs/EXPERTASTRA-SKILL-REPORT.md"):
        f = REPO_ROOT / rel
        if not f.exists():
            continue
        for i, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
            assert not DENY.search(line), f"{rel}:{i}: {line.strip()[:80]}"
