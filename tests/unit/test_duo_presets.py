"""Именованные пресеты маршрутизации (`routing.presets`, `--preset NAME`): какая пара моделей поедет — по имени.

Что фиксируют тесты:
  * конфиг: блок пресета валидируется теми же правилами, что `routing.pair/duo` (цели, персоны, стиль, исполнитель не на codex),
    имя — `[a-z0-9_-]+`, пресеты — только машинный слой (в проектном `.duo/config.json` — отказ), слои сливаются по имени целиком;
  * CLI: `--preset` вместо `--mode` (форма берётся из блока), конфликт с `--mode`/`--solo`, неизвестное имя — отказ со списком;
  * состояние: `state.preset` и `run_plan.preset` пишутся при первом `run`, `duo status` их показывает;
  * `--resume`: чужой `--preset` — отказ, свой или без флага — закреплённый; `--rebuild-routing` — по ТЕКУЩЕМУ блоку
    закреплённого пресета (исчез — отказ, без тихого отката); живой конфиг идущую серию не читает;
  * владельческий конфиг (pairglm/duoglm/pairastra/pairneon/pairneonastra/duoastraneon) собирает ровно заявленные пары;
    исполнитель на codex (astra) запрещён; агy-исполнитель при codex-проверяющем получает нейтральные промпты;
  * deprecated-режимы (gemini/pair2): строка-предупреждение в журнале НОВОЙ серии, не отказ; справка CLI помечает режимы.

Без модели и сети: поддельные драйверы мира (`routing.DRIVER_FACTORIES`), поддельный agy для проверки предупреждения.
Реестр проектов и конфиги пользователя — только во временных каталогах (автофикстура `isolated_xdg`).
"""

from __future__ import annotations

import argparse
import copy
import json
import re
import sys
from pathlib import Path

import pytest

import routing
from tests.unit.test_duo_codex_wave1 import CLAUDE_WORDS, cworld  # noqa: F401  (cworld — фикстура)
from tests.unit.test_duo_expert import SMART_AGY, FakeAgy
from tests.unit.test_duo_pair2 import MODELS as AGY_MODELS_TEXT
from tests.unit.test_duo_pipev3 import CHAIR_REPORT, _agents_dir, _mk_task, duo
from tests.unit.test_duo_routing import (  # noqa: F401  (world — фикстура)
    _repo,
    _write_layer,
    rcfg,
    run_to_impl_pending,
    state_of,
    world,
)

ROOT = Path(__file__).resolve().parents[2]
PERSONAS = ("feynman2", "torvalds2", "socrates2", "meadows2")

# Конфиг владельца (машинный слой): цели + шесть пресетов. Тот же JSON приведён в docs/CHEATSHEET-CONTROL.md.
OWNER_ROUTING = {
    "version": 1,
    "enabled": True,
    "targets": {
        "glm": {"profile": "claude", "model": "sonnet"},
        "glm54": {"profile": "claude", "model": "opus", "effort": "high"},
        "astra": {"profile": "codex", "model": "gpt-6.3-astra", "effort": "low"},
        "neon": {"profile": "agy", "model": "Gemini 4 Neon", "effort": "high", "style": "pair2"},
        "neonduo": {"profile": "agy", "model": "Gemini 4 Neon", "effort": "high"},
    },
    "presets": {
        "pairglm": {"roles": {"executor": "glm", "reviewer": "glm"}},
        "duoglm": {"roles": {"executor": "glm", "reviewer": "glm", "chairman": "glm"}},
        "pairastra": {"roles": {"executor": "glm", "reviewer": "astra"}},
        "pairneon": {"roles": {"executor": "glm", "reviewer": "neon"}},
        "pairneonastra": {"roles": {"executor": "neonduo", "reviewer": "astra"}},
        "duoastraneon": {
            "roles": {"executor": "glm", "reviewer": "astra", "chairman": "glm"},
            "personas": {"feynman2": "astra", "socrates2": "neonduo", "torvalds2": "astra", "meadows2": "neonduo"},
        },
    },
}
PRESET_FORMS = {"pairglm": "pair", "duoglm": "duo", "pairastra": "pair", "pairneon": "pair", "pairneonastra": "pair",
                "duoastraneon": "duo"}


def oroute() -> dict:
    return copy.deepcopy(OWNER_ROUTING)


def ocfg(tmp_path: Path, repo: Path | None = None, routing_cfg: dict | None = None, **over) -> dict:
    """cfg владельца: пресеты включены, персоны feynman2/torvalds2/socrates2/meadows2 существуют, цены codex — штатные."""
    repo = repo or _repo(tmp_path)
    cfg = rcfg(tmp_path, repo, routing_cfg if routing_cfg is not None else oroute(),
               council_agents_dir=_agents_dir(tmp_path, PERSONAS), codex={"prices": duo.DEFAULTS["codex"]["prices"]}, **over)
    cfg["pair"] = {"reviewer_plan": "feynman2", "reviewer_impl": "torvalds2"}
    cfg["duo"] = {**cfg["duo"], "members_plan": ["socrates2", "feynman2"], "members_impl": ["torvalds2", "meadows2"]}
    return cfg


def new_task(tmp_path: Path, routing_cfg: dict | None = None, **over):
    repo = _repo(tmp_path)
    td = _mk_task(repo)
    return repo, td, ocfg(tmp_path, repo, routing_cfg, **over)


def plan_for(cfg: dict, name: str, *, flag: str = "") -> dict:
    form = routing.preset_lookup(cfg, name)[0]
    plan = routing.build_plan(duo, cfg, form, executor_flag=flag, preset=name)
    routing.resolve_plan(duo, cfg, plan, routing.DriverPool(duo, cfg))
    return plan


def first_run(tmp_path: Path, preset: str = "pairastra", **kw):
    repo, td, cfg = new_task(tmp_path)
    p = duo.Pipeline(cfg, "demo", preset=preset, **kw)
    p.run()
    return repo, td, cfg, p


def bare(routing_cfg) -> dict:
    """Минимальный cfg без Pipeline: routing + участники duo по умолчанию (персоны duo-блока берутся из cfg["duo"])."""
    return {"routing": routing_cfg, "duo": copy.deepcopy(duo.DEFAULTS["duo"])}


