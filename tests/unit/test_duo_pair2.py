"""Режим pair2: исполнитель GLM 5.3, проверяющий Gemini 4 Neon — тот же транспорт agy, что у expert/gemini.

Что фиксируют тесты:
  * конфиг: секция `pair2` с умолчаниями (GLM без уровней, Neon high), `agy`-настройки наследуются от `expert.agy`,
    опечатки ловятся, config.json повторяет умолчания, таблица цен различает GLM 5.3 / 5.3 Flash / 5.4;
  * проводка: режим пинуется в state и `--mode pair2`, один проверяющий на обе фазы, свой бюджет;
  * разрешение моделей по `agy models` с GLM-строками: «GLM 5.3» — точное совпадение slug (не Flash), для GLM
    `--effort` не передаётся; GLM нет в списке (обёртка CLI его не добавила) — отказ предполёта называет ключ;
  * роль personas/pair2.md (Торвальдс-2 под Neon над работой GLM) полная; промпт — в стиле Gemini 4;
  * серия «план → код» проходит через настоящий AgyClient на поддельном agy, цена — по таблице pair2.prices;
    selftest, аудит, сброс и повтор после output_limit знают о режиме.
Без модели и сети: поддельный agy и скриптованный транспорт (паттерн test_duo_gemini).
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
claude-opus-5-5-medium        Claude Opus 5.5 (Medium)
glm-5.3-flash                 GLM 5.3 Flash
glm-5.3                       GLM 5.3
glm-5.4                       GLM 5.4
"""


def _pcfg(tmp_path: Path, repo: Path, **pair2) -> dict:
    cfg = _cfg(tmp_path, repo)
    cfg["auto_proceed_to_impl"] = False
    if pair2:
        cfg["pair2"] = pair2
    return cfg


def _pair2_pipeline(tmp_path: Path, **pair2) -> duo.Pipeline:
    tmp_path.mkdir(parents=True, exist_ok=True)
    repo = _init_repo(tmp_path)
    _mk_task(repo)
    return duo.Pipeline(_pcfg(tmp_path, repo, **pair2), "demo", mode="pair2")


@pytest.fixture
def agy(tmp_path, monkeypatch):
    fake = FakeAgy(tmp_path, monkeypatch)
    (tmp_path / "agy-models.txt").write_text(MODELS, encoding="utf-8")
    return fake


# --- конфиг ------------------------------------------------------------------------------------------------------


def test_modes_registry_and_cli_pin_know_pair2(tmp_path: Path, monkeypatch):
    assert "pair2" in duo.AGY_MODES and "pair2" in duo.VALID_MODES and duo.is_agy_mode("pair2")
    assert duo.GEMINI_STYLE_MODES == ("gemini", "pair2")
    import dashboard_data as dd
    assert dd.AGY_MODES == duo.AGY_MODES
    repo = _init_repo(tmp_path)
    cfg_path = tmp_path / "cfg.json"
    cfg_path.write_text(json.dumps({"repo": str(repo)}), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["duo_pipeline.py", "--config", str(cfg_path), "init", "--task", "p1",
                                      "--mode", "pair2"])
    duo.main()
    assert duo.load_json(repo / "pipeline" / "p1" / "state.json")["mode"] == "pair2"        # init пинует режим


def test_pair2_cfg_defaults_and_agy_inheritance_from_expert():
    d = duo.expert_cfg({}, "pair2")
    assert d["executor"] == {"model": "GLM 5.3", "effort": ""}                  # у GLM уровней рассуждений нет
    assert d["reviewer"] == {"name": "neon", "model": "Gemini 4 Neon", "effort": "high", "persona_file": ""}
    assert d["budget_usd"] is None and d["agy"]["command"] == "agy"
    cfg = {"expert": {"agy": {"command": "wrapped-agy", "reviewer_access": "shell"}, "budget_usd": 5},
           "pair2": {"agy": {"idle_min_sec": 7}, "reviewer": {"effort": "xhigh"}}}
    p = duo.expert_cfg(cfg, "pair2")
    assert (p["agy"]["command"], p["agy"]["idle_min_sec"], p["agy"]["reviewer_access"]) == ("wrapped-agy", 7, "shell")
    assert p["reviewer"]["effort"] == "xhigh" and p["budget_usd"] is None        # бюджет expert не просачивается
    assert duo.expert_cfg({"pair2": "мусор"}, "pair2") == d


