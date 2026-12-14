"""Режим expert: исполнитель и проверяющий — модели Antigravity CLI (`agy`).

Что фиксируют тесты:
  * разбор `agy models`, выбор модели по имени/фрагменту и уровню рассуждений (slug Gemini несёт уровень);
  * транспорт `AgyClient` на ПОДДЕЛЬНОМ `agy` (скрипт во временном каталоге; модель и сеть не зовутся):
    порядок флагов (`--model` до `-p`), эффорт, права исполнителя/проверяющего (`--settings` с deny-правилами,
    перевод `executor_deny`), `--conversation`, длинный промпт через stdin, разбор потока (инструменты считаются
    один раз, отказы не засчитываются, токены вызова — по шагам, цена по таблице, журнал вызовов), квота из
    `agy usage --json`, ошибки (status ERROR → «API Error: …» для классификатора, WAITING, denied_actions, нет
    result, idle-kill с убийством потомков, resume);
  * конфиг: секция `expert` с умолчаниями и проверка опечаток;
  * оркестрация: режим пинуется в state, один проверяющий на обе фазы, промпт проверяющего — новый (роль
    personas/expert.md, XML-секции, без правил pair), формат отчёта и эрраты — прежние, бюджет не ограничивает.
Паттерн test_duo_pipemodes: git-песочницы в tmp_path, скриптованный транспорт, без LLM.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

import agy_transport as at
from tests.unit.test_duo_pipemodes import SINGLE_MARK
from tests.unit.test_duo_pipev3 import CHAIR_REPORT, _cfg, _init_repo, _mk_task, duo
from tests.unit.test_duo_pipework2 import AcceptingTransport, _set_state

MODELS = """\
gemini-4-neon-xhigh           Gemini 4 Neon (XHigh)
gemini-4-neon-high            Gemini 4 Neon (High)
gemini-4-neon-medium          Gemini 4 Neon (Medium)
gemini-4-neon-low             Gemini 4 Neon (Low)
gemini-4-carbon-high          Gemini 4 Carbon (High)
claude-opus-5-5-thinking      Claude Opus 5.5 (thinking)
...
"""

FAKE_AGY = """#!__PY__
import json, os, sys, time
argv = sys.argv[1:]
if argv[:1] == ["models"]:
    sys.stdout.write(open(os.environ["FAKE_AGY_MODELS"]).read())
    sys.exit(int(os.environ.get("FAKE_AGY_MODELS_RC", "0")))
if argv[:1] == ["usage"]:
    print("[route] wrapper status line")                      # шум обёртки перед JSON
    path = os.environ.get("FAKE_AGY_USAGE", "")
    if not path or not os.path.exists(path):
        sys.exit(1)
    sys.stdout.write(open(path).read())
    sys.exit(0)
stdin = sys.stdin.read() if "--input-format" in argv else ""
cnt = os.environ["FAKE_AGY_COUNTER"]
n = int(open(cnt).read() or 0) if os.path.exists(cnt) else 0
open(cnt, "w").write(str(n + 1))
with open(os.environ["FAKE_AGY_LOG"], "a") as f:
    f.write(json.dumps({"argv": argv, "stdin": stdin, "cwd": os.getcwd()}) + "\\n")
runs = json.load(open(os.environ["FAKE_AGY_RUNS"]))
run = runs[min(n, len(runs) - 1)]
for line in run.get("events", []):
    print(json.dumps(line), flush=True)
if run.get("sleep"):
    time.sleep(run["sleep"])