def problems(routing_cfg: dict) -> list[str]:
    return routing.routing_problems(duo, bare(routing_cfg))


def mutated(fn) -> dict:
    r = oroute()
    fn(r)
    return r


def _ns(**kw) -> argparse.Namespace:
    base = {"task": "demo", "task_file": None, "mode": None, "isolation": None, "preset": None}
    base.update(kw)
    return argparse.Namespace(**base)


# ---------------------------------------------------------------------------
# A. Конфиг: валидация блоков пресетов
# ---------------------------------------------------------------------------


def test_owner_config_is_valid_and_forms_follow_the_block():
    assert problems(oroute()) == []
    cfg = bare(oroute())
    assert routing.preset_names(cfg) == sorted(PRESET_FORMS)
    for name, form in PRESET_FORMS.items():
        assert routing.preset_lookup(cfg, name) == (form, "")
    assert routing.preset_form({"roles": {"executor": "a", "reviewer": "b", "chairman": "c"}}) == "duo"
    assert routing.preset_form({"roles": {"executor": "a", "reviewer": "b"}}) == "pair"
    assert routing.preset_form({"roles": []}) is None and routing.preset_form([]) is None


def test_preset_with_unknown_target_is_refused_and_named():
    bad = problems(mutated(lambda r: r["presets"]["pairastra"]["roles"].update(reviewer="nowhere")))
    assert len(bad) == 1 and "presets.pairastra.roles.reviewer" in bad[0] and "nowhere" in bad[0]


def test_duo_preset_persona_outside_the_scenario_is_refused():
    bad = problems(mutated(lambda r: r["presets"]["duoastraneon"]["personas"].update(nobody="astra")))
    assert len(bad) == 1 and "presets.duoastraneon.personas.nobody" in bad[0]


def test_pair_preset_may_not_carry_personas_even_empty():
    for extra in ({}, {"feynman2": "astra"}):
        bad = problems(mutated(lambda r, e=extra: r["presets"]["pairastra"].update(personas=e)))
        assert len(bad) == 1 and "presets.pairastra" in bad[0] and "personas" in bad[0]


def test_style_in_a_duo_preset_is_refused_but_explicit_persona_style_passes():
    r = mutated(lambda r: r["presets"]["duoglm"]["roles"].update(reviewer="neon"))                # neon: style pair2
    bad = routing.routing_problems(duo, bare(r))
    assert any("presets.duoglm" in p and "стиль допустим только у проверяющего сценария pair" in p for p in bad)
    r2 = mutated(lambda r: (r["targets"]["neonduo"].update(style="persona"),
                            r["presets"]["duoglm"]["roles"].update(reviewer="neonduo")))
    assert problems(r2) == []


@pytest.mark.parametrize("name", ["pairastra", "duoastraneon"])
def test_executor_on_codex_is_refused_in_a_preset(name):
    bad = problems(mutated(lambda r: r["presets"][name]["roles"].update(executor="astra")))
    assert any(f"presets.{name}.roles.executor" in p and "codex" in p and "не поддерживается" in p for p in bad)


@pytest.mark.parametrize("name", ["Bad", "a b", "pair.astra", "ПАИР", "", "A1"])
def test_preset_name_must_match_the_pattern(name):
    bad = problems(mutated(lambda r: r["presets"].update({name: {"roles": {"executor": "glm", "reviewer": "glm"}}})))
    assert len(bad) == 1 and "имя пресета" in bad[0] and "[a-z0-9_-]" in bad[0]


@pytest.mark.parametrize("garbage", [None, [], "x", 5, True])
def test_presets_must_be_an_object_and_never_raise(garbage):
    r = oroute()
    r["presets"] = garbage
    bad = problems(r)
    assert any("routing.presets должен быть объектом" in p for p in bad)
    assert routing.preset_names(bare(r)) == []
    assert "routing.presets" in routing.preset_lookup(bare(r), "pairastra")[1] or routing.preset_lookup(
        bare(r), "pairastra")[0] is None


@pytest.mark.parametrize("block", [None, [], "x", {}, {"roles": []}, {"roles": {}}, {"roles": {"executor": "glm"}}])
def test_malformed_preset_blocks_give_diagnostics_not_exceptions(block):
    bad = problems(mutated(lambda r: r["presets"].update(broken=block)))
    assert bad and all("presets.broken" in p or "preset" in p for p in bad)
    broken = bare(mutated(lambda r: r["presets"].update(broken=block)))
    kind, msgs = routing.decide(duo, broken, "pair", preset="pairglm")                # раздел проверяется целиком
    assert kind == "error" and any("presets.broken" in m for m in msgs)


def test_preset_block_with_a_foreign_role_or_a_second_key_is_refused():
    bad = problems(mutated(lambda r: r["presets"]["pairglm"]["roles"].update(boss="glm")))
    assert any("presets.pairglm" in p for p in bad)
    bad2 = problems(mutated(lambda r: r["presets"]["pairglm"].update(mode="duo")))
    assert any("presets.pairglm" in p for p in bad2)


# ---------------------------------------------------------------------------
# B. Слои конфига: пресеты — только машинный слой
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("project_presets", [{"x": {"roles": {"executor": "glm", "reviewer": "glm"}}}, {}, None, [], "x"])
def test_presets_in_the_project_layer_are_refused_with_the_machine_layer_text(tmp_path, project_presets):
    tool = _write_layer(tmp_path / "tool.json", bare(oroute()))
    repo = _repo(tmp_path)
    _write_layer(repo / ".duo" / "config.json", {"routing": {"presets": project_presets}})
    cfg = duo.load_config(tool, repo=repo)
    assert cfg["_routing_presets_project"]
    assert cfg["routing"]["presets"] == OWNER_ROUTING["presets"]                  # проектные пресеты не применены
    kind, msgs = routing.decide(duo, cfg, "pair")
    assert kind == "error" and "пресеты — машинный слой" in msgs[0]
    kind2, msgs2 = routing.decide(duo, cfg, "pair", preset="pairastra")
    assert kind2 == "error" and "пресеты — машинный слой" in msgs2[0]