@pytest.mark.parametrize("section, needle", [
    ("мусор", "pair2 должен быть объектом"),
    ({"agy": {"command": ""}}, "pair2.agy.command"),
    ({"reviewer": {"effort": "ultra"}}, "pair2.reviewer.effort"),
    ({"executor": {"model": ""}}, "pair2.executor.model"),
    ({"prices": [{"match": "glm", "in": -1, "out": 1}]}, "pair2.prices[0] (glm).in"),
    ({"budget_usd": 0}, "pair2.budget_usd"),
])
def test_guard_config_rejects_bad_pair2_sections(section, needle):
    problems = duo.guard_config_problems({"pair2": section})
    assert any(needle in p for p in problems), problems
    assert not any(p.startswith(("expert", "gemini")) for p in problems)       # сообщения не путают секции


def test_shipped_config_json_mirrors_pair2_defaults():
    shipped = json.loads((Path(duo.__file__).parent / "config.json").read_text(encoding="utf-8"))["pair2"]
    shipped.pop("_comment", None)
    assert shipped == duo.DEFAULTS["pair2"]
    assert not [p for p in duo.guard_config_problems({"pair2": duo.DEFAULTS["pair2"]}) if "pair2" in p]


def test_models_summary_and_price_rows_tell_glm_models_apart():
    assert duo.models_summary({}, "pair2", "glm-5.3") == ["исполнитель: glm-5.3 (agy)",
                                                          "ревьюер neon: Gemini 4 Neon (agy, effort high)"]
    prices = duo.expert_cfg({}, "pair2")["prices"]
    assert at.price_for(prices, "glm-5.3-flash", "GLM 5.3 Flash")["out"] == 0.5     # Flash — не «просто 5.3»
    assert at.price_for(prices, "glm-5.3", "GLM 5.3")["in"] == 1.4
    assert at.price_for(prices, "glm-5.4", "GLM 5.4")["out"] == 4.4
    assert at.price_for(prices, "gemini-4-neon-high", "Gemini 4 Neon (High)")["in"] == 3.0
    assert at.price_for(prices, "gemini-4-hydrogen-high") is None                    # цена не выдумывается


def test_prices_are_one_shared_reference_with_mode_overrides_first():
    """Смена модели на дашборде не должна обнулять стоимость: gemini/pair2 берут общий справочник `expert.prices`,
    а свои строки режима ставятся ПЕРЕД ним (побеждает первая подходящая)."""
    shared = duo.DEFAULTS["expert"]["prices"]
    assert [r["match"] for r in shared].index("glm53flash") < [r["match"] for r in shared].index("glm53")
    for mode in ("gemini", "pair2"):
        assert duo.DEFAULTS[mode]["prices"] == []                                  # в умолчаниях — только переопределения
        merged = duo.expert_cfg({}, mode)["prices"]
        assert merged == shared
        for slug in ("glm-5.4", "gemini-4-carbon-high", "claude-opus-5-5-thinking", "gemini-4-neon-low"):
            assert at.price_for(merged, slug) is not None, (mode, slug)             # любая модель agy — с ценой
        assert at.price_for(merged, "claude-sonnet-5-5-medium") is None             # прайс не подтверждён — $0 с предупреждением
    cfg = {"pair2": {"prices": [{"match": "glm54", "in": 9.0, "out": 9.0}]},
           "expert": {"prices": [{"match": "glm54", "in": 1.0, "out": 1.0}, {"match": "x", "in": 2.0, "out": 2.0}]}}
    rows = duo.expert_cfg(cfg, "pair2")["prices"]
    assert at.price_for(rows, "glm-5.4")["in"] == 9.0                                # своя строка режима главнее
    assert at.price_for(rows, "x-model")["in"] == 2.0                                # общий справочник — запасной
    assert duo.expert_cfg({"expert": {"prices": "мусор"}, "pair2": {"prices": "мусор"}}, "pair2")["prices"] == shared
    assert duo.expert_cfg(cfg, "expert")["prices"] == cfg["expert"]["prices"]        # expert свою таблицу не расширяет


