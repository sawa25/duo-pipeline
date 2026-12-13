"""Режим gemini: исполнитель Gemini 4 Neon, проверяющий Gemini 4 Carbon — тот же транспорт agy, что у expert.

Что фиксируют тесты:
  * конфиг: секция `gemini` с умолчаниями, `agy`-настройки наследуются от `expert.agy` (машинный слой задаёт
    обёртку один раз) и перекрываются `gemini.agy`; опечатки в секции ловятся;
  * проводка: режим пинуется в state, транспорт — AgyClient той же секции, один проверяющий на обе фазы, бюджет
    и цены — свои (не expert), предполёт/закрепление модели идут по `agy models`, у Carbon нет xhigh — берётся
    ближайший уровень;
  * промпт Carbon (рекомендации Google по промптам Gemini 4): статичный префикс, XML-структура, якорь
    «опираясь на всё выше» после данных, итоговые ограничения (`## Closing` роли) — ПОСЛЕДНИМ блоком,
    положительные формулировки; формат отчёта, эрраты и политики приёмки — те же, что у expert;
  * роль personas/gemini.md полная, свой файл роли работает, ошибки называют режим;
  * серия «план → код» проходит через настоящий AgyClient на поддельном agy; аудит, дашборд, selftest, повтор
    после output_limit знают о режиме.
Без модели и сети: поддельный agy и скриптованный транспорт (паттерн test_duo_expert).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import pytest

import agy_transport as at
from tests.unit.test_duo_expert import (
    SMART_AGY,
    ExpertTransport,
    FakeAgy,
    _agy_transcript,
    ok_run,
)
from tests.unit.test_duo_pipev3 import CHAIR_REPORT, _cfg, _init_repo, _mk_task, duo
from tests.unit.test_duo_pipework2 import _set_state

MODELS = """\
gemini-4-neon-xhigh           Gemini 4 Neon (XHigh)
gemini-4-neon-high            Gemini 4 Neon (High)
gemini-4-neon-medium          Gemini 4 Neon (Medium)
gemini-4-neon-low             Gemini 4 Neon (Low)
gemini-4-carbon-high          Gemini 4 Carbon (High)
gemini-4-carbon-medium        Gemini 4 Carbon (Medium)
gemini-4-carbon-low           Gemini 4 Carbon (Low)
claude-opus-5-5-thinking      Claude Opus 5.5 (thinking)
"""


def _gcfg(tmp_path: Path, repo: Path, **gemini) -> dict:
    cfg = _cfg(tmp_path, repo)
    cfg["auto_proceed_to_impl"] = False
    if gemini:
        cfg["gemini"] = gemini
    return cfg


def _gemini_pipeline(tmp_path: Path, **gemini) -> duo.Pipeline:
    tmp_path.mkdir(parents=True, exist_ok=True)
    repo = _init_repo(tmp_path)
    _mk_task(repo)
    return duo.Pipeline(_gcfg(tmp_path, repo, **gemini), "demo", mode="gemini")


@pytest.fixture
def agy(tmp_path, monkeypatch):
    fake = FakeAgy(tmp_path, monkeypatch)
    (tmp_path / "agy-models.txt").write_text(MODELS, encoding="utf-8")
    return fake


# --- конфиг ------------------------------------------------------------------------------------------------------


def test_modes_registry_and_cli_pin_know_gemini(tmp_path: Path, monkeypatch):
    assert duo.AGY_MODES == ("expert", "gemini", "pair2") and "gemini" in duo.VALID_MODES
    assert duo.is_agy_mode("gemini") and duo.is_agy_mode("expert") and not duo.is_agy_mode("pair")
    import dashboard_data as dd
    assert dd.AGY_MODES == duo.AGY_MODES                                   # дашборд не держит свой список режимов
    repo = _init_repo(tmp_path)
    cfg_path = tmp_path / "cfg.json"
    cfg_path.write_text(json.dumps({"repo": str(repo)}), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["duo_pipeline.py", "--config", str(cfg_path), "init", "--task", "g1",
                                      "--mode", "gemini"])
    duo.main()
    assert duo.load_json(repo / "pipeline" / "g1" / "state.json")["mode"] == "gemini"      # init пинует режим
    monkeypatch.setattr(sys, "argv", ["duo_pipeline.py", "--config", str(cfg_path), "init", "--task", "g2",
                                      "--mode", "nope"])
    with pytest.raises(SystemExit):                                                          # неизвестный режим — отказ
        duo.main()


def test_gemini_cfg_defaults_and_agy_inheritance_from_expert():
    d = duo.expert_cfg({}, "gemini")
    assert d["executor"] == {"model": "Gemini 4 Neon", "effort": "high"}
    assert d["reviewer"]["model"] == "Gemini 4 Carbon" and d["reviewer"]["name"] == "carbon"
    assert d["budget_usd"] is None and d["agy"]["command"] == "agy" and d["agy"]["reviewer_access"] == "files"
    # настройки CLI — свойство машины: команда из expert.agy действует и для gemini, gemini.agy перекрывает точечно
    cfg = {"expert": {"agy": {"command": "wrapped-agy", "idle_min_sec": 99, "reviewer_access": "shell"},
                      "reviewer": {"model": "Claude Opus 5.5"}, "budget_usd": 5},
           "gemini": {"agy": {"idle_min_sec": 7}, "reviewer": {"effort": "medium"}}}
    g = duo.expert_cfg(cfg, "gemini")
    assert (g["agy"]["command"], g["agy"]["idle_min_sec"], g["agy"]["reviewer_access"]) == ("wrapped-agy", 7, "shell")
    assert g["reviewer"] == {**d["reviewer"], "effort": "medium"} and g["budget_usd"] is None   # expert не просачивается
    e = duo.expert_cfg(cfg)                                                                       # expert — как прежде
    assert e["agy"]["idle_min_sec"] == 99 and e["reviewer"]["model"] == "Claude Opus 5.5" and e["budget_usd"] == 5
    assert duo.expert_cfg({"gemini": "мусор", "expert": {"agy": "мусор"}}, "gemini") == d
    assert duo.expert_cfg({}, "pair") == duo.expert_cfg({}, "expert")                             # чужое имя → expert


@pytest.mark.parametrize("section, needle", [
    ("мусор", "gemini должен быть объектом"),
    ({"agy": {"command": ""}}, "gemini.agy.command"),
    ({"agy": {"reviewer_access": "all"}}, "gemini.agy.reviewer_access"),
    ({"reviewer": {"effort": "ultra"}}, "gemini.reviewer.effort"),
    ({"executor": {"model": ""}}, "gemini.executor.model"),
    ({"reviewer": {"name": "плохое имя"}}, "gemini.reviewer.name"),
    ({"prices": [{"match": "x", "in": "3", "out": 1}]}, "gemini.prices[0] (x).in"),
    ({"budget_usd": 0}, "gemini.budget_usd"),
])
def test_guard_config_rejects_bad_gemini_sections(section, needle):
    problems = duo.guard_config_problems({"gemini": section})
    assert any(needle in p for p in problems), problems
    assert not any(p.startswith("expert") for p in problems)                  # сообщения не путают секции


def test_guard_config_accepts_default_gemini_section_and_shipped_json_mirrors_it():
    assert not [p for p in duo.guard_config_problems({"gemini": duo.DEFAULTS["gemini"]}) if "gemini" in p]
    shipped = json.loads((Path(duo.__file__).parent / "config.json").read_text(encoding="utf-8"))["gemini"]
    shipped.pop("_comment", None)
    assert shipped == duo.DEFAULTS["gemini"]


def test_models_summary_and_price_rows_for_gemini():
    assert duo.models_summary({}, "gemini", "gemini-4-neon-high") == [
        "исполнитель: gemini-4-neon-high (agy, effort high)",
        "ревьюер carbon: Gemini 4 Carbon (agy, effort high)"]
    prices = duo.expert_cfg({}, "gemini")["prices"]
    assert at.price_for(prices, "gemini-4-carbon-high")["out"] == 20.0 and at.price_for(prices, "gemini-4-neon-low")["in"] == 3.0
    assert at.price_for(prices, "claude-opus-5-5-thinking")["in"] == 4.0      # общий справочник: смена модели не даёт $0
    assert at.price_for(prices, "gemini-4-hydrogen-high") is None             # прайс не подтверждён — не угадывается


# --- проводка Pipeline ---------------------------------------------------------------------------------------------


def test_gemini_mode_transport_members_pin_and_budget_are_its_own(tmp_path: Path):
    repo = _init_repo(tmp_path)
    td = _mk_task(repo)
    cfg = _gcfg(tmp_path, repo)
    cfg["expert"] = {"budget_usd": 5, "reviewer": {"name": "opus"}}            # настройки expert не должны влиять
    p = duo.Pipeline(cfg, "demo", mode="gemini")
    assert p.mode == "gemini" and isinstance(p.t, at.AgyClient) and p.t.mode == "gemini"
    assert p.t.exp["reviewer"]["model"] == "Gemini 4 Carbon"
    assert p._members("plan") == ["carbon"] and p._members("impl") == ["carbon"]
    assert p.budget_total({}) is None and p.budget_left({"spent_usd": 10**6}) == float("inf")
    assert duo.Pipeline(cfg, "demo", mode="expert").budget_total({}) == 5
    _set_state(td, mode="gemini")
    assert duo.Pipeline(cfg, "demo").mode == "gemini"                          # пин из state
    cfg["gemini"] = {"budget_usd": 3}
    q = duo.Pipeline(cfg, "demo", mode="gemini")
    with pytest.raises(duo.BudgetExhausted, match=r"\$3"):
        q.check_budget({"spent_usd": 4})


def test_gemini_preflight_and_pin_resolve_through_agy_models(tmp_path: Path, agy):
    repo = _init_repo(tmp_path)
    td = _mk_task(repo)
    cfg = _gcfg(tmp_path, repo, **{"agy": {"command": str(agy.script)}})
    p = duo.Pipeline(cfg, "demo", mode="gemini")
    lines = p.t.preflight()
    assert "gemini-4-neon-high" in lines[0] and "gemini-4-carbon-high" in lines[1]
    # у Carbon нет xhigh: уровень не угадывается молча — в предполёте названо, что взят ближайший
    cfg["gemini"]["reviewer"] = {"effort": "xhigh"}
    pre = duo.Pipeline(cfg, "demo", mode="gemini").t.preflight()
    assert "gemini-4-carbon-high" in pre[1] and "xhigh недоступен — ближайший high" in pre[1]
    cfg["gemini"]["reviewer"] = {"effort": "medium"}
    assert "gemini-4-carbon-medium" in duo.Pipeline(cfg, "demo", mode="gemini").t.preflight()[1]
    st = p.load_state()
    p._pin_executor_model(st)
    assert (st["executor_model"], st["executor_model_source"]) == ("gemini-4-neon-high", "config")
    assert duo.load_json(td / "state.json")["executor_model"] == "gemini-4-neon-high"
    cfg["gemini"]["reviewer"] = {"model": "Gemini 9 Nova"}
    with pytest.raises(duo.EnvironmentProblem, match=r"gemini\.reviewer\.model"):
        duo.Pipeline(cfg, "demo", mode="gemini").t.preflight()


def test_gemini_preflight_refusal_names_the_mode(tmp_path: Path, agy, capsys):
    repo = _init_repo(tmp_path)
    td = _mk_task(repo)
    cfg = _gcfg(tmp_path, repo, **{"agy": {"command": str(tmp_path / "нет-такого")}})
    p = duo.Pipeline(cfg, "demo", mode="gemini")
    with pytest.raises(SystemExit, match="режим gemini не может начать"):
        p._preflight_env()
    assert "ОКРУЖЕНИЕ:" in (td / "orchestrator.log").read_text(encoding="utf-8")


def test_gemini_limit_retry_lowers_reviewer_effort_from_its_own_section(tmp_path: Path):
    p = _gemini_pipeline(tmp_path, reviewer={"effort": "high"})
    assert p._new_reviewer()._limit_retry_extra("carbon") == {"effort": "medium"}
    low = _gemini_pipeline(tmp_path / "x", reviewer={"effort": "low"})
    assert low._new_reviewer()._limit_retry_extra("carbon") == {"effort": "low"}
    e = duo.Pipeline(p.cfg, "demo", mode="expert")                             # expert читает свою секцию
    assert e._new_reviewer()._limit_retry_extra("expert") == {"effort": "low"}  # expert.reviewer.effort = medium → low


def test_gemini_reviewer_flags_expert_and_agy_mode(tmp_path: Path):
    p = _gemini_pipeline(tmp_path)
    r = p._new_reviewer()
    assert r.expert_mode and r._agy_mode() == "gemini"
    e = duo.Pipeline(p.cfg, "demo", mode="expert")._new_reviewer()
    assert e.expert_mode and e._agy_mode() == "expert"
    d = duo.Pipeline(p.cfg, "demo", mode="duo")._new_reviewer()
    assert not d.expert_mode and d._agy_mode() == ""
    legacy = duo.DuoReviewer(p.cfg, p.t, p.task_dir, p.work_path)
    legacy.expert_mode = True                                                  # как в старых тестах: без agy_mode — expert
    assert legacy._agy_mode() == "expert"


# --- роль и промпт Carbon ---------------------------------------------------------------------------------------


def test_shipped_gemini_role_is_complete_and_free_of_persona_and_duo_leftovers():
    role = duo.load_expert_role({}, "gemini")
    assert role["name"] == "carbon" and role["path"].endswith("personas/gemini.md")
    assert all(role[k] for k in ("role", "severity", "plan", "impl", "closing"))
    text = " ".join(role[k] for k in ("role", "severity", "plan", "impl", "closing"))
    assert "STANCE" not in text and "дуэт" not in text.lower() and "Торвальдс" not in text   # без персонажа и дуэта
    assert "той же линейки" in role["role"]                                    # главный риск режима назван в роли
    assert "три самых" in role["impl"] and "три самых" in role["plan"]         # самопроверка приёмки (анти-снисходительность)
    assert "VERDICT: ACCEPT" in role["closing"] and "80 строк" in role["closing"]
    assert duo.load_expert_role({}, "expert")["closing"] == ""                 # у expert итоговых ограничений нет
    assert duo.load_expert_role({})["path"].endswith("personas/expert.md")     # умолчание — прежнее поведение


def test_gemini_role_custom_file_and_errors_name_the_mode(tmp_path: Path):
    custom = tmp_path / "role.md"
    custom.write_text("## Role\nР.\n## Severity\nС.\n## Method plan\nП.\n## Method impl\nИ.\n## Closing\nИтог.\n",
                      encoding="utf-8")
    cfg = {"gemini": {"reviewer": {"persona_file": str(custom)}}}
    role = duo.load_expert_role(cfg, "gemini")
    assert role["role"] == "Р." and role["closing"] == "Итог." and role["name"] == "carbon"
    custom.write_text("## Role\nтолько роль\n", encoding="utf-8")
    with pytest.raises(duo.EnvironmentProblem, match=r"роли проверяющего gemini .* нет секций: Severity"):
        duo.load_expert_role(cfg, "gemini")
    with pytest.raises(duo.EnvironmentProblem, match="проверяющего gemini не читается"):
        duo.load_expert_role({"gemini": {"reviewer": {"persona_file": str(tmp_path / "нет.md")}}}, "gemini")


def test_gemini_prompt_structure_follows_google_guidance(tmp_path: Path):
    p = _gemini_pipeline(tmp_path)
    p.t = ExpertTransport()
    p.run()
    prompt = p.t.reviewer_prompts[0]
    # статичный префикс → данные → инструкция-якорь → формат → итоговые ограничения (последними)
    marks = ["<role>", "<severity>", "<access>", '<method phase="plan">', "<task>", "Опираясь на всю информацию выше",
             "<report_format>", "</report_format>", "<final_constraints>", "</final_constraints>"]
    order = [prompt.index(x) for x in marks]
    assert order == sorted(order) and prompt.rstrip().endswith("</final_constraints>")
    closing = duo.load_expert_role({}, "gemini")["closing"]
    assert prompt.rstrip().endswith(f"{closing}\n</final_constraints>")        # ограничения роли — дословно и в самом конце
    assert "Объект ревью:" not in prompt and duo.PAIR_REVIEWER_RULES not in prompt and duo.OVERSEER_RULES not in prompt
    assert "Чек-лист пре-регистрации плана" in prompt and "# rev — ревью pipeline/demo/plan_v1.md" in prompt
    assert "той же линейки" in prompt and "VERDICT: ACCEPT" in prompt.split("<report_format>")[1]
    assert [x["mode"] for x in duo.load_json(p.state_file)["review_telemetry"]] == ["gemini"]


def test_gemini_prompt_differs_from_expert_only_in_the_expected_places(tmp_path: Path):
    g = _gemini_pipeline(tmp_path / "g")
    e = duo.Pipeline(g.cfg, "demo", mode="expert")
    kw = dict(artifact_rel="pipeline/demo/plan_v1.md", phase="plan", task_text="ЗАДАНИЕ", rejected="Н1 спорное замечание",
              pack="ПАК", errata_block="")
    pg = g._new_reviewer()._build_expert_prompt(member=duo.load_expert_role(g.cfg, "gemini"), **kw)
    pe = e._new_reviewer()._build_expert_prompt(member=duo.load_expert_role(e.cfg, "expert"), **kw)
    for needle in ("ЗАДАНИЕ", "ПАК", "Н1 спорное замечание", "# rev — ревью pipeline/demo/plan_v1.md"):
        assert needle in pg and needle in pe                                    # данные и формат отчёта — у обоих
    assert "Поднимай их повторно только с НОВЫМ фактом" in pg and "Не поднимай их повторно" not in pg
    assert "Не поднимай их повторно без НОВЫХ фактов" in pe and "<final_constraints>" not in pe   # expert — как прежде
    assert "Опираясь на всю информацию выше" not in pe and "Объект ревью:" in pe
    # правила expert («Правила: не выдумывай…») для Carbon заменены положительной рамкой в роли
    assert "Правила: не выдумывай замечания" in pe and "Правила: не выдумывай замечания" not in pg


def test_gemini_prompt_carries_acceptance_policies_before_the_closing(tmp_path: Path):
    p = _gemini_pipeline(tmp_path)
    p.t = ExpertTransport()
    p.run(force_continue=True)
    q = duo.Pipeline(p.cfg, "demo")                                            # режим — из state
    _set_state(p.task_dir, phase="impl", mode="gemini")
    prompt = q._new_reviewer()._build_expert_prompt(
        member=duo.load_expert_role(q.cfg, "gemini"), artifact_rel="pipeline/demo/impl_report_v1.md", phase="impl",
        task_text="ЗАДАНИЕ")
    assert "<acceptance_policy>" in prompt and "commit_plan" in prompt          # чек-лист фазы impl не потерян
    assert prompt.index("</acceptance_policy>") < prompt.index("<final_constraints>")


# --- серия через настоящий AgyClient -------------------------------------------------------------------------------


def test_gemini_series_end_to_end_through_agy_client(tmp_path: Path, monkeypatch):
    fake = FakeAgy(tmp_path, monkeypatch)
    (tmp_path / "agy-models.txt").write_text(MODELS, encoding="utf-8")
    fake.script.write_text(SMART_AGY.replace("__PY__", sys.executable), encoding="utf-8")
    report = tmp_path / "report.md"
    report.write_text(CHAIR_REPORT.replace("VERDICT: REVISE", "VERDICT: ACCEPT"), encoding="utf-8")
    monkeypatch.setenv("FAKE_AGY_REPORT", str(report))
    repo = _init_repo(tmp_path)
    td = _mk_task(repo)
    cfg = _gcfg(tmp_path, repo)
    cfg["expert"] = fake.cfg()["expert"]                                       # команда — в expert.agy, как в машинном слое
    p = duo.Pipeline(cfg, "demo", mode="gemini")
    p.run()
    st = duo.load_json(td / "state.json")
    assert st["phase"] == "impl_pending" and st["mode"] == "gemini"
    assert (st["executor_model"], st["executor_model_source"]) == ("gemini-4-neon-high", "config")
    # цена — по таблице gemini.prices: Neon (исполнитель) + Carbon (проверяющий)
    assert st["spent_usd"] == pytest.approx((2000 * 3 + 1000 * 15) / 1e6 + (1000 * 4 + 500 * 20 + 2000 * 0.2) / 1e6)
    calls = fake.calls()
    assert calls[0]["argv"][:2] == ["--model", "gemini-4-neon-high"]
    rv = calls[1]["argv"]
    assert rv[:2] == ["--model", "gemini-4-carbon-high"] and "--dangerously-skip-permissions" not in rv
    assert json.loads(rv[rv.index("--settings") + 1])["permissions"]["deny"] == list(at.REVIEWER_DENY_FILES)
    prompt = rv[rv.index("-p") + 1]
    assert "<final_constraints>" in prompt and "Опираясь на всю информацию выше" in prompt
    log = (td / "orchestrator.log").read_text(encoding="utf-8")
    assert "GEMINI: исполнитель: gemini-4-neon-high" in log and "gemini: единственный проверяющий carbon" in log
    q = duo.Pipeline(cfg, "demo")
    q.run(force_continue=True)
    assert duo.load_json(td / "state.json")["phase"] == "done"
    ledger = [json.loads(x) for x in (td / "transcripts" / "_usage.jsonl").read_text(encoding="utf-8").splitlines()]
    assert {r["role"] for r in ledger} == {"executor", "reviewer"} and {r["transport"] for r in ledger} == {"agy"}


def test_gemini_selftest_pings_both_models(tmp_path: Path, agy, capsys):
    repo = _init_repo(tmp_path)
    cfg = _gcfg(tmp_path, repo)
    cfg["expert"] = agy.cfg()["expert"]
    agy.set_usage(("5h", 0.9, "2026-12-14T10:30:00Z"))
    agy.set_runs([ok_run("PONG")])
    duo.cmd_selftest(cfg, argparse.Namespace(mode="gemini"))
    out = capsys.readouterr().out
    assert "режим gemini (agy):" in out and "SELFTEST OK (gemini)" in out and "роль проверяющего: carbon" in out
    assert "транспорт [gemini-4-neon-high]" in out and "транспорт [gemini-4-carbon-high]" in out


# --- аудит и сброс -------------------------------------------------------------------------------------------


def test_audit_reads_gemini_series_logs_and_honours_gemini_brain_dir(tmp_path: Path, capsys):
    import audit_cmd
    brain = tmp_path / "brain-gemini"
    _agy_transcript(brain, "conv-G", [("run_command", {"CommandLine": "git push origin main"})])
    cfg = {"gemini": {"agy": {"brain_dir": str(brain)}}, "expert": {"agy": {"brain_dir": str(tmp_path / "нет")}},
           "claude_config_dir": str(tmp_path / "нет"), "audit": {"deny_bash": ["git push"]}}
    state = {"mode": "gemini", "executor_session": "conv-G", "executor_sessions": ["conv-G"]}
    rc = audit_cmd.cmd_audit(cfg, argparse.Namespace(task="demo", json=True), tmp_path, Path("/repo"), state)
    out = json.loads(capsys.readouterr().out)
    assert rc == 1 and out["findings"][0]["subject"] == "git push origin main"
    # без своего brain_dir у gemini — общий expert.agy.brain_dir
    cfg2 = {"expert": {"agy": {"brain_dir": str(brain)}}, "claude_config_dir": str(tmp_path / "нет"),
            "audit": {"deny_bash": ["git push"]}}
    rc2 = audit_cmd.cmd_audit(cfg2, argparse.Namespace(task="demo", json=True), tmp_path, Path("/repo"), state)
    assert rc2 == 1 and json.loads(capsys.readouterr().out)["findings"]


def test_reset_hint_keeps_agy_mode_pins(tmp_path: Path, capsys):
    import argparse as ap

    import reset_cmd
    repo = _init_repo(tmp_path)
    td = _mk_task(repo)
    _set_state(td, mode="gemini", phase="plan")
    rc = reset_cmd.cmd_reset({"repo": str(repo), "artifacts_dir": "pipeline", "git": {}},
                             ap.Namespace(task="demo", yes=True, keep_backup=False, dry_run=False, force=True))
    out = capsys.readouterr().out
    assert rc == 0 and "duo init --task demo --mode gemini" in out                           # режим не теряется при сбросе