def test_project_presets_with_empty_machine_routing_still_explain_the_layer(tmp_path):
    tool = _write_layer(tmp_path / "tool.json", {})
    repo = _repo(tmp_path)
    _write_layer(repo / ".duo" / "config.json", {"routing": {"presets": {"pairastra": {}}}})
    cfg = duo.load_config(tool, repo=repo)
    assert routing.preset_lookup(cfg, "pairastra")[0] is None
    assert "пресеты — машинный слой" in routing.preset_lookup(cfg, "pairastra")[1]


def test_pipeline_refuses_project_presets_with_and_without_the_flag(tmp_path):
    repo, td, cfg = new_task(tmp_path)
    cfg["_routing_presets_project"] = {"names": ["x"]}
    with pytest.raises(SystemExit, match="машинный слой"):
        duo.Pipeline(cfg, "demo", preset="pairastra")
    assert "машинный слой" in duo.Pipeline(cfg, "demo", mode="pair").run_plan_problem
    cfg2 = ocfg(tmp_path / "e", routing_cfg={})                                    # машинный routing пуст
    cfg2["_routing_presets_project"] = {"names": ["x"]}
    td2 = _mk_task(Path(cfg2["repo"]))
    assert "машинный слой" in duo.Pipeline(cfg2, "demo", mode="pair").run_plan_problem
    del td, td2


def test_machine_layers_merge_presets_by_name_wholesale(tmp_path, monkeypatch):
    tool_routing = oroute()
    tool_routing["presets"]["duoastraneon"]["personas"] = {"socrates2": "astra"}
    tool = _write_layer(tmp_path / "tool.json", {"routing": tool_routing})
    user_cfg = Path(duo._user_config_path())
    _write_layer(user_cfg, {"routing": {"presets": {
        "duoastraneon": {"roles": {"executor": "glm", "reviewer": "glm", "chairman": "glm"}},
        "extra": {"roles": {"executor": "glm", "reviewer": "astra"}}}}})
    cfg = duo.load_config(tool, repo=None)
    merged = cfg["routing"]["presets"]
    assert "personas" not in merged["duoastraneon"]                                # блок заменён целиком, а не слит по ключам
    assert merged["extra"]["roles"]["reviewer"] == "astra" and merged["pairglm"] == OWNER_ROUTING["presets"]["pairglm"]
    assert not cfg.get("_routing_presets_project")


# ---------------------------------------------------------------------------
# C. decide / build_plan с пресетом
# ---------------------------------------------------------------------------


def test_decide_with_a_preset_is_on_or_a_precise_error():
    cfg = bare(oroute())
    assert routing.decide(duo, cfg, "pair", preset="pairastra") == ("on", [])
    assert routing.decide(duo, cfg, "duo", preset="duoastraneon") == ("on", [])
    kind, msgs = routing.decide(duo, cfg, "duo", preset="pairastra")
    assert kind == "error" and "pair" in msgs[0]
    kind, msgs = routing.decide(duo, cfg, "pair", preset="nope")
    assert kind == "error" and "доступны: " + ", ".join(sorted(PRESET_FORMS)) in msgs[0]
    assert routing.decide(duo, cfg, "solo", preset="pairastra")[0] == "error"
    assert routing.decide(duo, bare({}), "pair", preset="pairastra")[0] == "error"
    off = oroute()
    off["enabled"] = False
    kind, msgs = routing.decide(duo, bare(off), "pair", preset="pairastra")
    assert kind == "error" and "routing.enabled=false" in msgs[0]


def test_presets_without_the_flag_do_not_change_the_classic_route():
    cfg = bare(oroute())                                                    # слотов pair/duo нет — классика
    assert routing.decide(duo, cfg, "pair")[0] == "note" or routing.decide(duo, cfg, "pair")[0] == "off"
    with_slot = oroute()
    with_slot["pair"] = {"roles": {"executor": "glm", "reviewer": "neon"}}
    assert routing.decide(duo, bare(with_slot), "pair") == ("on", [])
    assert routing.decide(duo, bare(with_slot), "pair", preset="pairglm") == ("on", [])


def test_preset_is_an_addon_slots_stay_for_series_without_the_flag(tmp_path, cworld):
    r = oroute()
    r["pair"] = {"roles": {"executor": "glm", "reviewer": "neon"}}
    repo, td, cfg = new_task(tmp_path, r)
    classic = duo.Pipeline(cfg, "demo", mode="pair")
    assert classic.preset is None and classic.routing["scenario"] == "pair" and "preset" not in classic.routing
    assert classic.routing["assignments"]["reviewer:feynman2"]["driver"] == "agy"
    viaflag = duo.Pipeline(cfg, "demo", preset="pairastra")
    assert viaflag.routing["preset"] == "pairastra"
    assert viaflag.routing["assignments"]["reviewer:feynman2"]["driver"] == "codex"


def test_pairglm_and_duoglm_put_everyone_on_the_glm_target(tmp_path, cworld):
    _r, _td, cfg = new_task(tmp_path)
    for name, nroles in (("pairglm", 4), ("duoglm", 6)):
        plan = plan_for(cfg, name)
        assert plan["preset"] == name and plan["scenario"] == PRESET_FORMS[name]
        a = plan["assignments"]
        assert len(a) == nroles
        for key, row in a.items():
            assert (row["driver"], row["model"], row["style"]) == ("claude", "sonnet", "persona"), key
            assert row["resolved"]["model"] == "glm-5.3", key
        assert routing.validate_saved_plan(duo, plan, {"mode": PRESET_FORMS[name]}) == []
    assert set(plan_for(cfg, "pairglm")["assignments"]) == {"executor", "chairman", "reviewer:feynman2", "reviewer:torvalds2"}


