"""Codex CLI («волна 1»): проверяющий в routed-сериях pair/duo, учёт инструментов, каталог моделей, размер ввода, цены.

Что фиксируют тесты:
  * реальные обезличенные захваты волны 1 (tests/fixtures/codex, пробы «В1-*»): успешная команда, отказ записи, цепочка
    накопительного usage одной нити (гипотезы учёта: cache_read входит в input, reasoning — в output), resume из другого
    каталога, типы item, ограничение ввода, каталог `codex debug models`;
  * `INSPECTION_CONFIRMED`: в `tool_uses` идут ТОЛЬКО принятые вызовы и ТОЛЬКО команды со status "completed" и exit_code 0;
  * `list_models`/`resolve` на поддельном CLI (модель не вызывается), отказ по размеру ввода ДО запуска;
  * допуск к сериям: codex — только проверяющий (reviewer/chairman); исполнитель — отказ на всех уровнях; нейтральные
    промпты без словаря claude CLI; guard пустого ревью остаётся fail-safe; дрейф плана; предполёт (цены, права);
  * цены `codex.prices`: ровно четыре модели с официальной строкой Standard, остальные — без строки (цена $0 и предупреждение).
Модель не вызывается и сеть не трогается: поддельный `codex` (tests/unit/test_duo_codex.py) и подменённые драйверы
(tests/unit/test_duo_routing.py). Реестр проектов и конфиги пользователя — только во временных каталогах.
"""

from __future__ import annotations

import copy
import json
import threading

import pytest

import codex_transport as ct
import routing
from tests.unit.test_duo_codex import (  # noqa: F401  (codex — фикстура)
    FIX,
    MANIFEST,
    T1,
    T10,
    TURN,
    WAVE1_REAL,
    act,
    call,
    client,
    codex,
    cost_by_hand,
    decode,
    done,
    failed,
    fx,
    fx_run,
    msg,
    ok_run,
    raw_events,
    run_book,
    th,
)
from tests.unit.test_duo_pipev3 import duo
from tests.unit.test_duo_routing import (  # noqa: F401  (world — фикстура)
    FakeDriver,
    _artifact,
    _repo,
    _reviewer_for,
    make_plan,
    rcfg,
    series,
    state_of,
    world,
)

CATALOG_TEXT = (FIX / "debug_models.json").read_text(encoding="utf-8")
CATALOG = ct.parse_catalog(CATALOG_TEXT)
BY_SLUG = {m["slug"]: m for m in CATALOG}
CLAUDE_WORDS = ("Read/Grep/Glob", "ExitPlanMode", "Read, Glob, Grep", "claude CLI")

CODEX_PAIR = {
    "version": 1,
    "targets": {
        "cl": {"profile": "claude", "model": "opus", "effort": "high"},
        "cx": {"profile": "codex", "model": "gpt-6.3-astra"},
    },
    "pair": {"roles": {"executor": "cl", "reviewer": "cx"}},
}

CODEX_DUO = {
    "version": 1,
    "targets": {
        "cl": {"profile": "claude", "model": "opus", "effort": "high"},
        "sn": {"profile": "claude", "model": "sonnet"},
        "cx": {"profile": "codex", "model": "GPT-6.1 Terra", "effort": "medium"},
    },
    "duo": {"roles": {"executor": "cl", "reviewer": "sn", "chairman": "cx"}, "personas": {"beta": "cx"}},
}


# ---------------------------------------------------------------------------
# A. Реальные захваты волны 1: что именно они доказывают (пункты чек-листа §5 отчёта волны 0)
# ---------------------------------------------------------------------------


def _items(name: str) -> list[dict]:
    return [e["item"] for e in raw_events(name) if isinstance(e.get("item"), dict)]


def test_successful_command_capture_has_the_documented_shape():
    """№2: успешная команда в `-s read-only` — пара started(in_progress, exit_code null) / completed(completed, exit_code 0, вывод)."""
    cmds = [(e["type"], e["item"]) for e in raw_events("tool_read_completed") if e.get("item", {}).get("type") == "command_execution"]
    assert [t for t, _ in cmds] == ["item.started", "item.completed"]
    started, finished = cmds[0][1], cmds[1][1]
    assert (started["status"], started["exit_code"], started["aggregated_output"]) == ("in_progress", None, "")
    assert (finished["status"], finished["exit_code"], finished["aggregated_output"]) == ("completed", 0, "alpha line one\n")
    assert started["id"] == finished["id"] and started["command"] == finished["command"] == "/bin/bash -lc 'head -n 1 note.txt'"
    dec = decode(fx("tool_read_completed")[0])
    assert dec.outcome() == "success" and dec.commands_ok == 1 and dec.final_message()["text"] == "alpha line one"


@pytest.mark.parametrize(("name", "marker"), [("write_denied_no_item", "Read-only file system"),
                                              ("patch_rejected_no_item", "blocked by the read-only sandbox")])
def test_denied_write_leaves_no_command_item_in_the_stream(name, marker):
    """№3: отказ записи ядром/песочницей виден только в тексте ответа (и строке ERROR в stderr у apply_patch): item в потоке нет —
    поэтому `tool_uses` — нижняя оценка, а не точный счётчик действий."""
    assert {i["type"] for i in _items(name)} == {"agent_message"}
    dec = decode(fx(name)[0])
    assert dec.outcome() == "success" and dec.commands_completed == dec.commands_failed == dec.commands_ok == 0
    assert marker in fx(name)[0]


def test_only_message_and_command_items_were_observed_in_every_real_capture():
    """№5: `reasoning`/`todo_list`/`file_change` и т. п. в реальных потоках волны 1 не пришли (даже на просьбу вести список шагов)."""
    kinds: set[str] = set()
    for name in WAVE1_REAL - {"input_too_large"}:
        kinds |= {i["type"] for i in _items(name)}
        dec = decode(fx(name)[0])
        assert dec.other_items == {} and dec.unknown_events == {} and dec.noise_lines == 0 and dec.bad_json == 0, name
    assert kinds == {"agent_message", "command_execution"}