# --- проводка Pipeline ---------------------------------------------------------------------------------------------


def test_pair2_mode_transport_members_pin_and_budget_are_its_own(tmp_path: Path):
    repo = _init_repo(tmp_path)
    td = _mk_task(repo)
    cfg = _pcfg(tmp_path, repo)
    cfg["expert"] = {"budget_usd": 5, "reviewer": {"name": "opus"}}
    p = duo.Pipeline(cfg, "demo", mode="pair2")
    assert p.mode == "pair2" and isinstance(p.t, at.AgyClient) and p.t.mode == "pair2"
    assert p._members("plan") == ["neon"] and p._members("impl") == ["neon"]
    assert p.budget_total({}) is None
    _set_state(td, mode="pair2")
    assert duo.Pipeline(cfg, "demo").mode == "pair2"                              # пин из state
    cfg["pair2"] = {"budget_usd": 3}
    with pytest.raises(duo.BudgetExhausted, match=r"\$3"):
        duo.Pipeline(cfg, "demo", mode="pair2").check_budget({"spent_usd": 4})


def test_pair2_preflight_resolves_glm_exactly_and_reports_missing_glm(tmp_path: Path, agy):
    repo = _init_repo(tmp_path)
    _mk_task(repo)
    cfg = _pcfg(tmp_path, repo, **{"agy": {"command": str(agy.script)}})
    lines = duo.Pipeline(cfg, "demo", mode="pair2").t.preflight()
    assert lines[0].startswith("исполнитель: glm-5.3 —") and "кандидатов" not in lines[0]   # точный slug, не Flash/5.4
    assert lines[1].startswith("проверяющий: gemini-4-neon-high")
    cfg["pair2"]["executor"] = {"model": "GLM 5.3 Flash"}
    assert duo.Pipeline(cfg, "demo", mode="pair2").t.preflight()[0].startswith("исполнитель: glm-5.3-flash")
    cfg["pair2"]["executor"] = {"model": "GLM 5.4"}
    assert duo.Pipeline(cfg, "demo", mode="pair2").t.preflight()[0].startswith("исполнитель: glm-5.4")
    # обёртка CLI не добавила GLM — отказ называет ключ настройки, серия не начинается
    (agy.script.parent / "agy-models.txt").write_text(MODELS.split("glm-5.3-flash")[0], encoding="utf-8")
    cfg["pair2"]["executor"] = {"model": "GLM 5.3"}
    with pytest.raises(duo.EnvironmentProblem, match=r"pair2\.executor\.model"):
        duo.Pipeline(cfg, "demo", mode="pair2").t.preflight()


def test_pair2_glm_call_has_no_effort_flag_but_reviewer_slug_carries_its_level(tmp_path: Path, agy):
    repo = _init_repo(tmp_path)
    _mk_task(repo)
    cfg = _pcfg(tmp_path, repo, **{"agy": {"command": str(agy.script), "idle_min_sec": 5}})
    t = duo.Pipeline(cfg, "demo", mode="pair2").t
    slug, cli_eff, level = t._target("executor", "", "")
    assert (slug, cli_eff, level) == ("glm-5.3", "", "")
    cmd = t._build_cmd(slug, cli_eff, "executor", None, "задание", False, repo)
    assert cmd[cmd.index("--model") + 1] == "glm-5.3" and "--effort" not in cmd
    assert "--dangerously-skip-permissions" in cmd                              # права исполнителя — как у expert
    rslug, reff, rlevel = t._target("reviewer", "", "")
    assert (rslug, reff, rlevel) == ("gemini-4-neon-high", "", "high")          # уровень зашит в slug Neon