def test_pairastra_glm_executor_astra_reviewer_with_codex_access(tmp_path, cworld):
    _r, _td, cfg = new_task(tmp_path)
    plan = plan_for(cfg, "pairastra")
    a = plan["assignments"]
    assert a["executor"]["driver"] == "claude" and a["executor"]["resolved"]["model"] == "glm-5.3"
    for key in ("reviewer:feynman2", "reviewer:torvalds2"):
        assert (a[key]["driver"], a[key]["style"], a[key]["effort"]) == ("codex", "expert", "low")
        assert a[key]["resolved"]["model"] == "gpt-6.3-astra"
    assert a["chairman"]["driver"] == "codex" and a["chairman"]["style"] == "persona"      # в pair председатель = цель проверяющего
    assert plan["access"] == {"codex_reviewer": "shell"}


def test_pairneon_reviewer_is_agy_in_pair2_style(tmp_path, cworld):
    _r, _td, cfg = new_task(tmp_path)
    plan = plan_for(cfg, "pairneon")
    for key in ("reviewer:feynman2", "reviewer:torvalds2"):
        row = plan["assignments"][key]
        assert (row["driver"], row["style"], row["resolved"]["model"]) == ("agy", "pair2", "gemini-4-neon-high")
    assert plan["assignments"]["executor"]["driver"] == "claude"
    assert "codex_reviewer" not in plan["access"]


def test_pairneonastra_agy_executor_is_forced_to_persona_and_codex_reviewer_is_expert(tmp_path, cworld):
    _r, _td, cfg = new_task(tmp_path)
    plan = plan_for(cfg, "pairneonastra")
    ex = plan["assignments"]["executor"]
    assert (ex["driver"], ex["style"], ex["resolved"]["model"]) == ("agy", "persona", "gemini-4-neon-high")
    for key in ("reviewer:feynman2", "reviewer:torvalds2"):
        assert plan["assignments"][key]["driver"] == "codex" and plan["assignments"][key]["style"] == "expert"
    assert routing.validate_saved_plan(duo, plan, {"mode": "pair"}) == []


def test_agy_executor_target_with_a_non_persona_style_is_forced_to_persona(tmp_path, cworld):
    r = mutated(lambda r: r["presets"].update(pairneonexec={"roles": {"executor": "neon", "reviewer": "astra"}}))   # neon: style pair2
    _r, _td, cfg = new_task(tmp_path, r)
    assert routing.routing_problems(duo, cfg) == []
    plan = plan_for(cfg, "pairneonexec")
    ex = plan["assignments"]["executor"]
    assert (ex["driver"], ex["style"], ex["resolved"]["model"]) == ("agy", "persona", "gemini-4-neon-high")
    assert plan["assignments"]["reviewer:feynman2"]["style"] == "expert"
    assert routing.validate_saved_plan(duo, plan, {"mode": "pair"}) == []


def test_duoastraneon_four_persona_assignments_and_glm_chairman(tmp_path, cworld):
    _r, _td, cfg = new_task(tmp_path)
    plan = plan_for(cfg, "duoastraneon")
    a = plan["assignments"]
    assert {k: (v["driver"], v["style"]) for k, v in a.items()} == {
        "executor": ("claude", "persona"), "chairman": ("claude", "persona"),
        "reviewer:feynman2": ("codex", "persona"), "reviewer:socrates2": ("agy", "persona"),
        "reviewer:torvalds2": ("codex", "persona"), "reviewer:meadows2": ("agy", "persona")}
    assert a["chairman"]["resolved"]["model"] == "glm-5.3" and a["executor"]["resolved"]["model"] == "glm-5.3"
    assert a["reviewer:socrates2"]["resolved"]["model"] == "gemini-4-neon-high"
    assert a["reviewer:feynman2"]["resolved"]["model"] == "gpt-6.3-astra"
    assert plan["access"]["codex_reviewer"] == "shell" and "agy_reviewer" in plan["access"]
    assert routing.validate_saved_plan(duo, plan, {"mode": "duo"}) == []


def test_astra_executor_is_not_offered_anywhere(tmp_path, cworld):
    assert "codex" in routing.REVIEWER_ONLY_DRIVERS
    r = oroute()
    r["presets"]["astraexec"] = {"roles": {"executor": "astra", "reviewer": "glm"}}
    _r, _td, cfg = new_task(tmp_path, r)
    assert any("presets.astraexec.roles.executor" in p for p in routing.routing_problems(duo, cfg))
    with pytest.raises(SystemExit, match="presets.astraexec.roles.executor"):           # родитель `run` отказывает в терминале
        duo._run_preset_preflight(cfg, _ns(preset="astraexec"), {})
    p = duo.Pipeline(cfg, "demo", preset="astraexec")
    assert "presets.astraexec.roles.executor" in p.run_plan_problem
    with pytest.raises(SystemExit, match="ОТКАЗ"):
        p.run()
    assert cworld.calls == []


def test_executor_flag_on_top_of_a_preset_overrides_the_executor_only(tmp_path, cworld):
    _r, td, cfg = new_task(tmp_path)
    duo.Pipeline(cfg, "demo", preset="pairastra", executor_model="opus").run()
    st = state_of(td)
    assert st["preset"] == "pairastra" and st["executor_model"] == "opus" and st["executor_model_source"] == "flag"
    ex = st["run_plan"]["assignments"]["executor"]
    assert ex["model"] == "opus" and ex["resolved"]["model"] == "glm-5.4"
    assert st["run_plan"]["assignments"]["reviewer:feynman2"]["driver"] == "codex"
    assert st["run_plan"]["preset"] == "pairastra"


# ---------------------------------------------------------------------------
# D. CLI: --preset вместо --mode, конфликты, отказы
# ---------------------------------------------------------------------------


def test_preset_substitutes_the_mode(tmp_path, cworld):
    _r, _td, cfg = new_task(tmp_path)
    p = duo.Pipeline(cfg, "demo", preset="pairastra")
    assert p.mode == "pair" and p.preset == "pairastra" and p.routing["preset"] == "pairastra"
    q = duo.Pipeline(cfg, "demo", preset="duoastraneon")
    assert q.mode == "duo" and q.routing["scenario"] == "duo"
    assert duo.Pipeline(cfg, "demo", mode="pair", preset="pairastra").mode == "pair"          # совпадающая форма — можно