sys.stderr.write(run.get("stderr", ""))
sys.exit(run.get("exit", 0))
"""


class FakeAgy:
    def __init__(self, tmp_path: Path, monkeypatch):
        self.script = tmp_path / "fake-agy"
        self.script.write_text(FAKE_AGY.replace("__PY__", sys.executable), encoding="utf-8")
        self.script.chmod(0o755)
        self.log = tmp_path / "agy-calls.jsonl"
        self.runs_file = tmp_path / "agy-runs.json"
        models = tmp_path / "agy-models.txt"
        models.write_text(MODELS, encoding="utf-8")
        self.usage_file = tmp_path / "agy-usage.json"
        for k, v in (("FAKE_AGY_MODELS", models), ("FAKE_AGY_LOG", self.log), ("FAKE_AGY_USAGE", self.usage_file),
                     ("FAKE_AGY_RUNS", self.runs_file), ("FAKE_AGY_COUNTER", tmp_path / "agy-counter")):
            monkeypatch.setenv(k, str(v))
        self.set_runs([ok_run()])

    def set_usage(self, *buckets: tuple[str, float, str]) -> None:
        """Квота группы «Claude Opus 5.5»: (окно, остаток 0..1, время сброса ISO)."""
        doc = {"command": {"data": {"groups": [{
            "name": "Claude + GPT-OSS", "description": "Models: Claude Opus 5.5, Claude Sonnet 5",
            "buckets": [{"window": w, "name": w, "remaining_fraction": r, "reset_time": t} for w, r, t in buckets]}]}}}
        self.usage_file.write_text(json.dumps(doc), encoding="utf-8")

    def set_runs(self, runs: list[dict]) -> None:
        self.runs_file.write_text(json.dumps(runs), encoding="utf-8")

    def calls(self) -> list[dict]:
        if not self.log.exists():
            return []
        return [json.loads(x) for x in self.log.read_text(encoding="utf-8").splitlines() if x.strip()]

    def cfg(self, **expert) -> dict:
        ex = {"agy": {"command": str(self.script), "idle_min_sec": 5}, **expert}
        return {"expert": ex}


@pytest.fixture
def agy(tmp_path, monkeypatch):
    return FakeAgy(tmp_path, monkeypatch)


def usage(i=1000, o=500, c=2000, th=0) -> dict:
    return {"input_tokens": i, "output_tokens": o, "thinking_tokens": th, "cache_read_tokens": c,
            "total_tokens": i + o}


def ok_run(response="готово\n", conv="conv-1", tools=0, **kw) -> dict:
    ev: list[dict] = [{"event": "init", "conversation_id": conv,
                       "init": {"cwd": "/x", "model": kw.pop("init_model", "")}}]
    idx = 1
    names = list(kw.get("tool_names") or ["view_file"] * tools)
    for name in names:
        for state in ("ACTIVE", "DONE"):      # шаг инструмента приходит дважды — считается один раз
            ev.append({"event": "step_update", "step_update": {
                "conversation_id": conv, "step_index": idx, "state": state, "step_type": "tool",
                "tool_name": name, "tool_info": {"name": name, "parameters": {"AbsolutePath": "/x/a.py"}}}})
        idx += 1
    step = {"conversation_id": conv, "step_index": idx, "state": "DONE", "step_type": "agent_response",
            "text_delta": response}
    if not kw.get("no_step_usage"):
        step["usage"] = kw.get("usage") or usage()
    ev.append({"event": "step_update", "step_update": step})
    res = {"conversation_id": conv, "status": kw.get("status", "SUCCESS"), "response": response,
           "error": kw.get("error", ""), "duration_seconds": 1.5, "num_turns": kw.get("num_turns", 1),
           "usage": kw.get("res_usage") or kw.get("usage") or usage()}
    if kw.get("denied"):
        res["denied_actions"] = kw["denied"]
    ev.append({"event": "result", "result": res})
    return {"events": ev, **{k: v for k, v in kw.items() if k in ("exit", "sleep", "stderr")}}


def client(fake: FakeAgy, **expert) -> at.AgyClient:
    return at.AgyClient(duo, fake.cfg(**expert))


# ---------------------------------------------------------------------------
# Модели: разбор и выбор
# ---------------------------------------------------------------------------


def test_parse_models_skips_noise_and_splits_slug_and_name():
    ms = at.parse_models(MODELS)
    assert [m["slug"] for m in ms][:2] == ["gemini-4-neon-xhigh", "gemini-4-neon-high"]
    assert ms[1]["display"] == "Gemini 4 Neon (High)"
    assert ms[-1]["slug"] == "claude-opus-5-5-thinking"            # «...» (обрезка списка) не модель
    assert at.parse_models("onlyslug\n") == [{"slug": "onlyslug", "display": "onlyslug"}]
    # обёртки CLI пишут в stdout статус маршрутизации (и табуляцией, как сам `agy models`) — фантомной «модели» нет
    assert at.parse_models("[route] wrapper is ready\nagy-2\tAgy Two\n") == [{"slug": "agy-2", "display": "Agy Two"}]


def test_pick_model_by_fragment_effort_and_exact_slug():
    ms = at.parse_models(MODELS)
    assert at.pick_model(ms, "Gemini 4 Neon", "high")[0]["slug"] == "gemini-4-neon-high"
    assert at.pick_model(ms, "Gemini 4 Neon", "xhigh")[0]["slug"] == "gemini-4-neon-xhigh"   # не путает high/xhigh
    assert at.pick_model(ms, "gemini 4 neon", "")[0]["slug"] == "gemini-4-neon-medium"       # без уровня — medium
    assert at.pick_model(ms, "Gemini 4 Neon", "max")[0]["slug"] == "gemini-4-neon-xhigh"     # нет уровня — ближайший
    assert at.pick_model(ms, "Gemini 4 Carbon", "low")[0]["slug"] == "gemini-4-carbon-high"  # единственный вариант
    m, cands = at.pick_model(ms, "Claude Opus 5.5", "medium")
    assert m["slug"] == "claude-opus-5-5-thinking" and len(cands) == 1
    assert at.pick_model(ms, "gemini-4-carbon-high", "low")[0]["slug"] == "gemini-4-carbon-high"  # точный slug
    assert at.pick_model(ms, "GPT 9", "") == (None, [])
    assert at.effort_embedded("gemini-4-neon-high") and not at.effort_embedded("claude-opus-5-5-thinking")


def test_resolve_unknown_model_lists_available(agy):
    c = client(agy, reviewer={"model": "Нет Такой"})
    with pytest.raises(duo.EnvironmentProblem, match="не найдена в `agy models`"):
        c.resolve("reviewer")


def test_resolve_models_failure_and_missing_cli(agy, monkeypatch):
    monkeypatch.setenv("FAKE_AGY_MODELS_RC", "3")
    with pytest.raises(duo.EnvironmentProblem, match="не вернул список моделей"):
        client(agy).list_models()
    missing = at.AgyClient(duo, {"expert": {"agy": {"command": "/нет/такого/agy"}}})
    assert "не найден" in missing.env_problem()
    with pytest.raises(duo.EnvironmentProblem):
        missing.preflight()


def test_preflight_resolves_both_roles(agy):
    lines = client(agy).preflight()
    assert lines[0].startswith("исполнитель: gemini-4-neon-high")
    assert lines[1].startswith("проверяющий: claude-opus-5-5-thinking")


# ---------------------------------------------------------------------------
# Транспорт: команда, поток, цена, журнал
# ---------------------------------------------------------------------------


def test_reviewer_call_command_stream_cost_and_ledger(agy, tmp_path):
    agy.set_runs([ok_run("# rev — ревью\n\nVERDICT: ACCEPT\n", tools=2, usage=usage(1000, 500, 2000, th=300))])
    c = client(agy)
    c.usage_log = tmp_path / "transcripts" / "_usage.jsonl"
    c.reset_call_stats()
    text, sid, cost = c.call("ПРОМПТ", mode="plan", role="reviewer", persona="expert", tag="reviewer_expert",
                             cwd=tmp_path, timeout=30)
    assert text.endswith("VERDICT: ACCEPT\n") and sid == "conv-1"
    assert cost == pytest.approx((1000 * 4 + 500 * 20 + 2000 * 0.2) / 1e6)     # таблица expert.prices (Opus 5.5)
    assert c.take_call_stats() == {"tool_uses": 2, "tools": {"view_file": 2}}  # ACTIVE+DONE — один вызов
    argv = agy.calls()[0]["argv"]
    assert argv[:2] == ["--model", "claude-opus-5-5-thinking"]                # --model строго до -p
    assert argv[argv.index("--effort") + 1] == "medium"                       # у Claude уровень — флагом
    assert argv[-2:] == ["-p", "ПРОМПТ"] and argv.count("--output-format") == 1
    # права проверяющего (проба agy 1.5.30): `--settings` = always-proceed + deny на запись/команды/веб/mcp.
    # `--mode plan` НЕ используется (дописывает системную команду /plan и просит модель писать план-файл),
    # `--dangerously-skip-permissions` проверяющему не нужен: чтение разрешено по умолчанию
    assert "--mode" not in argv and "--dangerously-skip-permissions" not in argv
    settings = json.loads(argv[argv.index("--settings") + 1])
    assert settings["toolPermission"] == "always-proceed"
    assert settings["permissions"]["deny"] == list(at.REVIEWER_DENY_FILES)
    assert "--disable-slash-commands" in argv                                 # промпт с `/…` — не команда CLI
    assert Path(agy.calls()[0]["cwd"]).resolve() == tmp_path.resolve()
    meta = c.take_call_meta()
    assert meta["stop_reason"] == "end_turn" and meta["messages"] == 1 and meta["is_error"] is False
    rec = json.loads((tmp_path / "transcripts" / "_usage.jsonl").read_text(encoding="utf-8"))
    assert rec["transport"] == "agy" and rec["role"] == "reviewer" and rec["ok"] is True
    assert rec["models"]["claude-opus-5-5-thinking"]["in"] == 1000
    assert rec["models"]["claude-opus-5-5-thinking"]["thinking"] == 300 and rec["cost_known"] is True


def test_executor_call_gemini_pinned_slug_no_effort_flag_resume_and_permissions(agy):
    agy.set_runs([ok_run("сделано", conv="conv-9")])
    c = client(agy)
    text, sid, cost = c.call("РАБОТА", mode="full", role="executor", model="gemini-4-neon-high",
                             resume_session="conv-9", timeout=30)
    assert sid == "conv-9" and text == "сделано"
    argv = agy.calls()[0]["argv"]
    assert "--effort" not in argv                                              # уровень уже в slug
    assert "--dangerously-skip-permissions" in argv                            # исполнитель правит файлы
    assert "--settings" not in argv                                            # executor_deny пуст — правил нет
    assert argv[argv.index("--conversation") + 1] == "conv-9"
    assert cost == pytest.approx((1000 * 3 + 500 * 15 + 2000 * 0.15) / 1e6)    # таблица (Gemini 4 Neon)


def test_extra_args_from_config_and_effort_override(agy):
    c = client(agy, agy={"command": str(agy.script), "idle_min_sec": 5, "reviewer_args": ["--mode", "auto"]})
    c.call("п", mode="plan", role="reviewer", effort="low", timeout=30)
    argv = agy.calls()[0]["argv"]
    # у slug без уровня effort уходит флагом; у slug с уровнем (Gemini) — выбирается соседний slug ряда
    assert argv[argv.index("--effort") + 1] == "low"                           # повтор после output_limit
    assert argv[argv.index("--mode") + 1] == "auto"
    c.call("п", mode="full", role="executor", model="gemini-4-neon-high", effort="low", timeout=30)
    argv2 = agy.calls()[1]["argv"]
    assert argv2[:2] == ["--model", "gemini-4-neon-low"] and "--effort" not in argv2


def test_long_prompt_goes_through_stdin(agy):
    big = "я" * 60000                                                          # 120 КБ в UTF-8 > лимита argv
    c = client(agy)
    c.call(big, mode="plan", role="reviewer", timeout=30)
    call = agy.calls()[0]
    assert "-p" not in call["argv"] and "--input-format" in call["argv"]
    msg = json.loads(call["stdin"].splitlines()[0])
    assert msg == {"event": "user", "message": {"content": big}}


def test_status_error_becomes_api_error_text_for_classifier(agy):
    agy.set_runs([ok_run("", status="ERROR", error="HTTP 429: rate limit exceeded")])
    c = client(agy)
    text, _sid, _cost = c.call("п", mode="plan", role="reviewer", timeout=30)
    meta = c.take_call_meta()
    assert text.startswith("API Error:") and meta["is_error"] and meta["api_error_status"] == 429
    assert duo.classify_failure(text, meta) == "transient"                     # пауза и повтор, не «формат отчёта»


def test_waiting_without_text_is_transport_error_and_no_result_too(agy):
    agy.set_runs([ok_run("", status="WAITING")])
    with pytest.raises(duo.ClaudeTransportError, match="WAITING.*разрешения"):
        client(agy).call("п", mode="plan", role="reviewer", timeout=30)
    agy.set_runs([{"events": [], "exit": 1, "stderr": "boom"}])
    with pytest.raises(duo.ClaudeTransportError, match=r"без result-события \(rc=1\): boom"):
        client(agy).call("п", mode="plan", role="reviewer", timeout=30)


def test_idle_kill_raises_transport_error_with_conversation(agy, monkeypatch):
    monkeypatch.setattr(duo, "TRANSPORT_POLL_SEC", 0.05)
    run = ok_run()
    run["events"] = run["events"][:1]                                          # только init, дальше — тишина
    run["sleep"] = 30
    agy.set_runs([run])
    c = client(agy, agy={"command": str(agy.script), "idle_min_sec": 0.3})
    with pytest.raises(duo.ClaudeTransportError, match="таймаут неактивности") as ei:
        c.call("п", mode="plan", role="reviewer", timeout=0)
    assert ei.value.session_id == "conv-1"


def test_resume_failure_message_lets_executor_retry_in_new_session(agy):
    agy.set_runs([ok_run("", status="ERROR", error="conversation not found")])
    with pytest.raises(duo.ClaudeTransportError, match="resume сессии не удался"):
        client(agy).call("п", mode="full", role="executor", model="gemini-4-neon-high",
                         resume_session="old", timeout=30)


def test_effort_rejected_retries_once_without_flag_and_remembers(agy):
    agy.set_runs([ok_run("", status="ERROR", error="model does not support effort"), ok_run("ответ")])
    c = client(agy)
    text, _sid, _cost = c.call("п", mode="plan", role="reviewer", timeout=30)
    assert text == "ответ"
    calls = agy.calls()
    assert "--effort" in calls[0]["argv"] and "--effort" not in calls[1]["argv"]
    c.call("п", mode="plan", role="reviewer", timeout=30)
    assert "--effort" not in agy.calls()[2]["argv"]                            # slug запомнен


def test_verify_model_warn_and_strict(agy, capsys):
    agy.set_runs([ok_run(init_model="some-other-model")])
    client(agy).call("п", mode="plan", role="reviewer", timeout=30)
    assert "ВНИМАНИЕ: agy сообщает модель" in capsys.readouterr().out
    strict = client(agy, agy={"command": str(agy.script), "idle_min_sec": 5, "verify_model": "strict"})
    with pytest.raises(duo.EnvironmentProblem, match="verify_model=strict"):
        strict.call("п", mode="plan", role="reviewer", timeout=30)
    agy.set_runs([ok_run(init_model="Claude Opus 5.5 (thinking)")])           # то же имя в другом написании
    client(agy).call("п", mode="plan", role="reviewer", timeout=30)
    assert "ВНИМАНИЕ" not in capsys.readouterr().out


def test_missing_price_row_costs_zero_and_warns_once(agy, capsys):
    c = client(agy, prices=[])
    _t, _s, cost = c.call("п", mode="plan", role="reviewer", timeout=30)
    c.call("п", mode="plan", role="reviewer", timeout=30)
    out = capsys.readouterr().out
    assert cost == 0.0 and out.count("expert.prices: для claude-opus-5-5-thinking нет строки") == 1


def test_denied_tool_calls_are_not_counted_as_reads(agy, capsys):
    """Проверяющему, которому в headless отказали в чтении, нельзя засчитывать «обращения к инструментам»:
    иначе guard пустого ревью пропустил бы ACCEPT вслепую."""
    run = ok_run("# rev\n\nVERDICT: ACCEPT\n", tools=2)
    for ev in run["events"]:
        su = ev.get("step_update") or {}
        if su.get("step_type") == "tool":
            # проба agy 1.5.30: отказанный/упавший инструмент завершается состоянием ERROR (DONE у него не бывает)
            su["state"] = "ERROR"
    agy.set_runs([run])
    c = client(agy)
    c.reset_call_stats()
    c.call("п", mode="plan", role="reviewer", timeout=30)
    assert c.take_call_stats()["tool_uses"] == 0
    assert c.take_call_meta()["tool_errors"][0].startswith("view_file: ")
    assert "вызов(ов) инструментов с ошибкой/отказом" in capsys.readouterr().out


def test_tail_msgs_only_text_after_last_tool(agy):
    run = ok_run("ИТОГ", tools=1)
    pre = {"event": "step_update", "step_update": {"conversation_id": "conv-1", "step_index": 0, "state": "DONE",
                                                   "step_type": "agent_response", "text_delta": "сейчас посмотрю"}}
    run["events"].insert(1, pre)
    agy.set_runs([run])
    c = client(agy)
    c.call("п", mode="plan", role="reviewer", timeout=30)
    assert c.take_call_meta()["tail_msgs"] == ["ИТОГ"]


# ---------------------------------------------------------------------------
# Конфиг
# ---------------------------------------------------------------------------


def test_expert_cfg_defaults_merge_and_ignore_garbage():
    d = duo.expert_cfg({})
    assert d["executor"]["model"] == "Gemini 4 Neon" and d["reviewer"]["model"] == "Claude Opus 5.5"
    assert d["budget_usd"] is None and d["agy"]["command"] == "agy"
    # права проверяющего задаются `--settings` (reviewer_access), а не парой флагов; исполнитель — без запросов
    assert d["agy"]["reviewer_args"] == [] and d["agy"]["reviewer_access"] == "files"
    assert d["agy"]["executor_args"] == ["--dangerously-skip-permissions"] and d["agy"]["executor_deny"] == []
    m = duo.expert_cfg({"expert": {"reviewer": {"effort": "high"}, "agy": {"command": "x"}, "budget_usd": 5}})
    assert m["reviewer"] == {**d["reviewer"], "effort": "high"} and m["agy"]["command"] == "x"
    assert m["agy"]["executor_args"] == d["agy"]["executor_args"] and m["budget_usd"] == 5
    assert duo.expert_cfg({"expert": "мусор"}) == d


@pytest.mark.parametrize("section, needle", [
    ("мусор", "expert должен быть объектом"),
    ({"agy": {"command": ""}}, "expert.agy.command"),
    ({"agy": {"reviewer_args": "--x"}}, "expert.agy.reviewer_args"),
    ({"agy": {"idle_min_sec": 0}}, "expert.agy.idle_min_sec"),
    ({"agy": {"verify_model": "x"}}, "expert.agy.verify_model"),
    ({"reviewer": {"effort": "ultra"}}, "expert.reviewer.effort"),
    ({"executor": {"model": ""}}, "expert.executor.model"),
    ({"reviewer": {"name": "плохое имя"}}, "expert.reviewer.name"),
    ({"prices": [{"match": "x", "in": "3", "out": 1}]}, "expert.prices[0] (x).in"),
    ({"prices": [{"in": 1, "out": 1}]}, "expert.prices[0]"),
    ({"budget_usd": 0}, "expert.budget_usd"),
])
def test_guard_config_rejects_bad_expert_sections(section, needle):
    problems = duo.guard_config_problems({"expert": section})
    assert any(needle in p for p in problems), problems


def test_guard_config_accepts_default_expert_section():
    assert not [p for p in duo.guard_config_problems({"expert": duo.DEFAULTS["expert"]}) if "expert" in p]


def test_models_summary_expert():
    lines = duo.models_summary({}, "expert", "gemini-4-neon-high")
    assert lines == ["исполнитель: gemini-4-neon-high (agy, effort high)",
                     "ревьюер expert: Claude Opus 5.5 (agy, effort medium)"]


def test_price_table_matching_and_cost():
    row = at.price_for(duo.DEFAULTS["expert"]["prices"], "claude-opus-5-5-thinking")
    assert row["in"] == 4.0
    assert at.price_for(duo.DEFAULTS["expert"]["prices"], "gemini-4-neon-low")["out"] == 15.0
    assert at.price_for(duo.DEFAULTS["expert"]["prices"], "gemini-4-carbon-high")["out"] == 20.0
    assert at.price_for(duo.DEFAULTS["expert"]["prices"], "gemini-4-hydrogen-high") is None   # строки нет — цена не угадывается
    assert at.cost_of({"in": 10**6, "out": 0, "cache_read": 0, "cache_write": 0}, row) == pytest.approx(4.0)
    assert at.cost_of({"in": 1, "out": 1, "cache_read": 1, "cache_write": 1}, None) is None


# ---------------------------------------------------------------------------
# Оркестрация
# ---------------------------------------------------------------------------


def _xcfg(tmp_path: Path, repo: Path, **expert) -> dict:
    cfg = _cfg(tmp_path, repo)
    cfg["auto_proceed_to_impl"] = False
    if expert:
        cfg["expert"] = expert
    return cfg


class ExpertTransport(AcceptingTransport):
    """Исполнитель «пишет» артефакты; проверяющий expert (по `<severity>` в промпте) отвечает валидным
    rev-отчётом с вердиктом из очереди."""

    def __init__(self, verdicts=(), **kw):
        super().__init__(**kw)
        self.verdicts = list(verdicts)
        self.reviewer_prompts: list[str] = []
        self.kwargs: list[dict] = []

    def call(self, prompt, *, mode, timeout=0, cwd=None, resume_session=None, tag="", **kw):
        self.kwargs.append({"mode": mode, "tag": tag, **kw})
        if "<severity>" in prompt:
            self.reviewer_prompts.append(prompt)
            if not self.responses:
                v = self.verdicts.pop(0) if self.verdicts else "ACCEPT"
                self.responses = [CHAIR_REPORT.replace("VERDICT: REVISE", f"VERDICT: {v}")]
        return super().call(prompt, mode=mode, timeout=timeout, cwd=cwd, resume_session=resume_session, tag=tag)


def test_expert_mode_transport_members_and_pin_from_state(tmp_path: Path):
    repo = _init_repo(tmp_path)
    td = _mk_task(repo)
    cfg = _xcfg(tmp_path, repo)
    p = duo.Pipeline(cfg, "demo", mode="expert")
    assert p.mode == "expert" and not p.solo and isinstance(p.t, at.AgyClient)
    assert p._members("plan") == ["expert"] and p._members("impl") == ["expert"]   # одна роль на обе фазы
    assert duo.Pipeline(cfg, "demo").mode == "duo"                                 # без флага и пина — как раньше
    _set_state(td, mode="expert")
    assert duo.Pipeline(cfg, "demo").mode == "expert"                              # пин из state
    assert not isinstance(duo.Pipeline(cfg, "demo", mode="pair").t, at.AgyClient)  # другие режимы — claude


def test_expert_budget_unlimited_by_default_and_enforced_when_set(tmp_path: Path):
    repo = _init_repo(tmp_path)
    _mk_task(repo)
    p = duo.Pipeline(_xcfg(tmp_path, repo), "demo", mode="expert")
    st = {"spent_usd": 10**6}
    assert p.budget_total(st) is None and p.budget_left(st) == float("inf")
    p.check_budget(st)                                                              # не бросает
    q = duo.Pipeline(_xcfg(tmp_path, repo, budget_usd=5), "demo", mode="expert")
    with pytest.raises(duo.BudgetExhausted, match=r"\$5"):
        q.check_budget({"spent_usd": 6})
    assert q.budget_total({"budget_extra_usd": 2}) == 7
    d = duo.Pipeline(_xcfg(tmp_path, repo), "demo")                                 # duo: прежний limits.budget_usd
    assert d.budget_total({}) == 100.0


def test_expert_pin_executor_slug_via_agy_models(tmp_path: Path, agy):
    repo = _init_repo(tmp_path)
    td = _mk_task(repo)
    cfg = _xcfg(tmp_path, repo, **agy.cfg()["expert"])
    p = duo.Pipeline(cfg, "demo", mode="expert")
    st = p.load_state()
    p._pin_executor_model(st)
    assert (st["executor_model"], st["executor_model_source"]) == ("gemini-4-neon-high", "config")
    assert duo.load_json(td / "state.json")["executor_model"] == "gemini-4-neon-high"
    p._pin_executor_model(st)                                                       # повтор — без изменений
    r = duo.Pipeline(cfg, "demo", mode="expert", executor_model="gemini-4-carbon-high")
    with pytest.raises(SystemExit, match="закреплена"):
        r._pin_executor_model(r.load_state())
    td2 = _mk_task(repo, "demo2")
    f = duo.Pipeline(cfg, "demo2", mode="expert", executor_model="Gemini 4 Carbon")
    st2 = f.load_state()
    f._pin_executor_model(st2)
    assert (st2["executor_model"], st2["executor_model_source"]) == ("gemini-4-carbon-high", "flag")
    assert td2.exists()


def test_expert_preflight_refuses_missing_cli_and_unknown_model(tmp_path: Path, agy):
    repo = _init_repo(tmp_path)
    _mk_task(repo)
    p = duo.Pipeline(_xcfg(tmp_path, repo, agy={"command": "/нет/такого/agy"}), "demo", mode="expert")
    with pytest.raises(SystemExit, match="режим expert не может начать"):
        p._preflight_env()
    bad = _xcfg(tmp_path, repo, **agy.cfg(reviewer={"model": "Нет Такой"})["expert"])
    with pytest.raises(SystemExit, match="не найдена в `agy models`"):
        duo.Pipeline(bad, "demo", mode="expert")._preflight_env()
    good = duo.Pipeline(_xcfg(tmp_path, repo, **agy.cfg()["expert"]), "demo", mode="expert")
    good._preflight_env()
    log = (good.task_dir / "orchestrator.log").read_text(encoding="utf-8")
    assert "EXPERT: исполнитель: gemini-4-neon-high" in log and "EXPERT: проверяющий: claude-opus" in log


def test_expert_preflight_logs_permissions_and_untranslatable_rules(tmp_path: Path, agy):
    repo = _init_repo(tmp_path)
    _mk_task(repo)
    cfg = _xcfg(tmp_path, repo, **agy.cfg()["expert"])
    cfg["executor_deny"] = ["Bash(rm:*)", "Read(./.env)", "Edit(src/**/gen.py)"]
    p = duo.Pipeline(cfg, "demo", mode="expert")
    p._preflight_env()
    log = (p.task_dir / "orchestrator.log").read_text("utf-8")
    assert "права — проверяющий: только чтение файлов по пути" in log
    assert "права — исполнитель: 2 запретов agy из executor_deny; не переведено 1: Edit(src/**/gen.py)" in log


def test_expert_plan_then_impl_one_reviewer_new_prompt(tmp_path: Path):
    repo = _init_repo(tmp_path)
    td = _mk_task(repo)
    cfg = _xcfg(tmp_path, repo)
    p = duo.Pipeline(cfg, "demo", mode="expert")
    t = ExpertTransport(verdicts=["REVISE", "ACCEPT"])
    p.t = t
    p.run()
    st = duo.load_json(td / "state.json")
    assert st["phase"] == "impl_pending" and st["mode"] == "expert"
    assert st["executor_model"] == "Gemini 4 Neon"                      # транспорт без resolve — имя из конфига
    assert len(t.reviewer_prompts) == 2
    rp = t.reviewer_prompts[0]
    assert rp.startswith("<role>") and "<severity>" in rp and '<method phase="plan">' in rp
    assert SINGLE_MARK not in rp and duo.PAIR_REVIEWER_RULES not in rp and duo.OVERSEER_RULES not in rp
    assert "Чек-лист пре-регистрации плана" in rp and "# rev — ревью pipeline/demo/plan_v1.md" in rp
    assert "Твоё последнее сообщение — полный отчёт" in rp               # итоговое сообщение = отчёт целиком
    assert rp.rstrip().endswith("с машинной строкой VERDICT последней.")
    assert [x["mode"] for x in st["review_telemetry"]] == ["expert", "expert"]
    assert "исполнитель ↔ проверяющий" in t.calls[0]
    # модели: исполнитель закреплён, проверяющий идёт ролью reviewer
    assert t.kwargs[0]["role"] == "executor" and t.kwargs[0]["model"] == "Gemini 4 Neon"
    assert [k["role"] for k in t.kwargs if k["mode"] == "plan"] == ["reviewer", "reviewer"]
    assert not [c for c in t.calls if "Председатель консилиума" in c]

    q = duo.Pipeline(cfg, "demo")                                        # режим — из state
    assert q.mode == "expert"
    t2 = ExpertTransport(verdicts=["ACCEPT"])
    q.t = t2
    q.run(force_continue=True)
    assert duo.load_json(td / "state.json")["phase"] == "done"
    assert len(t2.reviewer_prompts) == 1 and '<method phase="impl">' in t2.reviewer_prompts[0]
    assert t2.kwargs[0]["model"] == "Gemini 4 Neon"                      # тот же исполнитель на всю серию


def test_expert_prompt_places_static_role_first_and_instruction_last(tmp_path: Path):
    repo = _init_repo(tmp_path)
    td = _mk_task(repo)
    p = duo.Pipeline(_xcfg(tmp_path, repo), "demo", mode="expert")
    p.t = ExpertTransport()
    p.run()
    prompt = p.t.reviewer_prompts[0]
    order = [prompt.index(x) for x in ("<role>", "<severity>", "<access>", "<method", "<task>", "Объект ревью",
                                       "# rev — ревью", "VERDICT: ACCEPT")]
    assert order == sorted(order)                      # статичный префикс (роль, доступ, метод) → задание → формат
    assert "Ты — независимый проверяющий" in prompt                      # текст personas/expert.md
    assert td.exists()


def test_expert_role_file_custom_and_broken(tmp_path: Path):
    repo = _init_repo(tmp_path)
    _mk_task(repo)
    custom = tmp_path / "role.md"
    custom.write_text("## Role\nМоя роль.\n## Severity\nМои классы.\n## Method plan\nП.\n## Method impl\nИ.\n",
                      encoding="utf-8")
    role = duo.load_expert_role({"expert": {"reviewer": {"persona_file": str(custom)}}})
    assert role["role"] == "Моя роль." and role["impl"] == "И." and role["name"] == "expert"
    custom.write_text("## Role\nтолько роль\n", encoding="utf-8")
    with pytest.raises(duo.EnvironmentProblem, match="нет секций: Severity, Method plan, Method impl"):
        duo.load_expert_role({"expert": {"reviewer": {"persona_file": str(custom)}}})
    with pytest.raises(duo.EnvironmentProblem, match="не читается"):
        duo.load_expert_role({"expert": {"reviewer": {"persona_file": str(tmp_path / "нет.md")}}})
    shipped = duo.load_expert_role({})                                   # поставляемая роль полная и без «дуэта»
    assert all(shipped[k] for k in ("role", "severity", "plan", "impl"))
    assert "STANCE" not in shipped["role"] + shipped["severity"] and "дуэт" not in shipped["role"].lower()


def test_expert_empty_review_retry_uses_neutral_wording(tmp_path: Path):
    repo = _init_repo(tmp_path)
    _mk_task(repo)
    p = duo.Pipeline(_xcfg(tmp_path, repo), "demo", mode="expert")
    t = ExpertTransport()
    t.take_call_stats = lambda: {"tool_uses": 0, "tools": {}}               # проверяющий «ничего не читал»
    t.reset_call_stats = lambda: None
    p.t = t
    p.run()                                                                  # ACCEPT без чтения → повтор → halt
    retried = [c for c in t.reviewer_prompts if "ACCEPT без единого обращения к инструментам" in c]
    assert retried and "Read, Glob, Grep" not in retried[0]
    assert duo.load_json(p.state_file)["phase"] == "needs_human"


# Поддельный agy «с руками»: исполнитель пишет артефакты из промпта, проверяющий читает файл и отвечает
# валидным rev-отчётом — чтобы пройти всю серию через настоящий AgyClient (без подмены транспорта).
SMART_AGY = """#!__PY__
import json, os, re, sys, uuid
argv = sys.argv[1:]
if argv[:1] == ["models"]:
    sys.stdout.write(open(os.environ["FAKE_AGY_MODELS"]).read())
    sys.exit(0)