def test_pair2_limit_retry_lowers_reviewer_effort_from_its_own_section(tmp_path: Path):
    p = _pair2_pipeline(tmp_path, reviewer={"effort": "xhigh"})
    assert p._new_reviewer()._limit_retry_extra("neon") == {"effort": "high"}
    r = p._new_reviewer()
    assert r.expert_mode and r._agy_mode() == "pair2"


# --- роль и промпт Neon ---------------------------------------------------------------------------------------------


def test_shipped_pair2_role_is_complete_and_written_for_a_foreign_executor():
    role = duo.load_expert_role({}, "pair2")
    assert role["name"] == "neon" and role["path"].endswith("personas/pair2.md")
    assert all(role[k] for k in ("role", "severity", "plan", "impl", "closing"))
    text = " ".join(role[k] for k in ("role", "severity", "plan", "impl", "closing"))
    assert "STANCE" not in text and "дуэт" not in text.lower() and "Торвальдс" not in text   # без персонажа и дуэта
    assert "Исполнитель — другая модель" in role["role"] and "той же линейки" not in role["role"]
    assert "Сверка утверждений отчёта" in role["impl"] and "заглушк" in role["impl"]       # слабое место GLM названо
    assert "три самых" in role["impl"] and "три самых" in role["plan"]
    assert "VERDICT: ACCEPT" in role["closing"] and "80 строк" in role["closing"]
    assert role["path"] != duo.load_expert_role({}, "gemini")["path"]


def test_pair2_role_custom_file_and_errors_name_the_mode(tmp_path: Path):
    custom = tmp_path / "role.md"
    custom.write_text("## Role\nР.\n## Severity\nС.\n## Method plan\nП.\n## Method impl\nИ.\n", encoding="utf-8")
    role = duo.load_expert_role({"pair2": {"reviewer": {"persona_file": str(custom)}}}, "pair2")
    assert role["role"] == "Р." and role["closing"] == "" and role["name"] == "neon"
    custom.write_text("## Role\nтолько роль\n", encoding="utf-8")
    with pytest.raises(duo.EnvironmentProblem, match=r"роли проверяющего pair2 .* нет секций: Severity"):
        duo.load_expert_role({"pair2": {"reviewer": {"persona_file": str(custom)}}}, "pair2")


def test_pair2_prompt_is_gemini_style_with_closing_last(tmp_path: Path):
    p = _pair2_pipeline(tmp_path)
    p.t = ExpertTransport()
    p.run()
    prompt = p.t.reviewer_prompts[0]
    marks = ["<role>", "<severity>", "<access>", '<method phase="plan">', "<task>", "Опираясь на всю информацию выше",
             "<report_format>", "</report_format>", "<final_constraints>", "</final_constraints>"]
    order = [prompt.index(x) for x in marks]
    assert order == sorted(order) and prompt.rstrip().endswith("</final_constraints>")
    closing = duo.load_expert_role({}, "pair2")["closing"]
    assert prompt.rstrip().endswith(f"{closing}\n</final_constraints>")
    assert "Исполнитель — другая модель" in prompt and "VERDICT: ACCEPT" in prompt.split("<report_format>")[1]
    assert [x["mode"] for x in duo.load_json(p.state_file)["review_telemetry"]] == ["pair2"]


# --- серия через настоящий AgyClient -------------------------------------------------------------------------------