def test_mode_preset_conflict_is_refused_with_both_forms_named(tmp_path):
    _r, _td, cfg = new_task(tmp_path)
    with pytest.raises(SystemExit) as ei:
        duo.Pipeline(cfg, "demo", mode="duo", preset="pairastra")
    msg = str(ei.value)
    assert "ОТКАЗ" in msg and "pairastra" in msg and "pair" in msg and "duo" in msg


@pytest.mark.parametrize("kw", [{"mode": "solo"}, {"solo": True}])
def test_preset_with_solo_is_refused(tmp_path, kw):
    _r, _td, cfg = new_task(tmp_path)
    with pytest.raises(SystemExit, match="solo"):
        duo.Pipeline(cfg, "demo", preset="pairastra", **kw)


@pytest.mark.parametrize("name", ["nope", ""])
def test_unknown_or_empty_preset_name_is_refused_with_the_list(tmp_path, name):
    _r, _td, cfg = new_task(tmp_path)
    with pytest.raises(SystemExit) as ei:
        duo.Pipeline(cfg, "demo", preset=name)
    assert "ОТКАЗ" in str(ei.value) and "доступны: " + ", ".join(sorted(PRESET_FORMS)) in str(ei.value)


def test_preset_with_routing_off_or_disabled_is_refused(tmp_path):
    _r, _td, cfg = new_task(tmp_path, {})
    with pytest.raises(SystemExit, match="ОТКАЗ"):
        duo.Pipeline(cfg, "demo", preset="pairastra")
    off = oroute()
    off["enabled"] = False
    _r2, _td2, cfg2 = new_task(tmp_path / "off", off)
    with pytest.raises(SystemExit, match="routing.enabled=false"):
        duo.Pipeline(cfg2, "demo", preset="pairastra")


def test_broken_section_refuses_a_preset_series_but_not_silently(tmp_path, cworld):
    r = mutated(lambda r: r["presets"]["pairglm"]["roles"].update(reviewer="nowhere"))
    _r, _td, cfg = new_task(tmp_path, r)
    with pytest.raises(SystemExit, match="nowhere"):                               # весь раздел проверяется целиком
        duo._run_preset_preflight(cfg, _ns(preset="pairastra"), {})
    p = duo.Pipeline(cfg, "demo", preset="pairastra")
    assert "nowhere" in p.run_plan_problem
    with pytest.raises(SystemExit, match="ОТКАЗ"):
        p.run()


def test_init_preset_pins_mode_and_preset_and_refuses_conflicts(tmp_path):
    repo = _repo(tmp_path)
    cfg = ocfg(tmp_path, repo)
    td = repo / "pipeline" / "demo"
    duo.cmd_init(cfg, _ns(preset="pairastra"))
    st = state_of(td)
    assert st["mode"] == "pair" and st["preset"] == "pairastra" and "run_plan" not in st
    for name, kw in (("c2", {"mode": "duo", "preset": "pairastra"}), ("c3", {"preset": "nope"}), ("c4", {"preset": ""})):
        with pytest.raises(SystemExit, match="ОТКАЗ"):
            duo.cmd_init(cfg, _ns(task=name, **kw))
        assert not (repo / "pipeline" / name / "state.json").exists()
    duo.cmd_init(cfg, _ns(task="c5", preset="duoastraneon"))
    assert state_of(repo / "pipeline" / "c5")["mode"] == "duo"


def test_init_preset_then_conflicting_flags_are_refused_at_run(tmp_path, cworld):
    repo = _repo(tmp_path)
    cfg = ocfg(tmp_path, repo)
    duo.cmd_init(cfg, _ns(preset="pairastra"))
    for kw in ({"mode": "solo"}, {"mode": "duo"}):
        problem = duo.Pipeline(cfg, "demo", **kw).run_plan_problem
        assert "pairastra" in problem
    with pytest.raises(SystemExit, match="solo"):
        duo.Pipeline(cfg, "demo", preset="pairastra", mode="solo")
    p = duo.Pipeline(cfg, "demo")                                                   # без флагов — закреплённый
    assert p.preset == "pairastra" and p.mode == "pair"


def test_flag_at_the_first_run_overrides_the_init_pin(tmp_path, cworld):
    repo = _repo(tmp_path)
    cfg = ocfg(tmp_path, repo)
    duo.cmd_init(cfg, _ns(preset="pairastra"))
    (repo / "pipeline" / "demo" / "task.md").write_text("# задача demo", encoding="utf-8")
    duo.Pipeline(cfg, "demo", preset="pairglm").run()
    st = state_of(repo / "pipeline" / "demo")
    assert st["preset"] == "pairglm" and st["run_plan"]["preset"] == "pairglm"


def test_parent_preflight_checks_the_flag_before_detaching(tmp_path):
    repo, td, cfg = new_task(tmp_path)
    pins: dict = {}
    duo._run_preset_preflight(cfg, _ns(preset="pairastra"), pins)                   # свежая серия, имя есть — молча
    duo._run_preset_preflight(cfg, _ns(preset=None), pins)
    with pytest.raises(SystemExit, match="ОТКАЗ"):
        duo._run_preset_preflight(cfg, _ns(preset="nope"), pins)
    with pytest.raises(SystemExit, match="solo"):
        duo._run_preset_preflight(cfg, _ns(preset="pairastra"), {"mode": "solo"})
    with pytest.raises(SystemExit, match="конфликт"):
        duo._run_preset_preflight(cfg, _ns(preset="pairastra"), {"mode": "duo"})
    st = state_of(td)
    st.update(executor_model="opus", executor_model_source="config")               # классика уже работала — без плана
    duo.save_json(td / "state.json", st)
    with pytest.raises(SystemExit, match="НОВОЙ серии"):
        duo._run_preset_preflight(cfg, _ns(preset="pairastra"), pins)
    duo._run_preset_preflight(cfg, _ns(preset=None), pins)