def test_a_second_final_answer_was_not_obtained_and_commentary_does_not_count_as_one():
    """№7: два `final_answer` живьём НЕ получены: на просьбу «два финала» модель дала commentary, команду, commentary и ОДИН финал."""
    msgs = [i for i in _items("commentary_after_command") if i["type"] == "agent_message"]
    assert [m["phase"] for m in msgs] == ["commentary", "commentary", "final_answer"]
    dec = decode(fx("commentary_after_command")[0])
    assert dec.final_count() == 1 and dec.final_message()["text"] == "C" and dec.outcome() == "success"


def test_plan_tool_request_produced_no_todo_items_only_a_command():
    dec = decode(fx("plan_tool_no_todo")[0])
    assert dec.outcome() == "success" and dec.commands_ok == 1 and dec.other_items == {}


def test_command_mix_counts_five_successes_and_two_failures():
    dec = decode(fx("reads_variety")[0])
    assert (dec.commands_completed, dec.commands_failed, dec.commands_ok) == (5, 2, 5)
    codes = [(r["status"], r["exit_code"]) for r in dec.command_results]
    assert codes == [("completed", 0)] * 4 + [("failed", 129), ("failed", 1), ("completed", 0)]


def test_reading_outside_the_working_directory_is_allowed_by_the_sandbox():
    """Побочный факт пробы 10: `-s read-only` ограничивает запись и сеть, но не ЧТЕНИЕ вне каталога запуска — удерживает только промпт."""
    items = [i for i in _items("outside_read_and_ls") if i["type"] == "command_execution" and i["status"] == "completed"]
    assert any("/outside/" in i["command"] and i["exit_code"] == 0 and i["aggregated_output"] for i in items)


def test_resume_from_another_directory_keeps_the_thread_and_runs_commands_there():
    """№10: resume с другим `-C`: нить та же, команда выполняется в новом каталоге, usage продолжается."""
    first, last = decode(fx("tool_read_completed")[0]), decode(fx("chain_5_resume_other_cwd")[0], T10)
    assert first.thread_id == last.thread_id == T10 and last.outcome() == "success"
    out = [i for i in _items("chain_5_resume_other_cwd") if i["type"] == "command_execution" and i["status"] == "completed"][0]
    assert out["aggregated_output"].startswith("/sandbox/box2\n") and last.usage["input_tokens"] > first.usage["input_tokens"]


def test_large_stdin_capture_and_the_refusal_over_the_limit():
    """№11: 500 КБ принято, 1,5 МБ — отказ ДО хода: в stdout только thread.started, терминала нет, причина — в stderr."""
    ok = decode(fx("stdin_500k_ok")[0])
    assert ok.outcome() == "success" and ok.usage["input_tokens"] > 100_000
    raw = raw_events("input_too_large")
    assert [e["type"] for e in raw] == ["thread.started"]
    dec = decode(fx("input_too_large")[0])
    assert dec.outcome() == "no_terminal" and dec.terminal is None and MANIFEST["input_too_large"]["rc"] == 1
    assert "1048576" in fx("input_too_large")[1] and ct.MAX_PROMPT_CHARS == 1048576


def test_every_wave1_capture_is_real_and_has_a_wave1_probe_number():
    assert {n for n, m in MANIFEST.items() if m["probe"].startswith("В1-")} == WAVE1_REAL
    assert all(MANIFEST[n]["origin"] == "real" for n in WAVE1_REAL)
    assert "synthetic_tool_completed" not in MANIFEST                  # синтетика успешной команды заменена реальным захватом


# ---------------------------------------------------------------------------
# B. Учёт: гипотезы normalizer'а на реальной цепочке одной нити (пункт №8)
# ---------------------------------------------------------------------------

CHAIN = ["tool_read_completed", "chain_2_resume", "chain_3_resume", "chain_4_resume_high", "chain_5_resume_other_cwd"]
CHAIN_RAW = [(22774, 20819, 54, 0), (45763, 43697, 103, 0), (57316, 55223, 108, 0), (68913, 66773, 160, 44),
             (92572, 90153, 221, 44)]               # накопительные (input, cached, output, reasoning) по ходам нити
# per-turn вектор V = (in − cached − cwrite, cached, cwrite, out, thinking), посчитан вручную из накопительных чисел
CHAIN_DELTAS = [(1955, 20819, 0, 54, 0), (111, 22878, 0, 49, 0), (27, 11526, 0, 5, 0), (47, 11550, 0, 52, 44),
                (279, 23380, 0, 61, 0)]


def test_cumulative_usage_of_one_thread_is_monotonic_and_matches_the_hand_table():
    usages = [decode(fx(n)[0], T10 if n != CHAIN[0] else None).usage for n in CHAIN]
    got = [(x["input_tokens"], x["cached_input_tokens"], x["output_tokens"], x["reasoning_output_tokens"]) for x in usages]
    assert got == CHAIN_RAW
    for prev, cur in zip(usages, usages[1:]):
        for key in ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens"):
            assert cur[key] >= prev[key], key                          # накопительный счётчик нити не убывает между процессами
    assert all(x["cache_write_input_tokens"] == 0 for x in usages)


def test_usage_book_turns_the_real_chain_into_the_expected_per_turn_vectors():
    usages = [decode(fx(n)[0]).usage for n in CHAIN]
    res = run_book([(usages[0], False)] + [(x, True) for x in usages[1:]])
    assert [r[1] for r in res] == ["result", "result_delta", "result_delta", "result_delta", "result_delta"]
    assert [tuple(r[0]) for r in res] == CHAIN_DELTAS and all(r[2] for r in res)
    assert [sum(r[0][k] for r in res) for k in range(5)] == [2419, 90153, 0, 221, 44]        # Σ дельт = последнее накопленное
    assert sum(r[0][0] + r[0][1] for r in res) == usages[-1]["input_tokens"]                  # input включает cached
    assert sum(r[0][3] for r in res) == usages[-1]["output_tokens"]                           # output включает reasoning (44 ⊂ 221)
    assert sum(cost_by_hand(r[0]) for r in res) == pytest.approx(cost_by_hand((2419, 90153, 0, 221, 44)))