def test_pair2_series_end_to_end_through_agy_client(tmp_path: Path, monkeypatch):
    fake = FakeAgy(tmp_path, monkeypatch)
    (tmp_path / "agy-models.txt").write_text(MODELS, encoding="utf-8")
    fake.script.write_text(SMART_AGY.replace("__PY__", sys.executable), encoding="utf-8")
    report = tmp_path / "report.md"
    report.write_text(CHAIR_REPORT.replace("VERDICT: REVISE", "VERDICT: ACCEPT"), encoding="utf-8")
    monkeypatch.setenv("FAKE_AGY_REPORT", str(report))
    repo = _init_repo(tmp_path)
    td = _mk_task(repo)
    cfg = _pcfg(tmp_path, repo)
    cfg["expert"] = fake.cfg()["expert"]
    p = duo.Pipeline(cfg, "demo", mode="pair2")
    p.run()
    st = duo.load_json(td / "state.json")
    assert st["phase"] == "impl_pending" and st["mode"] == "pair2"
    assert (st["executor_model"], st["executor_model_source"]) == ("glm-5.3", "config")
    # цена — по таблице pair2.prices: GLM 5.3 (исполнитель: 2000 вх, 1000 вых) + Neon (проверяющий: 1000 вх, 500 вых, 2000 кэш)
    assert st["spent_usd"] == pytest.approx((2000 * 1.4 + 1000 * 4.4) / 1e6 + (1000 * 3 + 500 * 15 + 2000 * 0.15) / 1e6)
    calls = fake.calls()
    assert calls[0]["argv"][:2] == ["--model", "glm-5.3"] and "--effort" not in calls[0]["argv"]
    rv = calls[1]["argv"]
    assert rv[:2] == ["--model", "gemini-4-neon-high"] and "--dangerously-skip-permissions" not in rv
    assert json.loads(rv[rv.index("--settings") + 1])["permissions"]["deny"] == list(at.REVIEWER_DENY_FILES)
    assert "<final_constraints>" in rv[rv.index("-p") + 1]
    log = (td / "orchestrator.log").read_text(encoding="utf-8")
    assert "PAIR2: исполнитель: glm-5.3" in log and "pair2: единственный проверяющий neon" in log
    q = duo.Pipeline(cfg, "demo")
    q.run(force_continue=True)
    assert duo.load_json(td / "state.json")["phase"] == "done"
    ledger = [json.loads(x) for x in (td / "transcripts" / "_usage.jsonl").read_text(encoding="utf-8").splitlines()]
    assert {r["role"] for r in ledger} == {"executor", "reviewer"} and {r["model"] for r in ledger} >= {"glm-5.3"}


def test_pair2_selftest_pings_both_models(tmp_path: Path, agy, capsys):
    repo = _init_repo(tmp_path)
    cfg = _pcfg(tmp_path, repo)
    cfg["expert"] = agy.cfg()["expert"]
    agy.set_runs([ok_run("PONG")])
    duo.cmd_selftest(cfg, argparse.Namespace(mode="pair2"))
    out = capsys.readouterr().out
    assert "режим pair2 (agy):" in out and "SELFTEST OK (pair2)" in out and "роль проверяющего: neon" in out
    assert "транспорт [glm-5.3]" in out and "транспорт [gemini-4-neon-high]" in out


def test_pair2_glm_quota_exhaustion_is_a_quota_stop_with_reset_time(tmp_path: Path, agy):
    """Лимит подписки z.ai приходит от моста как «Target error: …[1308] Usage limit reached… reset at <метка>»: транспорт отдаёт
    его как ошибку API, классификатор пайплайна — как квоту (остановка с временем сброса, а не повтор). В `agy usage` у GLM группы
    нет, поэтому текст ошибки не подменяется квотой «Gemini Models»."""
    import datetime as dt
    err = ("status 429: Target error: {\"error\":{\"code\":\"1308\",\"message\":\"[1308] Usage limit reached for 5 hour. "
           "Your limit will reset at 2026-12-14 21:39:28\"}}")
    agy.set_usage(("5h", 0.9, "2026-12-14T10:30:00Z"))                         # квота Gemini в норме
    agy.set_runs([ok_run("", status="ERROR", error=err)])
    cfg = {"expert": agy.cfg()["expert"], "pair2": {}}
    c = at.AgyClient(duo, cfg, mode="pair2")
    text, _sid, _cost = c.call("п", mode="full", role="executor", timeout=30)
    meta = c.take_call_meta()
    assert text.startswith("API Error: ") and "[1308]" in text
    assert duo.is_quota_text(text) and duo.classify_failure(text, meta) == "quota"
    want = dt.datetime(2026, 12, 14, 21, 39, 28, tzinfo=dt.timezone(dt.timedelta(hours=8))).timestamp()
    assert duo.parse_quota_reset(text) == want                                # метка — в поясе провайдера z.ai (UTC+8)
    argv = agy.calls()[0]["argv"]
    assert argv[argv.index("--model") + 1] == "glm-5.3"                       # вызов шёл именно моделью GLM