def test_detached_child_gets_the_preset_flag_and_conflicts_never_reach_it(tmp_path, monkeypatch):
    """Родитель `run` не ставит ребёнка с конфликтом; детач ре-экзекает ВСЮ командную строку, поэтому `--preset` доходит до него."""
    repo, td, cfg = new_task(tmp_path)
    cfg_path = _write_layer(tmp_path / "cfg.json", {"repo": str(repo), "routing": oroute()})
    captured: list = []
    monkeypatch.setattr(duo, "run_detached", lambda c, task, argv=None: captured.append((task, duo._detached_argv(c, argv))))
    base = ["duo_pipeline.py", "--config", str(cfg_path), "run", "--task", "demo"]
    monkeypatch.setattr(sys, "argv", [*base, "--preset", "pairastra"])
    duo.main()
    task, argv = captured[0]
    assert task == "demo" and argv[argv.index("--preset") + 1] == "pairastra" and argv[argv.index("--repo") + 1] == str(repo)
    captured.clear()
    for extra, needle in ((["--mode", "duo", "--preset", "pairastra"], "конфликт"), (["--preset", "nope"], "доступны"),
                          (["--solo", "--preset", "pairastra"], "solo")):
        monkeypatch.setattr(sys, "argv", [*base, *extra])
        with pytest.raises(SystemExit, match=needle):
            duo.main()
    assert captured == []


def test_help_marks_deprecated_and_legacy_modes_and_documents_the_preset_flag(monkeypatch, capsys):
    for cmd in ("run", "init"):
        monkeypatch.setattr(sys, "argv", ["duo_pipeline.py", cmd, "--help"])
        with pytest.raises(SystemExit):
            duo.main()
        out = " ".join(capsys.readouterr().out.split())
        assert "--preset" in out and "gemini (deprecated" in out and "pair2 (deprecated" in out and "expert (legacy" in out


# ---------------------------------------------------------------------------
# E. Состояние серии, status, resume, rebuild
# ---------------------------------------------------------------------------


def test_first_run_pins_the_preset_and_status_prints_it(tmp_path, cworld, capsys):
    repo, td, cfg, p = first_run(tmp_path)
    st = state_of(td)
    assert st["phase"] == "impl_pending" and st["mode"] == "pair" and st["preset"] == "pairastra"
    plan = st["run_plan"]
    assert plan["preset"] == "pairastra" and plan["scenario"] == "pair"
    assert routing.validate_saved_plan(duo, plan, st) == []
    assert [(c["driver"], c["role"]) for c in cworld.calls] == [("claude", "executor"), ("codex", "reviewer")]
    assert cworld.calls[0]["model"] == "sonnet" and cworld.calls[1]["model"] == "gpt-6.3-astra"
    log = (td / "orchestrator.log").read_text(encoding="utf-8")
    assert "МАРШРУТ: пресет pairastra (форма pair)" in log and "план прогона сохранён (сценарий pair, пресет pairastra)" in log
    capsys.readouterr()
    duo.cmd_status(cfg, argparse.Namespace(task="demo", all=False, json=False))
    assert "пресет: pairastra" in capsys.readouterr().out
    duo.cmd_status(cfg, argparse.Namespace(task="demo", all=False, json=True))
    assert json.loads(capsys.readouterr().out)["preset"] == "pairastra"


def test_series_without_a_preset_has_no_preset_anywhere(tmp_path, world, capsys):
    repo, td, cfg, p = run_to_impl_pending(tmp_path, world)
    st = state_of(td)
    assert "preset" not in st and "preset" not in st["run_plan"]
    assert routing.validate_saved_plan(duo, st["run_plan"], st) == []
    capsys.readouterr()
    duo.cmd_status(cfg, argparse.Namespace(task="demo", all=False, json=False))
    assert "пресет" not in capsys.readouterr().out
    duo.cmd_status(cfg, argparse.Namespace(task="demo", all=False, json=True))
    assert json.loads(capsys.readouterr().out)["preset"] is None
    with pytest.raises(SystemExit, match="БЕЗ пресета"):
        duo.Pipeline(cfg, "demo", preset="pairastra")                               # закреплённая серия без пресета
    q = duo.Pipeline(cfg, "demo")
    q.run(force_continue=True)
    assert state_of(td)["phase"] == "done" and "preset" not in state_of(td)


def test_classic_series_that_already_worked_refuses_a_preset(tmp_path, cworld):
    repo, td, cfg = new_task(tmp_path)
    st = state_of(td)
    st.update(mode="pair", executor_model="opus", executor_model_source="config")
    duo.save_json(td / "state.json", st)
    with pytest.raises(SystemExit, match="НОВОЙ серии"):
        duo.Pipeline(cfg, "demo", preset="pairastra")


def test_resume_with_a_foreign_preset_is_refused_own_or_none_is_fine(tmp_path, cworld):
    repo, td, cfg, p = first_run(tmp_path)
    before = (td / "state.json").read_text(encoding="utf-8")
    with pytest.raises(SystemExit, match="pairglm"):
        duo.Pipeline(cfg, "demo", preset="pairglm")
    with pytest.raises(SystemExit, match="pairastra"):
        duo.Pipeline(cfg, "demo", preset="duoastraneon")
    assert (td / "state.json").read_text(encoding="utf-8") == before
    assert "pairastra" in duo.Pipeline(cfg, "demo", mode="duo").run_plan_problem
    own = duo.Pipeline(cfg, "demo", preset="pairastra")
    assert own.preset == "pairastra" and own.run_plan_problem == ""
    bare = duo.Pipeline(cfg, "demo")
    assert bare.preset == "pairastra" and bare.mode == "pair" and bare.run_plan_problem == ""
    cworld.calls.clear()
    own.run(force_continue=True)
    assert state_of(td)["phase"] == "done" and {c["driver"] for c in cworld.calls} == {"claude", "codex"}


@pytest.mark.parametrize("flag", ["pairastra", None])
def test_plain_resume_continues_a_preset_series_with_its_own_flag_or_none(tmp_path, cworld, flag):
    """`run --resume` без `--rebuild-routing`: собственный `--preset` и отсутствие флага продолжают серию по закреплённому плану."""
    repo, td, cfg, p = first_run(tmp_path)
    before = state_of(td)["run_plan"]
    cworld.calls.clear()
    duo.Pipeline(cfg, "demo", preset=flag).run(force_continue=True, resume=True)
    st = state_of(td)
    assert st["phase"] == "done" and st["preset"] == "pairastra" and st["run_plan"] == before
    assert {(c["driver"], c["role"]) for c in cworld.calls} >= {("claude", "executor"), ("codex", "reviewer")}
    assert {c["model"] for c in cworld.calls if c["driver"] == "codex"} == {"gpt-6.3-astra"}