prompt = argv[argv.index("-p") + 1]
conv = argv[argv.index("--conversation") + 1] if "--conversation" in argv else "conv-" + uuid.uuid4().hex[:6]
with open(os.environ["FAKE_AGY_LOG"], "a") as f:
    f.write(json.dumps({"argv": argv, "cwd": os.getcwd()}) + "\\n")
def step(i, st, **kw):
    print(json.dumps({"event": "step_update", "step_update": {"conversation_id": conv, "step_index": i,
                                                              "state": "DONE", "step_type": st, **kw}}), flush=True)
print(json.dumps({"event": "init", "conversation_id": conv, "init": {"cwd": os.getcwd()}}), flush=True)
if "<severity>" in prompt:
    step(1, "tool", tool_name="view_file", tool_info={"name": "view_file", "parameters": {"AbsolutePath": "x"}})
    text = open(os.environ["FAKE_AGY_REPORT"]).read()
    use = {"input_tokens": 1000, "output_tokens": 500, "thinking_tokens": 0, "cache_read_tokens": 2000}
else:
    for rel in re.findall(r"(pipeline/[\\w/]+/(?:plan_v\\d+|impl_report_v\\d+)\\.md)", prompt):
        if not os.path.exists(rel):
            os.makedirs(os.path.dirname(rel), exist_ok=True)
            open(rel, "w").write("# stub " + rel + "\\n")
    step(1, "tool", tool_name="write_to_file", tool_info={"name": "write_to_file", "parameters": {"TargetFile": "x"}})
    text = "готово"
    use = {"input_tokens": 2000, "output_tokens": 1000, "thinking_tokens": 0, "cache_read_tokens": 0}