def test_same_model_tells_glm_flash_from_glm_and_ignores_reasoning_levels(tmp_path: Path, agy):
    """Подстрока («glm53» ⊂ «glm53flash») принимала бы подмену более дешёвой модели за запрошенную."""
    assert at.same_model_name("glm-5.3", "GLM 5.3") and at.same_model_name("glm-5.3-flash", "GLM 5.3 Flash")
    assert not at.same_model_name("glm-5.3", "glm-5.3-flash") and not at.same_model_name("GLM 5.3 Flash", "glm-5.3")
    assert not at.same_model_name("glm-5.3", "glm-5.4") and not at.same_model_name("", "glm-5.3")
    assert at.same_model_name("gemini-4-neon-high", "Gemini 4 Neon (Low)")          # уровень — не другая модель
    assert at.same_model_name("claude-opus-5-5-thinking", "Claude Opus 5.5 (thinking)")
    assert at.base_tokens("Gemini 4 Neon (XHigh)") == ["gemini", "4", "neon"]
    c = at.AgyClient(duo, {"expert": agy.cfg()["expert"]}, mode="pair2")
    assert c._same_model("glm-5.3", "glm-5.3") and c._same_model("", "glm-5.3")     # нет данных — не тревога
    assert not c._same_model("glm-5.3-flash", "glm-5.3") and not c._same_model("glm-5.3", "glm-5.3-flash")
    strict = {"expert": agy.cfg()["expert"], "pair2": {"agy": {"verify_model": "strict"}}}
    agy.set_runs([ok_run(init_model="GLM 5.3 Flash")])                               # просили glm-5.3, ответила Flash
    with pytest.raises(duo.EnvironmentProblem, match="verify_model=strict"):
        at.AgyClient(duo, strict, mode="pair2").call("п", mode="full", role="executor", timeout=30)
    agy.set_runs([ok_run(init_model="GLM 5.3")])                                     # то же имя в другом написании
    at.AgyClient(duo, strict, mode="pair2").call("п", mode="full", role="executor", timeout=30)


def test_glm_quota_error_does_not_run_agy_usage_but_gemini_still_does(tmp_path: Path, agy, monkeypatch):
    """У GLM нет группы в `agy usage` — гонять CLI (с его предполётом маршрута) зря; у моделей подписки сверка остаётся."""
    seen: list[str] = []
    monkeypatch.setattr(at.AgyClient, "usage_snapshot", lambda self: seen.append("usage") or None)
    agy.set_runs([ok_run("", status="ERROR", error="status 429: rate limit exceeded")])
    c = at.AgyClient(duo, {"expert": agy.cfg()["expert"], "pair2": {}}, mode="pair2")
    text, _sid, _cost = c.call("п", mode="full", role="executor", timeout=30)
    assert text.startswith("API Error: ") and seen == []                             # исполнитель GLM — без `agy usage`
    c.call("п", mode="plan", role="reviewer", timeout=30)
    assert seen == ["usage"]                                                         # проверяющий Neon — со сверкой


@pytest.mark.parametrize("body, quota", [
    ('{"error":{"code":"1308","message":"limit"}}', True),
    ('{"error": {"code": 1308}}', True),
    ("[1308] Usage limit reached for 5 hour", True),
    ("usage limit reached", True),
    ('{"error":{"code":"13080"}}', False),
    ('{"error":{"code":"500"}}', False),
])
def test_quota_text_recognises_raw_zai_error_code_without_the_phrase(body, quota):
    assert duo.is_quota_text("API Error: 429 " + body) is quota