def test_running_series_does_not_read_the_live_preset_block(tmp_path, cworld):
    repo, td, cfg, p = first_run(tmp_path)
    cfg["routing"]["presets"]["pairastra"]["roles"]["reviewer"] = "neon"            # правка конфига после старта
    cworld.calls.clear()
    q = duo.Pipeline(cfg, "demo")
    assert q.run_plan_problem == "" and q.routing["assignments"]["reviewer:feynman2"]["driver"] == "codex"
    q.run(force_continue=True)
    assert state_of(td)["phase"] == "done" and {c["driver"] for c in cworld.calls} == {"claude", "codex"}


@pytest.mark.parametrize("gone", ["delete_name", "delete_section", "garbage"])
def test_resume_and_status_survive_a_vanished_preset_but_rebuild_refuses(tmp_path, cworld, capsys, gone):
    repo, td, cfg, p = first_run(tmp_path)
    if gone == "delete_name":
        del cfg["routing"]["presets"]["pairastra"]
    elif gone == "delete_section":
        del cfg["routing"]["presets"]
    else:
        cfg["routing"]["presets"] = 5
    before = (td / "state.json").read_text(encoding="utf-8")
    q = duo.Pipeline(cfg, "demo")
    assert q.run_plan_problem == "" and q.preset == "pairastra"
    capsys.readouterr()
    duo.cmd_status(cfg, argparse.Namespace(task="demo", all=False, json=True))
    assert json.loads(capsys.readouterr().out)["preset"] == "pairastra"
    with pytest.raises(SystemExit, match="пресет 'pairastra'"):
        q.run(force_continue=True, resume=True, rebuild_routing=True)
    assert (td / "state.json").read_text(encoding="utf-8") == before                 # без тихого отката
    cworld.calls.clear()
    duo.Pipeline(cfg, "demo").run(force_continue=True)
    assert state_of(td)["phase"] == "done"


def test_rebuild_routing_follows_the_current_block_of_the_pinned_preset(tmp_path, cworld):
    repo, td, cfg, p = first_run(tmp_path)
    old = state_of(td)["run_plan"]
    cfg["routing"]["presets"]["pairastra"]["roles"]["reviewer"] = "neonduo"          # астру заменили на Neon
    q = duo.Pipeline(cfg, "demo")
    q.run(force_continue=True, resume=True, rebuild_routing=True)
    st = state_of(td)
    new = st["run_plan"]
    assert new["assignments"]["executor"] == old["assignments"]["executor"]
    assert new["assignments"]["reviewer:feynman2"]["driver"] == "agy" and new["preset"] == "pairastra"
    assert st["preset"] == "pairastra" and "rebuilt_at" in new and "codex_reviewer" not in new["access"]
    assert st["phase"] == "done"
    assert "план прогона пересобран" in (td / "orchestrator.log").read_text(encoding="utf-8")


@pytest.mark.parametrize("mutate,needle", [
    (lambda c: c["routing"]["presets"].pop("pairastra"), "пресет 'pairastra'"),
    (lambda c: c["routing"].update(enabled=False), "routing.enabled=false"),
    (lambda c: c["routing"]["presets"]["pairastra"]["roles"].update(reviewer="nowhere"), "nowhere"),
    (lambda c: c["routing"]["presets"]["pairastra"].update(roles={"executor": "glm", "reviewer": "glm", "chairman": "glm"}),
     "форм"),
    (lambda c: c.update(routing={}), "секция routing удалена"),
])
def test_rebuild_routing_for_a_preset_series_refuses_clearly_and_keeps_state(tmp_path, cworld, mutate, needle):
    repo, td, cfg, p = first_run(tmp_path)
    mutate(cfg)
    before = (td / "state.json").read_text(encoding="utf-8")
    with pytest.raises(SystemExit, match=needle):
        duo.Pipeline(cfg, "demo").run(force_continue=True, resume=True, rebuild_routing=True)
    assert (td / "state.json").read_text(encoding="utf-8") == before


@pytest.mark.parametrize("corrupt", ["state_other", "state_missing", "plan_missing"])
def test_pin_mismatch_between_state_and_plan_is_refused(tmp_path, cworld, corrupt):
    repo, td, cfg, p = first_run(tmp_path)
    st = state_of(td)
    if corrupt == "state_other":
        st["preset"] = "pairglm"
    elif corrupt == "state_missing":
        st.pop("preset")
    else:
        st["run_plan"].pop("preset")
    duo.save_json(td / "state.json", st)
    with pytest.raises(SystemExit, match="ОТКАЗ"):
        duo.Pipeline(cfg, "demo").run(force_continue=True, resume=True, rebuild_routing=True)


# ---------------------------------------------------------------------------
# F. Сквозные прогоны: промпты участников
# ---------------------------------------------------------------------------


def test_agy_executor_and_codex_reviewer_get_neutral_prompts(tmp_path, cworld):
    repo, td, cfg, p = first_run(tmp_path, "pairneonastra")
    st = state_of(td)
    assert st["phase"] == "impl_pending" and st["preset"] == "pairneonastra"
    by_role = {(c["driver"], c["role"]): c for c in cworld.calls}
    assert set(by_role) == {("agy", "executor"), ("codex", "reviewer")}
    for rec in by_role.values():
        for word in CLAUDE_WORDS:
            assert word not in rec["prompt"], (rec["driver"], word)
    assert by_role[("agy", "executor")]["model"] == "gemini-4-neon-high"
    assert by_role[("codex", "reviewer")]["model"] == "gpt-6.3-astra"