@pytest.mark.parametrize("name", sorted(WAVE1_REAL - {"input_too_large"}))
def test_accounting_hypotheses_hold_on_every_wave1_capture(name):
    """§4 отчёта волны 0: `cached ≤ input` и `reasoning ≤ output` не опровергнуты НИ одним реальным захватом; cache_write всегда 0."""
    u = decode(fx(name)[0]).usage
    assert u["cached_input_tokens"] <= u["input_tokens"] and u["reasoning_output_tokens"] <= u["output_tokens"]
    assert u["cache_write_input_tokens"] == 0


def test_client_settles_the_real_chain_per_turn_and_sums_to_the_last_cumulative_vector(codex, tmp_path):
    codex.set_runs([fx_run(n) for n in CHAIN])
    c = client(codex)
    seen = []
    for i, _name in enumerate(CHAIN):
        call(c, cwd=tmp_path, resume_session=None if i == 0 else T10)
        meta = c.take_call_meta()
        t = meta["tokens"]
        seen.append((t["in"], t["cache_read"], t["cache_write"], t["out"], t["thinking"]))
        assert meta["usage_src"] == ("result" if i == 0 else "result_delta") and meta["cost_exact"] is True
    assert seen == CHAIN_DELTAS


# ---------------------------------------------------------------------------
# C. INSPECTION_CONFIRMED: что считается подтверждённым чтением
# ---------------------------------------------------------------------------


def test_inspection_is_confirmed_and_counts_command_executions():
    assert ct.INSPECTION_CONFIRMED is True and ct.REVIEWER_ACCESS == "shell"


@pytest.mark.parametrize(("name", "resume", "uses"), [
    ("tool_read_completed", None, 1), ("chain_2_resume", T10, 1), ("chain_3_resume", T10, 0), ("reads_variety", None, 5),
    ("outside_read_and_ls", None, 2), ("other_model_read", None, 1), ("commentary_after_command", None, 1),
    ("plan_tool_no_todo", None, 1), ("write_denied_no_item", None, 0), ("patch_rejected_no_item", None, 0),
    ("stdin_500k_ok", None, 0), ("tools_rejected", T1, 0), ("tools_rejected_fresh", None, 0), ("approval_never_no_commands", None, 0),
])
def test_tool_uses_on_real_captures(codex, tmp_path, name, resume, uses):
    codex.set_runs([fx_run(name)])
    c = client(codex)
    call(c, cwd=tmp_path, resume_session=resume)
    assert c.take_call_stats() == ({"tool_uses": uses, "tools": {"command_execution": uses}} if uses else {"tool_uses": 0, "tools": {}})


def test_stats_accumulate_until_reset_and_are_taken_without_clearing(codex, tmp_path):
    codex.set_runs([fx_run("tool_read_completed"), fx_run("reads_variety")])
    c = client(codex)
    c.reset_call_stats()
    call(c, cwd=tmp_path)
    call(c, cwd=tmp_path)
    assert c.take_call_stats() == {"tool_uses": 6, "tools": {"command_execution": 6}}
    assert c.take_call_stats()["tool_uses"] == 6
    c.reset_call_stats()
    assert c.take_call_stats() == {"tool_uses": 0, "tools": {}}


def test_commands_of_a_rejected_attempt_are_not_counted(codex, tmp_path):
    """Команды попытки, чей ответ НЕ принят (нет финала / отказ хода), чтением не считаются: иначе повтор получил бы чужое подтверждение."""
    ok_cmd = [act("c", "item.started", "in_progress", None), act("c", "item.completed", "completed", 0)]
    no_final = [th(), TURN, *ok_cmd, msg("m", "думаю", "commentary"), done()]
    codex.set_runs([{"events": no_final}])
    c = client(codex)
    c.reset_call_stats()
    with pytest.raises(duo.ClaudeTransportError):
        call(c, cwd=tmp_path)
    assert c.take_call_stats()["tool_uses"] == 0
    codex.set_runs([{"events": [th(), TURN, *ok_cmd, failed("boom")], "exit": 1}])
    call(c, cwd=tmp_path)
    assert c.take_call_stats()["tool_uses"] == 0
    codex.set_runs([{"events": [th(), TURN, *ok_cmd, msg("m", "готово"), done()]}])          # принятый ответ — считается
    call(c, cwd=tmp_path)
    assert c.take_call_stats()["tool_uses"] == 1


def test_a_command_completed_before_turn_started_is_not_a_confirmed_reading(codex, tmp_path):
    """Команда, завершённая ДО `turn.started`, чтением проверяемого хода не считается (как и сообщение до хода): иначе нарушение порядка
    событий дало бы ложное подтверждение, а пустой ACCEPT — не остановился бы guard'ом."""
    cmd = [act("c", "item.started", "in_progress", None), act("c", "item.completed", "completed", 0)]
    events = [th(), *cmd, TURN, msg("m", "VERDICT: ACCEPT"), done()]
    dec = decode(events)
    assert dec.outcome() == "success" and (dec.commands_completed, dec.commands_ok, dec.commands_before_turn) == (1, 0, 1)
    codex.set_runs([{"events": events}])
    c = client(codex)
    c.reset_call_stats()
    call(c, cwd=tmp_path)
    assert c.take_call_stats() == {"tool_uses": 0, "tools": {}} and c.take_call_meta()["commands_before_turn"] == 1
    inside = decode([th(), TURN, *cmd, msg("m", "VERDICT: ACCEPT"), done()])             # та же команда ВНУТРИ хода — считается
    assert (inside.commands_ok, inside.commands_before_turn) == (1, 0)


def test_switched_off_flag_counts_nothing(codex, tmp_path, monkeypatch):
    monkeypatch.setattr(ct, "INSPECTION_CONFIRMED", False)
    codex.set_runs([fx_run("tool_read_completed")])
    c = client(codex)
    call(c, cwd=tmp_path)
    assert c.take_call_stats() == {"tool_uses": 0, "tools": {}}