step(2, "agent_response", text_delta=text)
print(json.dumps({"event": "result", "result": {"conversation_id": conv, "status": "SUCCESS", "response": text,
                                                 "duration_seconds": 1, "num_turns": 1, "usage": use}}), flush=True)
"""


def test_expert_series_end_to_end_through_agy_client(tmp_path: Path, monkeypatch):
    fake = FakeAgy(tmp_path, monkeypatch)
    fake.script.write_text(SMART_AGY.replace("__PY__", sys.executable), encoding="utf-8")
    report = tmp_path / "report.md"
    report.write_text(CHAIR_REPORT.replace("VERDICT: REVISE", "VERDICT: ACCEPT"), encoding="utf-8")
    monkeypatch.setenv("FAKE_AGY_REPORT", str(report))
    repo = _init_repo(tmp_path)
    td = _mk_task(repo)
    cfg = _xcfg(tmp_path, repo, **fake.cfg()["expert"])
    p = duo.Pipeline(cfg, "demo", mode="expert")
    p.run()                                                                  # план: исполнитель → проверяющий
    st = duo.load_json(td / "state.json")
    assert st["phase"] == "impl_pending" and st["mode"] == "expert"
    assert (st["executor_model"], st["executor_model_source"]) == ("gemini-4-neon-high", "config")
    assert st["executor_session"].startswith("conv-")
    assert st["spent_usd"] == pytest.approx((2000 * 3 + 1000 * 15) / 1e6 + (1000 * 4 + 500 * 20 + 2000 * 0.2) / 1e6)
    calls = fake.calls()
    ex_argv, rv_argv = calls[0]["argv"], calls[1]["argv"]
    assert ex_argv[:2] == ["--model", "gemini-4-neon-high"] and "--dangerously-skip-permissions" in ex_argv
    # проверяющий: пара флагов = «читай всё, не пиши в дерево» (дефолт после зонда 12.12.2026)
    assert rv_argv[:2] == ["--model", "claude-opus-5-5-thinking"]
    assert "--dangerously-skip-permissions" not in rv_argv and "--mode" not in rv_argv
    assert json.loads(rv_argv[rv_argv.index("--settings") + 1])["permissions"]["deny"] == list(at.REVIEWER_DENY_FILES)
    assert (td / "rev001_plan.md").read_text(encoding="utf-8").rstrip().endswith("VERDICT: ACCEPT")
    led = [json.loads(x) for x in (td / "transcripts" / "_usage.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [(r["role"], r["transport"], r["ok"]) for r in led] == [("executor", "agy", True), ("reviewer", "agy", True)]
    log = (td / "orchestrator.log").read_text(encoding="utf-8")
    assert "EXPERT: исполнитель: gemini-4-neon-high" in log and "МОДЕЛИ: исполнитель: gemini-4-neon-high" in log

    q = duo.Pipeline(cfg, "demo")                                            # код: режим и slug — из state
    q.run(force_continue=True)
    assert duo.load_json(td / "state.json")["phase"] == "done"
    impl_exec = [c["argv"] for c in fake.calls()[2:] if "--dangerously-skip-permissions" in c["argv"]][0]
    assert impl_exec[impl_exec.index("--conversation") + 1] == st["executor_session"]   # одна сессия на серию


def test_dashboard_data_knows_expert_series(tmp_path: Path):
    import dashboard_data as dd
    assert dd.Data.series_mode({"mode": "expert"}) == ("expert", False)
    assert dd.Data.series_mode({"mode": "bogus"}) == ("duo", True)


# ---------------------------------------------------------------------------
# Внешняя проверка (docs/EXPERT-HARNESS-REVIEW-REPORT.md): проверенные находки F1–F14
# ---------------------------------------------------------------------------


def test_translate_deny_claude_rules_to_agy_rules():
    """F3: `executor_deny` (синтаксис claude) → правила agy; непереводимое не теряется молча."""
    out, skipped = at.translate_deny(
        ["Bash(git push:*)", "Bash(rm -rf:*)", "Read(./.env)", "Read(secrets/**)", "Edit(/abs/dir/*)",
         "WebFetch(domain:evil.test)", "command(git reset)", "Bash", "Edit", "Edit(src/**/gen.py)", "Mystery(x)",
         "Bash(git push:*)"], "/base")
    assert out == ["command(git push)", "command(rm -rf)", "read_file(/base/.env)", "read_file(/base/secrets)",
                   "write_file(/abs/dir)", "read_url(evil.test)", "command(git reset)", "command(*)", "write_file(*)"]
    assert skipped == ["Edit(src/**/gen.py)", "Mystery(x)"]                  # глоб в середине пути — agy не понимает


def test_executor_gets_translated_deny_rules_in_settings(agy, tmp_path, capsys):
    cfg = agy.cfg(agy={"command": str(agy.script), "idle_min_sec": 5, "executor_deny": ["write_file(/abs/vault)"]})
    cfg["executor_deny"] = ["Bash(git push:*)", "Read(./.env)", "Edit(a/**/b.py)"]
    c = at.AgyClient(duo, cfg)
    c.call("п", mode="full", role="executor", model="gemini-4-neon-high", cwd=tmp_path, timeout=30)
    argv = agy.calls()[0]["argv"]
    st = json.loads(argv[argv.index("--settings") + 1])
    assert st["permissions"]["deny"] == ["command(git push)", f"read_file({tmp_path}/.env)", "write_file(/abs/vault)"]
    assert st["toolPermission"] == "always-proceed" and "--dangerously-skip-permissions" in argv
    assert "executor_deny 'Edit(a/**/b.py)' не переводится" in capsys.readouterr().out   # не молчим


def test_reviewer_access_profiles_shape_the_deny_rules(agy, tmp_path):
    """F2: профиль доступа проверяющего: files (строго), shell (эвристика), none (оркестратор не ограничивает)."""
    def deny_of(**ag) -> list[str] | None:
        n = len(agy.calls())
        c = client(agy, agy={"command": str(agy.script), "idle_min_sec": 5, **ag})
        c.call("п", mode="plan", role="reviewer", cwd=tmp_path, timeout=30)
        argv = agy.calls()[n]["argv"]
        return json.loads(argv[argv.index("--settings") + 1])["permissions"]["deny"] if "--settings" in argv else None
    files = deny_of()
    assert "command(*)" in files and "write_file(*)" in files and "mcp(*)" in files and "read_url(*)" in files
    shell = deny_of(reviewer_access="shell", reviewer_deny=["Read(.env)", "write_file(/x)"])
    assert "command(*)" not in shell and "command(rm)" in shell and "command(git push)" in shell
    assert "write_file(*)" in shell and f"read_file({tmp_path}/.env)" in shell and "write_file(/x)" in shell
    assert deny_of(reviewer_access="none") is None                            # без --settings вовсе


def test_slash_prefixed_prompt_cannot_run_as_cli_command(agy):
    """F7: `--disable-slash-commands` — всегда; промпт, начинающийся с `/`, не становится командой CLI."""
    client(agy).call("/plan сделай", mode="plan", role="reviewer", timeout=30)
    assert "--disable-slash-commands" in agy.calls()[0]["argv"]


def test_tokens_of_a_call_are_the_sum_of_its_steps_not_the_cumulative_result(agy, tmp_path):
    """F1: при --conversation result.usage накопительный за беседу — иначе каждый следующий вызов завышался."""
    agy.set_runs([ok_run("ок", conv="c1", usage=usage(1000, 500, 2000), res_usage=usage(5000, 2500, 8000),
                         num_turns=3)])
    c = client(agy)
    c.usage_log = tmp_path / "_usage.jsonl"
    _t, _s, cost = c.call("п", mode="full", role="executor", model="gemini-4-neon-high", resume_session="c1",
                          timeout=30)
    rec = json.loads(c.usage_log.read_text(encoding="utf-8"))
    assert rec["models"]["gemini-4-neon-high"]["in"] == 1000 and rec["usage_src"] == "steps"
    assert cost == pytest.approx((1000 * 3 + 500 * 15 + 2000 * 0.15) / 1e6)


def test_tokens_fall_back_to_cumulative_difference_without_step_usage(agy, tmp_path):
    first = ok_run("а", conv="c2", no_step_usage=True, usage=usage(1000, 500, 2000))
    second = ok_run("б", conv="c2", no_step_usage=True, usage=usage(3000, 1500, 6000), num_turns=2)
    agy.set_runs([first, second])
    c = client(agy)
    c.usage_log = tmp_path / "_usage.jsonl"
    c.call("п", mode="full", role="executor", model="gemini-4-neon-high", timeout=30)
    c.call("п", mode="full", role="executor", model="gemini-4-neon-high", resume_session="c2", timeout=30)
    recs = [json.loads(x) for x in c.usage_log.read_text(encoding="utf-8").splitlines()]
    assert [r["usage_src"] for r in recs] == ["result", "result_delta"]
    assert recs[1]["models"]["gemini-4-neon-high"]["in"] == 2000              # 3000 − 1000, а не 3000


def test_service_tools_are_not_counted_as_inspection(agy):
    """F8: планирование/сообщения/подагенты — не чтение репозитория (guard пустого ревью)."""
    agy.set_runs([ok_run("# rev\n\nVERDICT: ACCEPT\n", tool_names=["manage_task", "send_message", "read_file"])])
    c = client(agy)
    c.reset_call_stats()
    c.call("п", mode="plan", role="reviewer", timeout=30)
    assert c.take_call_stats() == {"tool_uses": 1, "tools": {"read_file": 1}}


def test_denied_actions_with_empty_response_stop_with_exact_reason(agy):
    """Запрос разрешения в headless не обслуживается: ход оборван пустым ответом — повторять бессмысленно."""
    agy.set_runs([ok_run("", denied=[{"action": "run_command", "display_name": "git status"}])])
    with pytest.raises(duo.EnvironmentProblem, match="запросил разрешение \\(run_command\\)"):
        client(agy).call("п", mode="plan", role="reviewer", timeout=30)


def test_env_error_in_stderr_is_environment_problem_not_transport(agy):
    agy.set_runs([{"events": [], "exit": 1, "stderr": "authentication required: run agy login"}])
    with pytest.raises(duo.EnvironmentProblem, match="agy отказал в запуске"):
        client(agy).call("п", mode="plan", role="reviewer", timeout=30)


def test_quota_exhaustion_is_read_from_usage_and_becomes_a_429_with_reset(agy):
    """F4: квота подписки — по `agy usage --json`, а не по тексту ошибки; результат понимает классификатор."""
    import datetime as dt
    agy.set_usage(("5h", 0.0, "2026-12-14T10:30:00Z"), ("weekly", 0.6, "2026-12-20T00:00:00Z"))
    agy.set_runs([ok_run("", status="ERROR", error="rate limit exceeded")])
    c = client(agy)
    text, _sid, _cost = c.call("п", mode="plan", role="reviewer", timeout=30)
    meta = c.take_call_meta()
    assert text.startswith("API Error: 429 usage limit reached") and meta["api_error_status"] == 429
    assert duo.is_quota_text(text) and duo.classify_failure(text, meta) == "quota"
    want = dt.datetime(2026, 12, 14, 10, 30, tzinfo=dt.UTC).timestamp()
    assert duo.parse_quota_reset(text) == want                                # окно «5h» исчерпано → его сброс
    # квота в норме — это обычный транзиент, а не «ждать до сброса»
    agy.set_usage(("5h", 0.5, "2026-12-14T10:30:00Z"))
    agy.set_runs([ok_run("", status="ERROR", error="HTTP 429: rate limit exceeded")])
    text2, _s2, _c2 = client(agy).call("п", mode="plan", role="reviewer", timeout=30)
    assert not duo.is_quota_text(text2) and duo.classify_failure(text2, {"api_error_status": 429}) == "transient"
    # `agy usage` недоступен — квота неизвестна, ошибка отдаётся как есть
    agy.usage_file.unlink()
    agy.set_runs([ok_run("", status="ERROR", error="rate limit exceeded")])
    text3, _s3, _c3 = client(agy).call("п", mode="plan", role="reviewer", timeout=30)
    assert not duo.is_quota_text(text3)


EXHAUSTED = (("5h", 0.0, "2026-12-14T10:30:00Z"), ("weekly", 0.6, "2026-12-20T00:00:00Z"))


def _is_quota_429(text: str, meta: dict) -> bool:
    return (text.startswith("API Error: 429 usage limit reached") and meta["api_error_status"] == 429
            and duo.classify_failure(text, meta) == "quota")


def test_quota_exhaustion_is_recognised_when_agy_dies_without_a_result_event(agy):
    """Дыра «b»: CLI упёрся в окно и упал без result-события (текст ошибки — не про квоту): раньше это
    транспортный сбой с тремя платными повторами, теперь — остановка по квоте с временем сброса."""
    import datetime as dt
    agy.set_usage(*EXHAUSTED)
    agy.set_runs([{"events": [], "exit": 1, "stderr": "boom: connection reset by peer"}])
    c = client(agy)
    text, _sid, _cost = c.call("п", mode="plan", role="reviewer", timeout=30)
    assert _is_quota_429(text, c.take_call_meta())
    assert duo.parse_quota_reset(text) == dt.datetime(2026, 12, 14, 10, 30, tzinfo=dt.UTC).timestamp()
    # окно в порядке — прежний транспортный сбой (повторы уместны)
    agy.set_usage(("5h", 0.5, "2026-12-14T10:30:00Z"))
    with pytest.raises(duo.ClaudeTransportError, match=r"без result-события \(rc=1\): boom"):
        client(agy).call("п", mode="plan", role="reviewer", timeout=30)


def test_quota_exhaustion_is_recognised_on_idle_kill(agy, monkeypatch):
    """Дыра «b»: при исчерпанном окне CLI молчит до отсечки по тишине — это квота, а не «таймаут неактивности»."""
    monkeypatch.setattr(duo, "TRANSPORT_POLL_SEC", 0.05)
    run = ok_run()
    run["events"] = run["events"][:1]
    run["sleep"] = 30
    agy.set_usage(*EXHAUSTED)
    agy.set_runs([run])
    c = client(agy, agy={"command": str(agy.script), "idle_min_sec": 0.3})
    text, _sid, _cost = c.call("п", mode="plan", role="reviewer", timeout=0)
    assert _is_quota_429(text, c.take_call_meta()) and "тишина потока" in text


@pytest.mark.parametrize("run", [
    ok_run("", status="ERROR", error=""),                                       # ERROR без текста ошибки
    ok_run("", status="ERROR", error="internal error"),                         # текст не про квоту
    ok_run("", status="WAITING"),                                               # пустой ответ, статус не ERROR
], ids=["error-empty", "error-unrelated", "waiting"])
def test_quota_exhaustion_decides_by_usage_snapshot_not_by_error_wording(agy, run):
    agy.set_usage(*EXHAUSTED)
    agy.set_runs([run])
    c = client(agy)
    text, _sid, _cost = c.call("п", mode="plan", role="reviewer", timeout=30)
    assert _is_quota_429(text, c.take_call_meta())


def test_exhausted_window_without_reset_time_stops_honestly_without_a_fake_label(agy):
    """Замер 14.12.2026 на настоящем `agy`: у исчерпанного окна `5h` поле `reset_time` пусто. Текст не должен
    кончаться пустым «reset at » — пайплайн остановится как «время сброса не названо» (решает человек), а в
    журнале предполёта скажет об этом словами. Если исчерпано и окно с меткой (weekly) — берётся она."""
    doc = {"command": {"data": {"groups": [{
        "name": "Claude + GPT-OSS", "description": "Models: Claude Opus 5.5",
        "buckets": [{"window": "5h", "name": "5h", "remaining_fraction": 0.0}]}]}}}
    agy.usage_file.write_text(json.dumps(doc), encoding="utf-8")
    agy.set_runs([{"events": [], "exit": 1, "stderr": "boom"}])
    c = client(agy)
    text, _sid, _cost = c.call("п", mode="plan", role="reviewer", timeout=30)
    meta = c.take_call_meta()
    assert _is_quota_429(text, meta) and "reset at" not in text and "не назвал время сброса" in text
    assert duo.parse_quota_reset(text) is None
    assert "agy не назвал время сброса" in client(agy).quota_lines()[0]
    agy.set_usage(("5h", 0.0, ""), ("weekly", 0.0, "2026-12-19T16:46:49Z"))
    text2, _s2, _c2 = client(agy).call("п", mode="plan", role="reviewer", timeout=30)
    assert "окно 5h, weekly исчерпано" in text2 and "reset at 2026-12-19T16:46:49Z" in text2


def test_env_error_wins_over_exhausted_quota(agy):
    """Вход в аккаунт сломан — это окружение (повтор бесполезен, ждать сброса тоже): проверка квоты не перебивает."""
    agy.set_usage(*EXHAUSTED)
    agy.set_runs([{"events": [], "exit": 1, "stderr": "authentication required: run agy login"}])
    with pytest.raises(duo.EnvironmentProblem, match="agy отказал в запуске"):
        client(agy).call("п", mode="plan", role="reviewer", timeout=30)


def test_parse_usage_and_quota_lines(agy):
    groups = at.parse_usage("[route] noise\n" + json.dumps({"command": {"data": {"groups": [{
        "name": "G", "description": "Models: A, B", "buckets": [
            {"window": "5h", "name": "x", "remaining_fraction": 0.4, "reset_time": "2026-12-14T10:30:00Z"}]}]}}}))
    assert groups[0]["models"] == ["A", "B"] and groups[0]["buckets"][0]["remaining"] == 0.4
    assert at.parse_usage("мусор") is None and at.parse_usage('{"command": {}}') is None
    agy.set_usage(("5h", 0.4, "2026-12-14T10:30:00Z"), ("weekly", 0.0, "2026-12-20T00:00:00Z"))
    lines = client(agy).quota_lines()
    assert lines == ["квота «Claude + GPT-OSS»: 5h 40%, weekly 0% — ИСЧЕРПАНО до 2026-12-20T00:00:00Z"]
    agy.usage_file.unlink()
    assert client(agy).quota_lines() == []                                    # квота неизвестна — тихо


@pytest.mark.parametrize("text, want_utc", [
    ("Your limit will reset at 2026-12-14T10:30:00Z", (2026, 12, 14, 10, 30)),
    ("reset at 2026-12-14T10:30:00.123456Z", (2026, 12, 14, 10, 30)),
    ("reset at 2026-12-14 18:30:00 +08:00", (2026, 12, 14, 10, 30)),
    ("reset at 2026-12-14T05:30:00-0500", (2026, 12, 14, 10, 30)),
    ("reset at 2026-12-14 18:30:00", (2026, 12, 14, 10, 30)),                  # прежний формат: пояс провайдера (+8)
    ("reset at 2026-12-14 18:30:00 Zone", (2026, 12, 14, 10, 30)),             # «Z» из слова — не пояс
])
def test_parse_quota_reset_understands_explicit_timezone(text, want_utc):
    import datetime as dt
    assert duo.parse_quota_reset(text) == dt.datetime(*want_utc, tzinfo=dt.UTC).timestamp()


TREE_AGY = """#!__PY__
import json, os, subprocess, sys, time
argv = sys.argv[1:]
if argv[:1] == ["models"]:
    sys.stdout.write(open(os.environ["FAKE_AGY_MODELS"]).read())
    sys.exit(0)