def test_duoglm_series_runs_end_to_end_on_the_glm_target(tmp_path, cworld):
    repo, td, cfg, p = first_run(tmp_path, "duoglm")
    st = state_of(td)
    assert st["phase"] == "impl_pending" and st["mode"] == "duo" and st["preset"] == "duoglm"
    assert {c["driver"] for c in cworld.calls} == {"claude"} and {c["model"] for c in cworld.calls} == {"sonnet"}
    assert st["run_plan"]["assignments"]["chairman"]["resolved"]["model"] == "glm-5.3"


def test_duoastraneon_series_routes_each_persona_to_its_model(tmp_path, cworld):
    repo, td, cfg, p = first_run(tmp_path, "duoastraneon")
    st = state_of(td)
    assert st["phase"] == "impl_pending" and st["mode"] == "duo" and st["preset"] == "duoastraneon"
    seen = {(c["persona"], c["driver"], c["model"]) for c in cworld.calls if c["role"] == "reviewer"}
    assert ("feynman2", "codex", "gpt-6.3-astra") in seen and ("socrates2", "agy", "gemini-4-neon-high") in seen
    assert {c["driver"] for c in cworld.calls if c["role"] in ("executor", "chairman")} == {"claude"}


# ---------------------------------------------------------------------------
# G. Deprecated: gemini / pair2 — предупреждение в журнале, не отказ
# ---------------------------------------------------------------------------


def _agy_series(tmp_path: Path, monkeypatch, mode: str):
    fake = FakeAgy(tmp_path, monkeypatch)
    (tmp_path / "agy-models.txt").write_text(AGY_MODELS_TEXT, encoding="utf-8")
    fake.script.write_text(SMART_AGY.replace("__PY__", sys.executable), encoding="utf-8")
    report = tmp_path / "report.md"
    report.write_text(CHAIR_REPORT.replace("VERDICT: REVISE", "VERDICT: ACCEPT"), encoding="utf-8")
    monkeypatch.setenv("FAKE_AGY_REPORT", str(report))
    repo = _repo(tmp_path)
    td = _mk_task(repo)
    cfg = rcfg(tmp_path, repo, {})
    cfg["expert"] = fake.cfg()["expert"]
    return repo, td, cfg, duo.Pipeline(cfg, "demo", mode=mode)


@pytest.mark.parametrize("mode", ["pair2", "gemini"])
def test_deprecated_modes_log_one_warning_for_a_new_series_and_still_run(tmp_path, monkeypatch, mode):
    repo, td, cfg, p = _agy_series(tmp_path, monkeypatch, mode)
    p.run()
    assert state_of(td)["phase"] == "impl_pending" and state_of(td)["mode"] == mode            # не отказ — серия поехала
    log = (td / "orchestrator.log").read_text(encoding="utf-8")
    assert log.count(f"ВНИМАНИЕ: режим {mode} deprecated, рекомендуем pair/duo с routing") == 1
    assert "docs/CHEATSHEET-CONTROL.md" in log
    duo.Pipeline(cfg, "demo").run(force_continue=True)                                           # resume — без повтора
    assert (td / "orchestrator.log").read_text(encoding="utf-8").count("deprecated") == 1


def test_expert_and_classic_modes_get_no_deprecation_warning(tmp_path, monkeypatch):
    repo, td, cfg, p = _agy_series(tmp_path, monkeypatch, "expert")
    p.run()
    assert state_of(td)["phase"] == "impl_pending"
    assert "deprecated" not in (td / "orchestrator.log").read_text(encoding="utf-8")


def test_deprecation_warning_is_not_repeated_on_a_restart_before_the_executor_pin(tmp_path, monkeypatch):
    repo, td, cfg, p = _agy_series(tmp_path, monkeypatch, "pair2")
    st = state_of(td)
    p._warn_deprecated_mode(st)
    p._warn_deprecated_mode(st)
    assert (td / "orchestrator.log").read_text(encoding="utf-8").count("deprecated") == 1
    assert duo.DEPRECATED_MODES == ("gemini", "pair2") and duo.LEGACY_MODES == ("expert",)
    assert set(duo.DEPRECATED_MODES + duo.LEGACY_MODES) <= set(duo.VALID_MODES)                   # код режимов не удалён


# ---------------------------------------------------------------------------
# H. Документация: JSON-пример конфига владельца валиден и совпадает с константой тестов
# ---------------------------------------------------------------------------


def _doc_json_blocks(path: Path) -> list[dict]:
    text = path.read_text(encoding="utf-8")
    out = []
    for m in re.finditer(r"```json\n(.*?)```", text, flags=re.S):
        try:
            data = json.loads(m.group(1))
        except ValueError:
            continue
        if isinstance(data, dict) and isinstance(data.get("routing"), dict) and "presets" in data["routing"]:
            out.append(data)
    return out


@pytest.mark.parametrize("doc", ["docs/CHEATSHEET-CONTROL.md", "docs/PROJECT-SETUP.md"])
def test_documented_machine_config_is_valid_and_matches_the_owner_config(doc):
    blocks = _doc_json_blocks(ROOT / doc)
    assert blocks, f"в {doc} нет полного JSON-примера с routing.presets"
    for data in blocks:
        assert problems(data["routing"]) == []
        assert data["routing"] == OWNER_ROUTING
        assert data.get("codex", {}).get("command") and data.get("expert", {}).get("agy", {}).get("command")


def test_documented_slot_example_in_the_cheatsheet_is_valid():
    """Пример слотов `routing.pair/duo` (jsonc, с комментариями) — тот, что копируют в конфиг: после снятия комментариев он валиден."""
    text = (ROOT / "docs/CHEATSHEET-CONTROL.md").read_text(encoding="utf-8")
    blocks = [m.group(1) for m in re.finditer(r"```jsonc\n(.*?)```", text, flags=re.S) if '"targets"' in m.group(1)]
    assert blocks, "в шпаргалке нет jsonc-примера слотов routing"
    for raw in blocks:
        data = json.loads(re.sub(r"(^|\s)//.*$", "", raw, flags=re.M))
        assert problems(data["routing"]) == []


def test_shipped_config_json_carries_no_presets_and_stays_classic():
    shipped = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    assert shipped.get("routing", {}) == {}