def test_bridge_configuration_error_is_an_environment_problem_not_a_retry(tmp_path: Path, agy):
    """Нет ключа z.ai / чужой токен моста — повтор упадёт так же: остановка по окружению, а не расход повторов."""
    msg = "agent executor error: Error 500, Message: bridge configuration error: ключ z.ai не найден, Status: INTERNAL"
    agy.set_runs([ok_run("", status="ERROR", error=msg)])
    c = at.AgyClient(duo, {"expert": agy.cfg()["expert"], "pair2": {}}, mode="pair2")
    with pytest.raises(duo.EnvironmentProblem, match="bridge configuration error"):
        c.call("п", mode="full", role="executor", timeout=30)
    assert at.ENV_ERROR_RE.search("Message: bridge configuration error: нужен локальный токен")
    assert not at.ENV_ERROR_RE.search("Error 502, Message: запрос к z.ai не удался: timed out")


def test_preflight_quota_lines_follow_the_pinned_executor_not_the_config(tmp_path: Path, agy):
    """В предполёте квота показывается для модели, на которой серия реально пойдёт (закреплённый slug/флаг)."""
    agy.set_usage(("5h", 0.4, "2026-12-14T10:30:00Z"))                               # группа «Claude + GPT-OSS»
    c = at.AgyClient(duo, {"expert": agy.cfg()["expert"], "pair2": {}}, mode="pair2")
    assert c.quota_lines() == []                                                     # GLM и Neon групп Claude не касаются
    lines = c.quota_lines("claude-opus-5-5-medium")                                  # флаг --executor-model
    assert lines == ["квота «Claude + GPT-OSS»: 5h 40%"]


def test_pipeline_preflight_passes_the_pinned_executor_to_quota_lines(tmp_path: Path):
    """Журнал предполёта показывает квоту той модели, на которой серия пойдёт: закреплённый slug главнее флага."""
    p = _pair2_pipeline(tmp_path)
    got: list = []
    p.t.preflight = lambda want="": []
    p.t.permission_summary = lambda repo=None: []
    p.t.quota_lines = lambda want="": got.append(want) or []
    p.executor_model_flag = "glm-5.4"
    p._preflight_env()
    _set_state(p.task_dir, executor_model="glm-5.3-flash")
    p._preflight_env()
    assert got == ["glm-5.4", "glm-5.3-flash"]


# --- аудит и сброс -------------------------------------------------------------------------------------------


def test_audit_reads_pair2_series_logs_and_honours_pair2_brain_dir(tmp_path: Path, capsys):
    import audit_cmd
    brain = tmp_path / "brain-pair2"
    _agy_transcript(brain, "conv-P", [("run_command", {"CommandLine": "git push origin main"})])
    cfg = {"pair2": {"agy": {"brain_dir": str(brain)}}, "expert": {"agy": {"brain_dir": str(tmp_path / "нет")}},
           "claude_config_dir": str(tmp_path / "нет"), "audit": {"deny_bash": ["git push"]}}
    state = {"mode": "pair2", "executor_session": "conv-P", "executor_sessions": ["conv-P"]}
    rc = audit_cmd.cmd_audit(cfg, argparse.Namespace(task="demo", json=True), tmp_path, Path("/repo"), state)
    out = json.loads(capsys.readouterr().out)
    assert rc == 1 and out["findings"][0]["subject"] == "git push origin main"


def test_reset_hint_keeps_pair2_pin(tmp_path: Path, capsys):
    import argparse as ap

    import reset_cmd
    repo = _init_repo(tmp_path)
    td = _mk_task(repo)
    _set_state(td, mode="pair2", phase="plan")
    rc = reset_cmd.cmd_reset({"repo": str(repo), "artifacts_dir": "pipeline", "git": {}},
                             ap.Namespace(task="demo", yes=True, keep_backup=False, dry_run=False, force=True))
    assert rc == 0 and "duo init --task demo --mode pair2" in capsys.readouterr().out