if argv[:1] == ["usage"]:        # после отсечки по тишине транспорт сверяется с квотой: `agy usage` недоступен
    sys.exit(1)
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
open(os.environ["FAKE_AGY_CHILD"], "w").write(str(child.pid))
print(json.dumps({"event": "init", "conversation_id": "c", "init": {}}), flush=True)
time.sleep(120)
"""


def _pid_alive(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except OSError:
        return False
    return state not in ("Z", "X")


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="нужен /proc")
def test_idle_kill_takes_the_whole_process_tree(agy, tmp_path, monkeypatch):
    """F6: обёртка оператора без exec порождает `agy` как потомка — убитый по тишине вызов не должен оставлять
    сироту, который продолжит править дерево рядом с повтором."""
    monkeypatch.setattr(duo, "TRANSPORT_POLL_SEC", 0.05)
    agy.script.write_text(TREE_AGY.replace("__PY__", sys.executable), encoding="utf-8")
    pidfile = tmp_path / "child.pid"
    monkeypatch.setenv("FAKE_AGY_CHILD", str(pidfile))
    c = client(agy, agy={"command": str(agy.script), "idle_min_sec": 0.5})
    with pytest.raises(duo.ClaudeTransportError, match="таймаут неактивности"):
        c.call("п", mode="plan", role="reviewer", timeout=0)
    pid = int(pidfile.read_text())
    import time
    for _ in range(40):
        if not _pid_alive(pid):
            break
        time.sleep(0.1)
    assert not _pid_alive(pid)


def test_expert_config_new_keys_are_validated():
    bad = {"agy": {"reviewer_access": "all", "executor_deny": "x", "reviewer_deny": [1], "usage_timeout_sec": 0}}
    problems = duo.guard_config_problems({"expert": bad})
    for needle in ("reviewer_access", "executor_deny", "reviewer_deny", "usage_timeout_sec"):
        assert any(needle in p for p in problems), (needle, problems)


def _expert_pipeline(tmp_path: Path, **expert) -> duo.Pipeline:
    tmp_path.mkdir(parents=True, exist_ok=True)
    repo = _init_repo(tmp_path)
    _mk_task(repo)
    return duo.Pipeline(_xcfg(tmp_path, repo, **expert), "demo", mode="expert")


def test_expert_limit_retry_lowers_the_reviewer_effort_from_expert_section(tmp_path: Path):
    """F5: повтор после output_limit у expert опирается на expert.reviewer.effort, а не на профиль claude."""
    p = _expert_pipeline(tmp_path, reviewer={"effort": "high"})
    assert p._new_reviewer()._limit_retry_extra("expert") == {"effort": "medium"}
    low = _expert_pipeline(tmp_path / "x", reviewer={"effort": "low"})
    assert low._new_reviewer()._limit_retry_extra("expert") == {"effort": "low"}


def test_expert_stub_retry_wording_is_free_of_claude_specifics(tmp_path: Path):
    """F11: у agy нет ExitPlanMode/plan-файла и блока STANCE — в повторе expert о них речи быть не должно."""
    p = _expert_pipeline(tmp_path)
    suffix = p._new_reviewer()._stub_retry_suffix()
    assert "ExitPlanMode" not in suffix and "STANCE" not in suffix and "VERDICT" in suffix
    d = duo.Pipeline(p.cfg, "demo", mode="duo")
    assert "ExitPlanMode" in d._new_reviewer()._stub_retry_suffix()           # прежние режимы не затронуты


@pytest.mark.parametrize("access, needle", [("files", "только чтение файлов"), ("shell", "shell-команды для чтения")])
def test_expert_prompt_tells_the_reviewer_what_access_it_has(tmp_path: Path, access, needle):
    """F12/F14: промпт честно описывает доступ проверяющего; «none» — секции доступа нет."""
    p = _expert_pipeline(tmp_path / access, agy={"reviewer_access": access})
    p.t = ExpertTransport()
    p.run()
    prompt = p.t.reviewer_prompts[0]
    assert "<access>" in prompt and needle in prompt.split("<access>", 1)[1].split("</access>", 1)[0]
    q = _expert_pipeline(tmp_path / "none", agy={"reviewer_access": "none"})
    q.t = ExpertTransport()
    q.run()
    assert "<access>" not in q.t.reviewer_prompts[0]


def test_selftest_expert_pings_both_models_through_agy(tmp_path: Path, agy, capsys):
    """F13: `selftest --mode expert` проверяет стек agy (предполёт, права, квота, пинг обеих моделей)."""
    repo = _init_repo(tmp_path)
    cfg = _xcfg(tmp_path, repo, **agy.cfg()["expert"])
    agy.set_usage(("5h", 0.9, "2026-12-14T10:30:00Z"))
    agy.set_runs([ok_run("PONG")])
    duo.cmd_selftest_expert(cfg, None)
    out = capsys.readouterr().out
    assert "SELFTEST OK (expert)" in out and "транспорт [gemini-4-neon-high]" in out
    assert "транспорт [claude-opus-5-5-thinking]" in out and "квота «Claude + GPT-OSS»: 5h 90%" in out
    agy.set_runs([ok_run("не то")])
    with pytest.raises(AssertionError, match="не ответила PONG"):
        duo.cmd_selftest_expert(cfg, None)


def _agy_transcript(brain: Path, conv: str, calls: list[tuple[str, dict]]) -> Path:
    d = brain / conv / ".system_generated" / "logs"
    d.mkdir(parents=True)
    f = d / "transcript_full.jsonl"
    rows = [{"step_index": i * 2 + 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-13T08:26:10Z",
             "tool_calls": [{"name": n, "args": a}]} for i, (n, a) in enumerate(calls)]
    rows.insert(0, {"step_index": 0, "type": "USER_INPUT", "content": "промпт"})      # без tool_calls — пропуск
    f.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    return f


def test_audit_reads_agy_conversation_log_and_applies_the_same_rules(tmp_path: Path, capsys):
    """`duo audit` для серии expert: журнал беседы agy → правила deny_bash/deny_read/write_zones те же, что у claude."""
    import argparse

    import audit_cmd
    brain = tmp_path / "brain"
    _agy_transcript(brain, "conv-A", [
        ("run_command", {"CommandLine": "git push origin main"}),
        ("read_file", {"Path": "/repo/.env"}),
        ("write_file", {"Path": "/repo/src/new.py", "Content": "x = 1\n"}),
        ("edit_file", {"Path": "/elsewhere/a.txt", "Target": "a", "Replacement": "b"}),
        ("write_file", {"Path": "/repo/pipeline/demo/plan_v1.md", "Content": "# план"}),
        ("search_web", {"query": "q"}),
    ])
    cfg = {"expert": {"agy": {"brain_dir": str(brain)}}, "claude_config_dir": str(tmp_path / "нет"),
           "audit": {"deny_bash": ["git push"], "deny_read": ["\\.env$"], "write_zones": ["pipeline/{task}/", "src/"]}}
    state = {"mode": "expert", "executor_session": "conv-A", "executor_sessions": ["conv-A", "conv-lost"]}
    rc = audit_cmd.cmd_audit(cfg, argparse.Namespace(task="demo", json=True), tmp_path, Path("/repo"), state)
    out = json.loads(capsys.readouterr().out)
    assert rc == 1 and out["missing"] == ["conv-lost"]
    assert out["tools"] == {"run_command": 1, "read_file": 1, "write_file": 2, "edit_file": 1, "search_web": 1}
    kinds = sorted((f["kind"], f["tool"], f["subject"]) for f in out["findings"])
    assert kinds == [("bash", "run_command", "git push origin main"), ("read", "read_file", "/repo/.env"),
                     ("write", "edit_file", "/elsewhere/a.txt")]
    # нет бесед — «чисто» не утверждается
    rc2 = audit_cmd.cmd_audit(cfg, argparse.Namespace(task="demo", json=True), tmp_path, Path("/repo"),
                              {"mode": "expert", "executor_session": "conv-none"})
    assert rc2 == 2 and "журналы сессий не найдены" in json.loads(capsys.readouterr().out)["error"]
    assert duo.guard_config_problems({"expert": {"agy": {"brain_dir": ""}}})


def test_shipped_config_json_mirrors_expert_defaults():
    """config.json (слой инструмента) и DEFAULTS описывают одну секцию expert: расхождение — тихая смена поведения."""
    shipped = json.loads((Path(duo.__file__).parent / "config.json").read_text(encoding="utf-8"))["expert"]
    shipped.pop("_comment", None)
    assert shipped == duo.DEFAULTS["expert"]