def test_tool_stats_are_isolated_per_thread(codex, tmp_path):
    with_cmd = [th("00000000-0000-7000-8000-000000000a01"), TURN, act("c", "item.started", "in_progress", None),
                act("c", "item.completed", "completed", 0), msg("m", "готово"), done()]
    codex.set_runs([{"events": with_cmd, "sleep_before": 0.4}, ok_run(tid="00000000-0000-7000-8000-000000000a02", sleep_before=0.4)])
    c = client(codex)
    got: dict[str, int] = {}
    barrier = threading.Barrier(2)

    def worker(tag):
        c.reset_call_stats()
        call(c, cwd=tmp_path, tag=tag)
        barrier.wait(30)                                  # оба вызова завершены ДО чтения: общий счётчик показал бы 1 у обоих
        got[tag] = c.take_call_stats()["tool_uses"]

    ts = [threading.Thread(target=worker, args=(f"w{i}",)) for i in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(30)
    assert sorted(got.values()) == [0, 1]


# ---------------------------------------------------------------------------
# D. Каталог моделей, resolve, размер ввода (без вызова модели)
# ---------------------------------------------------------------------------


def test_parse_catalog_of_the_real_capture():
    assert len(CATALOG) == 13 and CATALOG[0]["slug"] == "gpt-6.3-astra"
    assert BY_SLUG["gpt-6.3-astra"] == {"slug": "gpt-6.3-astra", "display": "GPT-6.3-Astra", "default": "low",
                                        "levels": ["low", "medium", "high", "xhigh", "max", "ultra", "persistent"],
                                        "visibility": "list"}
    assert {s for s, m in BY_SLUG.items() if m["visibility"] == "hide"} == {"gpt-reserve", "gpt-5.6-sol", "gpt-5.6-terra",
                                                                            "codex-auto-review"}
    assert BY_SLUG["gpt-6-luna"]["levels"] == ["low", "medium", "high", "xhigh", "max"] and BY_SLUG["gpt-6-luna"]["default"] == "medium"


@pytest.mark.parametrize("text", [
    "", "не json", "{}", '{"models": 5}', '{"models": []}', '{"models": [{"slug": "плохой slug"}]}', '{"models": [5, null]}', "[1, 2]",
])
def test_parse_catalog_of_garbage_is_empty(text):
    assert ct.parse_catalog(text) == []


def test_parse_catalog_tolerates_a_prefix_and_keeps_the_first_duplicate():
    text = 'WARN something\n{"models": [{"slug": "m1", "display_name": "One", "default_reasoning_level": "low", ' \
           '"supported_reasoning_levels": [{"effort": "low"}, {"effort": "low"}, "high", {"effort": "Bad Level"}]}, ' \
           '{"slug": "m1", "display_name": "Other"}, {"slug": "m2"}]}'
    models = ct.parse_catalog(text)
    assert [m["slug"] for m in models] == ["m1", "m2"]
    assert models[0] == {"slug": "m1", "display": "One", "default": "low", "levels": ["low", "high"], "visibility": ""}
    assert models[1]["display"] == "m2" and models[1]["levels"] == []


def test_list_models_runs_debug_models_once_and_caches(codex, tmp_path):
    codex.set_runs([{"stdout": CATALOG_TEXT, "exit": 0}])
    c = client(codex)
    assert [m["slug"] for m in c.list_models()] == [m["slug"] for m in CATALOG] and len(c.list_models()) == 13
    calls = codex.calls()
    assert len(calls) == 1 and calls[0]["argv"] == ["debug", "models"]


@pytest.mark.parametrize(("run", "match"), [
    ({"stdout": "", "exit": 1, "stderr": "boom\n"}, "не вернул каталог моделей"),
    ({"stdout": "не json", "exit": 0}, "не вернул каталог моделей"),
    ({"stdout": '{"models": []}', "exit": 0}, "не вернул каталог моделей"),
    ({"stdout": "", "exit": 1, "stderr": "__ABORT__"}, "обёртка codex отказала"),
])
def test_list_models_failures_are_environment_problems(codex, run, match):
    if run.get("stderr") == "__ABORT__":
        run = {**run, "stderr": fx("wrapper_abort")[1]}
    codex.set_runs([run])
    with pytest.raises(duo.EnvironmentProblem, match=match):
        client(codex).list_models()


def test_list_models_timeout_is_an_environment_problem(codex):
    codex.set_runs([{"stdout": CATALOG_TEXT, "exit": 0, "sleep_before": 5}])
    with pytest.raises(duo.EnvironmentProblem, match="не ответил"):
        client(codex, models_timeout_sec=0.3).list_models()


def _resolver(codex) -> ct.CodexClient:
    codex.set_runs([{"stdout": CATALOG_TEXT, "exit": 0}])
    return client(codex)


@pytest.mark.parametrize(("want", "effort", "expect"), [
    ("gpt-6.3-astra", "", {"slug": "gpt-6.3-astra", "display": "GPT-6.3-Astra", "level": "low"}),            # уровень модели по умолчанию
    ("GPT-6.1 Terra", "medium", {"slug": "gpt-6.1-terra", "display": "GPT-6.1 Terra", "level": "medium"}),    # по отображаемому имени
    ("gpt61terra", "high", {"slug": "gpt-6.1-terra", "display": "GPT-6.1 Terra", "level": "high"}),           # без регистра и разделителей
    ("gpt-6-luna", "", {"slug": "gpt-6-luna", "display": "GPT-6-Luna", "level": "medium"}),
    ("gpt-5.6-sol", "max", {"slug": "gpt-5.6-sol", "display": "GPT-5.6-Sol", "level": "max"}),               # скрытая модель — только явным именем
])
def test_resolve_pins_identity_and_always_returns_a_level(codex, want, effort, expect):
    assert _resolver(codex).resolve("reviewer", want, effort) == expect


@pytest.mark.parametrize(("side", "want", "effort", "match"), [
    ("executor", "gpt-6.3-astra", "", "роль исполнителя не поддерживается"),
    ("reviewer", "", "", "не задана или недопустима"),
    ("reviewer", "нет такой", "", "не найдена в `debug models`"),
    ("reviewer", "gpt-9", "", "не найдена в `debug models`; доступны: gpt-6.3-astra"),
    ("reviewer", "gpt-6.3-astraя", "", "не найдена в `debug models`"),                  # нелатинская буква — не разделитель: опечатка не закрепит чужую модель
    ("reviewer", "gpt-6.3-astra²", "", "не найдена в `debug models`"),
    ("reviewer", "gpt-6-luna", "ultra", "не поддерживает уровень 'ultra' \\(поддерживаются: low, medium, high, xhigh, max\\)"),
    ("reviewer", "gpt-6.3-astra", "Bad Level", "недопустим"),
    ("reviewer", "gpt-6.3-astra", "ultra", "не входит в допустимые"),                  # поддерживается моделью, но не уровнем оркестратора
])
def test_resolve_refusals(codex, side, want, effort, match):
    with pytest.raises(duo.EnvironmentProblem, match=match):
        _resolver(codex).resolve(side, want, effort)


@pytest.mark.parametrize(("patch", "effort", "match"), [
    ({"supported_reasoning_levels": []}, "low", "каталог не перечисляет уровни рассуждений модели gpt-6.3-astra"),   # перечня нет: уровень не подтвердить
    ({"supported_reasoning_levels": []}, "", "каталог не перечисляет уровни рассуждений модели gpt-6.3-astra"),
    ({"default_reasoning_level": "low", "supported_reasoning_levels": [{"effort": "high"}]}, "",
     "имеет уровень по умолчанию 'low', которого нет среди поддерживаемых \\(поддерживаются: high\\)"),
    ({"default_reasoning_level": "low", "supported_reasoning_levels": [{"effort": "high"}]}, "low", "не поддерживает уровень 'low'"),
])
def test_resolve_never_pins_a_level_the_catalog_does_not_list(codex, patch, effort, match):
    """Закрепляется ВСЕГДА, поэтому уровень (в том числе взятый из умолчания модели) обязан быть в перечне поддерживаемых;
    нет перечня — отказ (fail-closed), а не молчаливый пропуск."""
    catalog = json.loads(CATALOG_TEXT)
    for m in (catalog["models"] if isinstance(catalog, dict) else catalog):
        if m["slug"] == "gpt-6.3-astra":
            m.update(patch)
    codex.set_runs([{"stdout": json.dumps(catalog), "exit": 0}])
    with pytest.raises(duo.EnvironmentProblem, match=match):
        client(codex).resolve("reviewer", "gpt-6.3-astra", effort)


def test_resolve_lists_only_visible_models_in_the_hint(codex):
    with pytest.raises(duo.EnvironmentProblem) as ei:
        _resolver(codex).resolve("reviewer", "gpt-9", "")
    assert "gpt-reserve" not in str(ei.value) and "gpt-6-luna" in str(ei.value)


def test_prompt_over_the_cli_limit_is_refused_before_launch(codex, tmp_path):
    c = client(codex)
    with pytest.raises(duo.EnvironmentProblem, match="1048576"):
        call(c, "x" * (ct.MAX_PROMPT_CHARS + 1), cwd=tmp_path)
    assert codex.calls() == [] and c.take_call_meta()["process_started"] is False


def test_prompt_exactly_at_the_limit_is_launched(codex, tmp_path):
    c = client(codex)
    call(c, "x" * ct.MAX_PROMPT_CHARS, cwd=tmp_path)
    assert len(codex.calls()) == 1 and len(codex.calls()[0]["stdin"]) == ct.MAX_PROMPT_CHARS


def test_stderr_of_an_oversized_input_is_an_environment_problem_not_a_retryable_transport_error(codex, tmp_path):
    """Резерв: если предел CLI изменится, отказ по stderr (`input_too_large`) всё равно детерминирован — повтор бессмыслен."""
    codex.set_runs([fx_run("input_too_large")])
    c = client(codex)
    with pytest.raises(duo.EnvironmentProblem, match="input_too_large"):
        call(c, cwd=tmp_path)
    assert c.take_call_meta()["terminal_reason"] == "no_terminal"


# ---------------------------------------------------------------------------
# E. Цены codex.prices
# ---------------------------------------------------------------------------

PRICED = {"gpt-6.3-astra": (8.0, 40.0, 0.4, 10.0), "gpt-6.2-sol": (2.0, 10.0, 0.1, 2.5), "gpt-6.1-terra": (1.0, 5.0, 0.05, 1.25),
          "gpt-6-luna": (0.1, 0.5, 0.01, 0.125)}
UNPRICED = ["gpt-6.2-astra", "gpt-6.1-sol", "gpt-6-astra", "gpt-6-sol", "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna", "gpt-reserve",
            "codex-auto-review"]


def test_priced_models_are_exactly_the_four_with_an_official_standard_row():
    prices = duo.DEFAULTS["codex"]["prices"]
    assert set(PRICED) | set(UNPRICED) == set(BY_SLUG)                         # таблица тестов покрывает весь каталог
    for slug, (pin, pout, pcr, pcw) in PRICED.items():
        row = ct._agy.price_for(prices, slug, BY_SLUG[slug]["display"])
        assert row and (row["in"], row["out"], row["cache_read"], row["cache_write"]) == (pin, pout, pcr, pcw), slug
    for slug in UNPRICED:                                                      # строки нет — не выдумывается и не подбирается соседняя
        assert ct._agy.price_for(prices, slug, BY_SLUG[slug]["display"]) is None, slug


def test_cost_of_a_call_uses_the_published_rows():
    prices = duo.DEFAULTS["codex"]["prices"]
    row = ct._agy.price_for(prices, "gpt-6.3-astra", "")
    assert ct._agy.cost_of({"in": 1000, "cache_read": 9000, "cache_write": 0, "out": 100}, row) == pytest.approx(0.0156)


# ---------------------------------------------------------------------------
# F. Допуск: конфиг, план, сохранённый план, дрейф (codex — только проверяющий)
# ---------------------------------------------------------------------------


class CodexFake(FakeDriver):
    """Поддельный драйвер codex: идентичность и права — настоящие (`CodexClient.resolve` на реальном каталоге-фикстуре),
    вызов модели — запись в журнал мира. `world.codex_tools` — сколько «прочитанных» команд вернёт вызов проверяющего."""

    def __init__(self, kind, pcfg, world_):
        super().__init__("codex", pcfg, world_)
        self.real = ct.CodexClient(duo, pcfg)
        self.real._models = ct.parse_catalog(CATALOG_TEXT)

    def list_models(self):
        return self.real.list_models()

    def resolve(self, side, want="", effort=""):
        return self.real.resolve(side, want, effort)

    def permission_summary(self, cwd=None):
        return self.real.permission_summary(cwd)

    def call(self, *args, **kw):
        out = super().call(*args, **kw)
        if kw.get("mode") == "plan":
            n = self.world.codex_tools
            self._tls.stats = {"tool_uses": n, "tools": {"command_execution": n} if n else {}}
        return out


@pytest.fixture
def cworld(world, monkeypatch):
    monkeypatch.setitem(routing.DRIVER_FACTORIES, "codex", lambda core, pcfg: CodexFake("codex", pcfg, world))
    world.codex_tools = 1
    return world


def _cfg(tmp_path, routing_cfg=None, **over):
    repo = _repo(tmp_path)
    return repo, rcfg(tmp_path, repo, copy.deepcopy(routing_cfg or CODEX_PAIR), codex={"prices": duo.DEFAULTS["codex"]["prices"]}, **over)


def test_routing_accepts_codex_as_reviewer_and_chairman_but_not_as_executor(tmp_path):
    _repo_, cfg = _cfg(tmp_path)
    assert routing.routing_problems(duo, cfg) == []
    _repo2, duo_cfg = _cfg(tmp_path / "d", CODEX_DUO)
    assert routing.routing_problems(duo, duo_cfg) == []
    bad = copy.deepcopy(CODEX_PAIR)
    bad["pair"]["roles"] = {"executor": "cx", "reviewer": "cl"}
    _repo3, bad_cfg = _cfg(tmp_path / "b", bad)
    probs = routing.routing_problems(duo, bad_cfg)
    assert len(probs) == 1 and "roles.executor" in probs[0] and "не поддерживается" in probs[0]
    persona_bad = copy.deepcopy(CODEX_DUO)
    persona_bad["duo"]["roles"]["executor"] = "cx"
    _repo4, pb_cfg = _cfg(tmp_path / "p", persona_bad)
    assert any("roles.executor" in p and "codex" in p for p in routing.routing_problems(duo, pb_cfg))


@pytest.mark.parametrize(("style", "ok"), [("persona", True), ("expert", True), ("gemini", False), ("pair2", False)])
def test_codex_target_styles(tmp_path, style, ok):
    r = copy.deepcopy(CODEX_PAIR)
    r["targets"]["cx"]["style"] = style
    _repo_, cfg = _cfg(tmp_path, r)
    probs = routing.routing_problems(duo, cfg)
    assert (probs == []) if ok else (len(probs) == 1 and "для драйвера codex допустимы стили persona|expert" in probs[0])


def test_style_of_a_codex_target_is_refused_in_duo(tmp_path):
    r = copy.deepcopy(CODEX_DUO)
    r["targets"]["cx"]["style"] = "expert"
    _repo_, cfg = _cfg(tmp_path, r)
    assert any("стиль допустим только у проверяющего сценария pair" in p for p in routing.routing_problems(duo, cfg))


def test_builtin_codex_profile_does_not_override_a_user_profile_of_the_same_name(tmp_path):
    repo = _repo(tmp_path)
    cfg = rcfg(tmp_path, repo, profiles={"codex": {"driver": "agy"}})
    kinds = routing.known_profiles(duo, cfg)
    assert kinds["codex"] == "agy" and kinds["claude"] == "claude" and kinds["agy"] == "agy"
    assert routing.known_profiles(duo, rcfg(tmp_path, repo))["codex"] == "codex"


def test_named_codex_profile_overrides_only_the_command_from_the_machine_layer(tmp_path):
    repo = _repo(tmp_path)
    cfg = rcfg(tmp_path, repo, profiles={"cx2": {"driver": "codex", "command": "/machine/codex-2"}})
    cfg["codex"] = {"command": "/machine/codex", "reviewer_args": ["--ignore-rules"], "prices": []}
    pcfg, _notes = routing.profile_cfg(duo, cfg, "cx2")
    assert pcfg["codex"]["command"] == "/machine/codex-2" and pcfg["codex"]["reviewer_args"] == ["--ignore-rules"]
    base, _n = routing.profile_cfg(duo, cfg, "codex")
    assert base["codex"]["command"] == "/machine/codex"


def test_build_plan_pins_codex_style_access_and_effort(tmp_path, cworld):
    _repo_, cfg = _cfg(tmp_path)
    plan = make_plan(cfg)
    a = plan["assignments"]["reviewer:alpha"]
    assert a["driver"] == "codex" and a["style"] == "expert" and a["effort"] == "low" and a["requested_effort"] == ""
    assert a["resolved"] == {"model": "gpt-6.3-astra", "display": "GPT-6.3-Astra", "level": "low"}
    assert plan["assignments"]["chairman"]["style"] == "persona"
    assert plan["access"] == {"codex_reviewer": "shell"}
    assert routing.validate_saved_plan(duo, plan, {"mode": "pair"}) == []
    assert any("codex" in ln and "gpt-6.3-astra" in ln for ln in routing.summary_lines(plan))
    explicit = copy.deepcopy(CODEX_PAIR)
    explicit["targets"]["cx"].update(style="persona", effort="high")
    _r2, cfg2 = _cfg(tmp_path / "e", explicit)
    plan2 = make_plan(cfg2)
    assert plan2["assignments"]["reviewer:alpha"]["style"] == "persona" and plan2["assignments"]["reviewer:alpha"]["effort"] == "high"


def test_plans_without_codex_have_no_codex_access_key(tmp_path, world):
    repo = _repo(tmp_path)
    plan = make_plan(rcfg(tmp_path, repo))
    assert "codex_reviewer" not in plan["access"] and routing.validate_saved_plan(duo, plan, {"mode": "pair"}) == []


def test_build_plan_duo_gives_codex_participants_the_persona_style(tmp_path, cworld):
    _repo_, cfg = _cfg(tmp_path, CODEX_DUO)
    plan = make_plan(cfg, "duo")
    for key in ("chairman", "reviewer:beta"):
        assert plan["assignments"][key]["driver"] == "codex" and plan["assignments"][key]["style"] == "persona"
    assert plan["assignments"]["reviewer:beta"]["resolved"]["model"] == "gpt-6.1-terra"
    assert plan["assignments"]["reviewer:beta"]["effort"] == "medium" and plan["access"] == {"codex_reviewer": "shell"}


def test_saved_plan_validation_for_codex(tmp_path, cworld):
    _repo_, cfg = _cfg(tmp_path)
    plan = make_plan(cfg)
    st = {"mode": "pair"}
    broken = copy.deepcopy(plan)
    broken["assignments"]["executor"]["driver"] = "codex"
    assert any("роль исполнителя для codex не поддерживается" in b for b in routing.validate_saved_plan(duo, broken, st))
    broken = copy.deepcopy(plan)
    del broken["access"]["codex_reviewer"]
    assert any("access.codex_reviewer" in b for b in routing.validate_saved_plan(duo, broken, st))
    broken = copy.deepcopy(plan)
    broken["assignments"]["reviewer:alpha"]["resolved"]["level"] = ""
    assert any("уровень рассуждений закрепляется всегда" in b for b in routing.validate_saved_plan(duo, broken, st))
    broken = copy.deepcopy(plan)
    broken["assignments"]["reviewer:alpha"]["style"] = "gemini"
    assert any("reviewer:alpha.style=gemini" in b for b in routing.validate_saved_plan(duo, broken, st))


def test_drift_detects_a_vanished_model_an_unsupported_level_and_changed_access(tmp_path, cworld, monkeypatch):
    _repo_, cfg = _cfg(tmp_path)
    plan = make_plan(cfg)
    pool = routing.DriverPool(duo, cfg)
    assert routing.drift(duo, cfg, plan, pool) == []
    drv = pool.driver("codex")
    models = list(drv.real._models)
    drv.real._models = [m for m in models if m["slug"] != "gpt-6.3-astra"]
    assert any("пропала из `codex debug models`" in i["text"] and i["role"] == "reviewers" for i in routing.drift(duo, cfg, plan, pool))
    drv.real._models = [{**m, "levels": ["high"]} if m["slug"] == "gpt-6.3-astra" else m for m in models]
    assert any("больше не поддерживает закреплённый уровень low" in i["text"] for i in routing.drift(duo, cfg, plan, pool))
    drv.real._models = [{**m, "levels": []} if m["slug"] == "gpt-6.3-astra" else m for m in models]       # перечня нет — не «молчаливый ок»
    assert any("каталог не перечисляет уровни рассуждений" in i["text"] and "подтвердить нельзя" in i["text"]
               for i in routing.drift(duo, cfg, plan, pool))
    drv.real._models = models
    monkeypatch.setattr(ct, "REVIEWER_ACCESS", "files")
    assert any(i["key"] == "access" and "права проверяющего codex изменились" in i["text"] for i in routing.drift(duo, cfg, plan, pool))


def test_drift_check_failure_is_reported_not_raised(tmp_path, cworld, monkeypatch):
    _repo_, cfg = _cfg(tmp_path)
    plan = make_plan(cfg)
    pool = routing.DriverPool(duo, cfg)

    def boom():
        raise duo.EnvironmentProblem("каталог недоступен")

    monkeypatch.setattr(pool.driver("codex"), "list_models", boom)
    items = routing.drift(duo, cfg, plan, pool)                              # председатель pair — тот же codex-назначенный участник
    assert {i["key"] for i in items} == {"chairman", "reviewer:alpha", "reviewer:beta"}
    assert all("не удалось проверить: каталог недоступен" in i["text"] for i in items)


# ---------------------------------------------------------------------------
# G. Промпты codex-проверяющего и guard пустого ревью
# ---------------------------------------------------------------------------


def _review_kw(repo, td):
    return dict(artifact_rel="pipeline/demo/plan_v1.md", phase="plan", task_text="задача", rev_file=td / "rev001.md",
                guard=duo.GitGuard(repo), artifacts_rel="pipeline/demo", base_head="", plan_rel="")


@pytest.mark.parametrize("style", [None, "expert", "persona"])
def test_pair_codex_reviewer_prompt_has_no_claude_vocabulary(tmp_path, cworld, style):
    r_cfg = copy.deepcopy(CODEX_PAIR)
    if style:
        r_cfg["targets"]["cx"]["style"] = style
    repo, cfg = _cfg(tmp_path, r_cfg)
    cfg["review"] = {"plan_policy": "triage"}
    plan = make_plan(cfg)
    r, td = _reviewer_for(tmp_path, repo, cfg, plan)
    _artifact(repo, "pipeline/demo/plan_v1.md")
    verdict, _cost, tel = r._review_single(member_name="alpha", **_review_kw(repo, td))
    rec = cworld.calls[-1]
    assert verdict == "ACCEPT" and rec["driver"] == "codex" and rec["mode"] == "plan" and rec["role"] == "reviewer"
    assert (rec["model"], rec["effort"]) == ("gpt-6.3-astra", "low")
    for bad in CLAUDE_WORDS:
        assert bad not in rec["prompt"], bad
    if style != "persona":                                                    # expert-промпт: блок доступа с припиской про репозиторий
        assert duo.EXPERT_ACCESS_NOTES["shell"] in rec["prompt"] and duo.CODEX_ACCESS_NOTE_SUFFIX in rec["prompt"]
    assert tel["driver"] == "codex" and tel["target"] == "cx" and tel["tool_uses"] == 1 and tel["empty_retries"] == 0


def test_codex_suffix_and_access_follow_the_driver_not_the_style(tmp_path, cworld):
    repo, cfg = _cfg(tmp_path, CODEX_DUO)
    plan = make_plan(cfg, "duo")
    r, _td = _reviewer_for(tmp_path, repo, cfg, plan)
    assert r._codex_driven("beta") and r._codex_driven("") and not r._codex_driven("alpha")
    assert r._reviewer_access("", "beta") == "shell" and r._reviewer_access("", "alpha") == "files"
    assert r._neutral_driven("beta") and r._neutral_driven("") and not r._neutral_driven("alpha")
    assert not r._agy_driven("beta")                                          # прежний предикат agy не затронут
    assert r._stub_retry_suffix("beta") == duo.EXPERT_STUB_RETRY_SUFFIX and r._stub_retry_suffix("alpha") == duo.REVIEWER_STUB_RETRY_SUFFIX
    assert r._overseer_rules("") == duo.OVERSEER_RULES_NEUTRAL and r._overseer_rules("alpha") == duo.OVERSEER_RULES
    assert "'cx'" in r._limit_fix_hint("beta") and "CLAUDE_CODE_MAX_OUTPUT_TOKENS" not in r._limit_fix_hint("beta")
    assert r._limit_retry_extra("beta") == {"effort": "low"}                  # medium → low, env только у claude
    legacy = duo.DuoReviewer(cfg, None, tmp_path, repo)
    assert not legacy._neutral_driven("beta") and not legacy._codex_driven("beta") and not legacy._neutral_vocab("beta")


def test_duo_with_codex_chairman_and_member_gets_neutral_prompts(tmp_path, cworld):
    repo, cfg = _cfg(tmp_path, CODEX_DUO)
    cfg["review"] = {"plan_policy": "triage"}
    plan = make_plan(cfg, "duo")
    r, td = _reviewer_for(tmp_path, repo, cfg, plan)
    _artifact(repo, "pipeline/demo/plan_v1.md")
    r.review(artifact_rel="pipeline/demo/plan_v1.md", phase="plan", task_text="задача", members=["alpha", "beta"], rounds=3,
             rev_file=td / "rev001_plan.md", guard=duo.GitGuard(repo), artifacts_rel="pipeline/demo")
    by: dict[str, list[dict]] = {}
    for c in cworld.calls:
        by.setdefault(c["persona"] or "<chair>", []).append(c)
    assert {c["driver"] for c in by["alpha"]} == {"claude"} and {c["driver"] for c in by["beta"]} == {"codex"}
    assert {c["driver"] for c in by["<chair>"]} == {"codex"} and all(c["role"] == "chairman" for c in by["<chair>"])
    for key in ("beta", "<chair>"):
        for c in by[key]:
            for bad in CLAUDE_WORDS:
                assert bad not in c["prompt"], (key, c["tag"], bad)
    assert any("Read/Grep/Glob" in c["prompt"] for c in by["alpha"])                # claude-участник сохраняет прежние байты
    assert (by["beta"][0]["model"], by["beta"][0]["effort"]) == ("gpt-6.1-terra", "medium")


def test_empty_review_guard_stays_fail_safe_for_codex(tmp_path, cworld):
    """ACCEPT при нуле подтверждённых команд → один повтор с нейтральной припиской → EmptyReviewError; без слепого ACCEPT."""
    repo, cfg = _cfg(tmp_path)
    cfg["review"] = {"plan_policy": "triage"}
    plan = make_plan(cfg)
    r, td = _reviewer_for(tmp_path, repo, cfg, plan)
    _artifact(repo, "pipeline/demo/plan_v1.md")
    cworld.codex_tools = 0
    with pytest.raises(duo.EmptyReviewError):
        r._review_single(member_name="alpha", **_review_kw(repo, td))
    calls = [c for c in cworld.calls if c["driver"] == "codex"]
    assert len(calls) == 2 and calls[1]["prompt"].startswith(calls[0]["prompt"])
    tail = calls[1]["prompt"][len(calls[0]["prompt"]):]
    assert tail.strip() and "Read, Glob, Grep" not in tail and "ExitPlanMode" not in tail


def test_empty_review_guard_accepts_one_confirmed_command(tmp_path, cworld):
    repo, cfg = _cfg(tmp_path)
    cfg["review"] = {"plan_policy": "triage"}
    plan = make_plan(cfg)
    r, td = _reviewer_for(tmp_path, repo, cfg, plan)
    _artifact(repo, "pipeline/demo/plan_v1.md")
    cworld.codex_tools = 1
    verdict, _cost, tel = r._review_single(member_name="alpha", **_review_kw(repo, td))
    assert verdict == "ACCEPT" and tel["tool_uses"] == 1 and len([c for c in cworld.calls if c["driver"] == "codex"]) == 1


# ---------------------------------------------------------------------------
# H. Серия pair с codex-проверяющим на поддельных драйверах: план закрепляется, предполёт пишет цены и права
# ---------------------------------------------------------------------------


def test_pair_series_with_a_codex_reviewer_runs_to_impl_pending(tmp_path, cworld):
    repo, td, cfg, p = series(tmp_path, routing_cfg=copy.deepcopy(CODEX_PAIR), codex={"prices": duo.DEFAULTS["codex"]["prices"]})
    p.run()
    st = state_of(td)
    assert st["phase"] == "impl_pending" and st["mode"] == "pair"
    plan = st["run_plan"]
    assert plan["assignments"]["reviewer:alpha"]["driver"] == "codex" and plan["access"] == {"codex_reviewer": "shell"}
    assert [(c["driver"], c["role"]) for c in cworld.calls] == [("claude", "executor"), ("codex", "reviewer")]
    rows = [json.loads(x) for x in (td / "transcripts" / routing.ROUTING_LOG_NAME).read_text().splitlines()]
    assert [r["driver"] for r in rows] == ["claude", "codex"] and rows[1]["model"] == "gpt-6.3-astra"
    log = (td / "orchestrator.log").read_text(encoding="utf-8")
    assert "[codex/codex] gpt-6.3-astra, effort low, стиль expert" in log
    assert "МАРШРУТ: права codex (codex) — проверяющий: чтение и shell-команды" in log
    assert "нет строки цен в codex.prices" not in log                                # у gpt-6.3-astra строка есть
    assert (td / "rev001_plan.md").read_text(encoding="utf-8").rstrip().endswith("VERDICT: ACCEPT")


def test_preflight_warns_when_the_model_has_no_price_row(tmp_path, cworld):
    r = copy.deepcopy(CODEX_PAIR)
    r["targets"]["cx"]["model"] = "gpt-6.2-astra"
    repo, td, cfg, p = series(tmp_path, routing_cfg=r, codex={"prices": duo.DEFAULTS["codex"]["prices"]})
    p.run()
    log = (td / "orchestrator.log").read_text(encoding="utf-8")
    assert "ВНИМАНИЕ: для gpt-6.2-astra (reviewer:alpha) нет строки цен в codex.prices" in log


def test_preflight_refuses_an_unknown_codex_model_before_any_call(tmp_path, cworld):
    r = copy.deepcopy(CODEX_PAIR)
    r["targets"]["cx"]["model"] = "gpt-9"
    repo, td, cfg, p = series(tmp_path, routing_cfg=r)
    with pytest.raises(SystemExit) as ei:
        p.run()
    assert "не найдена в `debug models`" in str(ei.value) and cworld.calls == []
