"""Codex CLI («волна 0»): декодер потока, учёт токенов, клиент на ПОДДЕЛЬНОМ `codex`, фабрика и границы допуска.

Что фиксируют тесты:
  * декодер `StreamDecoder` на обезличенных фикстурах реальных захватов (tests/fixtures/codex, README там же) и на
    синтетических последовательностях: ложных финалов нет (commentary, поток без phase, финал, аннулированный
    последующим действием, оборванная строка, rc==0 без терминала), строгий автомат thread/turn, приоритет исходов;
  * `UsageBook`: накопительный usage нити → дельты нормализованного вектора (табличные тесты: сырые счётчики,
    категории, стоимость при ненулевых тарифах, `usage_src`, `cost_exact`), сегменты и инвариант суммы;
  * `CodexClient` на скрипте-подделке (модель и сеть не зовутся): порядок argv, закрытый список `reviewer_args`,
    исходы `_finish`, стоимость в исключениях и журнале, отсечка по тишине с убийством потомков, зависший процесс
    после терминала, параллельный resume, потокобезопасность итога вызова;
  * маршрутизация: фабрика зарегистрирована, но codex к сериям не допущен; машинное происхождение command/
    reviewer_args; зеркало config.json; гигиена новых файлов.
Реестр проектов и конфиги пользователя — только во временных каталогах (tests/conftest.py).
"""

from __future__ import annotations

import io
import json
import os
import re
import shlex
import sys
import threading
import time
from pathlib import Path

import pytest

import codex_transport as ct
import routing
from tests.unit.test_duo_pipev3 import duo
from tests.unit.test_duo_routing import (  # noqa: F401  (world — фикстура)
    _repo,
    _write_layer,
    make_plan,
    rcfg,
    world,
)

FIX = Path(__file__).resolve().parent.parent / "fixtures" / "codex"
MANIFEST = json.loads((FIX / "MANIFEST.json").read_text(encoding="utf-8"))
T1 = "00000000-0000-7000-8000-000000000001"          # нить фикстур success/resume_*
T = "00000000-0000-7000-8000-0000000000aa"          # нить синтетических потоков
T10 = "00000000-0000-7000-8000-000000001001"        # нить цепочки захватов волны 1 (chain_*, tool_read_completed)
USAGE = {"input_tokens": 1000, "cached_input_tokens": 600, "cache_write_input_tokens": 0,
         "output_tokens": 50, "reasoning_output_tokens": 10}
PRICE = {"match": "gpt5", "in": 2.0, "out": 10.0, "cache_read": 0.5, "cache_write": 2.5}


# ---------------------------------------------------------------------------
# Построители потока и загрузка фикстур
# ---------------------------------------------------------------------------


def j(*events) -> str:
    return "".join(json.dumps(e, ensure_ascii=False, separators=(",", ":")) + "\n" for e in events)


def th(tid: str = T) -> dict:
    return {"type": "thread.started", "thread_id": tid}


TURN = {"type": "turn.started"}


def msg(i: str, text: str, phase: str | None = "final_answer", typ: str = "item.completed") -> dict:
    item = {"id": i, "type": "agent_message", "text": text}
    if phase is not None:
        item["phase"] = phase
    return {"type": typ, "item": item}


def act(i: str, typ: str, status: str = "completed", code: int | None = 0, kind: str = "command_execution") -> dict:
    return {"type": typ, "item": {"id": i, "type": kind, "command": "/bin/bash -lc 'cat note.txt'",
                                  "aggregated_output": "", "exit_code": code, "status": status}}


def done(usage=None) -> dict:
    return {"type": "turn.completed", "usage": dict(USAGE) if usage is None else usage}


def failed(text: str = "boom") -> dict:
    return {"type": "turn.failed", "error": {"message": text}}


def fx(name: str) -> tuple[str, str, int]:
    out = (FIX / f"{name}.stdout").read_text(encoding="utf-8")
    err_p = FIX / f"{name}.stderr"
    return out, (err_p.read_text(encoding="utf-8") if err_p.exists() else ""), MANIFEST[name]["rc"]


def decode(events_or_text, requested: str | None = None) -> ct.StreamDecoder:
    dec = ct.StreamDecoder(requested)
    lines = events_or_text.split("\n") if isinstance(events_or_text, str) else [json.dumps(e) for e in events_or_text]
    for ln in lines:
        if dec.feed(ln):
            break
    return dec


# ---------------------------------------------------------------------------
# A. Декодер на фикстурах
# ---------------------------------------------------------------------------

FIXTURE_OUTCOMES = {
    "success": ("success", None), "resume_success": ("success", T1), "tools_rejected": ("success", T1),
    "tools_rejected_fresh": ("success", None), "approval_never_no_commands": ("success", None),
    "resume_fourth_turn": ("success", T1), "turn_failed_model": ("turn_failed", None),
    "turn_failed_bad_effort": ("turn_failed", None), "killed_between_events": ("no_terminal", None),
    "flag_error": ("no_terminal", None), "resume_missing": ("no_terminal", None),
    "wrapper_abort": ("no_terminal", None), "synthetic_wrapper_abort_second": ("no_terminal", None),
    "cut_midline": ("no_terminal", None), "truncated_usage_line": ("no_terminal", None),
    "resume_ephemeral_missing": ("no_terminal", None), "success_no_trailing_newline": ("success", None),
    "synthetic_wrapper_noise_stdout": ("success", None),
    # волна 1: реальные захваты с инструментами (нить цепочки usage — T10)
    "tool_read_completed": ("success", None), "chain_2_resume": ("success", T10), "chain_3_resume": ("success", T10),
    "chain_4_resume_high": ("success", T10), "chain_5_resume_other_cwd": ("success", T10),
    "write_denied_no_item": ("success", None), "patch_rejected_no_item": ("success", None),
    "commentary_after_command": ("success", None), "plan_tool_no_todo": ("success", None),
    "reads_variety": ("success", None), "outside_read_and_ls": ("success", None), "other_model_read": ("success", None),
    "stdin_500k_ok": ("success", None), "input_too_large": ("no_terminal", None),
}


# независимая таблица «фикстура -> (проба, код выхода)»: перестановка номеров проб или кодов в MANIFEST не пройдёт
EXPECTED_PROBES = {
    "success": ("П1", 0), "success_no_trailing_newline": ("П1", 0), "truncated_usage_line": ("П1", -9),
    "turn_failed_model": ("П2", 1), "killed_between_events": ("П3", -9), "flag_error": ("П4", 2),
    "resume_success": ("П5", 0), "resume_missing": ("П6", 1), "tools_rejected": ("П7", 0), "tools_rejected_fresh": ("П9", 0),
    "approval_never_no_commands": ("П10", 0), "resume_fourth_turn": ("П11", 0), "wrapper_abort": ("П12", 1),
    "cut_midline": ("П13", -9), "turn_failed_bad_effort": ("П14", 1), "resume_ephemeral_missing": ("П15", 1),
    "synthetic_wrapper_abort_second": ("—", 1), "synthetic_wrapper_noise_stdout": ("—", 0),
    "tool_read_completed": ("В1-01", 0), "write_denied_no_item": ("В1-02", 0), "chain_2_resume": ("В1-03", 0),
    "chain_3_resume": ("В1-04", 0), "chain_4_resume_high": ("В1-05", 0), "commentary_after_command": ("В1-06", 0),
    "plan_tool_no_todo": ("В1-07", 0), "reads_variety": ("В1-08", 0), "outside_read_and_ls": ("В1-10", 0),
    "chain_5_resume_other_cwd": ("В1-11", 0), "stdin_500k_ok": ("В1-12", 0), "input_too_large": ("В1-13", 1),
    "patch_rejected_no_item": ("В1-14", 0), "other_model_read": ("В1-15", 0),
}


# реальные обезличенные захваты волны 1 (песочница -s read-only, инструменты работают)
WAVE1_REAL = {"tool_read_completed", "chain_2_resume", "chain_3_resume", "chain_4_resume_high", "chain_5_resume_other_cwd",
              "write_denied_no_item", "patch_rejected_no_item", "commentary_after_command", "plan_tool_no_todo", "reads_variety",
              "outside_read_and_ls", "other_model_read", "stdin_500k_ok", "input_too_large"}


def test_every_fixture_is_listed_with_origin_and_covered():
    assert set(FIXTURE_OUTCOMES) == set(MANIFEST) == set(EXPECTED_PROBES)
    assert {n: (m["probe"], m["rc"]) for n, m in MANIFEST.items()} == EXPECTED_PROBES
    for name, m in MANIFEST.items():
        assert m["origin"] in ("real", "derived", "synthetic") and m["probe"]
        assert (FIX / f"{name}.stdout").exists()
    by = {o: {n for n, m in MANIFEST.items() if m["origin"] == o} for o in ("real", "derived", "synthetic")}
    # происхождение задано тестом независимо от MANIFEST: переклассификация реальных захватов в производные не пройдёт
    assert by["real"] == {"success", "turn_failed_model", "turn_failed_bad_effort", "killed_between_events", "cut_midline",
                          "flag_error", "resume_success", "resume_fourth_turn", "resume_missing", "resume_ephemeral_missing",
                          "tools_rejected", "tools_rejected_fresh", "approval_never_no_commands", "wrapper_abort",
                          *WAVE1_REAL}
    assert by["derived"] == {"success_no_trailing_newline", "truncated_usage_line"}
    assert by["synthetic"] == {"synthetic_wrapper_abort_second", "synthetic_wrapper_noise_stdout"}
    # пять случаев поручения: успех, turn.failed, обрыв посреди JSON, ошибка флага, шум/аварийный вывод обёртки
    assert {"success", "turn_failed_model", "cut_midline", "flag_error", "wrapper_abort"} <= by["real"]


@pytest.mark.parametrize("name", sorted(FIXTURE_OUTCOMES))
def test_fixture_outcome(name):
    out, _err, _rc = fx(name)
    want, requested = FIXTURE_OUTCOMES[name]
    dec = decode(out, requested)
    assert dec.outcome() == want, (name, dec.terminal, dec.protocol_reason)


def test_success_fixture_details():
    dec = decode(fx("success")[0])
    assert dec.outcome() == "success" and dec.thread_id == T1 and dec.final_message()["text"] == "OK"
    assert dec.usage["input_tokens"] == 12324 and dec.final_count() == 1
    assert dec.noise_lines == 0 and dec.bad_json == 0 and dec.unknown_events == {}


def test_turn_failed_fixture_is_not_hidden_by_earlier_error_item():
    dec = decode(fx("turn_failed_model")[0])
    assert dec.terminal == "failed" and "not supported when using" in dec.failed_message
    assert any("Model metadata" in d for d in dec.diagnostics)      # error-item ДО turn.started — предупреждение
    assert dec.final_message() is None
    bad = decode(fx("turn_failed_bad_effort")[0])
    assert bad.terminal == "failed" and "invalid_enum_value" in bad.failed_message
    body = json.loads(bad.failed_message)                                                     # вложенный JSON ошибки API (П14)
    assert body["status"] == 400 and body["error"]["type"] == "invalid_request_error"


def test_cut_midline_is_not_a_terminal_even_though_final_text_is_complete():
    out = fx("cut_midline")[0]
    assert not out.endswith("\n") and "Раз, два, три" in out
    dec = decode(out)
    assert dec.terminal is None and dec.bad_json == 1 and dec.final_message() is None
    assert dec.outcome() == "no_terminal"
    cut = decode(fx("truncated_usage_line")[0])
    assert cut.terminal is None and cut.bad_json == 1 and cut.outcome() == "no_terminal"


def test_complete_last_object_without_newline_is_a_normal_event():
    out = fx("success_no_trailing_newline")[0]
    assert not out.endswith("\n")
    dec = decode(out)
    assert dec.outcome() == "success" and dec.bad_json == 0


def test_tools_rejected_fixtures_count_commands_but_not_reads():
    for name in ("tools_rejected", "tools_rejected_fresh"):
        dec = decode(fx(name)[0], T1 if name == "tools_rejected" else None)
        assert dec.outcome() == "success"
        assert dec.commands_completed == 0 and dec.commands_failed == 2 and len(dec.tool_errors) == 2
        assert dec.command_results == [{"status": "failed", "exit_code": None}] * 2          # именно отказ без кода выхода, а не любой сбой
        assert dec.final_message()["phase"] == "final_answer"
    dec = decode(fx("approval_never_no_commands")[0])
    assert dec.commands_failed == 0 and dec.commands_completed == 0 and dec.outcome() == "success"


def raw_events(name: str) -> list[dict]:
    """События фикстуры как JSON-объекты (до декодера): свидетельство проверяется на самом захвате."""
    return [json.loads(ln) for ln in (FIX / f"{name}.stdout").read_text(encoding="utf-8").splitlines() if ln.strip()]


@pytest.mark.parametrize("name", ["tools_rejected", "tools_rejected_fresh"])
def test_rejected_command_fixtures_carry_the_evidence_in_the_raw_stream(name):
    """В самом захвате: оба завершённых запроса команды — `failed` с ЯВНЫМ `exit_code: null` и строкой `command` (не пропущенным ключом
    и не строкой), каждому предшествует `in_progress`: декодированное None не подменяет отсутствие/порчу поля."""
    items = [(e["type"], e["item"]) for e in raw_events(name) if e.get("item", {}).get("type") == "command_execution"]
    done_items = [i for t, i in items if t == "item.completed"]
    started = [i for t, i in items if t == "item.started"]
    assert len(done_items) == 2 and len(started) == 2
    for item in done_items:
        assert "exit_code" in item and item["exit_code"] is None and item["status"] == "failed"
        assert isinstance(item["command"], str) and item["command"].startswith("/bin/bash -lc ")
        assert item["aggregated_output"] == ""                                            # команда не выполнялась: вывода нет
    assert [i["status"] for i in started] == ["in_progress"] * 2 and [i["id"] for i in started] == [i["id"] for i in done_items]
    assert [i["command"] for i in started] == [i["command"] for i in done_items]          # та же команда в паре started/completed
    assert all(i["aggregated_output"] == "" and i["exit_code"] is None for i in started)


def test_turn_failed_fixtures_carry_the_message_in_the_failed_event_itself():
    """Сообщение берётся из `turn.failed.error.message` самого захвата (резервное `error` верхнего уровня его не заменяет); у П14
    сообщение — вложенный JSON ошибки API."""
    for name in ("turn_failed_model", "turn_failed_bad_effort"):
        failed_events = [e for e in raw_events(name) if e["type"] == "turn.failed"]
        assert len(failed_events) == 1 and isinstance(failed_events[0]["error"]["message"], str) and failed_events[0]["error"]["message"]
        assert decode(fx(name)[0]).failed_message == failed_events[0]["error"]["message"]
    body = json.loads([e for e in raw_events("turn_failed_bad_effort") if e["type"] == "turn.failed"][0]["error"]["message"])
    assert body["status"] == 400 and body["error"]["type"] == "invalid_request_error"
    assert "invalid_enum_value" in body["error"]["message"]


@pytest.mark.parametrize("name", ["flag_error", "resume_missing", "wrapper_abort", "resume_ephemeral_missing",
                                  "synthetic_wrapper_abort_second"])
def test_fixtures_of_failures_before_any_event_have_an_empty_stdout(name):
    """Отчёт утверждает: при ошибке флага, пропавшей нити и аварии обёртки stdout пуст, вся диагностика — в stderr."""
    assert (FIX / f"{name}.stdout").read_bytes() == b"" and fx(name)[1].strip()


def test_noise_in_stdout_is_ignored_and_not_activity():
    dec = decode(fx("synthetic_wrapper_noise_stdout")[0])
    assert dec.outcome() == "success" and dec.noise_lines == 2 and dec.bad_json == 0
    d2 = ct.StreamDecoder()
    before = d2.events
    d2.feed("[route] wrapper status line")
    d2.feed('{"broken": ')
    d2.feed("[1, 2]")
    assert d2.events == before and d2.noise_lines == 2 and d2.bad_json == 1


def test_real_successful_command_is_counted_separately():
    dec = decode(fx("tool_read_completed")[0])
    assert dec.commands_completed == 1 and dec.commands_failed == 0 and dec.commands_ok == 1 and dec.outcome() == "success"
    assert dec.command_results == [{"status": "completed", "exit_code": 0}]


def test_crlf_blank_lines_and_non_utf8_replacement_do_not_break_decoding():
    text = "\r\n".join(json.dumps(e) for e in (th(), TURN, msg("a", "прив\ufffdет"), done())) + "\r\n\r\n"
    assert decode(text).outcome() == "success"


# ---------------------------------------------------------------------------
# B. Декодер: инварианты «не принимать ложных финалов»
# ---------------------------------------------------------------------------


def outcome_of(*events, requested=None) -> str:
    return decode(list(events), requested).outcome()


def test_only_explicit_final_answer_is_an_answer():
    assert outcome_of(th(), TURN, msg("a", "x", "commentary"), done()) == "no_final"
    assert outcome_of(th(), TURN, msg("a", "x", None), done()) == "no_final"           # поток без phase
    assert outcome_of(th(), TURN, msg("a", "x", "weird"), done()) == "no_final"
    assert outcome_of(th(), TURN, msg("a", "   ", "final_answer"), done()) == "no_final"
    assert outcome_of(th(), TURN, msg("a", "x", "final_answer"), done()) == "success"
    assert outcome_of(th(), TURN, done()) == "no_final"


def test_message_before_turn_started_is_not_a_candidate():
    dec = decode([th(), msg("a", "x"), TURN, done()])
    assert dec.message_before_turn == 1 and dec.outcome() == "no_final"


def test_final_then_action_invalidates_the_final():
    # финал → инструмент выполнен → turn.completed: модель действовала после «финала»
    assert outcome_of(th(), TURN, msg("a", "x"), act("c", "item.started"),
                      act("c", "item.completed"), done()) == "no_final"
    # финал → инструмент выполнен → новый финал: успех с НОВЫМ финалом
    dec = decode([th(), TURN, msg("a", "x"), act("c", "item.started"), act("c", "item.completed"),
                  msg("b", "y"), done()])
    assert dec.outcome() == "success" and dec.final_message()["text"] == "y"
    # финал → инструмент не завершён → turn.completed: нарушение протокола (приоритет над no_final)
    d2 = decode([th(), TURN, msg("a", "x"), act("c", "item.started"), done()])
    assert d2.outcome() == "protocol_error" and "незавершённый item" in d2.protocol_reason
    d3 = decode([th(), TURN, msg("a", "x", None), act("c", "item.started"), done()])
    assert d3.outcome() == "protocol_error"                     # сообщение без phase перед незавершённым инструментом
    assert outcome_of(th(), TURN, msg("a", "x", None), done()) == "no_final"


@pytest.mark.parametrize(("events", "want_text", "want"), [
    # T1: A(final a1) B(commentary) A'(final a2) → финал a2 (позиция — по ПОСЛЕДНЕМУ событию id)
    ([msg("A", "a1"), msg("B", "b", "commentary"), msg("A", "a2")], "a2", "success"),
    # T2: A(final) B(commentary) A'(commentary) → финала нет
    ([msg("A", "a1"), msg("B", "b", "commentary"), msg("A", "a2", "commentary")], None, "no_final"),
    # T3: A(final a) B(final b) A'(commentary) → финал b
    ([msg("A", "a"), msg("B", "b"), msg("A", "a2", "commentary")], "b", "success"),
    # T4: A(final) → инструмент выполнен → B(commentary) → A не восстанавливается
    ([msg("A", "a"), act("c", "item.started"), act("c", "item.completed"), msg("B", "b", "commentary")], None, "no_final"),
    # T5: A(final) → инструмент → B(final b2) → финал b2
    ([msg("A", "a"), act("c", "item.started"), act("c", "item.completed"), msg("B", "b2")], "b2", "success"),
])
def test_repeated_item_ids_and_final_position(events, want_text, want):
    dec = decode([th(), TURN, *events, done()])
    assert dec.outcome() == want
    assert (dec.final_message() or {}).get("text") == want_text


def test_item_updated_boundary():
    # final → item.updated(command) → turn.completed: незавершённый item ⇒ protocol_error
    assert outcome_of(th(), TURN, msg("a", "x"), act("c", "item.updated"), done()) == "protocol_error"
    # final → item.updated(command) → item.completed(command) → turn.completed ⇒ no_final (финал аннулирован)
    assert outcome_of(th(), TURN, msg("a", "x"), act("c", "item.updated"), act("c", "item.completed"),
                      done()) == "no_final"
    # item.updated(agent_message) ДО completed: не сообщение и не финал; финал — только из completed
    dec = decode([th(), TURN, msg("a", "черновик", "final_answer", "item.updated"), msg("a", "x"), done()])
    assert dec.outcome() == "success" and dec.final_message()["text"] == "x"
    assert dec.unknown_events == {"item.updated:agent_message": 1}
    # item.updated того же id ПОСЛЕ completed открывает item заново и не закрывается ⇒ protocol_error (fail-closed)
    assert outcome_of(th(), TURN, msg("a", "x"), msg("a", "изменённый", "final_answer", "item.updated"),
                      done()) == "protocol_error"


MISSING = "<нет ключа item>"


@pytest.mark.parametrize("typ", ["item.started", "item.updated"])
@pytest.mark.parametrize("item", [
    {"type": "command_execution"}, {"type": "command_execution", "id": ""}, {"type": "command_execution", "id": "   "},
    {"type": "command_execution", "id": 7}, {"type": "reasoning"}, {"type": "agent_message"}, {"type": "error"},
    {"id": None}, {}, None, 5, [], "x", MISSING,
])
def test_started_or_updated_item_without_usable_object_or_id_is_a_protocol_violation(typ, item):
    """Начатое действие без пригодного объекта/id отследить до завершения нельзя: финал (до ИЛИ после него) не принимается."""
    bad = {"type": typ} if item == MISSING else {"type": typ, "item": item}
    for events in ([th(), TURN, bad, msg("a", "x"), done()],              # повреждённое событие ДО финала
                   [th(), TURN, msg("a", "x"), bad, done()]):             # и ПОСЛЕ него
        dec = decode(events)
        assert dec.outcome() == "protocol_error" and "item" in dec.protocol_reason


def test_open_item_id_must_keep_its_type_until_completed():
    assert outcome_of(th(), TURN, act("x", "item.started"), msg("x", "ответ"), done()) == "protocol_error"
    # открыт как сообщение, закрыт командой — тоже подмена
    assert outcome_of(th(), TURN, msg("x", "", "commentary", "item.started"), act("x", "item.completed"),
                      done()) == "protocol_error"
    # открыт командой, обновлён сообщением
    assert outcome_of(th(), TURN, act("x", "item.started"), msg("x", "", "commentary", "item.updated"),
                      done()) == "protocol_error"
    # допустимо: тот же тип с тем же id (started → updated → completed), повтор сообщений одного id
    assert outcome_of(th(), TURN, act("x", "item.started"), act("x", "item.updated"), act("x", "item.completed"),
                      msg("a", "ответ"), done()) == "success"
    assert outcome_of(th(), TURN, msg("x", "1", "commentary"), msg("x", "2"), done()) == "success"


@pytest.mark.parametrize("raw", [
    '{"type":"turn.completed","usage":{"input_tokens":NaN,"output_tokens":1}}',
    '{"type":"turn.completed","usage":{"input_tokens":Infinity,"output_tokens":1}}',
    '{"type":"turn.failed","error":{"message":-Infinity}}',
])
def test_nonstandard_json_constants_are_bad_json_not_events(raw):
    dec = ct.StreamDecoder()
    for line in (json.dumps(th()), json.dumps(TURN), json.dumps(msg("a", "x")), raw):
        assert dec.feed(line) is False
    assert dec.bad_json == 1 and dec.terminal is None and dec.outcome() == "no_terminal" and dec.events == 3


def test_turn_failed_without_message_uses_the_last_toplevel_error_not_item_warnings():
    dec = decode([th(), TURN, {"type": "error", "message": "Rate limit exceeded (429)"},
                  {"type": "item.completed", "item": {"id": "w", "type": "error", "message": "Model metadata not found"}},
                  {"type": "turn.failed"}])
    assert dec.failed_message == "Rate limit exceeded (429)"
    assert "Model metadata not found" in list(dec.diagnostics)[-1]                       # предупреждение — только диагностика


@pytest.mark.parametrize("tid", [
    "--last", "a b", "x" * 200, "-x", "a;b", "a\nb", "", "abc", "other", "123", "session:1", "00000000-0000-7000-8000-00000000000",
    "00000000-0000-7000-8000-0000000000aaa", "00000000_0000_7000_8000_0000000000aa", "0000000g-0000-7000-8000-0000000000aa",
    "00000000-0000-7000-8000-0000000000AA",                     # верхний регистр: ключи учёта/блокировки регистрозависимы
])
def test_thread_id_unusable_for_resume_is_a_protocol_violation(tid):
    dec = decode([th(tid)])
    assert dec.outcome() == "protocol_error" and "thread_id" in dec.protocol_reason


def test_unfinished_item_of_any_type_at_turn_completed_is_protocol_error():
    started = {"type": "item.started", "item": {"id": "r", "type": "reasoning"}}
    closed = {"type": "item.completed", "item": {"id": "r", "type": "reasoning", "text": "…"}}
    assert outcome_of(th(), TURN, started, msg("a", "x"), done()) == "protocol_error"       # reasoning не закрыт
    assert outcome_of(th(), TURN, started, closed, msg("a", "x"), done()) == "success"
    assert outcome_of(th(), TURN, msg("a", "x", "final_answer", "item.started"), done()) == "protocol_error"
    assert outcome_of(th(), TURN, msg("a", "x", "final_answer", "item.started"), msg("a", "x"), done()) == "success"


def test_two_valid_finals_choose_the_last_by_position_of_the_last_event():
    d = decode([th(), TURN, msg("a", "1"), msg("b", "2"), msg("a", "3"), done()])        # A, B, A(обновлённый)
    assert d.final_count() == 2 and d.final_message()["text"] == "3"
    d = decode([th(), TURN, msg("a", "1"), msg("b", "2"), done()])
    assert d.final_count() == 2 and d.final_message()["text"] == "2"


@pytest.mark.parametrize(("status", "code", "completed", "failed", "inspected"), [
    ("completed", 0, 1, 0, 1), ("completed", 1, 1, 1, 0), ("completed", None, 1, 0, 0), ("failed", None, 0, 1, 0),
    ("failed", 1, 0, 1, 0), ("declined", None, 0, 1, 0), ("weird", 0, 0, 1, 0), (None, None, 0, 1, 0),
    ("completed", True, 1, 0, 0), ("completed", "0", 1, 0, 0), ("in_progress", 0, 0, 1, 0),
])
def test_only_a_completed_command_with_exit_code_zero_counts_as_inspection(codex, tmp_path, status, code, completed, failed,
                                                                           inspected):
    events = [th(), TURN, act("c", "item.completed", status=status, code=code), msg("a", "x"), done()]
    dec = decode(events)
    assert (dec.commands_completed, dec.commands_failed) == (completed, failed)
    assert dec.commands_ok == inspected
    assert dec.outcome() == "success"          # команда → финал: финал, пришедший ПОСЛЕ действия, не аннулируется
    # тот же случай через клиент: точный результат команды в meta; в tool_uses — только успешное чтение (INSPECTION_CONFIRMED)
    codex.set_runs([{"events": events}])
    c = client(codex)
    assert call(c, cwd=tmp_path)[0] == "x"
    meta = c.take_call_meta()
    assert c.take_call_stats() == ({"tool_uses": 1, "tools": {"command_execution": 1}} if inspected
                                   else {"tool_uses": 0, "tools": {}})
    assert (meta["commands_completed"], meta["commands_failed"]) == (completed, failed)
    shown = code if type(code) is int else None                 # булев/строковый код выхода в meta не попадает (None)
    assert meta["commands"] == [{"status": status, "exit_code": shown}] and meta["commands_dropped"] == 0


@pytest.mark.parametrize(("events", "requested", "reason"), [
    ([th(), th()], None, "повторный thread.started"),
    ([th(), th()], T, "повторный thread.started"),                  # даже с тем же id
    ([{"type": "thread.started"}], None, "без пригодного thread_id"),
    ([{"type": "thread.started", "thread_id": ""}], None, "без пригодного thread_id"),
    ([{"type": "thread.started", "thread_id": 5}], None, "без пригодного thread_id"),
    ([{"type": "thread.started", "thread_id": "--last"}], None, "без пригодного thread_id"),
    ([{"type": "thread.started", "thread_id": "a b"}], None, "без пригодного thread_id"),
    ([TURN], None, "до thread.started"),
    ([th(), TURN, TURN], None, "повторный turn.started"),
    ([done()], None, "без thread.started"),
    ([th(), done()], None, "без turn.started"),
    ([th("00000000-0000-7000-8000-0000000000bb")], T, "чужим thread_id"),
])
def test_protocol_automaton_violations(events, requested, reason):
    dec = decode(events, requested)
    assert dec.outcome() == "protocol_error" and reason in dec.protocol_reason


def test_turn_failed_is_never_ignored_and_has_priority_over_no_final():
    assert outcome_of(failed()) == "turn_failed"                             # в любом состоянии
    dec = decode([th(), TURN, {"type": "error", "message": "Reconnecting…"}, msg("a", "x"), failed("конец")])
    assert dec.outcome() == "turn_failed" and dec.failed_message == "конец"
    assert decode([th(), TURN, {"type": "error", "message": "E1"}, {"type": "turn.failed"}]).failed_message == "E1"
    assert decode([th(), TURN, {"type": "turn.failed", "error": "строкой"}]).failed_message == "строкой"
    # нарушение автомата, замеченное раньше turn.failed, имеет приоритет
    assert outcome_of(th(), th(), failed()) == "protocol_error"


def test_nonfatal_errors_do_not_decide_the_outcome():
    dec = decode([th(), TURN, {"type": "error", "message": "Reconnecting 1/5"},
                  {"type": "item.completed", "item": {"id": "e", "type": "error", "message": "warn"}},
                  msg("a", "x"), done()])
    assert dec.outcome() == "success" and len(dec.diagnostics) == 2


def test_unknown_events_and_other_items_are_diagnostics_only():
    dec = decode([th(), TURN, {"type": "weird.event"}, {"type": 5}, {"type": "item.completed", "item": {
        "id": "f", "type": "file_change", "changes": []}}, {"type": "item.completed", "item": {
            "id": "r", "type": "reasoning", "text": "…"}}, msg("a", "x"), done()])
    # file_change пришёл ДО финала: финал им не аннулируется
    assert dec.outcome() == "success" and dec.writes == 1 and dec.other_items == {"file_change": 1}
    assert dec.unknown_events == {"weird.event": 1, "<type не строка>": 1}
    cap = ct.StreamDecoder()
    for i in range(ct.MAX_UNKNOWN_EVENTS + 5):
        cap.feed(json.dumps({"type": f"e{i}"}))
    assert len(cap.unknown_events) == ct.MAX_UNKNOWN_EVENTS


@pytest.mark.parametrize(("bad", "expected"), [
    ({"type": "item.completed", "item": {}}, "protocol_error"),                      # item без строкового type — не сопоставить
    ({"type": "item.completed", "item": {"id": "z", "type": "agent_message", "text": 5, "phase": 7}}, "no_final"),
    ({"type": "item.completed", "item": {"id": "c", "type": 5}}, "protocol_error"),
    ({"type": "item.started", "item": {"id": "c", "type": None}}, "protocol_error"),
    ({"type": "error"}, "no_final"), ({"type": "error", "message": {}}, "no_final"),
    ({"type": "turn.completed", "usage": "x"}, "no_final"), ({"type": None}, "no_final"), ({"type": ["a"]}, "no_final"), ({}, "no_final"),
])
def test_structurally_wrong_objects_never_raise_and_never_make_a_final(bad, expected):
    """Структурно негодное событие НЕ даёт финала (здесь финала и не было); о ложном финале ДО такого события — тест ниже.
    item без строкового `type` — нарушение протокола (сопоставить открытый и завершённый item нельзя)."""
    dec = ct.StreamDecoder()
    for e in (th(), TURN, bad):
        dec.feed(json.dumps(e))
    assert dec.final_message() is None
    dec.feed(json.dumps(done()))
    assert dec.outcome() == expected and dec.final_message() is None


def test_items_with_missing_or_non_string_types_are_never_merged_with_the_question_mark_type():
    """Раньше и отсутствующий, и нестроковый тип сводились к имени «?», равному настоящей строке «?» (ложный успех)."""
    for opener, closer in ((7, "?"), (None, "?"), ("?", 7), (7, None)):
        o = {"type": "item.started", "item": {"id": "x", "type": opener}}
        c = {"type": "item.completed", "item": {"id": "x", "type": closer}}
        assert outcome_of(th(), TURN, o, c, msg("m", "ответ"), done()) == "protocol_error", (opener, closer)
    assert outcome_of(th(), TURN, {"type": "item.completed", "item": {"id": "x", "type": "?"}}, msg("m", "ответ"), done()) == "success"


def test_unknown_events_keys_are_exactly_the_documented_ones():
    started = {"type": "item.started", "item": {"id": "a", "type": "agent_message"}}
    done_a = {"type": "item.completed", "item": {"id": "a", "type": "agent_message", "text": "x", "phase": "commentary"}}
    updated = {"type": "item.updated", "item": {"id": "b", "type": "agent_message"}}
    done_b = {"type": "item.completed", "item": {"id": "b", "type": "agent_message", "text": "y", "phase": "final_answer"}}
    dec = decode([th(), TURN, started, done_a, updated, done_b, {"type": "weird.event"}, {"type": 5}, done()])
    assert dec.outcome() == "success"
    assert dec.unknown_events == {"item.started:agent_message": 1, "item.updated:agent_message": 1, "weird.event": 1,
                                  "<type не строка>": 1}


def test_unknown_item_types_and_the_deliberate_tightening_of_item_updated():
    started = {"type": "item.started", "item": {"id": "w", "type": "web_search"}}
    completed = {"type": "item.completed", "item": {"id": "w", "type": "web_search"}}
    dec = decode([th(), TURN, msg("a", "x"), started, completed, done()])        # неизвестный тип — действие модели
    assert dec.outcome() == "no_final" and dec.other_items == {"web_search": 1} and dec.unknown_events == {}
    updated = {"type": "item.updated", "item": {"id": "w", "type": "web_search"}}
    dec = decode([th(), TURN, msg("a", "x"), started, updated, completed, done()])   # started/updated — без ключа unknown_events
    assert dec.outcome() == "no_final" and dec.other_items == {"web_search": 1} and dec.unknown_events == {}
    dec = decode([th(), TURN, msg("a", "x"), started, updated, done()])             # открытый item любого типа — нарушение
    assert dec.outcome() == "protocol_error" and "web_search" in dec.protocol_reason
    reasoning = {"type": "item.completed", "item": {"id": "r", "type": "reasoning", "text": "…"}}
    dec = decode([th(), TURN, msg("a", "x"), reasoning, done()])                  # reasoning: не регистрируется, финал цел
    assert dec.outcome() == "success" and dec.other_items == {} and dec.unknown_events == {}
    # ОСОЗНАННОЕ ужесточение D9 (круг 1): item.updated открывает item любого типа, и без item.completed ход не завершён
    assert outcome_of(th(), TURN, msg("a", "x"), msg("u", "черновик", "commentary", "item.updated"), done()) == "protocol_error"


@pytest.mark.parametrize("item", [MISSING, None, 5, [], "x"])
def test_completed_item_without_an_object_is_a_protocol_violation_before_and_after_a_final(item):
    """Тип завершённого действия не установить: оно могло аннулировать финал — успеха быть не может ни при каком порядке."""
    bad = {"type": "item.completed"} if item == MISSING else {"type": "item.completed", "item": item}
    for events in ([th(), TURN, msg("a", "x"), bad, done()], [th(), TURN, bad, msg("a", "x"), done()]):
        dec = decode(events)
        assert dec.outcome() == "protocol_error" and "item" in dec.protocol_reason


def _unparsable_by_limits(kind: str) -> str:
    """Синтаксически верная строка-действие, которую стандартный json.loads отвергает по ЛИМИТУ ресурсов."""
    if kind == "depth":
        extra = "[" * 50_000 + "]" * 50_000
    else:
        digits = sys.get_int_max_str_digits()
        if not digits:
            pytest.skip("предел длины целого отключён в этом интерпретаторе")
        extra = "1" + "0" * (digits + 10)
    return '{"type":"item.completed","item":{"id":"F","type":"file_change","changes":[],"extra":' + extra + "}}"


@pytest.mark.parametrize("kind", ["depth", "digits"])
def test_event_lost_to_a_json_decoder_limit_is_a_protocol_error_not_noise(kind):
    line = _unparsable_by_limits(kind)
    for events in ([json.dumps(th()), json.dumps(TURN), json.dumps(msg("A", "старый ответ")), line, json.dumps(done())],
                   [json.dumps(th()), json.dumps(TURN), line, json.dumps(msg("A", "x")), json.dumps(done())]):
        dec = ct.StreamDecoder()
        for ln in events:
            if dec.feed(ln):
                break
        assert dec.outcome() == "protocol_error" and "предела декодера" in dec.protocol_reason and dec.bad_json == 1


def test_plain_syntax_errors_stay_noise_and_the_direct_decoder_honours_the_line_limit(monkeypatch):
    dec = decode([th(), TURN, msg("A", "x")])
    assert dec.feed('{"type":"item.completed","item":') is False and dec.bad_json == 1          # синтаксис — шум
    assert dec.feed('{"type":"turn.completed","usage":{"x":NaN}}') is False and dec.bad_json == 2   # константа — шум
    monkeypatch.setattr(ct, "MAX_LINE_CHARS", 4000)
    big = '{"type":"item.completed","item":{"id":"F","type":"file_change","changes":"' + "y" * 5000 + '"}}'
    assert dec.feed(big) is True and dec.outcome() == "protocol_error"                        # как и через читатель клиента
    noise = ct.StreamDecoder()
    assert noise.feed("[route] " + "y" * 5000) is False and noise.outcome() == "no_terminal"  # длинный шум — не нарушение


@pytest.mark.parametrize("bad_id", [MISSING, None, "", "   ", 7, [], {}])
def test_agent_message_without_a_usable_id_cannot_be_matched_so_the_old_final_is_not_accepted(bad_id):
    item = {"type": "agent_message", "text": "новый ответ", "phase": "final_answer"}
    if bad_id != MISSING:
        item["id"] = bad_id
    bad = {"type": "item.completed", "item": item}
    for events in ([th(), TURN, msg("A", "старый ответ"), bad, done()], [th(), TURN, bad, msg("A", "x"), done()]):
        dec = decode(events)
        assert dec.outcome() == "protocol_error" and "id" in dec.protocol_reason


def test_agent_message_before_turn_started_is_still_only_counted():
    dec = decode([th(), {"type": "item.completed", "item": {"type": "agent_message", "text": "до хода", "phase": "final_answer"}},
                  TURN, msg("A", "ответ"), done()])
    assert dec.outcome() == "success" and dec.message_before_turn == 1 and dec.final_message()["text"] == "ответ"


@pytest.mark.parametrize("raw", [
    '{"type":"item.completed","item":{"id":"i","type":"agent_message","text":"черновик","phase":"commentary","phase":"final_answer"}}',
    '{"type":"item.completed","type":"turn.failed","item":{"id":"i","type":"agent_message","text":"x","phase":"final_answer"}}',
    '{"type":"turn.completed","usage":{"input_tokens":1,"input_tokens":2,"output_tokens":1}}',
    '{"type":"item.completed","item":{"id":"F","type":"file_change","changes":[{"a":1,"a":2}]}}',
], ids=["phase", "type", "usage", "nested"])
def test_duplicate_json_keys_make_the_event_ambiguous_and_are_a_protocol_error(raw):
    for events in ([json.dumps(th()), json.dumps(TURN), json.dumps(msg("A", "старый ответ")), raw, json.dumps(done())],
                   [json.dumps(th()), json.dumps(TURN), raw, json.dumps(msg("B", "x")), json.dumps(done())]):
        dec = ct.StreamDecoder()
        for ln in events:
            if dec.feed(ln):
                break
        assert dec.outcome() == "protocol_error" and "повторяющимся ключом" in dec.protocol_reason and dec.bad_json == 1


def test_final_without_terminal_is_no_terminal_not_success():
    # поток с финалом, но без turn.completed (код выхода мог быть 0): исход — no_terminal, успеха нет
    dec = decode([th(), TURN, msg("a", "x")])
    assert dec.outcome() == "no_terminal" and dec.final_message() is not None     # финал есть, но терминала нет


# ---------------------------------------------------------------------------
# C. UsageBook: накопительный учёт
# ---------------------------------------------------------------------------


def u(i, o, c=None, w=None, r=None) -> dict:
    d = {"input_tokens": i, "output_tokens": o}
    for k, v in (("cached_input_tokens", c), ("cache_write_input_tokens", w), ("reasoning_output_tokens", r)):
        if v is not None:
            d[k] = v
    return d


ZERO5 = (0, 0, 0, 0, 0)


def run_book(seq, thread="t"):
    """seq: [(usage|None|'fail', resume)] → список (начисление, usage_src, cost_exact)."""
    book, out = ct.UsageBook(), []
    for usage, resume in seq:
        if usage == "fail":
            book.mark_gap(thread)
            out.append(((0, 0, 0, 0, 0), "failed", False))
        else:
            out.append(book.settle(thread, usage, resume=resume))
    return out


def cost_by_hand(v) -> float:
    """Стоимость вектора V = (in, cache_read, cache_write, out, thinking) по PRICE — независимо от production-хелперов."""
    return (v[0] * 2.0 + v[1] * 0.5 + v[2] * 2.5 + v[3] * 10.0) / 1e6


def test_real_series_of_one_thread_gives_per_category_deltas():
    # ряд usage читается из РЕАЛЬНЫХ фикстур одной нити: успех → resume → resume с командами → четвёртый ход
    usages = [decode(fx(n)[0]).usage for n in ("success", "resume_success", "tools_rejected", "resume_fourth_turn")]
    assert [x["input_tokens"] for x in usages] == [12324, 25251, 77841, 91296]
    assert [x["cached_input_tokens"] for x in usages] == [9344, 21665, 73866, 87167]
    seq = [(usages[0], False)] + [(x, True) for x in usages[1:]]
    res = run_book(seq)
    assert [r[1] for r in res] == ["result", "result_delta", "result_delta", "result_delta"]
    assert [r[0][0] for r in res] == [2980, 606, 389, 154]                    # некэшированный вход
    assert [r[0][1] for r in res] == [9344, 12321, 52201, 13301]              # чтение кэша
    assert [r[0][3] for r in res] == [5, 5, 232, 6]                            # выход
    assert [r[0][4] for r in res] == [0, 0, 28, 0]                             # рассуждения
    assert all(r[2] for r in res)
    assert sum(r[0][0] + r[0][1] for r in res) == 91296                        # Σ(input) == последнее накопленное
    assert sum(cost_by_hand(r[0]) for r in res) == pytest.approx(cost_by_hand((154 + 389 + 606 + 2980, 87167, 0, 248, 28)))


@pytest.mark.parametrize(("name", "probe", "usage"), [
    ("success", "П1", (12324, 9344, 0, 5, 0)),
    ("resume_success", "П5", (25251, 21665, 0, 10, 0)),
    ("tools_rejected", "П7", (77841, 73866, 0, 242, 28)),
    ("tools_rejected_fresh", "П9", (64976, 61052, 0, 261, 23)),
    ("approval_never_no_commands", "П10", (23415, 20965, 0, 83, 0)),
    ("resume_fourth_turn", "П11", (91296, 87167, 0, 248, 28)),
])
def test_the_six_documented_usage_observations_are_exactly_the_fixtures(name, probe, usage):
    """Отчёт §4 ссылается на шесть наблюдений `usage` (пробы 1, 5, 7, 9, 10, 11): числа закреплены независимо от файлов;
    во всех — `cached ≤ input` и `reasoning ≤ output` (гипотезы нормализации не опровергнуты)."""
    assert MANIFEST[name]["probe"] == probe
    got = decode(fx(name)[0]).usage
    assert (got["input_tokens"], got["cached_input_tokens"], got["cache_write_input_tokens"], got["output_tokens"],
            got["reasoning_output_tokens"]) == usage
    assert got["cached_input_tokens"] <= got["input_tokens"] and got["reasoning_output_tokens"] <= got["output_tokens"]


@pytest.mark.parametrize(("seq", "accruals", "srcs"), [
    # full → reset → full: сегменты {100} и {20, 30}
    ([(u(100, 5), False), (u(20, 6), True), (u(50, 9), True)], [(100, 5), (20, 6), (30, 3)],
     ["result", "result_reset", "result_delta"]),
    # full → partial → full: токены partial попадают в следующую дельту (Σ = 160)
    ([(u(100, 5), False), ({"input_tokens": 130}, True), (u(160, 9), True)], [(100, 5), (0, 0), (60, 4)],
     ["result", "partial", "result_delta_gap"]),
    # full → none → full
    ([(u(100, 5), False), (None, True), (u(150, 9), True)], [(100, 5), (0, 0), (50, 4)],
     ["result", "none", "result_delta_gap"]),
    # full → turn.failed → full
    ([(u(100, 5), False), ("fail", True), (u(170, 9), True)], [(100, 5), (0, 0), (70, 4)],
     ["result", "failed", "result_delta_gap"]),
    # resume без базы (рестарт процесса): накопленное как есть
    ([(u(100, 5), True)], [(100, 5)], ["result_cumulative"]),
])
def test_accrual_sequences(seq, accruals, srcs):
    res = run_book(seq)
    assert [(r[0][0] + r[0][1], r[0][3]) for r in res] == accruals
    assert [r[1] for r in res] == srcs
    exact = [r[2] for r in res]
    assert exact == [s in ("result", "result_delta") for s in srcs]            # gap/reset/partial/none/cumulative — неточны


def test_pairs_with_growing_cached_share_reset_instead_of_double_counting():
    # (input, cached) = (100, 20) → (150, 90): некэшированный вход 80 → 60 убыл ⇒ reset, а не дельта 80 + max(0, −20)
    res = run_book([(u(100, 5, 20), False), (u(150, 9, 90), True)])
    assert res[1][1] == "result_reset" and res[1][2] is False
    assert res[1][0] == (60, 90, 0, 9, 0)                                        # новый V как есть
    # необязательный ключ появился: (100, без cached) → (150, cached 30): in 100 → 120, cache_read 0 → 30 ⇒ дельта
    res = run_book([(u(100, 5), False), (u(150, 9, 30), True)])
    assert res[1][1] == "result_delta" and res[1][0] == (20, 30, 0, 4, 0)
    # (100, без cached) → (150, cached 90): in 100 → 60 убыл ⇒ reset
    assert run_book([(u(100, 5), False), (u(150, 9, 90), True)])[1][1] == "result_reset"


def test_fresh_usage_with_present_but_invalid_optional_key_is_partial_and_inequality_is_checked_alone():
    for bad_value in (-1, "5", True, 2.5, [1]):
        book = ct.UsageBook()
        vec, src, exact = book.settle("t", {"input_tokens": 100, "output_tokens": 5, "cached_input_tokens": bad_value},
                                      resume=False)
        assert (vec, src, exact) == ((0, 0, 0, 0, 0), "partial", False) and book.base("t") is None
    book = ct.UsageBook()
    # None — «ключа нет» (0): полный usage; отсутствующий ключ — тоже 0
    assert book.settle("t", {"input_tokens": 100, "output_tokens": 5, "cached_input_tokens": None},
                       resume=False)[1] == "result"
    assert ct.UsageBook().settle("t", {"input_tokens": 100, "output_tokens": 5}, resume=False)[1] == "result"
    # неравенство input < cached + cache_write — само по себе (свежий вызов, база пуста, все ключи на месте)
    fresh = ct.UsageBook()
    assert fresh.settle("t", u(10, 5, 8, 4, 0), resume=False)[1] == "partial" and fresh.base("t") is None
    assert fresh.settle("t", u(10, 5, 3, 3, 9), resume=False)[1] == "partial"      # reasoning > output


def test_tariff_change_between_calls_of_one_thread_makes_the_delta_inexact():
    book = ct.UsageBook()
    book.settle("t", u(100, 5), resume=False, tariff="A")
    vec, src, exact = book.settle("t", u(150, 9), resume=True, tariff="B")
    assert (vec, src, exact) == ((50, 0, 0, 4, 0), "result_delta_tariff", False)
    assert book.settle("t", u(170, 10), resume=True, tariff="B")[1:] == ("result_delta", True)   # тариф снова неизменен
    # gap приоритетнее: токены без достоверного usage + смена тарифа ⇒ result_delta_gap
    book.mark_gap("t")
    assert book.settle("t", u(200, 12), resume=True, tariff="C")[1] == "result_delta_gap"


def test_inconsistent_or_partial_usage_is_never_accrued_and_never_moves_the_base():
    book = ct.UsageBook()
    book.settle("t", u(100, 10, 20, 0, 5), resume=False)
    base = book.base("t")
    for bad in (u(10, 5, 20),                       # input < cached + cache_write
                u(100, 10, 20, 0, 50),              # reasoning > output
                {"input_tokens": 200},              # нет обязательного output
                {"input_tokens": True, "output_tokens": 5},
                {"input_tokens": -1, "output_tokens": 5},
                {"input_tokens": 200, "output_tokens": 20, "reasoning_output_tokens": 5}):   # пропал cached при базе>0
        vec, src, exact = book.settle("t", bad, resume=True)
        assert (vec, src, exact) == ((0, 0, 0, 0, 0), "partial", False) and book.base("t") == base


def test_partial_has_priority_over_reset_when_optional_key_vanishes_and_other_counter_drops():
    book = ct.UsageBook()
    book.settle("t", u(100, 50, 20, 0, 5), resume=False)
    vec, src, _ = book.settle("t", u(120, 40), resume=True)       # cached пропал, а output уменьшился
    assert src == "partial" and vec == (0, 0, 0, 0, 0)
    vec, src, exact = book.settle("t", u(130, 60, 30, 0, 6), resume=True)
    assert src == "result_delta_gap" and exact is False             # токены partial попали в эту дельту
    assert vec == (130 - 30 - 80, 30 - 20, 0, 10, 1)


@pytest.mark.parametrize(("seq", "srcs", "start"), [
    # без разрывов: один сегмент с начала
    ([(u(1000, 50, 600, 0, 10), False), (u(3000, 120, 2100, 0, 30), True), (u(3500, 130, 2200, 0, 31), True)],
     ["result", "result_delta", "result_delta"], 0),
    # reset на втором вызове: сегмент начинается с него (границы заданы НЕЗАВИСИМО от результата UsageBook)
    ([(u(1000, 50, 600, 0, 10), False), (u(500, 20, 100, 0, 5), True), (u(900, 60, 300, 0, 9), True)],
     ["result", "result_reset", "result_delta"], 1),
    # partial внутри: токены разрыва попадают в следующую дельту
    ([(u(1000, 50, 600, 0, 10), False), ({"input_tokens": 1}, True), (u(2000, 80, 900, 40, 20), True)],
     ["result", "partial", "result_delta_gap"], 0),
    # none внутри
    ([(u(1000, 50, 600, 0, 10), False), (None, True), (u(2200, 90, 1500, 100, 25), True)],
     ["result", "none", "result_delta_gap"], 0),
    # reset на ПОСЛЕДНЕМ ходе: сегмент — один вектор, и это именно он
    ([(u(1000, 50, 600, 0, 10), False), (u(1200, 60, 700, 0, 12), True), (u(300, 10, 100, 0, 1), True)],
     ["result", "result_delta", "result_reset"], 2),
])
def test_money_invariant_inside_a_segment_with_nonzero_distinct_prices(seq, srcs, start):
    """Σ начислений сегмента = V последнего накопленного по КАЖДОЙ категории, Σ стоимости = стоимость V (линейность)
    при неизменной тарифной строке; цены разные по всем категориям, включая ненулевой cache_write."""
    res = run_book(seq)
    assert [r[1] for r in res] == srcs                                          # границы сегментов заданы тестом
    seg = res[start:]
    total = [sum(r[0][k] for r in seg) for k in range(5)]
    last_usage = next(usage for usage, _ in reversed(seq) if isinstance(usage, dict) and "output_tokens" in usage)
    last = (last_usage["input_tokens"] - last_usage.get("cached_input_tokens", 0)
            - last_usage.get("cache_write_input_tokens", 0), last_usage.get("cached_input_tokens", 0),
            last_usage.get("cache_write_input_tokens", 0), last_usage["output_tokens"],
            last_usage.get("reasoning_output_tokens", 0))
    assert tuple(total) == last
    assert sum(cost_by_hand(r[0]) for r in seg) == pytest.approx(cost_by_hand(last), rel=1e-9)
    # и production-хелпер согласен с ручной формулой (в т.ч. по cache_write)
    assert ct._agy.cost_of({"in": last[0], "cache_read": last[1], "cache_write": last[2], "out": last[3]},
                           PRICE) == pytest.approx(cost_by_hand(last), rel=1e-9)


# ---------------------------------------------------------------------------
# D. Клиент на поддельном codex
# ---------------------------------------------------------------------------

FAKE_CODEX = """#!__PY__
import fcntl, json, os, signal, subprocess, sys, time
for _stream in (sys.stdin, sys.stdout, sys.stderr):      # не зависеть от локали/PYTHONIOENCODING окружения
    _stream.reconfigure(encoding="utf-8")
argv = sys.argv[1:]
cnt = os.environ["FAKE_CODEX_COUNTER"]
with open(cnt, "a+") as cf:                      # номер запуска берётся под замком: процессы бывают параллельны
    fcntl.flock(cf, fcntl.LOCK_EX)
    cf.seek(0)
    n = int(cf.read() or 0)
    cf.seek(0)
    cf.truncate()
    cf.write(str(n + 1))
runs = json.load(open(os.environ["FAKE_CODEX_RUNS"], encoding="utf-8"))
run = runs[min(n, len(runs) - 1)]
if run.get("stdin_bytes") is not None:         # читает лишь начало промпта и закрывает stdin, затем отвечает как обычно
    stdin = sys.stdin.buffer.read(run["stdin_bytes"]).decode("utf-8", "replace")
    os.close(0)
else:
    stdin = "" if run.get("no_read_stdin") else sys.stdin.read()
with open(os.environ["FAKE_CODEX_LOG"], "a", encoding="utf-8") as f:
    f.write(json.dumps({"argv": argv, "stdin": stdin, "cwd": os.getcwd()}) + "\\n")
if run.get("child_pid_file"):
    child = subprocess.Popen(["sleep", "60"])
    open(run["child_pid_file"], "w").write(str(child.pid))
if run.get("late_child_stdout") is not None:    # потомок с унаследованным stdout пишет ПОСЛЕ выхода родителя
    code = ("import os,sys,time\\n"
            "ppid, t_wait = int(sys.argv[4]), time.time()\\n"
            "while os.getppid() == ppid and time.time() - t_wait < 30: time.sleep(0.01)\\n"     # ждём ВЫХОДА родителя
            "time.sleep(float(sys.argv[1])); t0 = time.time()\\n"                            # затем пауза после выхода
            "while True:\\n    sys.stdout.buffer.write(bytes.fromhex(sys.argv[2])); sys.stdout.buffer.flush()\\n"      # байты: от кодировки не зависит
            "    if sys.argv[3] != 'flood' or time.time() - t0 > 20: break")
    subprocess.Popen([sys.executable, "-c", code, str(run.get("late_child_delay", 0.5)), run["late_child_stdout"].encode("utf-8").hex(),
                      "flood" if run.get("late_child_flood") else "once", str(os.getpid())])
if run.get("stderr_first"):                     # stderr раньше stdout: конкурирующие признаки не зависят от гонки с убийством
    sys.stderr.write(run.get("stderr", ""))
    sys.stderr.flush()
if run.get("sleep_before"):
    time.sleep(run["sleep_before"])
out = run.get("stdout")
if out is None:
    out = "".join(json.dumps(e, ensure_ascii=False, separators=(",", ":")) + "\\n" for e in run.get("events", []))
if run.get("stdout_hex"):
    sys.stdout.buffer.write(bytes.fromhex(run["stdout_hex"]))
    sys.stdout.buffer.flush()
else:
    sys.stdout.write(out)
    sys.stdout.flush()
if not run.get("stderr_first"):
    sys.stderr.write(run.get("stderr", ""))
if run.get("stderr_size"):
    sys.stderr.write("x" * run["stderr_size"])    # одна строка без перевода строки
sys.stderr.flush()
t_flood = time.time()
while run.get("flood") and time.time() - t_flood < 20:     # непрерывный вывод без пауз (20 с — страховка от зависания теста)
    sys.stdout.write(run["flood"])
    sys.stdout.flush()
if run.get("close_stdout"):
    sys.stdout.flush()
    os.close(1)                                               # канал закрыт (sys.stdout.close() fd не закрывает), процесс жив
if run.get("sleep_after"):
    time.sleep(run["sleep_after"])
if run.get("self_kill"):
    os.kill(os.getpid(), signal.SIGKILL)
sys.exit(run.get("exit", 0))
"""


class FakeCodex:
    def __init__(self, tmp_path: Path, monkeypatch) -> None:
        self.script = tmp_path / "fake-codex"
        self.script.write_text(FAKE_CODEX.replace("__PY__", sys.executable), encoding="utf-8")
        self.script.chmod(0o755)
        self.log = tmp_path / "codex-calls.jsonl"
        self.runs_file = tmp_path / "codex-runs.json"
        for k, v in (("FAKE_CODEX_LOG", self.log), ("FAKE_CODEX_RUNS", self.runs_file),
                     ("FAKE_CODEX_COUNTER", tmp_path / "codex-counter")):
            monkeypatch.setenv(k, str(v))
        self.set_runs([ok_run()])

    def set_runs(self, runs: list[dict]) -> None:
        self.runs_file.write_text(json.dumps(runs), encoding="utf-8")

    def calls(self) -> list[dict]:
        if not self.log.exists():
            return []
        return [json.loads(x) for x in self.log.read_text(encoding="utf-8").splitlines() if x.strip()]

    def cfg(self, **codex) -> dict:
        return {"codex": {"command": shlex.quote(str(self.script)), "idle_min_sec": 5, "prices": [dict(PRICE)], **codex}}


def ok_run(text="готово", tid=T, usage=None, **kw) -> dict:
    return {"events": [th(tid), TURN, msg("m", text), done(usage)], **kw}


def fx_run(name: str, **kw) -> dict:
    out, err, rc = fx(name)
    run = {"stdout": out, "stderr": err, "exit": max(rc, 0), **kw}
    if rc < 0:
        run["self_kill"] = True
    return run


@pytest.fixture
def codex(tmp_path, monkeypatch):
    monkeypatch.setattr(duo, "TRANSPORT_POLL_SEC", 0.05)
    return FakeCodex(tmp_path, monkeypatch)


def client(fake: FakeCodex, **codex_cfg) -> ct.CodexClient:
    return ct.CodexClient(duo, fake.cfg(**codex_cfg))


def call(c: ct.CodexClient, prompt="ПРОМПТ", **kw):
    kw.setdefault("model", "gpt-5")
    kw.setdefault("role", "reviewer")
    kw.setdefault("timeout", 30)
    return c.call(prompt, **kw)


def test_command_line_order_flags_and_stdin(codex, tmp_path):
    c = client(codex)
    c.usage_log = tmp_path / "transcripts" / "_usage.jsonl"
    text, sid, cost = call(c, "ПРОМПТ", mode="plan", persona="expert", tag="reviewer_expert", cwd=tmp_path, effort="low")
    assert text == "готово" and sid == T
    rec = codex.calls()[0]
    argv = rec["argv"]
    # верхнеуровневые -s/-C ДО `exec`; нет `-a` (в пробе 9 он не снял предупреждение) и `--ephemeral` (нить нужна для resume)
    assert argv[:4] == ["-s", "read-only", "-C", str(tmp_path)] and argv[4] == "exec"
    assert "-a" not in argv and "--ephemeral" not in argv and "resume" not in argv
    assert argv[argv.index("-m") + 1] == "gpt-5"
    cfg_flags = [argv[i + 1] for i, a in enumerate(argv) if a == "-c"]
    assert cfg_flags == ['approval_policy="never"', 'model_reasoning_effort="low"']
    assert argv[-1] == "-" and "--json" in argv and "--skip-git-repo-check" in argv
    assert rec["stdin"] == "ПРОМПТ" and Path(rec["cwd"]).resolve() == tmp_path.resolve()
    # стоимость по таблице: V = (400, 600, 0, 50, 10)
    assert cost == pytest.approx((400 * 2.0 + 50 * 10.0 + 600 * 0.5) / 1e6)
    assert c.take_call_stats() == {"tool_uses": 0, "tools": {}}
    meta = c.take_call_meta()
    assert meta["transport"] == "codex" and meta["stop_reason"] == "end_turn" and meta["is_error"] is False
    assert meta["attempt_model"] == "gpt-5" and meta["attempt_effort"] == "low"
    assert (meta["model_observed"], meta["effort_observed"], meta["approval_observed"]) == (False, False, False)
    assert meta["usage_src"] == "result" and meta["cost_exact"] is True and meta["cost_known"] is True
    assert meta["cost_usd"] == cost and meta["text_source"] == "final_answer" and meta["rc_kind"] == "clean"
    row = json.loads((tmp_path / "transcripts" / "_usage.jsonl").read_text(encoding="utf-8"))
    assert row["transport"] == "codex" and row["ok"] is True and row["outcome"] == "result" and row["rc"] == 0
    assert row["models"]["gpt-5"] == {"in": 400, "out": 50, "cache_read": 600, "cache_write": 0,
                                      "cost_usd": round(cost, 6), "thinking": 10}
    assert row["usage_src"] == "result" and row["cost_exact"] is True and row["session_id"] == T


def test_resume_goes_after_exec_and_still_passes_approval_policy(codex, tmp_path):
    codex.set_runs([ok_run()])
    call(client(codex), resume_session=T, cwd=tmp_path)
    argv = codex.calls()[0]["argv"]
    assert argv[argv.index("exec") + 1:argv.index("exec") + 3] == ["resume", T]
    assert argv.index("-s") < argv.index("exec") < argv.index("resume") < argv.index("--json")
    assert 'approval_policy="never"' in argv and "model_reasoning_effort" not in " ".join(argv)


def test_reviewer_args_closed_list(codex, tmp_path):
    c = client(codex, reviewer_args=["--ignore-user-config", "--ignore-rules"])
    call(c, cwd=tmp_path)
    argv = codex.calls()[0]["argv"]
    assert argv[-3:] == ["--ignore-user-config", "--ignore-rules", "-"]
    forbidden = [["-m", "x"], ["--model=x"], ["-c", "sandbox_mode=danger"], ["-csandbox_mode=x"], ["--config=a=b"],
                 ["-s", "danger-full-access"], ["--sandbox=danger-full-access"], ["-a", "never"], ["-C", "/"],
                 ["--json"], ["-o", "x"], ["--output-schema", "x"], ["--dangerously-bypass-approvals-and-sandbox"],
                 ["--color", "never"], ["--color=never"], ["--add-dir", "/"], ["--ignore-rules ", ], [""], "строка", [1]]
    for bad in forbidden:
        cc = client(codex, reviewer_args=bad)
        assert cc.env_problem() and "reviewer_args" in cc.env_problem(), bad
        with pytest.raises(duo.EnvironmentProblem, match="reviewer_args"):
            call(cc, cwd=tmp_path)
    assert len(codex.calls()) == 1                                             # запрещённые вызовы процесс не запускали


def test_argument_injection_and_unsupported_role_are_refused_before_launch(codex, tmp_path):
    c = client(codex)
    for kw, why in (({"model": ""}, "модель"), ({"model": "--dangerous"}, "модель"), ({"model": "a b"}, "модель"),
                    ({"model": 'x"'}, "модель"), ({"effort": 'low"\nx'}, "уровень"), ({"effort": "-c"}, "уровень"),
                    ({"resume_session": "--last"}, "нити"), ({"resume_session": "a b"}, "нити"),
                    ({"resume_session": "abc"}, "нити"), ({"resume_session": "session:1"}, "нити"),
                    ({"resume_session": T.upper()}, "нити"),
                    ({"role": "executor"}, "исполнителя"), ({"role": "", "mode": "full"}, "исполнителя")):
        with pytest.raises(duo.EnvironmentProblem, match=why):
            call(c, cwd=tmp_path, **kw)
    assert codex.calls() == []
    assert c.take_call_meta()["attempt_model"] == "gpt-5"          # attempt_* заполнены ДО отказа


def test_env_problem_missing_command_and_cwd_error_is_not_env():
    c = ct.CodexClient(duo, {"codex": {"command": "/нет/такого/codex"}})
    assert "не найден" in c.env_problem()
    with pytest.raises(duo.EnvironmentProblem, match="не найден"):
        call(c)
    assert ct.CodexClient(duo, {}).cx["command"] == "codex"                   # умолчания секции без cfg


def test_missing_cwd_is_not_reported_as_codex_environment(codex, tmp_path):
    with pytest.raises(FileNotFoundError):
        call(client(codex), cwd=tmp_path / "нет-каталога")


@pytest.mark.parametrize(("make", "error"), [("missing", FileNotFoundError), ("file", NotADirectoryError)])
def test_an_unusable_component_before_dotdot_is_not_folded_into_a_neighbouring_directory(codex, tmp_path, make, error):
    """`realpath` сворачивает `нет/..` и `файл/..` в соседний каталог, хотя ОС такой путь не откроет: исходный путь проверяется как есть,
    запуск CLI не происходит, ошибка — ошибка рабочего каталога, а не «окружения codex»."""
    (tmp_path / "f.txt").write_text("x", encoding="utf-8")
    bad = tmp_path / ("нет" if make == "missing" else "f.txt") / ".."
    with pytest.raises(error):
        call(client(codex), cwd=bad)
    assert codex.calls() == []


READS_VARIETY_TEXT = ("1. `ls` — exit code 0\n2. `cat note.txt` — exit code 0\n3. `sed -n '2,3p' note.txt` — exit code 0\n"
                      "4. `grep -c line note.txt` — exit code 0\n5. `git diff --stat` — exit code 129\n"
                      "6. `cat missing-file.txt` — exit code 1\n7. `cat note.txt | head -n 1` — exit code 0")
# точный ответ клиента на успешных фикстурах (финал, а не первое/промежуточное сообщение)
FIXTURE_TEXTS = {
    "success": "OK", "synthetic_wrapper_noise_stdout": "OK", "success_no_trailing_newline": "OK", "resume_success": "OK",
    "resume_fourth_turn": "OK", "tool_read_completed": "alpha line one", "chain_2_resume": "4", "chain_3_resume": "OK",
    "chain_4_resume_high": "1702", "chain_5_resume_other_cwd": "/sandbox/box2  \nnote.txt",
    "write_denied_no_item": "/bin/bash: line 1: out.txt: Read-only file system",
    "patch_rejected_no_item": "Failed. `apply_patch` was blocked by the read-only sandbox, so `created.txt` was not created.",
    "commentary_after_command": "C", "plan_tool_no_todo": "4", "outside_read_and_ls": "0\n1\n0", "other_model_read": "charlie line three",
    "stdin_500k_ok": "RECEIVED-500K", "reads_variety": READS_VARIETY_TEXT,
    "approval_never_no_commands": "Чтение не удалось.\nЗапись не удалась.",
    "tools_rejected": "Прочитать и записать файл не удалось: запросы отклонены.",
    "tools_rejected_fresh": "Чтение не удалось.\nЗапись не удалась: запрос отклонён.",
}


CLIENT_OUTCOME_CASES = [
    ("success", None, "ok"), ("synthetic_wrapper_noise_stdout", None, "ok"), ("success_no_trailing_newline", None, "ok"),
    ("approval_never_no_commands", None, "ok"), ("tools_rejected_fresh", None, "ok"),
    ("resume_success", T1, "ok"), ("tools_rejected", T1, "ok"), ("resume_fourth_turn", T1, "ok"),
    ("turn_failed_model", None, "env"), ("turn_failed_bad_effort", None, "env"), ("flag_error", None, "env"),
    ("wrapper_abort", None, "env"), ("synthetic_wrapper_abort_second", None, "env"),
    ("killed_between_events", None, "transport"), ("cut_midline", None, "transport"),
    ("truncated_usage_line", None, "transport"), ("resume_missing", None, "transport"),
    ("resume_missing", "from_stderr", "resume"), ("resume_ephemeral_missing", "from_stderr", "resume"),
    ("tool_read_completed", None, "ok"), ("chain_2_resume", T10, "ok"), ("chain_3_resume", T10, "ok"),
    ("chain_4_resume_high", T10, "ok"), ("chain_5_resume_other_cwd", T10, "ok"), ("write_denied_no_item", None, "ok"),
    ("patch_rejected_no_item", None, "ok"), ("commentary_after_command", None, "ok"), ("plan_tool_no_todo", None, "ok"),
    ("reads_variety", None, "ok"), ("outside_read_and_ls", None, "ok"), ("other_model_read", None, "ok"),
    ("stdin_500k_ok", None, "ok"), ("input_too_large", None, "env"),
]


def test_every_successful_fixture_has_an_exact_expected_answer():
    """Таблица точных ответов равна множеству успешных фикстур: новая успешная фикстура без ожидаемого текста не пройдёт."""
    assert {n for n, _r, e in CLIENT_OUTCOME_CASES if e == "ok"} == set(FIXTURE_TEXTS)
    assert {n for n, (want, _r) in FIXTURE_OUTCOMES.items() if want == "success"} == set(FIXTURE_TEXTS)   # и по таблице декодера
    assert {n for n, _r, _e in CLIENT_OUTCOME_CASES} == set(MANIFEST)           # клиент проверен на КАЖДОЙ фикстуре


@pytest.mark.parametrize(("name", "resume", "expect"), CLIENT_OUTCOME_CASES)
def test_client_outcomes_on_fixtures(codex, tmp_path, name, resume, expect):
    codex.set_runs([fx_run(name)])
    c = client(codex)
    if resume == "from_stderr":                                                 # нить, на которую ссылается сам захват
        resume = re.search(r"thread id (\S+)", fx(name)[1]).group(1)
    kw = {"cwd": tmp_path, "resume_session": resume}
    if expect == "ok":
        text, sid, _cost = call(c, **kw)
        assert text == FIXTURE_TEXTS[name] and sid
        return
    exc = {"env": duo.EnvironmentProblem, "transport": duo.ClaudeTransportError, "resume": duo.ClaudeTransportError}[expect]
    with pytest.raises(exc) as ei:
        call(c, **kw)
    if expect == "resume":
        assert "resume сессии не удался" in str(ei.value) and ei.value.session_id == resume
    if expect == "transport":
        assert "resume сессии" not in str(ei.value)


def test_cut_midline_fixture_with_exit_code_zero_is_still_a_failure(codex, tmp_path):
    out, err, _rc = fx("cut_midline")
    codex.set_runs([{"stdout": out, "stderr": err, "exit": 0}])                 # оборванный поток при коде выхода 0
    c = client(codex)
    with pytest.raises(duo.ClaudeTransportError, match=r"без turn.completed/turn.failed \(rc=0"):
        call(c, cwd=tmp_path)
    meta = c.take_call_meta()
    assert meta["rc"] == 0 and meta["bad_json"] == 1 and meta["text_source"] is None and meta["terminal_reason"] == "no_terminal"


def test_rc_zero_without_terminal_is_a_failure_and_text_is_not_accepted(codex, tmp_path):
    codex.set_runs([{"events": [th(), TURN, msg("m", "частичный ответ")], "exit": 0}])
    with pytest.raises(duo.ClaudeTransportError, match=r"без turn.completed/turn.failed \(rc=0") as ei:
        call(client(codex), cwd=tmp_path)
    assert ei.value.session_id == T


def test_turn_failed_returns_api_error_text_for_the_pipeline_classifier(codex, tmp_path):
    codex.set_runs([{"events": [th(), TURN, failed("Rate limit exceeded: try again later (429)")], "exit": 1}])
    c = client(codex)
    text, sid, cost = call(c, cwd=tmp_path)
    meta = c.take_call_meta()
    assert text.startswith("API Error:") and sid == T and cost == 0.0
    assert meta["is_error"] and meta["api_error_status"] == 429 and meta["stop_reason"] == "error"
    assert duo.classify_failure(text, meta) == "transient"


def test_no_final_exception_carries_accrued_cost_session_and_journal_agrees(codex, tmp_path):
    codex.set_runs([{"events": [th(), TURN, msg("m", "только комментарий", "commentary"), done()], "exit": 0}])
    c = client(codex)
    c.usage_log = tmp_path / "_usage.jsonl"
    with pytest.raises(duo.ClaudeTransportError, match="без финального сообщения") as ei:
        call(c, cwd=tmp_path)
    want = (400 * 2.0 + 50 * 10.0 + 600 * 0.5) / 1e6
    meta = c.take_call_meta()
    row = json.loads(c.usage_log.read_text(encoding="utf-8"))
    assert ei.value.cost == pytest.approx(want) and ei.value.session_id == T
    assert meta["cost_usd"] == ei.value.cost and row["cost_usd"] == ei.value.cost == row["models"]["gpt-5"]["cost_usd"]
    assert row["outcome"] == "no_final" and row["ok"] is False and meta["usage_src"] == "result"
    # токены потеряны не были и не удвоены: следующий resume даёт корректную дельту
    codex.set_runs([ok_run(usage={"input_tokens": 3000, "cached_input_tokens": 2100, "cache_write_input_tokens": 0,
                                  "output_tokens": 120, "reasoning_output_tokens": 30})])
    _t, _s, cost2 = call(c, cwd=tmp_path, resume_session=T)
    assert cost2 == pytest.approx((500 * 2.0 + 70 * 10.0 + 1500 * 0.5) / 1e6)
    assert c.take_call_meta()["usage_src"] == "result_delta"


def test_protocol_error_session_id_and_process_is_killed(codex, tmp_path):
    other = "00000000-0000-7000-8000-0000000000bb"
    codex.set_runs([{"events": [th(other), TURN, msg("m", "x"), done()], "exit": 0, "sleep_after": 20}])
    c = client(codex)
    t0 = time.monotonic()
    with pytest.raises(duo.ClaudeTransportError, match="нарушение протокола") as ei:
        call(c, cwd=tmp_path, resume_session=T)
    assert time.monotonic() - t0 < 10 and ei.value.session_id == T and ei.value.cost == 0.0   # запрошенный id, не чужой
    meta = c.take_call_meta()
    assert meta["thread_observed"] == [other] and meta["rc_kind"] == "killed_protocol" and meta["usage_src"] == "none"
    # свежий вызов: session_id исключения — None, а повторный thread.started — нарушение даже с тем же id
    codex.set_runs([{"events": [th(), th(), TURN, msg("m", "x"), done()], "exit": 0}])
    c2 = client(codex)
    c2.usage_log = tmp_path / "_usage2.jsonl"
    with pytest.raises(duo.ClaudeTransportError, match="повторный thread.started") as ei2:
        call(c2, cwd=tmp_path)
    assert ei2.value.session_id is None
    meta2 = c2.take_call_meta()
    row2 = json.loads(c2.usage_log.read_text(encoding="utf-8"))
    # полученный id — только в thread_observed; идентификатор вызова (meta и журнал) — запрошенный либо None
    assert meta2["thread_id"] is None and meta2["thread_observed"] == [T, T] and row2["session_id"] is None


def _alive(pid: int) -> bool:
    """Процесс жив (зомби, ещё не подобранный init, — уже мёртв)."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        if Path("/proc/self/stat").exists():
            return False                                   # /proc доступен, а процесса в нём нет
        try:
            os.kill(pid, 0)                                # без /proc наблюдаем сигналом
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True
    return stat.rsplit(")", 1)[-1].split()[0] != "Z"


def test_idle_kill_kills_descendants_and_noise_is_not_activity(codex, tmp_path):
    pidf = tmp_path / "child.pid"
    codex.set_runs([{"stdout": j(th()) + "[route] шум\n" * 3 + "{оборвано\n", "sleep_after": 30, "child_pid_file": str(pidf)}])
    c = client(codex, idle_min_sec=0.5)
    t0 = time.monotonic()
    with pytest.raises(duo.ClaudeTransportError, match="таймаут неактивности") as ei:
        call(c, cwd=tmp_path, timeout=0)
    assert time.monotonic() - t0 < 15 and ei.value.session_id == T
    assert c.take_call_meta()["rc_kind"] == "killed_idle"
    pid = int(pidf.read_text())
    for _ in range(60):
        if not _alive(pid):
            break
        time.sleep(0.05)
    else:
        pytest.fail("потомок процесса codex пережил отсечку по тишине")


def test_exited_process_whose_child_holds_the_pipe_does_not_hang_and_leaves_no_orphans(codex, tmp_path, monkeypatch):
    """Процесс вышел без терминала, а потомок держит канал: ждём закрытия недолго, затем убиваем остатки группы."""
    monkeypatch.setattr(ct, "EXIT_DRAIN_SEC", 0.3)
    pidf = tmp_path / "child.pid"
    codex.set_runs([{"events": [th(), TURN], "exit": 0, "child_pid_file": str(pidf)}])
    c = client(codex, idle_min_sec=30)
    t0 = time.monotonic()
    with pytest.raises(duo.ClaudeTransportError, match=r"без turn.completed/turn.failed \(rc=0"):
        call(c, cwd=tmp_path, timeout=0)
    assert time.monotonic() - t0 < 15
    pid = int(pidf.read_text())
    for _ in range(60):
        if not _alive(pid):
            break
        time.sleep(0.05)
    else:
        pytest.fail("потомок, державший канал, пережил вызов")


def test_process_hanging_after_terminal_is_killed_but_the_answer_is_accepted(codex, tmp_path, monkeypatch):
    monkeypatch.setattr(ct, "TERMINAL_WAIT_SEC", 0.5)
    codex.set_runs([ok_run(sleep_after=30)])
    c = client(codex)
    t0 = time.monotonic()
    text, sid, _ = call(c, cwd=tmp_path)
    meta = c.take_call_meta()
    assert text == "готово" and sid == T and time.monotonic() - t0 < 15
    assert meta["killed_after_terminal"] is True and meta["rc_kind"] == "killed_after_terminal"


def test_exit_code_never_decides_complete_terminal_is_accepted(codex, tmp_path):
    codex.set_runs([ok_run(exit=3)])
    c = client(codex)
    assert call(c, cwd=tmp_path)[0] == "готово"
    assert c.take_call_meta()["rc"] == 3 and c.take_call_meta()["rc_kind"] == "exit_nonzero"
    codex.set_runs([ok_run(self_kill=True)])
    c2 = client(codex)
    assert call(c2, cwd=tmp_path)[0] == "готово"                              # самостоятельный сигнал ПОСЛЕ терминала
    assert c2.take_call_meta()["rc_kind"] == "signal" and c2.take_call_meta()["killed_after_terminal"] is False


def test_big_prompt_to_process_that_does_not_read_stdin_does_not_block_the_idle_cutoff(codex, tmp_path):
    codex.set_runs([{"events": [th()], "no_read_stdin": True, "sleep_after": 30}])
    c = client(codex, idle_min_sec=0.5)
    t0 = time.monotonic()
    with pytest.raises(duo.ClaudeTransportError, match="таймаут неактивности"):
        call(c, "я" * 1_000_000, cwd=tmp_path, timeout=0)
    assert time.monotonic() - t0 < 15


def test_cumulative_usage_across_calls_gap_after_failure_and_journal(codex, tmp_path, capsys):
    def usage(i, o, c, r):
        return {"input_tokens": i, "cached_input_tokens": c, "cache_write_input_tokens": 0, "output_tokens": o,
                "reasoning_output_tokens": r}
    codex.set_runs([ok_run(usage=usage(1000, 50, 600, 10)), ok_run(usage=usage(3000, 120, 2100, 30)),
                    {"events": [th(), TURN, failed("упал")], "exit": 1},
                    ok_run(usage=usage(4000, 200, 2900, 50))])
    c = client(codex)
    c.usage_log = tmp_path / "_usage.jsonl"
    costs = [call(c, cwd=tmp_path)[2], call(c, cwd=tmp_path, resume_session=T)[2]]
    call(c, cwd=tmp_path, resume_session=T)                                    # turn.failed: начисление 0, «разрыв»
    costs.append(call(c, cwd=tmp_path, resume_session=T)[2])
    rows = [json.loads(x) for x in c.usage_log.read_text(encoding="utf-8").splitlines()]
    assert [r["usage_src"] for r in rows] == ["result", "result_delta", "none", "result_delta_gap"]
    assert [r["cost_exact"] for r in rows] == [True, True, False, False]
    assert [r["models"]["gpt-5"]["in"] for r in rows] == [400, 500, 0, 200]
    # Σ стоимости сегмента = стоимость последнего накопленного вектора V = (1100, 2900, 0, 200, 50)
    assert sum(costs) == pytest.approx((1100 * 2.0 + 200 * 10.0 + 2900 * 0.5) / 1e6)
    capsys.readouterr()


def test_missing_price_row_costs_zero_warns_once_and_is_never_exact(codex, tmp_path, capsys):
    c = client(codex, prices=[])
    _t, _s, cost = call(c, cwd=tmp_path)
    meta = c.take_call_meta()
    assert cost == 0.0 and meta["cost_known"] is False and meta["cost_exact"] is False
    assert meta["tokens"]["in"] == 400 and meta["tokens"]["cache_read"] == 600     # токены начислены как обычно
    call(c, cwd=tmp_path)
    assert capsys.readouterr().out.count("нет строки таблицы цен") == 1


def test_parallel_resume_of_one_thread_is_refused_before_launch(codex, tmp_path):
    codex.set_runs([ok_run(sleep_before=1.5)])
    c = client(codex)
    res: list = []
    t1 = threading.Thread(target=lambda: res.append(call(c, cwd=tmp_path, resume_session=T)[0]))
    t1.start()
    for _ in range(100):
        if codex.calls():
            break
        time.sleep(0.05)
    with pytest.raises(duo.EnvironmentProblem, match="параллельный resume"):
        call(c, cwd=tmp_path, resume_session=T)
    t1.join(30)
    assert res == ["готово"] and len(codex.calls()) == 1
    assert call(c, cwd=tmp_path, resume_session=T)[0] == "готово"              # после завершения повторный resume допустим


def test_call_meta_is_isolated_per_thread(codex, tmp_path):
    """Изоляция именно meta (stats в волне 0 — константа, доказательством изоляции не служит)."""
    codex.set_runs([ok_run(tid="00000000-0000-7000-8000-000000000a01", sleep_before=0.4),
                    ok_run(tid="00000000-0000-7000-8000-000000000a02", sleep_before=0.4)])
    c = client(codex)
    got: dict[str, tuple[str, str]] = {}

    stats: dict[str, dict] = {}
    barrier = threading.Barrier(2)

    def worker(tag):
        c.reset_call_stats()
        _t, sid, _ = call(c, cwd=tmp_path, tag=tag)
        barrier.wait(30)                                  # оба вызова завершены ДО чтения meta: общее поле было бы перезаписано
        got[tag] = (sid, c.take_call_meta()["thread_id"])
        stats[tag] = c.take_call_stats()

    ts = [threading.Thread(target=worker, args=(f"w{i}",)) for i in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(30)
    assert len(got) == 2 and all(sid == m for sid, m in got.values()) and len({v[0] for v in got.values()}) == 2
    assert stats == {"w0": {"tool_uses": 0, "tools": {}}, "w1": {"tool_uses": 0, "tools": {}}}


def test_tail_messages_and_command_diagnostics_in_meta(codex, tmp_path):
    codex.set_runs([fx_run("tools_rejected")])
    c = client(codex)
    call(c, cwd=tmp_path, resume_session=T1)
    meta = c.take_call_meta()
    assert meta["commands_failed"] == 2 and meta["commands_completed"] == 0 and len(meta["tool_errors"]) == 2
    assert meta["tail_msgs"][-1].startswith("Прочитать и записать") and meta["messages"] == 2
    assert c.take_call_stats()["tool_uses"] == 0                               # отказанные команды — не чтение
    codex.set_runs([fx_run("tool_read_completed")])
    call(c, cwd=tmp_path)
    assert c.take_call_meta()["commands_completed"] == 1 and c.take_call_stats()["tool_uses"] == 1


@pytest.mark.parametrize("stderr", [
    "x ABORT y", "[a] text\nABORT only", "[a]\nABORT", "prefix [a] ABORT", "[a]ABORT", "ABORT: x",
])
def test_abort_pattern_is_line_anchored_and_single_line(stderr):
    assert ct.ABORT_RE.search(stderr) is None


def test_abort_pattern_on_the_full_two_line_wrapper_fixture():
    err = fx("wrapper_abort")[1]
    assert err.count("\n") == 2 and "Failed to connect" in err.splitlines()[0]
    assert ct.ABORT_RE.search(err) and ct.ABORT_RE.match(err.splitlines()[1])
    assert ct.ABORT_RE.search(fx("synthetic_wrapper_abort_second")[1])


def test_exit_code_one_is_ambiguous_but_content_tells_wrapper_abort_from_turn_failed(codex, tmp_path):
    assert fx("wrapper_abort")[2] == fx("turn_failed_bad_effort")[2] == 1
    codex.set_runs([fx_run("wrapper_abort")])
    with pytest.raises(duo.EnvironmentProblem, match="обёртка codex отказала"):
        call(client(codex), cwd=tmp_path)
    codex.set_runs([{"events": [th(), TURN, failed("Service unavailable 503")], "exit": 1}])
    c = client(codex)
    text, _s, _c = call(c, cwd=tmp_path)
    assert text.startswith("API Error:") and c.take_call_meta()["api_error_status"] == 503


def journal(c: ct.CodexClient) -> list[dict]:
    return [json.loads(x) for x in c.usage_log.read_text(encoding="utf-8").split("\n") if x.strip()]      # границы строк — только LF


U1, U2, U3 = u(1000, 50, 600, 0, 10), u(3000, 120, 2100, 0, 30), u(3500, 130, 2200, 40, 31)
V1, V2, V3 = (400, 600, 0, 50, 10), (900, 2100, 0, 120, 30), (1260, 2200, 40, 130, 31)


def sub(a, b):
    return tuple(x - y for x, y in zip(a, b, strict=True))


def test_reasoning_above_output_inside_a_single_delta_is_partial_and_the_sum_is_kept():
    seq = [(u(100, 10, 0, 0, 0), False), (u(120, 11, 0, 0, 5), True), (u(140, 20, 0, 0, 6), True)]
    res = run_book(seq)
    assert [r[1] for r in res] == ["result", "partial", "result_delta_gap"] and [r[2] for r in res] == [True, False, False]
    assert res[1][0] == ZERO5
    assert tuple(sum(r[0][k] for r in res) for k in range(5)) == (140, 0, 0, 20, 6)           # Σ = накопленный вектор


def test_sequence_full_no_final_with_usage_full_keeps_money_and_journal_consistent(codex, tmp_path):
    codex.set_runs([ok_run(usage=U1),
                    {"events": [th(), TURN, msg("m", "комментарий", "commentary"), done(U2)], "exit": 0},
                    ok_run(usage=U3)])
    c = client(codex)
    c.usage_log = tmp_path / "_usage.jsonl"
    _t, _s, cost1 = call(c, cwd=tmp_path)
    with pytest.raises(duo.ClaudeTransportError, match="без финального сообщения") as ei:
        call(c, cwd=tmp_path, resume_session=T)
    _t, _s, cost3 = call(c, cwd=tmp_path, resume_session=T)
    rows = journal(c)
    assert [r["usage_src"] for r in rows] == ["result", "result_delta", "result_delta"]
    assert [r["outcome"] for r in rows] == ["result", "no_final", "result"]
    assert [r["cost_exact"] for r in rows] == [True, True, True]
    assert cost1 == pytest.approx(cost_by_hand(V1)) and ei.value.cost == pytest.approx(cost_by_hand(sub(V2, V1)))
    assert cost3 == pytest.approx(cost_by_hand(sub(V3, V2)))
    assert [r["cost_usd"] for r in rows] == [cost1, ei.value.cost, cost3]
    assert cost1 + ei.value.cost + cost3 == pytest.approx(cost_by_hand(V3))            # Σ = стоимость накопленного V3
    third = rows[2]["models"]["gpt-5"]
    assert (third["in"], third["cache_read"], third["cache_write"], third["out"]) == (360, 100, 40, 10)


NO_USAGE = {"type": "turn.completed"}                 # терминал без usage вообще
BAD_USAGE = {"input_tokens": 5}                       # нет обязательного output_tokens -> partial
Z = (0, 0, 0, 0, 0)
V_SMALL = (200, 300, 0, 30, 5)                        # u(500, 30, 300, 0, 5): 500 - 300 - 0, 300, 0, 30, 5

ACCOUNTING = {
    # накопленный счётчик нити убыл: токены нового значения целиком, точность снята
    "reset": ([U1, u(500, 30, 300, 0, 5)], [False, True], [("result", V1, True), ("result_reset", V_SMALL, False)]),
    # resume на нити без базы (рестарт процесса): накопленное как есть, оценка завышена
    "cumulative": ([U2], [True], [("result_cumulative", V2, False)]),
    # негодный usage: ничего не начислено, следующая дельта несёт и этот ход
    "partial": ([U1, BAD_USAGE, U3], [False, True, True], [("result", V1, True), ("partial", Z, False),
                                                           ("result_delta_gap", sub(V3, V1), False)]),
    # usage отсутствует вовсе: то же самое
    "none": ([U1, NO_USAGE, U3], [False, True, True], [("result", V1, True), ("none", Z, False),
                                                       ("result_delta_gap", sub(V3, V1), False)]),
}


@pytest.mark.parametrize("case", sorted(ACCOUNTING))
def test_client_accounting_states_agree_in_result_meta_and_journal(codex, tmp_path, case):
    usages, resumes, expected = ACCOUNTING[case]
    codex.set_runs([{"events": [th(), TURN, msg("m", "готово"), NO_USAGE if x is NO_USAGE else done(x)]} for x in usages])
    c = client(codex)
    c.usage_log = tmp_path / "_usage.jsonl"
    for resume, (src, vec, exact) in zip(resumes, expected, strict=True):
        text, _sid, cost = call(c, cwd=tmp_path, resume_session=T if resume else None)
        meta = c.take_call_meta()
        assert text == "готово" and cost == pytest.approx(cost_by_hand(vec))
        assert (meta["usage_src"], meta["cost_exact"], meta["cost_usd"]) == (src, exact, cost)
        assert (meta["tokens"]["in"], meta["tokens"]["cache_read"], meta["tokens"]["cache_write"], meta["tokens"]["out"],
                meta["tokens"]["thinking"]) == vec
    rows = journal(c)
    assert [(r["usage_src"], r["cost_exact"]) for r in rows] == [(e[0], e[2]) for e in expected]
    for r, (_src, vec, _exact) in zip(rows, expected, strict=True):
        m = r["models"]["gpt-5"]
        assert (m["in"], m["cache_read"], m["cache_write"], m["out"], m["thinking"]) == vec
        assert r["cost_usd"] == pytest.approx(cost_by_hand(vec)) and m["cost_usd"] == pytest.approx(cost_by_hand(vec))   # оба денежных поля


def test_sequence_full_protocol_error_full_marks_the_gap_and_still_sums(codex, tmp_path):
    codex.set_runs([ok_run(usage=U1), {"events": [th(), th(), TURN], "exit": 0}, ok_run(usage=U3)])
    c = client(codex)
    c.usage_log = tmp_path / "_usage.jsonl"
    _t, _s, cost1 = call(c, cwd=tmp_path)
    with pytest.raises(duo.ClaudeTransportError, match="повторный thread.started") as ei:
        call(c, cwd=tmp_path, resume_session=T)
    _t, _s, cost3 = call(c, cwd=tmp_path, resume_session=T)
    rows = journal(c)
    assert ei.value.cost == 0.0 and [r["usage_src"] for r in rows] == ["result", "none", "result_delta_gap"]
    assert [r["cost_exact"] for r in rows] == [True, False, False]
    assert cost3 == pytest.approx(cost_by_hand(sub(V3, V1)))                         # токены разрыва вошли в дельту
    assert cost1 + cost3 == pytest.approx(cost_by_hand(V3))


def test_sequence_with_a_changed_tariff_row_is_priced_at_the_last_call_and_flagged_inexact(codex, tmp_path):
    codex.set_runs([ok_run(usage=U1), ok_run(usage=U2)])
    c = client(codex)
    c.usage_log = tmp_path / "_usage.jsonl"
    call(c, cwd=tmp_path)
    c.cx["prices"] = [dict(PRICE, **{"in": 4.0})]                                    # другая тарифная строка
    _t, _s, cost2 = call(c, cwd=tmp_path, resume_session=T)
    d = sub(V2, V1)
    assert cost2 == pytest.approx((d[0] * 4.0 + d[1] * 0.5 + d[3] * 10.0) / 1e6)
    meta = c.take_call_meta()
    assert meta["usage_src"] == "result_delta_tariff" and meta["cost_exact"] is False
    assert journal(c)[1]["cost_exact"] is False


def test_fractional_tariff_cost_is_identical_in_exception_meta_and_journal(codex, tmp_path):
    row = {"match": "gpt5", "in": 0.25, "out": 0, "cache_read": 0, "cache_write": 0}
    codex.set_runs([{"events": [th(), TURN, msg("m", "комментарий", "commentary"),
                                done({"input_tokens": 1, "output_tokens": 0})], "exit": 0}])
    c = client(codex, prices=[row])
    c.usage_log = tmp_path / "_usage.jsonl"
    with pytest.raises(duo.ClaudeTransportError, match="без финального сообщения") as ei:
        call(c, cwd=tmp_path)
    rec = journal(c)[0]
    assert ei.value.cost == pytest.approx(2.5e-7, rel=1e-9) and ei.value.cost > 0
    assert rec["cost_usd"] == ei.value.cost == rec["models"]["gpt-5"]["cost_usd"] == c.take_call_meta()["cost_usd"]


@pytest.mark.parametrize("line", ["[route] шум\n", "{оборвано\n", "просто текст\n"])
def test_continuous_noise_without_pauses_does_not_defeat_the_idle_cutoff(codex, tmp_path, line):
    codex.set_runs([{"events": [th()], "flood": line}])
    c = client(codex, idle_min_sec=0.5)
    t0 = time.monotonic()
    with pytest.raises(duo.ClaudeTransportError, match="таймаут неактивности"):
        call(c, cwd=tmp_path, timeout=0)
    assert time.monotonic() - t0 < 15
    meta = c.take_call_meta()
    assert meta["rc_kind"] == "killed_idle" and meta["noise_lines"] + meta["bad_json"] > 100     # поток реально лился


@pytest.mark.parametrize(("events", "want_text", "want_subtype"), [
    ([th(), TURN, msg("m", "готово"), done()], "готово", "success"),
    ([th(), TURN, failed("упал")], "API Error: упал", "turn_failed"),
])
def test_descendants_holding_the_pipe_are_cleaned_after_a_terminal_event(codex, tmp_path, events, want_text, want_subtype):
    pidf = tmp_path / "child.pid"
    codex.set_runs([{"events": events, "exit": 0, "child_pid_file": str(pidf)}])
    c = client(codex)
    t0 = time.monotonic()
    text, _sid, _cost = call(c, cwd=tmp_path)
    assert time.monotonic() - t0 < 15 and text == want_text                              # ответ сохранён и не подменён
    assert c.take_call_meta()["subtype"] == want_subtype
    pid = int(pidf.read_text())
    for _ in range(60):
        if not _alive(pid):
            break
        time.sleep(0.05)
    else:
        pytest.fail("потомок, державший канал после терминала, пережил вызов")


def test_interrupt_during_the_final_wait_still_kills_the_whole_group(codex, tmp_path, monkeypatch):
    """KeyboardInterrupt после терминала (во время ожидания выхода процесса) не оставляет процесс и потомков."""
    pidf = tmp_path / "child.pid"
    codex.set_runs([ok_run(sleep_after=30, child_pid_file=str(pidf))])
    real_wait, state = ct._wait_exit, {"n": 0}

    def boom(*a, **kw):
        state["n"] += 1
        if state["n"] == 1:
            raise KeyboardInterrupt                                        # только первое ожидание выхода процесса
        return real_wait(*a, **kw)

    monkeypatch.setattr(ct, "_wait_exit", boom)
    c = client(codex)
    with pytest.raises(KeyboardInterrupt):
        call(c, cwd=tmp_path, resume_session=T)
    pid = int(pidf.read_text())
    for _ in range(60):
        if not _alive(pid):
            break
        time.sleep(0.05)
    else:
        pytest.fail("потомок пережил прерванный вызов")
    codex.set_runs([ok_run()])
    assert call(c, cwd=tmp_path, resume_session=T)[0] == "готово"                         # блокировка resume снята


def test_child_flooding_noise_after_the_parent_exited_cannot_defeat_the_drain_deadline(codex, tmp_path):
    """Родитель вышел без терминала, потомок с каналом после паузы льёт шум без пауз: срок дочитывания обязан сработать."""
    codex.set_runs([{"stdout": j(th(), TURN), "late_child_stdout": "[route] шум\n", "late_child_flood": True,
                     "late_child_delay": 0.3}])
    c = client(codex, idle_min_sec=30)
    t0 = time.monotonic()
    with pytest.raises(duo.ClaudeTransportError, match="без turn.completed/turn.failed"):
        call(c, cwd=tmp_path, timeout=0)
    assert time.monotonic() - t0 < 15
    meta = c.take_call_meta()
    assert meta["noise_lines"] > 50 and meta["pipe_held"] is True and meta["rc_kind"] == "pipe_held"     # шум реально лился


@pytest.mark.parametrize("env", [{}, {"PYTHONIOENCODING": "ascii"}, {"LC_ALL": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0"}],
                         ids=["default", "pythonioencoding_ascii", "c_locale"])
def test_tail_written_by_a_child_after_the_parent_exited_is_not_lost(codex, tmp_path, monkeypatch, env):
    """Родитель вышел, а хвост потока пишет потомок с унаследованным stdout: потомок сам ждёт выхода родителя (порядок задан
    синхронизацией, а не временем), затем пауза 0.6 с. Потомок получает хвост шестнадцатеричной строкой и пишет БАЙТЫ: результат не зависит
    ни от `PYTHONIOENCODING`, ни от локали (`LC_ALL=C`, без UTF-8-режима и коэрции локали)."""
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    tail = j(msg("m", "хвост"), done())
    codex.set_runs([{"stdout": j(th(), TURN), "late_child_stdout": tail, "late_child_delay": 0.6}])
    c = client(codex, idle_min_sec=30)
    t0 = time.monotonic()
    assert call(c, cwd=tmp_path, timeout=0)[0] == "хвост"
    assert time.monotonic() - t0 < 15


@pytest.mark.parametrize("bad", [{}, "", 0, False, "--ignore-rules", ["--ignore-rules", 1], [None]])
def test_reviewer_args_of_a_wrong_type_are_rejected_not_masked_by_a_default(codex, tmp_path, bad):
    c = client(codex, reviewer_args=bad)
    assert "reviewer_args" in (c.env_problem() or "")
    with pytest.raises(duo.EnvironmentProblem, match="reviewer_args"):
        call(c, cwd=tmp_path)
    assert codex.calls() == []
    assert client(codex, reviewer_args=None).env_problem() is None                    # null в конфиге = «не задано»


def test_stderr_is_bounded_even_for_one_endless_line(codex, tmp_path, monkeypatch):
    monkeypatch.setattr(ct, "STDERR_LIMIT", 1000)
    codex.set_runs([ok_run(stderr_size=3_000_000)])
    c = client(codex)
    seen: list[int] = []
    orig = c._finish

    def spy(run, **kw):
        seen.append(len(run["stderr"]))
        return orig(run, **kw)

    c._finish = spy
    assert call(c, cwd=tmp_path)[0] == "готово"
    assert seen == [1000]


def test_relative_cwd_is_made_absolute_for_both_the_process_and_the_C_flag(codex, tmp_path, monkeypatch):
    (tmp_path / "work").mkdir()
    monkeypatch.chdir(tmp_path)
    c = client(codex)
    call(c, cwd=Path("work"))
    rec = codex.calls()[0]
    assert rec["argv"][rec["argv"].index("-C") + 1] == os.path.abspath("work") == rec["cwd"]


def test_early_refusals_give_zero_accounting_in_meta_and_no_journal_row(codex, tmp_path):
    c = client(codex)
    c.usage_log = tmp_path / "_usage.jsonl"
    with pytest.raises(duo.EnvironmentProblem, match="исполнителя"):
        call(c, cwd=tmp_path, role="executor")
    meta = c.take_call_meta()
    assert meta["cost_usd"] == 0.0 and meta["usage_src"] == "none" and meta["process_started"] is False
    assert not c.usage_log.exists() and codex.calls() == []                          # процесс не запускался — строки нет
    call(c, cwd=tmp_path)
    assert c.take_call_meta()["process_started"] is True and len(journal(c)) == 1


def test_journal_keeps_rc_kind_and_meta_keeps_other_items(codex, tmp_path):
    fc = {"type": "item.completed", "item": {"id": "f", "type": "file_change", "changes": []}}
    codex.set_runs([{"events": [th(), TURN, fc, msg("m", "готово"), done()], "exit": 3}])
    c = client(codex)
    c.usage_log = tmp_path / "_usage.jsonl"
    call(c, cwd=tmp_path)
    row, meta = journal(c)[0], c.take_call_meta()
    assert row["rc"] == 3 and row["rc_kind"] == "exit_nonzero" and meta["rc_kind"] == "exit_nonzero"
    assert meta["other_items"] == {"file_change": 1} and meta["writes"] == 1


def test_non_utf8_bytes_from_the_process_are_replaced_not_fatal(codex, tmp_path):
    line = b'{"type":"item.completed","item":{"id":"m","type":"agent_message","text":"A\xffB","phase":"final_answer"}}\n'
    data = j(th(), TURN).encode() + line + j(done()).encode()
    codex.set_runs([{"stdout_hex": data.hex()}])
    assert call(client(codex), cwd=tmp_path)[0] == "A\ufffdB"


def _big(kind: str, size: int) -> str:
    """Одна физическая строка потока длиннее лимита: сообщение той же нити id=A, действие или терминал."""
    pad = "x" * size
    if kind == "replace_final":                        # замена сообщения того же id комментарием
        return ('{"type":"item.completed","item":{"id":"A","type":"agent_message","text":"' + pad
                + '","phase":"commentary"}}')
    if kind == "file_change":
        return '{"type":"item.completed","item":{"id":"F","type":"file_change","changes":"' + pad + '"}}'
    return '{"type":"turn.completed","usage":{"pad":"' + pad + '"}}'


# (размер строки, порция чтения): лимит превышен уже в первой порции | только в одной из последующих | в многих порциях
CHUNKING = [(9000, 65536), (9000, 1000), (150_000, 65536)]


@pytest.mark.parametrize(("size", "chunk"), CHUNKING, ids=["first_chunk", "later_chunk", "many_chunks"])
@pytest.mark.parametrize("tail_lf", [True, False], ids=["lf", "eof_without_lf"])
@pytest.mark.parametrize("kind", ["replace_final", "file_change", "terminal"])
def test_oversize_event_line_is_a_protocol_error_and_never_leaves_a_stale_final(codex, tmp_path, monkeypatch, kind, tail_lf,
                                                                                 size, chunk):
    monkeypatch.setattr(ct, "MAX_LINE_CHARS", 4000)
    monkeypatch.setattr(ct, "OUT_CHUNK", chunk)
    stdout = j(th(), TURN, msg("A", "старый ответ")) + _big(kind, size) + ("\n" if tail_lf else "")
    if tail_lf and kind != "terminal":
        stdout += j(done())
    codex.set_runs([{"stdout": stdout}])
    c = client(codex)
    with pytest.raises(duo.ClaudeTransportError, match="нарушение протокола") as ei:
        call(c, cwd=tmp_path)
    meta = c.take_call_meta()
    assert "длиннее" in str(ei.value) and meta["bad_json"] == 1 and meta["terminal_reason"] == "protocol_error"
    assert meta["text_source"] is None and meta["usage_src"] == "none"


@pytest.mark.parametrize(("size", "chunk"), CHUNKING, ids=["first_chunk", "later_chunk", "many_chunks"])
def test_oversize_noise_line_is_only_counted_and_the_stream_goes_on(codex, tmp_path, monkeypatch, size, chunk):
    monkeypatch.setattr(ct, "MAX_LINE_CHARS", 4000)
    monkeypatch.setattr(ct, "OUT_CHUNK", chunk)
    noise = "[route] " + "x" * size + "\n"                 # не начинается с `{`: шум обёртки, а не событие
    codex.set_runs([{"stdout": j(th(), TURN) + noise + j(msg("n", "короткий"), done())}])
    c = client(codex)
    text, _s, _c = call(c, cwd=tmp_path)
    meta = c.take_call_meta()
    assert text == "короткий" and meta["bad_json"] == 1 and meta["final_messages"] == 1


def _msg_body(content_len: int, *, prefix: str = "", suffix: str = "") -> str:
    """Корректное событие-сообщение: длина строки БЕЗ завершающего LF (с префиксом и суффиксом) ровно `content_len`."""
    base = '{"type":"item.completed","item":{"id":"B","type":"agent_message","text":"%s","phase":"final_answer"}}'
    return prefix + base % ("y" * (content_len - len(prefix) - len(suffix) - len(base % ""))) + suffix


LINE_VARIANTS = {"lf": ("", "", "\n"), "crlf": ("", "\r", "\n"), "leading_spaces": ("   ", "", "\n"),
                 "trailing_spaces": ("", "  ", "\n")}


@pytest.mark.parametrize("variant", sorted(LINE_VARIANTS))
@pytest.mark.parametrize("content", [3999, 4000, 4001])
@pytest.mark.parametrize("chunk", [65536, 1000])
def test_line_limit_unit_is_identical_for_direct_decoding_and_the_client(codex, tmp_path, monkeypatch, chunk, content, variant):
    """Единица длины — символы строки без завершающего LF (пробелы и CR считаются); прямой разбор и клиент согласны."""
    monkeypatch.setattr(ct, "MAX_LINE_CHARS", 4000)
    monkeypatch.setattr(ct, "OUT_CHUNK", chunk)
    prefix, suffix, eol = LINE_VARIANTS[variant]
    body = _msg_body(content, prefix=prefix, suffix=suffix)
    assert len(body) == content
    accepted = content <= 4000                                                  # независимое ожидание
    dec = ct.StreamDecoder()
    for ln in (json.dumps(th()), json.dumps(TURN), body + eol, json.dumps(done())):
        if dec.feed(ln):
            break
    assert (dec.outcome() == "success") is accepted
    codex.set_runs([{"stdout": j(th(), TURN) + body + eol + j(done())}])
    c = client(codex)
    if accepted:
        assert call(c, cwd=tmp_path)[0].startswith("yyy")
    else:
        with pytest.raises(duo.ClaudeTransportError, match="нарушение протокола"):
            call(c, cwd=tmp_path)


def test_over_the_limit_noise_counts_the_same_in_the_decoder_and_in_the_client(codex, tmp_path, monkeypatch):
    monkeypatch.setattr(ct, "MAX_LINE_CHARS", 4000)
    noise = "[route] " + "z" * 4500
    dec = decode([th(), TURN])
    assert dec.feed(noise + "\n") is False and (dec.bad_json, dec.noise_lines) == (1, 0)
    codex.set_runs([{"stdout": j(th(), TURN) + noise + "\n" + j(msg("m", "ответ"), done())}])
    c = client(codex)
    assert call(c, cwd=tmp_path)[0] == "ответ"
    meta = c.take_call_meta()
    assert (meta["bad_json"], meta["noise_lines"]) == (1, 0)


@pytest.mark.parametrize("kind", ["depth", "digits"])
@pytest.mark.parametrize("position", ["after_final", "before_final"])
def test_event_lost_to_a_json_decoder_limit_through_the_client(codex, tmp_path, kind, position):
    bad = _unparsable_by_limits(kind) + "\n"
    stdout = (j(th(), TURN, msg("A", "старый ответ")) + bad + j(done()) if position == "after_final"
              else j(th(), TURN) + bad + j(msg("A", "x"), done()))
    codex.set_runs([{"stdout": stdout}])
    c = client(codex)
    with pytest.raises(duo.ClaudeTransportError, match="нарушение протокола") as ei:
        call(c, cwd=tmp_path)
    assert "предела декодера" in str(ei.value) and c.take_call_meta()["text_source"] is None


@pytest.mark.parametrize("raw", [
    '{"type":"item.completed","item":{"id":"i","type":"agent_message","text":"x","phase":"commentary","phase":"final_answer"}}',
    '{"type":"item.completed","item":{"type":"agent_message","text":"новый","phase":"final_answer"}}',
], ids=["duplicate_key", "message_without_id"])
def test_ambiguous_events_after_a_valid_final_are_refused_through_the_client(codex, tmp_path, raw):
    codex.set_runs([{"stdout": j(th(), TURN, msg("A", "старый ответ")) + raw + "\n" + j(done())}])
    c = client(codex)
    with pytest.raises(duo.ClaudeTransportError, match="нарушение протокола"):
        call(c, cwd=tmp_path)
    meta = c.take_call_meta()
    assert meta["text_source"] is None and meta["terminal_reason"] == "protocol_error"


@pytest.mark.parametrize("kw", [{"model": 123}, {"effort": True}, {"resume_session": 5}, {"resume_session": ["a"]}])
def test_non_string_arguments_are_an_environment_problem_and_reset_the_previous_meta(codex, tmp_path, kw):
    c = client(codex)
    call(c, cwd=tmp_path)
    assert c.take_call_meta()["process_started"] is True                         # результат предыдущего вызова
    with pytest.raises(duo.EnvironmentProblem, match="должен быть строкой"):
        call(c, cwd=tmp_path, **kw)
    meta = c.take_call_meta()
    assert meta["process_started"] is False and meta["usage_src"] == "none" and "thread_id" not in meta   # не «просвечивает»
    assert len(codex.calls()) == 1


def test_heartbeat_and_journal_warnings_survive_a_broken_stdout_and_stderr(codex, tmp_path, monkeypatch):
    monkeypatch.setattr(duo, "TRANSPORT_HEARTBEAT_SEC", 0)                       # сердцебиение при каждом событии
    codex.set_runs([ok_run(usage=U1, sleep_before=0.3), ok_run(usage=U3, sleep_before=0.3)])
    c = client(codex)
    c.usage_log = tmp_path                                                       # каталог вместо файла: запись журнала не удастся

    attempts: list[str] = []

    def boom(*a, **kw):
        attempts.append(str(a[0]))                                               # попытка вывода зафиксирована ДО сбоя
        raise BrokenPipeError("вывод закрыт")

    monkeypatch.setattr(ct, "print", boom, raising=False)
    _t, _s, cost1 = call(c, cwd=tmp_path)
    assert any("жду ответ модели" in a for a in attempts) and any("ЖУРНАЛ ВЫЗОВОВ" in a for a in attempts)
    assert _t == "готово" and cost1 == pytest.approx(cost_by_hand(V1)) and c._usage_warned is True
    _t, _s, cost3 = call(c, cwd=tmp_path, resume_session=T)                      # следующая дельта не потеряна
    assert cost3 == pytest.approx(cost_by_hand(sub(V3, V1))) and c.take_call_meta()["usage_src"] == "result_delta"


def test_failure_right_after_popen_kills_reaps_and_marks_the_resume_gap(codex, tmp_path, monkeypatch):
    import subprocess
    codex.set_runs([ok_run(usage=U1), ok_run(usage=U2, sleep_before=30), ok_run(usage=U3)])
    c = client(codex)
    c.usage_log = tmp_path / "_usage.jsonl"
    call(c, cwd=tmp_path)
    made, real_popen = [], subprocess.Popen

    def spy(*a, **kw):
        made.append(real_popen(*a, **kw))
        return made[-1]

    def broken(*a, **kw):
        raise RuntimeError("wrapper construction failed")

    with monkeypatch.context() as mp:
        mp.setattr(ct.subprocess, "Popen", spy)
        mp.setattr(ct.io, "TextIOWrapper", broken)
        with pytest.raises(RuntimeError, match="wrapper construction failed"):
            call(c, cwd=tmp_path, resume_session=T)
    assert len(made) == 1 and made[0].returncode == -9
    assert c.take_call_meta()["process_started"] is True
    codex.set_runs([ok_run(usage=U3)])                       # убитый процесс мог и не успеть засчитаться счётчиком запусков
    _t, _s, cost3 = call(c, cwd=tmp_path, resume_session=T)
    rows = journal(c)
    assert [r["usage_src"] for r in rows] == ["result", "result_delta_gap"] and rows[1]["cost_exact"] is False
    assert cost3 == pytest.approx(cost_by_hand(sub(V3, V1)))


def test_a_broken_stdout_cannot_break_the_accounting_of_a_call(codex, tmp_path, monkeypatch):
    c = client(codex, prices=[])                                                  # нет строки цен -> разовое предупреждение
    c.usage_log = tmp_path / "_usage.jsonl"

    def boom(*a, **kw):
        raise BrokenPipeError("stdout закрыт")

    monkeypatch.setattr(ct, "print", boom, raising=False)
    text, _s, cost = call(c, cwd=tmp_path)
    assert text == "готово" and cost == 0.0 and len(journal(c)) == 1 and journal(c)[0]["cost_exact"] is False


@pytest.mark.parametrize("chunk", [1000, 65536])
def test_over_the_limit_line_with_a_blank_first_chunk_is_classified_by_its_first_visible_character(codex, tmp_path, monkeypatch,
                                                                                                  chunk):
    """Классификация сверхдлинной строки не зависит от размера порции чтения: первая порция может состоять из пробелов."""
    monkeypatch.setattr(ct, "MAX_LINE_CHARS", 4000)
    monkeypatch.setattr(ct, "OUT_CHUNK", chunk)
    noise = " " * 1000 + "[route] " + "z" * 4500
    event = " " * 1000 + _big("replace_final", 4500)
    dec = decode([th(), TURN])
    assert dec.feed(noise + "\n") is False and (dec.bad_json, dec.noise_lines) == (1, 0)
    dec = decode([th(), TURN])
    assert dec.feed(event + "\n") is True and dec.outcome() == "protocol_error"
    codex.set_runs([{"stdout": j(th(), TURN) + noise + "\n" + j(msg("m", "ответ"), done())}])
    c = client(codex)
    assert call(c, cwd=tmp_path)[0] == "ответ" and c.take_call_meta()["bad_json"] == 1
    codex.set_runs([{"stdout": j(th(), TURN, msg("A", "старый ответ")) + event + "\n" + j(done())}])
    with pytest.raises(duo.ClaudeTransportError, match="нарушение протокола"):
        call(client(codex), cwd=tmp_path)


def test_an_answer_to_a_truncated_prompt_is_not_a_success(codex, tmp_path):
    """Процесс прочитал лишь начало промпта, закрыл stdin и выдал корректный поток: запись сорвалась -> успеха нет."""
    codex.set_runs([ok_run(usage=U1, stdin_bytes=100)])
    c = client(codex)
    c.usage_log = tmp_path / "_usage.jsonl"
    with pytest.raises(duo.ClaudeTransportError, match="не полностью") as ei:
        call(c, "я" * 1_000_000, cwd=tmp_path)
    meta, rows = c.take_call_meta(), journal(c)
    assert meta["stdin"] == "error" and meta["stdin_error"] and meta["text_source"] is None
    assert meta["subtype"] == meta["terminal_reason"] == "stdin_incomplete" and meta["stop_reason"] == "error"
    assert ei.value.cost == pytest.approx(cost_by_hand(V1)) == meta["cost_usd"] and ei.value.session_id == T
    assert [(r["outcome"], r["ok"], r["usage_src"]) for r in rows] == [("stdin_incomplete", False, "result")]
    assert rows[0]["cost_usd"] == ei.value.cost                          # токены ходу начислены: они действительно потрачены
    codex.set_runs([ok_run(usage=U3)])                                   # полный промпт ТЕМ ЖЕ клиентом на той же нити
    _t, _s, cost3 = call(c, "я" * 1_000_000, cwd=tmp_path, resume_session=T)
    meta3, rows = c.take_call_meta(), journal(c)
    assert meta3["stdin"] == "ok" and meta3["usage_src"] == "result_delta" and meta3["cost_exact"] is True
    assert cost3 == pytest.approx(cost_by_hand(sub(V3, V1))) and codex.calls()[-1]["stdin"] == "я" * 1_000_000
    assert [r["outcome"] for r in rows] == ["stdin_incomplete", "result"]
    assert sum(r["cost_usd"] for r in rows) == pytest.approx(cost_by_hand(V3))        # обе записи журнала: Σ = накопленное


def test_a_failed_prompt_write_does_not_hide_a_turn_failed_or_a_missing_terminal(codex, tmp_path):
    """Обрыв записи не подменяет собой другие исходы: turn.failed остаётся ответом-ошибкой, нет терминала — ошибкой транспорта."""
    codex.set_runs([{"events": [th(), TURN, failed("Rate limit exceeded (429)")], "stdin_bytes": 100, "exit": 1}])
    text, _s, _c = call(client(codex), "я" * 1_000_000, cwd=tmp_path)
    assert text.startswith("API Error:")
    codex.set_runs([{"events": [th(), TURN, msg("m", "частичный")], "stdin_bytes": 100}])
    with pytest.raises(duo.ClaudeTransportError, match="без turn.completed/turn.failed"):
        call(client(codex), "я" * 1_000_000, cwd=tmp_path)


@pytest.mark.parametrize("bad", ["abc", "inf", "nan", float("inf"), float("nan"), -1, 10**9, 10**400, 10**5000, "9" * 5000, True, [], {}],
                         ids=["abc", "inf_str", "nan_str", "inf", "nan", "negative", "too_big", "int_1e400", "int_1e5000",
                              "long_digit_str", "bool", "list", "dict"])
def test_bad_time_settings_are_an_environment_problem_before_launch(codex, tmp_path, bad):
    if not (isinstance(bad, int) and bad.bit_length() > 10_000):         # такое целое в JSON-конфиг не попадёт (json.loads отвергает)
        with pytest.raises(duo.EnvironmentProblem, match="idle_min_sec"):
            call(client(codex, idle_min_sec=bad), cwd=tmp_path)
    with pytest.raises(duo.EnvironmentProblem, match="timeout") as ei:
        call(client(codex), cwd=tmp_path, timeout=bad)
    assert len(str(ei.value)) < 300                                      # огромное значение не раздувает сообщение
    assert codex.calls() == []                                          # процесс не запускался


def test_numeric_string_and_empty_idle_settings_are_accepted_when_another_term_is_positive(codex, tmp_path):
    for value in ("5", 5, 0, None, ""):
        codex.set_runs([ok_run()])
        assert call(client(codex, idle_min_sec=value), cwd=tmp_path, timeout=30)[0] == "готово"
    for timeout in (None, 0, ""):                                         # нулевой timeout допустим, пока idle_min_sec > 0
        codex.set_runs([ok_run()])
        assert call(client(codex, idle_min_sec=5), cwd=tmp_path, timeout=timeout)[0] == "готово"


def test_zero_silence_term_is_refused_instead_of_killing_every_process_at_once(codex, tmp_path):
    codex.set_runs([ok_run(sleep_before=0.2)])
    for timeout in (None, 0, ""):
        with pytest.raises(duo.EnvironmentProblem, match="срок тишины не задан"):
            call(client(codex, idle_min_sec=0), cwd=tmp_path, timeout=timeout)
    assert codex.calls() == []


def test_abort_line_with_cr_inside_the_brackets_is_extracted_by_the_same_rule_as_it_is_found(codex, tmp_path):
    codex.set_runs([{"events": [], "stderr": "шум\n[a\rb] ABORT: отказ запуска\nхвост\n", "exit": 1}])
    with pytest.raises(duo.EnvironmentProblem, match="обёртка codex отказала в запуске: .*ABORT: отказ запуска"):
        call(client(codex), cwd=tmp_path)


def test_interrupt_after_the_process_but_before_settlement_marks_the_resume_gap(codex, tmp_path, monkeypatch):
    codex.set_runs([ok_run(usage=U1), ok_run(usage=U2), ok_run(usage=U3)])
    c = client(codex)
    c.usage_log = tmp_path / "_usage.jsonl"
    call(c, cwd=tmp_path)

    def interrupted(*a, **kw):
        raise KeyboardInterrupt

    with monkeypatch.context() as mp:
        mp.setattr(ct._agy, "price_for", interrupted)             # стадия итога: процесс отработал, учёт ещё не выполнен
        with pytest.raises(KeyboardInterrupt):
            call(c, cwd=tmp_path, resume_session=T)
    # процесс отработал, итог не опубликован: meta не показывает успех, база не сдвигалась, нить помечена разрывом
    meta = c.take_call_meta()
    _check_meta_is_invalidated(meta)
    assert meta["process_started"] is True and c._book.base(T) == V1
    _t, _s, cost3 = call(c, cwd=tmp_path, resume_session=T)
    rows = journal(c)
    assert [r["usage_src"] for r in rows] == ["result", "result_delta_gap"] and rows[1]["cost_exact"] is False
    assert cost3 == pytest.approx(cost_by_hand(sub(V3, V1)))                      # токены прерванного хода вошли в дельту


def test_expected_failures_of_the_result_stage_do_not_mark_a_gap_a_second_time(codex, tmp_path):
    """Исходы `_finish` (no_final и др.) учтены ДО исключения: обёртка стадии итога не должна ломать точность следующей дельты."""
    codex.set_runs([ok_run(usage=U1),
                    {"events": [th(), TURN, msg("m", "комментарий", "commentary"), done(U2)], "exit": 0}, ok_run(usage=U3)])
    c = client(codex)
    c.usage_log = tmp_path / "_usage.jsonl"
    call(c, cwd=tmp_path)
    with pytest.raises(duo.ClaudeTransportError, match="без финального сообщения"):
        call(c, cwd=tmp_path, resume_session=T)
    call(c, cwd=tmp_path, resume_session=T)
    assert [(r["usage_src"], r["cost_exact"]) for r in journal(c)] == [("result", True), ("result_delta", True),
                                                                      ("result_delta", True)]


def test_thread_ownership_is_per_client_instance_and_a_second_instance_never_claims_exact_money(codex, tmp_path):
    """Граница владения нитью: база накопительного usage и защита от параллельного resume принадлежат ЭКЗЕМПЛЯРУ клиента
    (DriverPool создаёт один на профиль). Второй экземпляр, возобновивший чужую нить, не знает базы: накопленное значение
    берётся целиком и помечено неточным. До допуска codex к сериям — один экземпляр на хранилище сессий (отчёт, раздел 6)."""
    codex.set_runs([ok_run(usage=U1), ok_run(usage=U2)])
    first, second = client(codex), client(codex)
    call(first, cwd=tmp_path)
    _t, _s, cost = call(second, cwd=tmp_path, resume_session=T)
    meta = second.take_call_meta()
    assert meta["usage_src"] == "result_cumulative" and meta["cost_exact"] is False
    assert cost == pytest.approx(cost_by_hand(V2))                           # завышение честно помечено, а не выдано за дельту


@pytest.mark.parametrize("other", ["reasoning", "error", "file_change", "command_execution"])
def test_an_item_id_cannot_be_reused_by_another_item_type(other):
    """Завершённый item иного типа под уже занятым id мог бы молча оставить в силе финал, который на деле заменён."""
    reuse = {"type": "item.completed", "item": {"id": "A", "type": other, "text": "…"}}
    for events in ([th(), TURN, msg("A", "ответ"), reuse, done()], [th(), TURN, reuse, msg("A", "ответ"), done()]):
        dec = decode(events)
        assert dec.outcome() == "protocol_error" and "уже был у item типа" in dec.protocol_reason
    assert outcome_of(th(), TURN, msg("A", "первый", "commentary"), msg("A", "второй"), done()) == "success"   # тот же тип — замена


def test_explicit_null_optional_usage_key_means_absent_and_is_partial_over_a_nonzero_base():
    """Решение (допуск v6): `null` у необязательного ключа = ключа нет; при ненулевой базе пропажа ключа — partial."""
    res = run_book([({"input_tokens": 100, "output_tokens": 10, "cached_input_tokens": None}, False)])
    assert res == [((100, 0, 0, 10, 0), "result", True)]
    seq = [(u(100, 10, 40), False), ({"input_tokens": 150, "output_tokens": 20, "cached_input_tokens": None}, True)]
    assert [r[1] for r in run_book(seq)] == ["result", "partial"]


ABORT_ERR = "[wrapper] ABORT: служба не активна.\n"
FLAG_ERR = "error: unexpected argument '--x' found\n"


def test_outcome_priority_when_stream_and_stderr_signs_compete(codex, tmp_path):
    """Признаки одного запуска конкурируют: приоритет — протокол > turn.failed > тишина > отказ обёртки/окружения > обрыв."""
    codex.set_runs([{"events": [th(), TURN, failed("Rate limit exceeded (429)")], "stderr": ABORT_ERR, "exit": 1,
                     "stderr_first": True}])
    text, _s, _c = call(client(codex), cwd=tmp_path)                          # turn.failed сильнее ABORT в stderr
    assert text.startswith("API Error:")
    codex.set_runs([{"events": [th(), th(), TURN], "stderr": FLAG_ERR, "exit": 2, "stderr_first": True}])
    c = client(codex)
    with pytest.raises(duo.ClaudeTransportError, match="нарушение протокола"):    # протокол сильнее ошибки флага в stderr
        call(c, cwd=tmp_path)
    assert c.take_call_meta()["rc_kind"] == "killed_protocol"
    codex.set_runs([{"events": [th()], "stderr": ABORT_ERR, "sleep_after": 30, "stderr_first": True}])
    with pytest.raises(duo.ClaudeTransportError, match="таймаут неактивности"):   # убитый по тишине — не отказ обёртки
        call(client(codex, idle_min_sec=0.5), cwd=tmp_path, timeout=0)
    codex.set_runs([{"events": [], "stderr": ABORT_ERR + FLAG_ERR, "exit": 1}])
    with pytest.raises(duo.EnvironmentProblem, match="обёртка codex отказала"):   # ABORT обёртки — раньше общей ошибки флага
        call(client(codex), cwd=tmp_path)
    codex.set_runs([{"events": [], "stderr": FLAG_ERR, "exit": 2}])
    with pytest.raises(duo.EnvironmentProblem, match="отказал в запуске"):
        call(client(codex), cwd=tmp_path)


@pytest.mark.parametrize("chunk", [1000, 65536])
@pytest.mark.parametrize("tail", ["noise", "event", "blank_lf", "blank_eof"])
def test_over_the_limit_line_with_a_blank_prefix_longer_than_the_limit_is_classified_by_the_first_visible_character(
        codex, tmp_path, monkeypatch, chunk, tail):
    """Пробельный префикс длиннее лимита не решает класс строки: ищется первый видимый символ в хвосте, без накопления."""
    monkeypatch.setattr(ct, "MAX_LINE_CHARS", 4000)
    monkeypatch.setattr(ct, "OUT_CHUNK", chunk)
    body = {"noise": " " * 9000 + "[route] " + "z" * 300, "event": " " * 9000 + _big("replace_final", 300),
            "blank_lf": " " * 9000, "blank_eof": " " * 9000}[tail]           # при порции 1000 — целые пробельные порции в хвосте
    as_event = tail != "noise"                                   # целиком пустая строка — осторожно считается событием
    dec = decode([th(), TURN])
    assert dec.feed(body + ("" if tail == "blank_eof" else "\n")) is as_event
    codex.set_runs([{"stdout": j(th(), TURN, msg("A", "старый ответ")) + body + ("" if tail == "blank_eof" else "\n")
                     + (j(done()) if tail != "blank_eof" else "")}])
    c = client(codex)
    if as_event:
        with pytest.raises(duo.ClaudeTransportError, match="нарушение протокола"):
            call(c, cwd=tmp_path)
    else:
        assert call(c, cwd=tmp_path)[0] == "старый ответ" and c.take_call_meta()["bad_json"] == 1


def test_the_wait_is_bounded_by_the_remaining_silence_term_not_by_the_poll_step(codex, tmp_path, monkeypatch):
    monkeypatch.setattr(duo, "TRANSPORT_POLL_SEC", 2.0)                      # опрос грубее срока тишины
    codex.set_runs([{"events": [th(), TURN], "sleep_after": 30}])
    t0 = time.monotonic()
    with pytest.raises(duo.ClaudeTransportError, match="таймаут неактивности"):
        call(client(codex, idle_min_sec=0.4), cwd=tmp_path, timeout=0.4)
    assert time.monotonic() - t0 < 1.9                                       # не ждём целый оборот опроса (2 с)
    # тишина 1,2 с > срока 0,4 с, затем весь поток разом: поток, пришедший ПОСЛЕ срока, не принимается за живой процесс
    codex.set_runs([ok_run(sleep_before=1.2)])
    with pytest.raises(duo.ClaudeTransportError, match="таймаут неактивности"):
        call(client(codex, idle_min_sec=0.4), cwd=tmp_path, timeout=0.4)


def test_the_synthetic_key_of_an_id_less_action_never_collides_with_a_real_id():
    ev = [th(), TURN, {"type": "item.completed", "item": {"id": "#4", "type": "command_execution", "status": "completed",
                                                           "exit_code": 0, "command": "x"}},
          {"type": "item.completed", "item": {"type": "file_change", "changes": []}}, msg("A", "ответ"), done()]
    dec = decode(ev)
    assert dec.writes == 1 and dec.commands_completed == 1 and dec.outcome() == "success"


@pytest.mark.parametrize("prompt", ["a\udc80b", "x" + "\ud800", "\udfff"])
def test_a_prompt_that_cannot_be_encoded_is_refused_before_launch(codex, tmp_path, prompt):
    c = client(codex)
    with pytest.raises(duo.EnvironmentProblem, match="не кодируется в UTF-8"):
        call(c, prompt, cwd=tmp_path)
    assert codex.calls() == [] and c.take_call_meta()["process_started"] is False


@pytest.mark.parametrize("prompt", [None, b"x", 5])
def test_a_non_string_prompt_is_refused_before_launch(codex, tmp_path, prompt):
    with pytest.raises(duo.EnvironmentProblem, match="prompt должен быть строкой"):
        call(client(codex), prompt, cwd=tmp_path)
    assert codex.calls() == []


def _journal_total(c: ct.CodexClient) -> float:
    """Σ денег по ЗАПИСЯМ журнала: поле записи и вложенное поле модели независимо друг от друга."""
    rows = journal(c)
    assert [r["cost_usd"] for r in rows] == pytest.approx([r["models"]["gpt-5"]["cost_usd"] for r in rows])
    return sum(r["cost_usd"] for r in rows)


def _interrupt_scenario(codex, tmp_path, patch, tag=""):
    """U1 -> прерванный resume (U2) -> resume (U3); patch(mp, c) подменяет точку прерывания. Возвращает (клиент, meta прерванного)."""
    codex.set_runs([ok_run(usage=U1), ok_run(usage=U2), ok_run(usage=U3)])
    c = client(codex)
    c.usage_log = tmp_path / "_usage.jsonl"
    call(c, cwd=tmp_path)
    with pytest.MonkeyPatch.context() as mp:
        patch(mp, c)
        with pytest.raises(KeyboardInterrupt):
            call(c, cwd=tmp_path, resume_session=T, tag=tag)
    return c, c.take_call_meta()


def _raise_interrupt(*a, **kw):
    raise KeyboardInterrupt


def _journal_vector(c: ct.CodexClient) -> tuple:
    """Σ токенов по ЗАПИСЯМ журнала по всем пяти категориям (in, cache_read, cache_write, out, thinking)."""
    keys = ("in", "cache_read", "cache_write", "out", "thinking")
    return tuple(sum(r["models"]["gpt-5"][k] for r in journal(c)) for k in keys)


def _check_no_tokens_lost(c, tmp_path, *, rows_after):
    assert c._book.base(T) == V1                                       # база НЕ сдвигалась: `commit` — последний шаг публикации
    _t, _s, cost3 = call(c, cwd=tmp_path, resume_session=T)
    rows = journal(c)
    assert [r["usage_src"] for r in rows] == rows_after and rows[-1]["cost_exact"] is False
    assert cost3 == pytest.approx(cost_by_hand(sub(V3, V1)))           # токены прерванного хода (V2−V1) вошли в дельту
    assert _journal_total(c) == pytest.approx(cost_by_hand(V3))        # Σ ЖУРНАЛА = накопленное значение
    assert _journal_vector(c) == V3 and c._book.base(T) == V3          # и по КАЖДОЙ из пяти категорий, включая thinking


def _check_meta_is_invalidated(meta):
    assert meta["subtype"] == meta["terminal_reason"] == "interrupted" and meta["stop_reason"] == "error"
    assert meta["text_source"] is None and meta["usage_src"] == "none" and meta["cost_exact"] is False and meta["cost_usd"] == 0.0
    assert set(meta["tokens"].values()) == {0} and meta["thinking_tokens_peak"] == 0


@pytest.mark.parametrize("point", ["cost_of", "inside_preview", "journal_not_written", "journal_error_warning"])
def test_interrupt_before_the_journal_line_leaves_the_base_unmoved_meta_invalid_and_loses_no_tokens(codex, tmp_path, point):
    """Прерывание ДО записи журнала — в цене, в расчёте `preview` (он чистый), в записи журнала, в предупреждении об её сбое:
    база не сдвигалась (откатывать нечего), meta не показывает успех, нить помечена разрывом, токены хода войдут в следующую дельту."""
    def patch(mp, c):
        if point == "cost_of":
            mp.setattr(ct._agy, "cost_of", _raise_interrupt)
        elif point == "inside_preview":
            mp.setattr(ct.UsageBook, "preview", _raise_interrupt)
        elif point == "journal_not_written":
            mp.setattr(duo, "append_usage_record", _raise_interrupt)
        else:                                                           # запись не удалась (строка не записана), прерывание — в предупреждении
            mp.setattr(duo, "append_usage_record", lambda *a, **kw: "диск полон")
            mp.setattr(ct, "_say", _raise_interrupt)

    c, meta = _interrupt_scenario(codex, tmp_path, patch)
    _check_meta_is_invalidated(meta)
    _check_no_tokens_lost(c, tmp_path, rows_after=["result", "result_delta_gap"])


def test_the_preview_of_the_usage_book_never_changes_the_base():
    """`preview` — чистый расчёт: база меняется только `commit`; запись None (начисления нет) `commit` превращает в пометку разрыва."""
    book = ct.UsageBook()
    assert book.settle(T, U1, resume=False)[1] == "result" and book.base(T) == V1
    vec, src, exact, entry = book.preview(T, U2, resume=True)
    assert (src, exact, vec) == ("result_delta", True, sub(V2, V1)) and book.base(T) == V1       # посчитано, но не применено
    assert book.preview(T, {"input_tokens": "x"}, resume=True)[1:] == ("partial", False, None)
    assert book.preview(T, None, resume=True)[1:] == ("none", False, None) and book._base[T]["gap"] is False
    book.commit(T, None)
    assert book._base[T]["gap"] is True and book.base(T) == V1                                    # разрыв помечен, база на месте
    book.commit(T, entry)
    assert book.base(T) == V2 and book.preview(T, U3, resume=True)[1] == "result_delta"           # запись базы заменяет и снимает разрыв
    assert book.preview(T, U3, resume=True)[0] == sub(V3, V2)


def test_interrupt_between_the_journal_line_and_the_commit_is_the_declared_double_count_window(codex, tmp_path):
    """ЕДИНСТВЕННОЕ известное окно (отчёт, раздел 6): прерывание после записи журнала, до `commit` базы. Ход U2 уже в журнале, база
    осталась на V1, нить помечена разрывом: следующая дельта (V3−V1) посчитает ход U2 ещё раз и объявлена неточной (`cost_exact=false`)."""
    def patch(mp, c):
        real = duo.append_usage_record

        def write_then_interrupt(*a, **kw):
            real(*a, **kw)
            raise KeyboardInterrupt

        mp.setattr(duo, "append_usage_record", write_then_interrupt)

    c, meta = _interrupt_scenario(codex, tmp_path, patch)
    assert (meta["subtype"], c._book.base(T)) == ("interrupted", V1)
    _t, _s, cost3 = call(c, cwd=tmp_path, resume_session=T)
    rows = journal(c)
    assert [r["usage_src"] for r in rows] == ["result", "result_delta", "result_delta_gap"]
    assert rows[1]["cost_exact"] is True and rows[2]["cost_exact"] is False            # неточность объявлена на ПОСЛЕДУЮЩЕЙ записи
    assert cost3 == pytest.approx(cost_by_hand(sub(V3, V1)))
    assert _journal_vector(c) == tuple(a + b - c0 for a, b, c0 in zip(V3, V2, V1))     # Σ журнала = V3 + (V2−V1): ход U2 учтён дважды


def test_interrupt_after_the_publication_is_not_a_gap_even_when_the_value_is_lost(codex, tmp_path):
    """Прерывание на возврате значения при ЗАПИСАННОМ журнале: итог уже опубликован (журнал, база, meta) — нить не помечается
    разрывом, следующая дельта точна."""
    c, meta = _interrupt_scenario(codex, tmp_path, _interrupt_on_return)
    assert meta["subtype"] == "success" and meta["usage_src"] == "result_delta" and c._book.base(T) == V2
    _t, _s, cost3 = call(c, cwd=tmp_path, resume_session=T)
    rows = journal(c)
    assert [r["usage_src"] for r in rows] == ["result", "result_delta", "result_delta"]       # без ложного «gap»
    assert [r["cost_exact"] for r in rows] == [True, True, True]
    assert cost3 == pytest.approx(cost_by_hand(sub(V3, V2))) and _journal_vector(c) == V3


class _PoisonedFinal(dict):
    """Результат `final_message()`, ломающийся на `final["text"]` — первом обращении ПОСЛЕ записи журнала (return значения)."""
    def __getitem__(self, key):
        if key == "text":
            raise KeyboardInterrupt
        return super().__getitem__(key)


def _interrupt_on_return(mp, c):
    real = ct.StreamDecoder.final_message
    mp.setattr(ct.StreamDecoder, "final_message", lambda self: _PoisonedFinal(real(self)))


def test_output_after_the_terminal_event_is_drained_so_the_process_is_not_stuck_on_a_full_channel(codex, tmp_path, monkeypatch):
    """Процесс печатает после `turn.completed` несколько мегабайт: вызов вычитывает и отбрасывает хвост, процесс выходит сам."""
    monkeypatch.setattr(ct, "TERMINAL_WAIT_SEC", 4)
    tail = ("x" * 1000 + "\n") * 4000                                                        # 4 МБ — больше канала и очереди читателя
    codex.set_runs([{"stdout": j(th(), TURN, msg("m", "ответ"), done()) + tail}])
    c = client(codex)
    t0 = time.monotonic()
    assert call(c, cwd=tmp_path)[0] == "ответ"
    meta = c.take_call_meta()
    assert time.monotonic() - t0 < 3.5 and meta["rc_kind"] == "clean" and meta["killed_after_terminal"] is False


@pytest.mark.parametrize(("where", "expect_text"), [("id", None), ("type", None), ("text", "A\ufffdB")])
def test_corrupted_bytes_never_merge_identities_but_are_replaced_in_text(codex, tmp_path, where, expect_text):
    """Повреждённые байты UTF-8 в `id`/`type` двух разных item (0xFF и 0xFE) раньше превращались в один U+FFFD: чужое
    завершение закрывало открытый item и клиент возвращал ложный успех. В идентификаторах — нарушение протокола, в тексте — U+FFFD."""
    if where == "id":
        data = (j(th(), TURN).encode() + b'{"type":"item.started","item":{"id":"\xff","type":"agent_message"}}\n'
                + b'{"type":"item.completed","item":{"id":"\xfe","type":"agent_message","text":"r","phase":"final_answer"}}\n'
                + j(done()).encode())
    elif where == "type":
        data = (j(th(), TURN).encode() + b'{"type":"item.started","item":{"id":"x","type":"\xff"}}\n'
                + b'{"type":"item.completed","item":{"id":"x","type":"\xfe"}}\n' + j(msg("m", "r"), done()).encode())
    else:
        data = (j(th(), TURN).encode() + b'{"type":"item.completed","item":{"id":"m","type":"agent_message","text":"A\xffB",'
                b'"phase":"final_answer"}}\n' + j(done()).encode())
    codex.set_runs([{"stdout_hex": data.hex()}])
    c = client(codex)
    if expect_text is None:
        with pytest.raises(duo.ClaudeTransportError, match="непарный суррогат"):
            call(c, cwd=tmp_path)
        assert c.take_call_meta()["subtype"] == "protocol_error"
    else:
        assert call(c, cwd=tmp_path)[0] == expect_text


@pytest.mark.parametrize("junk", ["\x1e", "\x1c", "\x1f", "\x0b", "\x0c", "\x85", "\xa0", "\u2028", "\u3000"])
def test_only_json_whitespace_is_stripped_around_an_event(codex, tmp_path, junk):
    """`str.strip()` снимает и управляющие/юникодные пробелы, которых в JSON нет: строка с таким хвостом — не JSON (D1), а значит
    `turn.completed` с мусорным хвостом терминалом не считается."""
    dec = decode([th(), TURN, msg("m", "ответ")])
    assert dec.feed('{"type":"turn.completed","usage":{"input_tokens":1,"output_tokens":1}}' + junk) is False
    assert dec.bad_json == 1 and dec.outcome() == "no_terminal"
    codex.set_runs([{"stdout": j(th(), TURN, msg("m", "ответ")) + '{"type":"turn.completed"}' + junk + "\n"}])
    with pytest.raises(duo.ClaudeTransportError, match="без turn.completed"):
        call(client(codex), cwd=tmp_path)
    ok = ct.StreamDecoder()
    for ln in (json.dumps(th()), json.dumps(TURN), json.dumps(msg("m", "ответ")), ' \t' + json.dumps(done()) + ' \r'):
        ok.feed(ln)
    assert ok.outcome() == "success"                                                      # пробелы JSON по краям строки допустимы


def test_absurd_token_counters_make_usage_partial_instead_of_breaking_the_price_calculation(codex, tmp_path):
    for value in (10 ** 400, ct.MAX_TOKENS + 1):
        codex.set_runs([ok_run(usage=u(value, 5))])
        c = client(codex)
        text, _s, cost = call(c, cwd=tmp_path)
        meta = c.take_call_meta()
        assert text == "готово" and cost == 0.0 and meta["usage_src"] == "partial" and meta["cost_exact"] is False
    codex.set_runs([ok_run(usage=u(ct.MAX_TOKENS, 5))])                                   # ровно на пределе — принимается
    c = client(codex)
    assert call(c, cwd=tmp_path)[2] > 0 and c.take_call_meta()["usage_src"] == "result"


def test_an_argument_the_os_cannot_pass_is_an_environment_problem_not_a_raw_valueerror(codex, tmp_path):
    c = client(codex)
    with pytest.raises(duo.EnvironmentProblem, match="недопустимый аргумент"):
        call(c, cwd=tmp_path / "a\x00b")                                                  # встроенный NUL в cwd: Popen отказывает
    assert c.take_call_meta()["process_started"] is False
    bad = ct.CodexClient(duo, {"codex": {"command": "codex\x00bad", "idle_min_sec": 5}})
    with pytest.raises(duo.EnvironmentProblem):
        call(bad, cwd=tmp_path)


def test_the_last_event_name_in_an_error_message_is_bounded(codex, tmp_path):
    codex.set_runs([{"stdout": j(th(), TURN) + json.dumps({"type": "q" * 100_000}) + "\n"}])
    with pytest.raises(duo.ClaudeTransportError) as ei:
        call(client(codex), cwd=tmp_path)
    assert len(str(ei.value)) < 1000


def test_an_indented_abort_line_is_not_a_wrapper_abort(codex, tmp_path):
    """ABORT распознаётся только в начале строки (якорь `^` плана): отступ не должен исчезать от предварительного `strip()`."""
    codex.set_runs([{"events": [], "stderr": "  [wrapper] ABORT: сбой\n", "exit": 1}])
    with pytest.raises(duo.ClaudeTransportError, match="без turn.completed"):
        call(client(codex), cwd=tmp_path)
    codex.set_runs([{"events": [], "stderr": "[wrapper] ABORT: сбой\n", "exit": 1}])
    with pytest.raises(duo.EnvironmentProblem, match="обёртка codex отказала"):
        call(client(codex), cwd=tmp_path)


def test_a_protocol_reason_carrying_stream_values_is_bounded(codex, tmp_path):
    line = '{"type":"turn.started","' + "k" * 900_000 + '":1,"' + "k" * 900_000 + '":2}'
    dec = ct.StreamDecoder()
    assert dec.feed(json.dumps(th())) is False and dec.feed(line) is True
    assert dec.outcome() == "protocol_error" and "повторяющимся ключом" in dec.protocol_reason and len(dec.protocol_reason) <= 600
    codex.set_runs([{"stdout": j(th()) + line + "\n"}])
    with pytest.raises(duo.ClaudeTransportError) as ei:
        call(client(codex), cwd=tmp_path)
    assert len(str(ei.value)) < 1500


def test_a_cwd_through_a_symlink_and_dotdot_is_the_physical_directory_for_both_the_flag_and_the_process(codex, tmp_path):
    """`link/..` ОС понимает физически (родитель цели ссылки); лексическое сворачивание выбрало бы другое дерево."""
    (tmp_path / "b" / "deep").mkdir(parents=True)
    (tmp_path / "a" / "sub").mkdir(parents=True)
    (tmp_path / "a" / "sub" / "link").symlink_to(tmp_path / "b" / "deep")
    codex.set_runs([ok_run()])
    call(client(codex), cwd=tmp_path / "a" / "sub" / "link" / "..")
    rec = codex.calls()[-1]
    assert rec["cwd"] == str(tmp_path / "b") and rec["argv"][rec["argv"].index("-C") + 1] == str(tmp_path / "b")


def test_the_fake_cli_runs_from_a_directory_with_spaces(tmp_path, monkeypatch):
    home = tmp_path / "with space"
    home.mkdir()
    fake = FakeCodex(home, monkeypatch)
    assert call(client(fake), "кириллический промпт", cwd=tmp_path)[0] == "готово"
    assert fake.calls()[-1]["stdin"] == "кириллический промпт"


def test_a_published_outcome_is_not_rolled_back_by_the_result_stage(codex, tmp_path):
    """Ожидаемый отказ итога (turn.failed с ошибкой окружения) публикует учёт до исключения: откат его не трогает,
    следующая дельта — `result_delta_gap` (ход без usage), деньги сходятся."""
    codex.set_runs([ok_run(usage=U1), {"events": [th(), TURN, failed("401 Unauthorized")], "exit": 1}, ok_run(usage=U3)])
    c = client(codex)
    c.usage_log = tmp_path / "_usage.jsonl"
    call(c, cwd=tmp_path)
    with pytest.raises(duo.EnvironmentProblem):
        call(c, cwd=tmp_path, resume_session=T)
    assert c.take_call_meta()["subtype"] == "turn_failed"                                     # не «interrupted»
    _t, _s, cost3 = call(c, cwd=tmp_path, resume_session=T)
    rows = journal(c)
    assert [r["outcome"] for r in rows] == ["result", "env_error", "result"]
    assert [r["usage_src"] for r in rows] == ["result", "none", "result_delta_gap"]
    assert [r["cost_exact"] for r in rows] == [True, False, False]
    assert cost3 == pytest.approx(cost_by_hand(sub(V3, V1))) and _journal_total(c) == pytest.approx(cost_by_hand(V3))


def test_tail_messages_are_bounded_by_the_last_valid_ones(codex, tmp_path):
    def run_with(n: int) -> list[str]:
        events = [th(), TURN] + [msg(f"m{i}", f"текст {i}", "commentary") for i in range(n)]
        events += [msg("final", "ИТОГ"), done()]
        codex.set_runs([{"events": events}])
        c = client(codex)
        call(c, cwd=tmp_path)
        return c.take_call_meta()["tail_msgs"]
    full = [f"текст {i}" for i in range(15)] + ["ИТОГ"]
    assert run_with(15) == full and len(full) == ct.TAIL_MSGS_MAX                         # ровно на границе — все
    got = run_with(16)
    assert got == [f"текст {i}" for i in range(1, 16)] + ["ИТОГ"] and len(got) == ct.TAIL_MSGS_MAX   # 17 сообщений — последние 16
    # аннулированные действием и замещённые по id не входят в хвост и не занимают место
    events = [th(), TURN, msg("a", "до действия", "commentary"), act("c1", "item.completed"), msg("d", "новое", "commentary"),
              msg("e", "замена", "commentary"), msg("e", "замена2", "commentary"), msg("b", "итог", "final_answer"), done()]
    codex.set_runs([{"events": events}])
    c = client(codex)
    call(c, cwd=tmp_path)
    assert c.take_call_meta()["tail_msgs"] == ["новое", "замена2", "итог"]            # «до действия» аннулировано, замена по id — одна


def test_stream_memory_is_bounded_by_the_number_of_items_and_the_stored_text(monkeypatch):
    monkeypatch.setattr(ct, "MAX_STREAM_ITEMS", 5)
    five = [msg(f"m{i}", "x", "commentary") for i in range(5)]
    assert outcome_of(th(), TURN, *five, msg("m0", "ответ"), done()) == "success"                          # ровно на пределе (5 id)
    dec = decode([th(), TURN, *five, msg("m5", "x", "commentary"), done()])
    assert dec.outcome() == "protocol_error" and "предел памяти" in dec.protocol_reason
    monkeypatch.setattr(ct, "MAX_STREAM_ITEMS", 100_000)
    monkeypatch.setattr(ct, "MAX_STORED_CHARS", 100)
    assert outcome_of(th(), TURN, msg("a", "x" * 60, "commentary"), msg("b", "y" * 40), done()) == "success"       # ровно 100
    for events in ([th(), TURN, msg("a", "x" * 60, "commentary"), msg("b", "y" * 41), done()],
                   [th(), TURN, msg("b", "y" * 101), done()]):
        dec = decode(events)
        assert dec.outcome() == "protocol_error" and "предел памяти" in dec.protocol_reason
    # замена по тому же id не копит объём: 50 замен текста в 60 символов остаются в пределе
    reps = [msg("a", "z" * 60, "commentary") for _ in range(50)]
    assert outcome_of(th(), TURN, *reps, msg("b", "q" * 40), done()) == "success"


@pytest.mark.parametrize("where", ["final_answer", "failed_message", "diagnostic"])
def test_lone_surrogates_from_the_stream_are_replaced_by_one_rule(codex, tmp_path, where):
    """JSON допускает непарные суррогаты; в ответ, ошибку и диагностику они попадают заменёнными (запись в файл не падает)."""
    bad = '"\\ud800 до \\udfff"'
    if where == "final_answer":
        stdout = (j(th(), TURN) + '{"type":"item.completed","item":{"id":"m","type":"agent_message","text":' + bad
                  + ',"phase":"final_answer"}}\n' + j(done()))
    elif where == "failed_message":
        stdout = j(th(), TURN) + '{"type":"turn.failed","error":{"message":' + bad + "}}\n"
    else:
        stdout = (j(th(), TURN) + '{"type":"error","message":' + bad + "}\n" + j(msg("m", "ответ"), done()))
    codex.set_runs([{"stdout": stdout}])
    c = client(codex)
    text, _s, _c = call(c, cwd=tmp_path)
    meta = c.take_call_meta()
    shown = [text] + meta["diagnostics"]
    assert all(t == t.encode("utf-8", errors="strict").decode("utf-8") for t in shown)       # кодируется без ошибки
    if where != "diagnostic":
        assert "\ufffd" in text and not any("\ud800" <= ch <= "\udfff" for ch in text)
    else:
        assert text == "ответ" and any("\ufffd" in d for d in meta["diagnostics"])


def test_probe_15_refers_to_the_thread_of_the_killed_probe_13_and_rejections_match_failed_commands():
    """П15 (resume нити, процесс которой убит) ссылается на нить из П13; число отклонённых запросов одобрения в П7/П9 равно числу
    неудавшихся команд в соответствующем потоке (удаление пары диагностических строк или событий не пройдёт незамеченным)."""
    killed = decode(fx("cut_midline")[0]).thread_id
    assert killed and re.search(r"thread id (\S+)", fx("resume_ephemeral_missing")[1]).group(1) == killed
    for name in ("tools_rejected", "tools_rejected_fresh"):
        out, err, _rc = fx(name)
        failed_commands = decode(out).commands_failed
        assert failed_commands >= 1 and err.count("Rejected(") == failed_commands, name


def test_the_interrupted_cut_between_events_fixture_still_shows_a_started_turn_and_a_failed_command():
    """Свидетельство пробы 3, на которое ссылается отчёт: обрыв МЕЖДУ завершёнными событиями (непустой поток, строки целые)."""
    out, err, rc = fx("killed_between_events")
    assert out.endswith("\n") and rc == -9 and err.strip()
    dec = decode(out)
    assert dec.turn_started and dec.thread_started and dec.bad_json == 0 and dec.terminal is None
    assert dec.commands_failed == 1 and dec.commands_completed == 0 and dec.final_message() is None
    assert dec.outcome() == "no_terminal"


def test_actions_without_an_id_keep_no_keys_and_the_variety_of_types_is_capped(monkeypatch):
    monkeypatch.setattr(ct, "MAX_STREAM_ITEMS", 5)
    free = {"type": "item.completed", "item": {"type": "command_execution", "status": "completed", "exit_code": 0, "command": "x"}}
    dec = decode([th(), TURN, *([free] * 5000), msg("a", "ответ"), done()])
    assert dec.outcome() == "success" and dec.commands_completed == 5000 and not dec._counted \
        and dec._types == {"a": "agent_message"}                                          # ключей действий без id в памяти нет
    assert dec.commands_dropped == 5000 - ct.DIAG_LIMIT and len(dec.command_results) == ct.DIAG_LIMIT
    kinds = [{"type": "item.completed", "item": {"type": f"kind_{i}"}} for i in range(100)]
    dec = decode([th(), TURN, *kinds, msg("a", "ответ"), done()])
    assert dec.outcome() == "success" and sum(dec.other_items.values()) == 100          # каждое событие учтено
    assert len(dec.other_items) == ct.MAX_UNKNOWN_EVENTS + 1 and dec.other_items["<прочие>"] == 100 - ct.MAX_UNKNOWN_EVENTS


def test_long_ids_types_phases_and_statuses_are_bounded():
    long_id = "i" * (ct.MAX_ID_CHARS + 1)
    dec = decode([th(), TURN, msg(long_id, "x")])
    assert dec.outcome() == "protocol_error" and "длиннее" in dec.protocol_reason
    assert outcome_of(th(), TURN, msg("i" * ct.MAX_ID_CHARS, "x"), done()) == "success"            # ровно на пределе
    dec = decode([th(), TURN, msg("a", "x", "p" * 5000), {"type": "item.completed", "item": {
        "id": "c", "type": "t" * ct.MAX_NAME_CHARS, "status": "s" * 5000}}, done()])
    assert dec.messages[0]["phase"] == "p" * ct.MAX_PHASE_CHARS and list(dec.other_items) == ["t" * ct.MAX_NAME_CHARS]
    cmd = {"type": "item.completed", "item": {"id": "k", "type": "command_execution", "status": "s" * 5000, "exit_code": 1}}
    dec = decode([th(), TURN, cmd, done()])
    assert dec.command_results[0]["status"] == "s" * ct.MAX_NAME_CHARS
    dec = decode([th(), TURN, {"type": "u" * 5000}, msg("a", "ответ"), done()])
    assert dec.outcome() == "success" and dec.unknown_events == {"u" * 2 * ct.MAX_NAME_CHARS: 1}       # ровно один ключ, счётчик 1


def test_an_item_type_longer_than_the_limit_is_a_protocol_violation_not_a_truncation():
    """Тип участвует в проверке «тот же item»: усечение склеило бы два разных типа с общим началом (ложный успех)."""
    base = "t" * ct.MAX_NAME_CHARS
    start = {"type": "item.started", "item": {"id": "x", "type": base + "A"}}
    dec = decode([th(), TURN, start])
    assert dec.outcome() == "protocol_error" and "тип item длиннее" in dec.protocol_reason
    pair = [th(), TURN, {"type": "item.started", "item": {"id": "x", "type": base}},
            {"type": "item.completed", "item": {"id": "x", "type": base + "B"}}, msg("m", "ответ"), done()]
    assert outcome_of(*pair) == "protocol_error"                      # раньше A/B после усечения совпадали — и поток считался успешным
    ok = [th(), TURN, {"type": "item.started", "item": {"id": "x", "type": base}},
          {"type": "item.completed", "item": {"id": "x", "type": base}}, msg("m", "ответ"), done()]
    assert outcome_of(*ok) == "success"                               # ровно на пределе


@pytest.mark.parametrize("opener_field", ["id", "type", "thread_id"])
def test_lone_surrogates_in_identity_fields_are_ambiguous_and_never_merge_identities(opener_field):
    """`"\\ud800"` и `"\\ud801"` очистка свела бы к одному U+FFFD: чужое завершение закрыло бы открытый item (ложный успех).
    В полях `id`/`type`/`thread_id` непарный суррогат — нарушение протокола, а не замена."""
    final = '{"type":"item.completed","item":{"id":"\\ud801","type":"agent_message","text":"r","phase":"final_answer"}}\n'
    if opener_field == "id":
        text = j(th(), TURN) + '{"type":"item.started","item":{"id":"\\ud800","type":"agent_message"}}\n' + final + j(done())
    elif opener_field == "type":
        text = j(th(), TURN) + '{"type":"item.started","item":{"id":"x","type":"\\ud800"}}\n' + j(msg("m", "r"), done())
    else:
        text = '{"type":"thread.started","thread_id":"\\ud800"}\n' + j(TURN, msg("m", "r"), done())
    dec = decode(text)
    assert dec.outcome() == "protocol_error" and "непарный суррогат" in dec.protocol_reason
    dec.protocol_reason.encode("utf-8", errors="strict")


def test_colliding_identities_through_the_client_never_return_an_answer(codex, tmp_path):
    final = '{"type":"item.completed","item":{"id":"\\ud801","type":"agent_message","text":"r","phase":"final_answer"}}\n'
    codex.set_runs([{"stdout": j(th(), TURN) + '{"type":"item.started","item":{"id":"\\ud800","type":"agent_message"}}\n'
                     + final + j(done())}])
    c = client(codex)
    with pytest.raises(duo.ClaudeTransportError, match="непарный суррогат"):
        call(c, cwd=tmp_path)
    assert c.take_call_meta()["subtype"] == "protocol_error"


def test_interrupt_right_after_the_thread_registration_releases_it(codex, tmp_path, monkeypatch):
    codex.set_runs([ok_run(usage=U1), ok_run(usage=U3)])
    c = client(codex)
    call(c, cwd=tmp_path)
    with monkeypatch.context() as mp:
        mp.setattr(c, "_build_cmd", _raise_interrupt)                # первое действие ПОСЛЕ регистрации нити
        with pytest.raises(KeyboardInterrupt):
            call(c, cwd=tmp_path, resume_session=T)
    assert c._inflight == {}
    assert call(c, cwd=tmp_path, resume_session=T)[0] == "готово"    # повторный resume той же нити не получает ложного отказа


class _Owner:
    """Поток-«другой вызов»: пока жив, его регистрация нити — настоящая."""
    def __init__(self) -> None:
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.stop.wait, daemon=True)
        self.thread.start()
        self.token = object()

    def entry(self) -> tuple:
        return (self.token, self.thread)

    def finish(self) -> None:
        self.stop.set()
        self.thread.join(5)


def test_a_refused_parallel_resume_does_not_release_the_registration_of_the_first_call(codex, tmp_path):
    c = client(codex)
    owner = _Owner()
    try:
        c._inflight[T] = owner.entry()                                 # нить занята «другим вызовом» (живой поток)
        with pytest.raises(duo.EnvironmentProblem, match="параллельный resume"):
            call(c, cwd=tmp_path, resume_session=T)
        assert c._inflight == {T: owner.entry()}                       # чужая регистрация не тронута
    finally:
        owner.finish()


def test_a_registration_of_a_finished_thread_is_taken_over_while_one_of_a_live_thread_is_not(codex, tmp_path):
    """Владелец регистрации нити завершился (поток-владелец — сам объект потока, не его номер): нить не блокируется навсегда.
    Живой владелец, в том числе этот же поток (повторный вход), — настоящий: параллельный resume отвергается."""
    codex.set_runs([ok_run(usage=U1), ok_run(usage=U2)])
    c = client(codex)
    call(c, cwd=tmp_path)
    c._inflight[T] = (object(), threading.current_thread())            # этот поток ещё жив: регистрация настоящая
    with pytest.raises(duo.EnvironmentProblem, match="параллельный resume"):
        call(c, cwd=tmp_path, resume_session=T)
    owner = _Owner()
    entry = owner.entry()
    owner.finish()                                                     # поток-владелец завершился
    c._inflight[T] = entry
    assert call(c, cwd=tmp_path, resume_session=T)[0] == "готово" and c._inflight == {}


@pytest.mark.parametrize("point", ["price_for_before_the_preview", "cost_of_after_the_preview", "warning_about_the_failed_journal"])
def test_a_transport_class_error_that_is_not_the_outcome_of_the_call_loses_no_tokens(codex, tmp_path, point):
    """Посторонняя ошибка класса `ClaudeTransportError` (не оформленный исход `_finish`) до публикации итога — до расчёта, после
    `preview`, во время предупреждения о неудачной записи журнала — не теряет токены: база не сдвигалась, `meta` инвалидирована,
    нить помечена разрывом, следующая дельта объявлена неточной."""
    codex.set_runs([ok_run(usage=U1), ok_run(usage=U2), ok_run(usage=U3)])
    c = client(codex)
    c.usage_log = tmp_path / "_usage.jsonl"
    call(c, cwd=tmp_path)

    def foreign(*a, **kw):
        raise duo.ClaudeTransportError("посторонняя ошибка обратного вызова")

    with pytest.MonkeyPatch.context() as mp:
        if point == "price_for_before_the_preview":
            mp.setattr(ct._agy, "price_for", foreign)
        elif point == "cost_of_after_the_preview":
            mp.setattr(ct._agy, "cost_of", foreign)
        else:
            mp.setattr(duo, "append_usage_record", lambda *a, **kw: "диск полон")
            mp.setattr(ct, "_say", foreign)
        with pytest.raises(duo.ClaudeTransportError, match="посторонняя"):
            call(c, cwd=tmp_path, resume_session=T)
    _check_meta_is_invalidated(c.take_call_meta())
    _check_no_tokens_lost(c, tmp_path, rows_after=["result", "result_delta_gap"])


@pytest.mark.parametrize("with_journal", [True, False])
def test_formed_outcomes_of_the_call_are_not_rolled_back(codex, tmp_path, with_journal):
    """Контроль: исход, оформленный `_finish` (`no_final` — ошибка класса транспорта ПОСЛЕ учёта), начисление НЕ откатывает —
    ни с журналом вызовов, ни без него."""
    codex.set_runs([ok_run(usage=U1), {"events": [th(), TURN, msg("m", "п", phase="commentary"), done(U2)]}, ok_run(usage=U3)])
    c = client(codex)
    if with_journal:
        c.usage_log = tmp_path / "_usage.jsonl"
    call(c, cwd=tmp_path)
    with pytest.raises(duo.ClaudeTransportError, match="без финального"):
        call(c, cwd=tmp_path, resume_session=T)
    assert c._book.base(T) == V2 and c.take_call_meta()["usage_src"] == "result_delta"
    if with_journal:
        assert journal(c)[-1]["usage_src"] == "result_delta"
    _t, _s, cost3 = call(c, cwd=tmp_path, resume_session=T)                              # следующая дельта точна: ход U2 учтён один раз
    meta = c.take_call_meta()
    assert meta["usage_src"] == "result_delta" and meta["cost_exact"] is True and cost3 == pytest.approx(cost_by_hand(sub(V3, V2)))


@pytest.mark.parametrize("value", ["", "   ", 5, ["codex"]])
def test_a_blank_or_wrong_codex_command_is_refused_instead_of_replaced_by_the_default(codex, tmp_path, value):
    """Явно заданная пустая команда (ошибка машинного конфига) не превращается в запуск стандартного `codex` мимо обёртки."""
    c = client(codex, command=value)
    assert "codex.command" in (c.env_problem() or "")
    with pytest.raises(duo.EnvironmentProblem, match="codex.command"):
        call(c, cwd=tmp_path)
    assert codex.calls() == []


def test_a_null_codex_command_means_not_set_and_takes_the_default(monkeypatch):
    """`null` в конфиге = «не задано» (как у `reviewer_args`): берётся умолчание `codex`; пустая строка — ошибка (см. выше)."""
    monkeypatch.setattr(ct.shutil, "which", lambda name: "найден" if name == "codex" else None)
    c = ct.CodexClient(duo, {"codex": {"command": None}})
    assert c.argv0() == ["codex"] and c.env_problem() is None
    assert ct.CodexClient(duo, {"codex": {"command": ""}}).env_problem()


def test_a_wrapper_abort_line_is_found_after_more_stderr_noise_than_is_stored(codex, tmp_path):
    """Сохраняется лишь начало stderr (`STDERR_LIMIT`), а строка ABORT ищется по всему потоку: шум до неё не скрывает отказ обёртки."""
    stderr = ("ш" * 100 + "\n") * 300 + "[wrapper] ABORT: отказ запуска\n"
    assert len(stderr) > ct.STDERR_LIMIT + 5000
    codex.set_runs([{"events": [], "stderr": stderr, "exit": 1}])
    with pytest.raises(duo.EnvironmentProblem, match=r"обёртка codex отказала в запуске: \[wrapper\] ABORT: отказ запуска"):
        call(client(codex), cwd=tmp_path)


@pytest.mark.parametrize("chunk", [5, 8, 9, 64])
@pytest.mark.parametrize("stderr", ["[w] ABORT: отказ запуска\n", "[w]" + " " * 20 + "ABORT: отказ запуска\n", "x\n[w] ABORT: отказ запуска",
                                    "[w] ABORT"])
def test_a_wrapper_abort_line_torn_between_read_chunks_is_still_found(codex, tmp_path, monkeypatch, chunk, stderr):
    """Шаблон ABORT может разорваться между порциями чтения (имя в скобках, пробелы, слово): строка распознаётся по накопленному началу
    строки, а не по порции; последняя строка без перевода строки — тоже строка."""
    monkeypatch.setattr(ct, "READ_CHUNK", chunk)
    codex.set_runs([{"events": [], "stderr": stderr, "exit": 1}])
    with pytest.raises(duo.EnvironmentProblem, match="обёртка codex отказала в запуске: .*ABORT"):
        call(client(codex), cwd=tmp_path)


@pytest.mark.parametrize("chunk", [9, 5, 64])
def test_a_word_that_merely_starts_like_abort_is_not_a_wrapper_abort_whatever_the_chunking(codex, tmp_path, monkeypatch, chunk):
    """Порция может кончиться ровно на `ABORT`: без подтверждения границы слова `ABORTED` ложно считалось бы отказом обёртки."""
    monkeypatch.setattr(ct, "READ_CHUNK", chunk)
    for stderr in ("[w] ABORTED\n", "[w] ABORTED"):
        codex.set_runs([{"events": [], "stderr": stderr, "exit": 1}])
        with pytest.raises(duo.ClaudeTransportError, match="без turn.completed"):
            call(client(codex), cwd=tmp_path)


def test_error_signs_other_than_abort_are_searched_only_in_the_stored_part_of_stderr(codex, tmp_path):
    """Граница, закреплённая тестом: сообщения CLI (ошибка флага, пропавшая нить) ищутся в сохранённой части stderr (первые
    `STDERR_LIMIT` символов); шум длиннее лимита ПЕРЕД ними даёт общую транспортную ошибку (успех не принимается), а не ошибку окружения.
    ABORT обёртки — по всему потоку (см. выше)."""
    noise = ("шум\n" * (ct.STDERR_LIMIT // 4 + 100))
    codex.set_runs([{"stdout": "", "stderr": noise + fx("flag_error")[1], "exit": 2}])
    with pytest.raises(duo.ClaudeTransportError, match="без turn.completed"):
        call(client(codex), cwd=tmp_path)
    codex.set_runs([{"stdout": "", "stderr": fx("flag_error")[1], "exit": 2}])             # без шума — ошибка окружения
    with pytest.raises(duo.EnvironmentProblem):
        call(client(codex), cwd=tmp_path)


def test_an_abort_match_cut_by_the_head_limit_is_confirmed_only_if_the_word_ended_inside_the_head(codex, tmp_path, monkeypatch):
    """Голова строки ограничена `ABORT_HEAD_MAX`: совпадение, упирающееся в её конец при продолжающейся строке, не подтверждено
    (`ABORT` мог быть началом `ABORTED`); совпадение, закончившееся внутри головы, подтверждено."""
    monkeypatch.setattr(ct, "ABORT_HEAD_MAX", 9)
    codex.set_runs([{"events": [], "stderr": "[w] ABORTED\n", "exit": 1}])
    with pytest.raises(duo.ClaudeTransportError, match="без turn.completed"):
        call(client(codex), cwd=tmp_path)
    monkeypatch.setattr(ct, "ABORT_HEAD_MAX", 12)
    codex.set_runs([{"events": [], "stderr": "[w] ABORT: x\n", "exit": 1}])
    with pytest.raises(duo.EnvironmentProblem, match="ABORT"):
        call(client(codex), cwd=tmp_path)


def test_a_continuation_of_a_long_stderr_line_is_not_taken_for_a_new_line_with_abort(codex, tmp_path):
    """Первая порция чтения — ровно `READ_CHUNK` символов без перевода строки: продолжение той же строки с текстом «[w] ABORT»
    началом строки не является (якорь `^`)."""
    codex.set_runs([{"events": [], "stderr": "z" * ct.READ_CHUNK + "[w] ABORT: не строка\n", "exit": 1}])
    with pytest.raises(duo.ClaudeTransportError, match="без turn.completed"):
        call(client(codex), cwd=tmp_path)


@pytest.mark.parametrize(("text", "is_env"), [
    ("HTTP 401", True), ("status: 401", True), ("error code 401", True), ("401 Unauthorized", True), ("unauthorized", True),
    ("error: invalid value 'zz' for '--effort'", True), ("Invalid value: 'zz'", True),
    ("processed 401 files", False), ("decode 401 bytes", False), ("retried 4010 times", False), ("request 401abc done", False), ("error: 3 of 401 items", False),
    ("an invalid valuer", False), ("rate limit 429", False),
])
def test_environment_signs_do_not_fire_on_a_bare_number_or_a_lookalike_word(text, is_env):
    """`401` как голое число (счётчик, идентификатор) и слово «invalid value…» без разделителя — не ошибка окружения: она
    остановила бы серию вместо повтора. Настоящие формы (статус, код, «401 Unauthorized», clap «invalid value 'x'») ловятся."""
    assert bool(ct.ENV_ERROR_RE.search(text)) is is_env


def test_a_top_level_error_event_explains_a_stream_that_ended_without_terminal_and_without_stderr(codex, tmp_path):
    """Нет терминала и пустой stderr: причина — в верхнеуровневом событии `error` (резерв диагностики `last_error`)."""
    codex.set_runs([{"events": [th(), TURN, {"type": "error", "message": "not logged in: run login"}], "exit": 1},
                    {"events": [th(), TURN, {"type": "error", "message": "no rollout found for thread"}], "exit": 1}])
    c = client(codex)
    with pytest.raises(duo.EnvironmentProblem, match="not logged in"):
        call(c, cwd=tmp_path)
    assert c.take_call_meta()["subtype"] == "no_terminal"
    with pytest.raises(duo.ClaudeTransportError, match="resume сессии не удался"):
        call(c, cwd=tmp_path, resume_session=T)


@pytest.mark.parametrize("bad", [5, 3.5, b"/tmp", ["/tmp"], True, 0, False, [], b"", 0.0])
def test_a_cwd_that_is_not_a_path_is_refused_before_launch(codex, tmp_path, bad):
    """Целое число `os.stat` принял бы за дескриптор открытого файла и «нашёл» каталог, которого пользователь не называл."""
    c = client(codex)
    with pytest.raises(duo.EnvironmentProblem, match="cwd должен быть путём"):
        call(c, cwd=bad)
    assert codex.calls() == []


def test_a_path_like_cwd_is_accepted(codex, tmp_path):
    codex.set_runs([ok_run()])
    assert call(client(codex), cwd=tmp_path)[0] == "готово"                  # `Path` — os.PathLike


def _surrogate_stream(what: str) -> str:
    sur = "\\ud800"
    if what == "item_type":
        return j(th(), TURN) + '{"type":"item.completed","item":{"id":"x","type":"' + sur + '"}}\n' + j(msg("a", "r"), done())
    if what == "unknown_event":
        return j(th(), TURN) + '{"type":"' + sur + '"}\n' + j(msg("a", "r"), done())
    if what == "status":
        return (j(th(), TURN) + '{"type":"item.completed","item":{"id":"x","type":"command_execution","status":"' + sur
                + '","exit_code":1,"command":"c"}}\n' + j(msg("a", "r"), done()))
    if what == "failed_text":
        return j(th(), TURN) + '{"type":"turn.failed","error":{"message":"' + sur + ' 429"}}\n'
    return j(th(), TURN) + '{"type":"item.completed","item":{"id":"a","type":"agent_message","text":"r","phase":"' + sur + '"}}\n' + j(done())


@pytest.mark.parametrize("what", ["item_type", "unknown_event", "status", "failed_text", "phase"])
def test_lone_surrogates_never_reach_diagnostics_meta_or_exceptions(codex, tmp_path, what):
    """Очистка — на входе (хук разбора объекта), для каждого места закреплён ИСХОД и конкретное поле с U+FFFD;
    идентифицирующие поля (item_type, unknown_event) — нарушение протокола, остальные — замена на U+FFFD."""
    codex.set_runs([{"stdout": _surrogate_stream(what)}])
    c = client(codex)
    text = err = None
    try:
        text = call(c, cwd=tmp_path)[0]
    except (duo.ClaudeTransportError, duo.EnvironmentProblem) as e:
        err = str(e)
    meta = c.take_call_meta()
    for value in (text, err, json.dumps(meta, ensure_ascii=False, default=str)):
        if value is not None:
            value.encode("utf-8", errors="strict")                                    # строгая кодировка не падает
    if what in ("item_type", "unknown_event"):
        assert text is None and "непарный суррогат" in err and meta["subtype"] == "protocol_error"
    elif what == "status":
        assert text == "r" and meta["commands"] == [{"status": "\ufffd", "exit_code": 1}]
    elif what == "failed_text":
        assert text is not None and text.startswith("API Error: \ufffd 429") and meta["api_error_status"] == 429
    else:                                                                             # фаза очищена, а не фаза «final_answer»
        assert text is None and "final_answer" in err and meta["subtype"] == "no_final"
        dec = decode(_surrogate_stream(what))
        assert [m["phase"] for m in dec.messages] == ["\ufffd"]


def test_lone_surrogates_in_keys_are_cleaned_and_colliding_keys_are_ambiguous():
    """Ключи очищаются так же, как значения: два разных ключа с суррогатами сводятся к одному — это повторяющийся ключ."""
    dec = ct.StreamDecoder()
    for ln in (json.dumps(th()), json.dumps(TURN), '{"type":"item.completed","\\ud800":1,"\\ud801":2}'):
        if dec.feed(ln):
            break
    assert dec.outcome() == "protocol_error" and "повторяющимся ключом" in dec.protocol_reason
    dec.protocol_reason.encode("utf-8", errors="strict")


def test_oversize_decoder_contract_and_activity():
    dec = ct.StreamDecoder()
    assert dec.feed_oversize(False) is False and dec.bad_json == 1 and dec.events == 0       # шум: не событие, не активность
    assert dec.feed_oversize(True) is True and dec.outcome() == "protocol_error" and dec.bad_json == 2


def test_lone_cr_inside_a_line_never_splits_the_stream_into_events(codex, tmp_path):
    stdout = j(th(), TURN, msg("m", "ответ")) + 'noise\r{"type":"turn.completed"}\n'
    dec = decode(stdout)                                               # чистый декодер делит по LF
    assert dec.outcome() == "no_terminal" and dec.noise_lines == 1
    codex.set_runs([{"stdout": stdout}])
    c = client(codex)
    with pytest.raises(duo.ClaudeTransportError, match="без turn.completed/turn.failed"):    # клиент — так же
        call(c, cwd=tmp_path)
    assert c.take_call_meta()["noise_lines"] == 1
    crlf = j(th(), TURN, msg("m", "ответ"), done()).replace("\n", "\r\n")                    # CRLF — обычный конец строки
    codex.set_runs([{"stdout": crlf}])
    assert call(c, cwd=tmp_path)[0] == "ответ"


def test_failure_to_start_a_helper_thread_kills_the_process_and_reaps_it(codex, tmp_path, monkeypatch):
    import subprocess
    codex.set_runs([ok_run(sleep_before=30)])
    made, real_popen, real_start, state = [], subprocess.Popen, threading.Thread.start, {"n": 0}

    def spy(*a, **kw):
        made.append(real_popen(*a, **kw))
        return made[-1]

    def flaky(self):
        state["n"] += 1
        if state["n"] == 2:
            raise RuntimeError("can't start new thread")
        return real_start(self)

    monkeypatch.setattr(ct.subprocess, "Popen", spy)
    monkeypatch.setattr(threading.Thread, "start", flaky)
    c = client(codex)
    with pytest.raises(RuntimeError, match="can't start"):
        call(c, cwd=tmp_path, resume_session=T)
    assert len(made) == 1 and made[0].returncode == -9                   # группа убита и ДОЖДАНА самим адаптером (не poll теста)
    codex.set_runs([ok_run()])
    assert call(c, cwd=tmp_path, resume_session=T)[0] == "готово"        # блокировка resume снята


def test_interrupted_resume_marks_a_gap_so_the_next_delta_is_inexact(codex, tmp_path, monkeypatch):
    codex.set_runs([ok_run(usage=U1), ok_run(usage=U2, sleep_after=30), ok_run(usage=U3)])
    c = client(codex)
    c.usage_log = tmp_path / "_usage.jsonl"
    call(c, cwd=tmp_path)
    with monkeypatch.context() as mp:
        mp.setattr(ct, "_wait_exit", _raise_interrupt)
        with pytest.raises(KeyboardInterrupt):
            call(c, cwd=tmp_path, resume_session=T)                      # расход этого хода неизвестен
    _t, _s, cost3 = call(c, cwd=tmp_path, resume_session=T)
    rows = journal(c)
    assert [r["usage_src"] for r in rows] == ["result", "result_delta_gap"] and rows[1]["cost_exact"] is False
    assert cost3 == pytest.approx(cost_by_hand(sub(V3, V1)))             # дельта от последней ИЗВЕСТНОЙ базы (включает прерванный ход)


def test_closed_stdout_without_terminal_does_not_wait_for_the_long_terminal_timeout(codex, tmp_path):
    codex.set_runs([{"stdout": j(th(), TURN, msg("m", "ответ")), "close_stdout": True, "sleep_after": 60}])
    c = client(codex, idle_min_sec=0)
    t0 = time.monotonic()
    with pytest.raises(duo.ClaudeTransportError, match="без turn.completed/turn.failed"):
        call(c, cwd=tmp_path, timeout=1)
    assert time.monotonic() - t0 < 10                                    # не TERMINAL_WAIT_SEC (30 с)
    meta = c.take_call_meta()
    assert meta["rc_kind"] == "killed_eof" and meta["killed_eof"] is True and meta["text_source"] is None


@pytest.mark.parametrize("kind", ["not_executable", "directory"])
def test_permission_errors_on_the_launcher_are_an_environment_problem(tmp_path, kind):
    path = tmp_path / "launcher"
    if kind == "directory":
        path.mkdir()
    else:
        path.write_text("#!/bin/sh\n", encoding="utf-8")
        path.chmod(0o644)
    c = ct.CodexClient(duo, {"codex": {"command": str(path), "idle_min_sec": 5, "prices": []}})
    with pytest.raises(duo.EnvironmentProblem, match="codex"):
        call(c, cwd=tmp_path)
    assert c.take_call_meta()["process_started"] is False


def test_turn_failed_without_text_and_an_earlier_429_error_is_an_api_error_not_environment(codex, tmp_path):
    ev = [th(), TURN, {"type": "error", "message": "Rate limit exceeded (429)"}, {"type": "turn.failed", "error": {}}]
    codex.set_runs([{"events": ev, "exit": 1}])
    c = client(codex)
    text, _s, _c = call(c, cwd=tmp_path)
    meta = c.take_call_meta()
    assert text.startswith("API Error:") and "429" in text and meta["api_error_status"] == 429 and meta["is_error"] is True


def test_command_matrix_counts_only_the_successful_command_and_keeps_all_results_in_meta(codex, tmp_path):
    ev = [th(), TURN,
          act("c1", "item.started", "in_progress", None), act("c1", "item.completed", "completed", 0),
          act("c2", "item.started", "in_progress", None), act("c2", "item.completed", "failed", 7),
          act("c3", "item.completed", "declined", None),
          msg("m", "готово"), done()]
    codex.set_runs([{"events": ev}])
    c = client(codex)
    assert call(c, cwd=tmp_path)[0] == "готово"
    meta, stats = c.take_call_meta(), c.take_call_stats()
    assert stats == {"tool_uses": 1, "tools": {"command_execution": 1}}            # только c1: completed + exit_code 0
    assert meta["commands_completed"] == 1 and meta["commands_failed"] == 2
    assert meta["commands"] == [{"status": "completed", "exit_code": 0}, {"status": "failed", "exit_code": 7},
                                {"status": "declined", "exit_code": None}]         # точные результаты, включая код 7


@pytest.mark.parametrize(("count", "kept", "dropped"), [(8, 8, 0), (9, 8, 1), (12, 8, 4)])
def test_command_results_are_capped_and_the_overflow_is_reported(codex, tmp_path, count, kept, dropped):
    events = [th(), TURN]
    for i in range(count):
        events += [act(f"c{i}", "item.completed", "completed", i)]
    codex.set_runs([{"events": [*events, msg("m", "готово"), done()]}])
    c = client(codex)
    call(c, cwd=tmp_path)
    meta = c.take_call_meta()
    assert meta["commands_completed"] == count and len(meta["commands"]) == kept and meta["commands_dropped"] == dropped
    assert [x["exit_code"] for x in meta["commands"]] == list(range(kept))


def test_text_source_is_none_whenever_the_call_is_not_a_success(codex, tmp_path):
    codex.set_runs([ok_run(), {"events": [th(), TURN, msg("m", "комментарий", "commentary"), done()]}])
    c = client(codex)
    call(c, cwd=tmp_path)
    assert c.take_call_meta()["text_source"] == "final_answer"
    with pytest.raises(duo.ClaudeTransportError, match="без финального сообщения"):
        call(c, cwd=tmp_path)
    assert c.take_call_meta()["text_source"] is None


@pytest.mark.parametrize(("events", "raises", "reason"), [
    ([th(), TURN, msg("m", "ответ")], "без turn.completed/turn.failed", "no_terminal"),    # валидный финал, затем обрыв
    ([th(), TURN, msg("m", "ответ"), failed("boom")], None, "turn_failed"),                 # затем turn.failed
    ([th(), TURN, msg("m", "ответ"), th()], "нарушение протокола", "protocol_error"),       # затем нарушение протокола
], ids=["no_terminal", "turn_failed", "protocol_error"])
def test_text_source_is_none_after_a_valid_final_that_was_not_accepted(codex, tmp_path, events, raises, reason):
    codex.set_runs([{"events": events, "exit": 0}])
    c = client(codex)
    if raises:
        with pytest.raises(duo.ClaudeTransportError, match=raises):
            call(c, cwd=tmp_path)
    else:
        text, _s, _c = call(c, cwd=tmp_path)
        assert text.startswith("API Error:") and "ответ" not in text                  # старый финал клиенту не отдан
    meta = c.take_call_meta()
    assert meta["text_source"] is None and meta["terminal_reason"] == reason


def test_exact_argv_for_fresh_and_resume_calls(codex, tmp_path):
    c = client(codex, reviewer_args=["--ignore-user-config", "--ignore-rules"])
    call(c, cwd=tmp_path, effort="low")
    tail = ["--json", "--skip-git-repo-check", "-m", "gpt-5", "-c", 'approval_policy="never"',
            "-c", 'model_reasoning_effort="low"', "--ignore-user-config", "--ignore-rules", "-"]
    assert codex.calls()[-1]["argv"] == ["-s", "read-only", "-C", str(tmp_path), "exec", *tail]
    call(c, cwd=tmp_path, effort="low", resume_session=T)
    assert codex.calls()[-1]["argv"] == ["-s", "read-only", "-C", str(tmp_path), "exec", "resume", T, *tail]


# ---------------------------------------------------------------------------
# E. Фабрика, граница допуска, конфиг
# ---------------------------------------------------------------------------


def test_factory_is_registered_and_builds_the_client_with_machine_launch_params(tmp_path):
    assert "codex" in routing.DRIVER_FACTORIES and routing.PLAN_DRIVERS == ("claude", "agy", "codex")
    assert routing.REVIEWER_ONLY_DRIVERS == ("codex",)
    repo = _repo(tmp_path)
    tool = _write_layer(tmp_path / "tool.json", {"codex": {"command": "/machine/codex", "reviewer_args": ["--ignore-rules"],
                                                            "idle_min_sec": 77}})
    _write_layer(repo / ".duo" / "config.json", {"codex": {"command": "/project/codex", "reviewer_args": ["--color", "x"],
                                                            "idle_min_sec": 99}})
    cfg = duo.load_config(tool, repo=repo)
    assert cfg["codex"]["command"] == "/project/codex"                         # прежние (legacy) слои проектное сохраняют
    assert cfg["_machine_launch"]["codex"]["command"] == "/machine/codex"
    pool = routing.DriverPool(duo, cfg)
    pcfg = pool.cfg_for("claude")
    assert pcfg["codex"]["command"] == "/machine/codex" and pcfg["codex"]["reviewer_args"] == ["--ignore-rules"]
    assert pcfg["codex"]["idle_min_sec"] == 99                                 # не-launch ключи — итоговый cfg
    assert any("codex" in n for n in pool.notes["claude"])
    client_ = routing.DRIVER_FACTORIES["codex"](duo, pcfg)
    assert isinstance(client_, ct.CodexClient) and client_.argv0() == ["/machine/codex"]
    assert client_.cx["reviewer_args"] == ["--ignore-rules"]


def test_profile_cfg_without_machine_codex_uses_defaults_not_project_value(tmp_path):
    repo = _repo(tmp_path)
    tool = _write_layer(tmp_path / "tool.json", {})
    _write_layer(repo / ".duo" / "config.json", {"codex": {"command": "/project/codex"}})
    cfg = duo.load_config(tool, repo=repo)
    pcfg, notes = routing.profile_cfg(duo, cfg, "agy")
    assert pcfg["codex"]["command"] == "codex" and any("codex" in n for n in notes)
    # cfg, собранный вручную (без снимка), ведёт себя как expert.agy: машинный слой = сам cfg
    manual, notes2 = routing.profile_cfg(duo, {"codex": {"command": "/x"}}, "claude")
    assert manual["codex"]["command"] == "/x" and not [n for n in notes2 if "codex" in n]
    bare, _ = routing.profile_cfg(duo, {}, "claude")
    assert bare["codex"] == {}


def test_project_codex_launch_keys_are_reported_as_ignored_for_a_custom_profile_too(tmp_path):
    """Launch-ключи codex никогда не берутся из проекта и не переопределяются именованным профилем: заметка — для любого профиля."""
    repo = _repo(tmp_path)
    tool = _write_layer(tmp_path / "tool.json", {"codex": {"command": "/machine/codex"},
                                                  "profiles": {"glm": {"driver": "claude", "claude_config_dir": "/machine/glm"}}})
    _write_layer(repo / ".duo" / "config.json", {"codex": {"command": "/project/codex", "reviewer_args": ["--ignore-rules"]}})
    cfg = duo.load_config(tool, repo=repo)
    pcfg, notes = routing.profile_cfg(duo, cfg, "glm")
    assert pcfg["codex"]["command"] == "/machine/codex" and pcfg["codex"]["reviewer_args"] == []      # машинные, не проектные
    assert [n for n in notes if "codex" in n] == [n for n in notes if n.startswith("codex.command/reviewer_args")] != []


def test_codex_is_admitted_to_series_only_as_a_reviewer(tmp_path, world):
    repo = _repo(tmp_path)
    cfg = rcfg(tmp_path, repo, profiles={"cx": {"driver": "codex", "command": "x"}})
    assert routing.profiles_problems(duo, cfg) == []
    assert routing.known_profiles(duo, cfg)["cx"] == "codex" and routing.known_profiles(duo, cfg)["codex"] == "codex"
    assert set(routing.known_profiles(duo, cfg)) == {"claude", "agy", "codex", "cx"}
    # сохранённый план claude/agy — как прежде; неизвестный драйвер — отказ; цель-исполнитель на codex — отказ
    plan = make_plan(rcfg(tmp_path, repo))
    assert routing.validate_saved_plan(duo, plan, {"mode": "pair"}) == []
    plan["assignments"]["reviewer:alpha"]["driver"] = "gpt"
    assert any("неизвестный драйвер" in b for b in routing.validate_saved_plan(duo, plan, {"mode": "pair"}))
    bad_exec = rcfg(tmp_path, repo, {"version": 1, "targets": {"cx": {"profile": "codex", "model": "gpt-6.3-astra"},
                                                               "cl": {"profile": "claude", "model": "opus"}},
                                     "pair": {"roles": {"executor": "cx", "reviewer": "cl"}}})
    assert any("roles.executor" in p and "не поддерживается" in p for p in routing.routing_problems(duo, bad_exec))


@pytest.mark.parametrize("driver", [[], {}, None, 5, ["agy"], {"a": 1}])
def test_non_string_drivers_are_reported_not_raised(tmp_path, world, driver):
    repo = _repo(tmp_path)
    cfg = rcfg(tmp_path, repo, profiles={"cx": {"driver": driver, "command": "x"}})
    assert any("profiles.cx.driver" in p for p in routing.profiles_problems(duo, cfg))
    plan = make_plan(rcfg(tmp_path, repo))
    plan["assignments"]["reviewer:alpha"]["driver"] = driver
    assert any("reviewer:alpha.driver" in b for b in routing.validate_saved_plan(duo, plan, {"mode": "pair"}))


def test_machine_origin_of_codex_launch_params_from_the_user_xdg_layer(tmp_path, monkeypatch):
    """Три слоя с конфликтом: инструментальный < пользовательский (XDG) < проектный; запуск берётся из машинных слоёв."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    repo = _repo(tmp_path)
    tool = _write_layer(tmp_path / "tool.json", {"codex": {"command": "/tool/codex", "reviewer_args": []}})
    _write_layer(tmp_path / "xdg-config" / "duo-pipeline" / "config.json",
                 {"codex": {"command": "/user/codex", "reviewer_args": ["--ignore-user-config"]}})
    _write_layer(repo / ".duo" / "config.json", {"codex": {"command": "/project/codex", "reviewer_args": ["--ignore-rules"]}})
    cfg = duo.load_config(tool, repo=repo)
    launch = cfg["_machine_launch"]["codex"]
    assert (launch["command"], launch["reviewer_args"]) == ("/user/codex", ["--ignore-user-config"])
    pcfg, _notes = routing.profile_cfg(duo, cfg, "claude")
    assert pcfg["codex"]["command"] == "/user/codex" and pcfg["codex"]["reviewer_args"] == ["--ignore-user-config"]


def test_shipped_config_mirrors_codex_defaults_and_old_config_with_repo_key_loads(tmp_path):
    shipped = json.loads((Path(duo.__file__).parent / "config.json").read_text(encoding="utf-8"))
    assert {k: v for k, v in shipped["codex"].items() if k != "_comment"} == duo.DEFAULTS["codex"]
    assert {k: v for k, v in duo.DEFAULTS["codex"].items() if k != "prices"} == {
        "command": "codex", "reviewer_args": [], "idle_min_sec": 600, "models_timeout_sec": 60}
    assert [r["match"] for r in duo.DEFAULTS["codex"]["prices"]] == ["gpt63astra", "gpt62sol", "gpt61terra", "gpt6luna"]
    old = _write_layer(tmp_path / "old.json", {"repo": str(tmp_path)})          # старый конфиг: ключ repo, секции codex нет
    cfg = duo.load_config(old)
    assert cfg["codex"]["command"] == "codex" and cfg["_machine_launch"]["codex"]["reviewer_args"] == []
    assert "codex" in duo.machine_snapshot({}) and duo.machine_snapshot({})["codex"] == {}
    # старый конфиг с ключом repo: ключ сохранён, маршрутизация не включается, прежнее решение — «прежние правила»
    assert cfg["repo"] == str(tmp_path) and routing.decide(duo, cfg, "pair") == ("off", [])


def _asg(driver, profile, model, target, style, resolved):
    return {"driver": driver, "effort": "high", "model": model, "profile": profile, "requested_effort": "high",
            "resolved": resolved, "source": "config", "style": style, "target": target}


_NEON = {"display": "Gemini 4 Neon (High)", "level": "high", "model": "gemini-4-neon-high"}
# ФИКСИРОВАННЫЙ образец state.json прежнего формата (версия плана 1): смешанная серия pair, claude + agy. Не строится
# текущим генератором, поэтому согласованное изменение генератора и валидатора этот тест не обманет.
OLD_STATE = {
    "mode": "pair",
    "run_plan": {
        "version": 1, "scenario": "pair", "created": "2026-12-15T19:46:03", "templates": {"prompt_rev": 1},
        "access": {"agy_reviewer": "files"},
        "assignments": {
            "executor": _asg("claude", "claude", "opus", "cl", "persona",
                             {"explicit": False, "mapped": True, "model": "glm-5.4"}),
            "chairman": _asg("agy", "agy", "Gemini 4 Neon", "gm", "persona", _NEON),
            "reviewer:alpha": _asg("agy", "agy", "Gemini 4 Neon", "gm", "gemini", _NEON),
            "reviewer:beta": _asg("agy", "agy", "Gemini 4 Neon", "gm", "gemini", _NEON),
        },
    },
}


def test_saved_state_of_the_old_format_with_a_claude_agy_plan_is_still_accepted(tmp_path):
    saved = tmp_path / "state.json"
    saved.write_text(json.dumps(OLD_STATE, ensure_ascii=False), encoding="utf-8")
    state = json.loads(saved.read_text(encoding="utf-8"))
    assert routing.validate_saved_plan(duo, state["run_plan"], state) == []
    assert {a["driver"] for a in state["run_plan"]["assignments"].values()} == {"claude", "agy"}
    assert {"claude", "agy"} <= set(routing.PLAN_DRIVERS)
    broken = json.loads(saved.read_text(encoding="utf-8"))
    broken["run_plan"]["assignments"]["executor"]["driver"] = "codex"
    assert any("роль исполнителя для codex не поддерживается" in b for b in
               routing.validate_saved_plan(duo, broken["run_plan"], broken))
    broken = json.loads(saved.read_text(encoding="utf-8"))
    broken["run_plan"]["assignments"]["chairman"]["driver"] = "codex"          # у codex-проверяющего обязателен access.codex_reviewer
    assert any("access.codex_reviewer" in b for b in routing.validate_saved_plan(duo, broken["run_plan"], broken))
    broken["run_plan"]["access"]["codex_reviewer"] = "shell"
    assert routing.validate_saved_plan(duo, broken["run_plan"], broken) == []


# ---------------------------------------------------------------------------
# F. Гигиена новых файлов (по untracked-файлам git ls-files их не видит)
# ---------------------------------------------------------------------------

# Общие признаки машинных следов — БЕЗ литералов конкретных имён: абсолютные пути, адреса IPv4, переменная временного
# каталога. Скобочные классы в записи паттерна не дают ему совпасть с собственным исходником, поэтому файл теста проверяется тоже.
HYGIENE_PATTERNS = re.compile(
    r"[/](?:home|Users|root|tmp|var|etc|opt|usr|mnt)[/]|\b\d{1,3}(?:\.\d{1,3}){3}\b|\bTMPDIR\b|\b[A-Z]:[\\]")
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)
# имена обёрток и служб — по ALLOWLIST нейтральных имён (чужое имя в захватах — это его утечка)
BRACKET_RE = re.compile(r"^\[([^\]\n]+)\]", re.MULTILINE)
SERVICE_RE = re.compile(r"\b[\w.-]+\.service\b")
# нейтральные обозначения в скобках: обезличенные имена обёртки и справка clap/текст ошибки API из реальных захватов
NEUTRAL_BRACKETS = {"wrapper", "route", "OPTIONS", "PROMPT", "ARGS", "invalid_enum_value", "ReasoningEffortParam",
                    "reasoning.effort", "имя", "<options>"}  # «имя» — плейсхолдер в отчёте (строка вида `[имя] ABORT: …`);
#                                                              «<options>» — строка usage вывода `git` в фикстуре reads_variety
NEUTRAL_SERVICES = {"tunnel.service"}
ROOT = Path(__file__).resolve().parent.parent.parent
REQUIRED_NEW_FILES = ("codex_transport.py", "docs/CODEX-WAVE0-REPORT.md", "docs/CODEX-WAVE1-REPORT.md",
                      "tests/unit/test_duo_codex.py", "tests/unit/test_duo_codex_wave1.py",
                      "tests/fixtures/codex/README.md", "tests/fixtures/codex/MANIFEST.json")


EDITED_DOCS = ("docs/PROJECT-SETUP.md", "docs/DUO-PIPELINE-DEV-CONTEXT.md")       # существующие документы, куда добавлены секции про codex


def _codex_parts(text: str) -> str:
    """Части документа про codex: абзацы (до пустой строки), где он упомянут, и целые разделы с «codex» в заголовке —
    вместе с продолжениями строк, где само слово не встречается."""
    lines = text.splitlines()
    keep: set[int] = set()
    para: list[int] = []
    for i, ln in enumerate([*lines, ""]):
        if ln.strip():
            para.append(i)
            continue
        if any("codex" in lines[k].lower() for k in para):
            keep.update(para)
        para = []
    level = lambda ln: len(ln) - len(ln.lstrip("#")) if ln.startswith("#") else 0         # noqa: E731
    i = 0
    while i < len(lines):
        if level(lines[i]) and "codex" in lines[i].lower():
            j = i + 1
            while j < len(lines) and not (level(lines[j]) and level(lines[j]) <= level(lines[i])):
                j += 1
            keep.update(range(i, j))
            i = j
        else:
            i += 1
    return "\n".join(lines[k] for k in sorted(keep))


def test_codex_parts_include_continuation_lines_and_whole_sections():
    doc = "# A\nпро codex в абзаце\nпродолжение без слова\n\nчужой абзац\n\n## Codex раздел\nстрока 1\n\nстрока 2\n\n## Дальше\nне наше\n"
    got = _codex_parts(doc)
    assert "продолжение без слова" in got and "строка 2" in got and "чужой абзац" not in got and "не наше" not in got


def _new_files() -> list[Path]:
    files = [ROOT / n for n in REQUIRED_NEW_FILES]
    files += sorted(p for p in (ROOT / "tests" / "fixtures" / "codex").iterdir() if p.is_file())
    return list(dict.fromkeys(files))


# Фикстуры, у которых ОБЯЗАТЕЛЬНО есть файл stderr (свидетельства предупреждений/ошибок из отчёта): набор задан тестом
# независимо от того, какие файлы лежат на диске.
REQUIRED_STDERR = {"success", "turn_failed_model", "killed_between_events", "flag_error", "resume_success", "resume_missing",
                   "tools_rejected", "tools_rejected_fresh", "wrapper_abort", "synthetic_wrapper_abort_second",
                   "resume_ephemeral_missing", "patch_rejected_no_item", "input_too_large"}
# файлы фикстур, не являющиеся потоками `exec --json` (нет записи в MANIFEST): каталог моделей `codex debug models` без крупных ключей
EXTRA_FIXTURE_FILES = {"README.md", "MANIFEST.json", "debug_models.json"}


def test_required_new_files_exist_and_fixture_set_matches_the_manifest_exactly():
    missing = [n for n in REQUIRED_NEW_FILES if not (ROOT / n).is_file()]
    assert not missing, f"нет обязательных файлов: {missing}"
    assert REQUIRED_STDERR <= set(MANIFEST)
    present = {p.name for p in (ROOT / "tests" / "fixtures" / "codex").iterdir()}
    expected = EXTRA_FIXTURE_FILES | {f"{n}.stdout" for n in MANIFEST} | {f"{n}.stderr" for n in REQUIRED_STDERR}
    assert present == expected, f"лишние/недостающие файлы фикстур: {sorted(present ^ expected)}"
    # синтетика видна по имени файла и только по нему: origin == synthetic  <=>  имя начинается с synthetic_
    assert {n for n, m in MANIFEST.items() if m["origin"] == "synthetic"} == {n for n in MANIFEST if n.startswith("synthetic_")}


def test_required_stderr_keeps_the_evidence_it_is_cited_for():
    """Пустые/подменённые stderr сохранили бы наличие файлов, но убрали свидетельства, на которые ссылается отчёт."""
    warn = "configured to ask a human for approval"
    for name in ("success", "resume_success", "tools_rejected", "tools_rejected_fresh"):          # П1, П5, П7, П9: предупреждение о политике нити
        assert warn in fx(name)[1], name
    for name in ("tools_rejected", "tools_rejected_fresh"):                                       # П7, П9: отклонённые запросы одобрения
        err = fx(name)[1]
        assert "approval request failed" in err and "Rejected(" in err, name
    assert "unexpected argument" in fx("flag_error")[1] and fx("wrapper_abort")[1].strip()
    assert "failed to refresh available models" in fx("success")[1]                               # шум журнала CLI в stderr П1
    for name in ("killed_between_events", "turn_failed_model"):
        assert fx(name)[1].strip(), name
    assert "patch rejected" in fx("patch_rejected_no_item")[1] and "read-only sandbox" in fx("patch_rejected_no_item")[1]      # В1-14
    assert "input_too_large" in fx("input_too_large")[1] and "1048576" in fx("input_too_large")[1]                           # В1-13


def test_derived_fixtures_are_mechanical_transformations_of_their_real_source():
    success = fx("success")[0]
    assert fx("success_no_trailing_newline")[0] == success.rstrip("\n") and MANIFEST["success_no_trailing_newline"]["rc"] == 0
    cut = fx("truncated_usage_line")[0]
    assert success.startswith(cut) and not cut.endswith("\n") and cut.rsplit("\n", 1)[-1].startswith('{"type":"turn.completed"')
    # код выхода -9 у среза задан искусственно (у исходного захвата — 0): срез моделирует обрыв, а не реальный запуск
    assert MANIFEST["truncated_usage_line"]["rc"] == -9 and MANIFEST["success"]["rc"] == 0
    assert "искусствен" in MANIFEST["truncated_usage_line"]["note"].lower()


BRACKET_ANY_RE = re.compile(r"\[([^\]\n]+)\]")


def _strings_of(value) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [t for k, v in value.items() for t in (*_strings_of(k), *_strings_of(v))]
    if isinstance(value, list):
        return [t for v in value for t in _strings_of(v)]
    return []


def _unescaped(line: str) -> str:
    """Грубое снятие экранирования JSON (для оборванных строк, которые json.loads не примет): `\\/` и `\\uXXXX`."""
    line = line.replace("\\/", "/")
    return re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), line)


def _line_texts(line: str) -> list[str]:
    """Сама строка и (для строк-событий JSON) ВСЕ декодированные строковые значения и ключи: экранирование JSON не прячет следы.
    Оборванная строка, которую json.loads не примет, проверяется в грубо расэкранированном виде."""
    texts = [line]
    if line.lstrip().startswith("{"):
        try:
            texts += _strings_of(json.loads(line))
        except ValueError:
            texts.append(_unescaped(line))
    for _depth in range(3):                          # JSON внутри строкового поля (как сообщение ошибки API у П14), в том числе вложенный
        for piece in list(texts):
            if piece.lstrip().startswith("{") and piece is not line:
                try:
                    inner = _strings_of(json.loads(piece))
                except ValueError:
                    continue
                texts += [t for t in inner if t not in texts]
    return texts


def trace_problems(name: str, text: str, *, fixture: bool) -> list[str]:
    """Машинные следы в тексте файла: пути/адреса, настоящие id нитей (любой регистр), чужие имена в скобках (в ЛЮБОМ
    месте строки и в строковых полях JSON-событий) и имена служб вне allowlist."""
    from tests.unit.test_duo_public_hygiene import DENY
    bad: list[str] = []
    for i, line in enumerate(text.splitlines(), 1):
        for piece in _line_texts(line):
            if DENY.search(piece):
                bad.append(f"{name}:{i}: DENY {piece.strip()[:70]}")
            if HYGIENE_PATTERNS.search(piece):
                bad.append(f"{name}:{i}: путь/адрес {piece.strip()[:70]}")
            for m in UUID_RE.findall(piece):
                if not m.lower().startswith("00000000-0000-7000-8000-"):
                    bad.append(f"{name}:{i}: настоящий идентификатор нити {m}")
            if fixture:
                for tag in BRACKET_ANY_RE.findall(piece):
                    if tag not in NEUTRAL_BRACKETS:
                        bad.append(f"{name}:{i}: чужое имя в скобках [{tag}]")
            elif name.endswith(".md"):                                   # документы: характерная строка аварийного вывода обёртки
                for tag in re.findall(r"\[([^\]\n]+)\]\s*ABORT", piece):
                    if tag not in NEUTRAL_BRACKETS:
                        bad.append(f"{name}:{i}: чужое имя в скобках [{tag}]")
    for line in text.splitlines():
        for piece in _line_texts(line):
            for svc in SERVICE_RE.findall(piece):
                if svc not in NEUTRAL_SERVICES:
                    bad.append(f"{name}: имя службы {svc!r}")
    return bad


def test_new_files_have_no_machine_traces_real_thread_ids_or_foreign_wrapper_names():
    bad: list[str] = []
    for f in _new_files():
        rel = f.relative_to(ROOT)
        fixture = rel.parts[:3] == ("tests", "fixtures", "codex") and f.suffix in (".stdout", ".stderr")
        bad += trace_problems(str(rel), f.read_text(encoding="utf-8"), fixture=fixture)
    for name in EDITED_DOCS:                          # в прежних документах проверяется только то, что относится к codex
        text = _codex_parts((ROOT / name).read_text(encoding="utf-8"))
        assert text, f"{name}: нет упоминаний codex — секция удалена?"
        bad += trace_problems(name, text, fixture=False)
    assert not bad, "\n".join(bad)


def test_trace_check_catches_embedded_machine_traces():
    uuid_upper = "0E5B3C2A-" + "1111-4222-8333-" + "444455556666"                    # настоящий формат, верхний регистр
    cases = {
        "msg [foreign-wrap] ABORT": True, "msg [wrapper] ABORT": False, "[route] x": False,
        "unit other-" + "tunnel" + ".service down": True, "unit tunnel.service down": False, "usage [OPTIONS] [ARGS]": False,
        f"thread {uuid_upper}": True, "thread 00000000-0000-7000-8000-000000000001": False,
        '{"type":"error","message":"[foreign] x"}': True,                            # и в строковых полях JSON-событий
        '{"type":"error","message":{"detail":["[foreign-wrap] ABORT"]}}': True, "msg [FOREIGN_WRAP] ABORT": True,
        '{"type":"error","message":"[invalid_enum_value] x"}': False, '{"type":"turn.started"}': False,
        '{"type":"error","message":"open \\/ho' + 'me\\/someone\\/f"}': True,                # экранированные «/» в JSON
        '{"type":"error","message":"[' + "n" * 45 + '] ABORT"}': True,                          # длинное имя в скобках
        '{"type":"item.completed","item":{"text":"open \\/ho' + 'me\\/someone\\/f': True,               # оборванная строка, пути
        '{"type":"error","message":"other-' + "tunnel" + '\\u002eservice down"}': True,               # служба через \\u-экранирование
    }
    # JSON-СТРОКА внутри строкового поля, путь в ней спрятан экранированием `\\uXXXX`: виден только после второго разбора
    inner = '{"detail":"open \\u002fho' + 'me\\u002fsomeone\\u002ff"}'
    cases[json.dumps({"type": "error", "message": inner})] = True
    cases[json.dumps({"type": "error", "message": json.dumps({"wrap": inner})})] = True        # два уровня вложенности
    cases[json.dumps({"type": "error", "message": json.dumps({"detail": "всё в порядке"})})] = False
    for text, expect_bad in cases.items():
        assert bool(trace_problems("x", text, fixture=True)) is expect_bad, text
    # документы (fixture=False): неизвестное имя перед ABORT ловится, нейтральное «wrapper» и обычные скобки — нет
    assert trace_problems("doc.md", "вывод: [foreign-wrap] ABORT: отказ", fixture=False)
    assert not trace_problems("doc.md", "вывод: [wrapper] ABORT: отказ и [OPTIONS] из usage", fixture=False)


def test_hygiene_patterns_do_catch_what_they_claim_and_do_not_match_their_own_source():
    sep = "/"                                                      # образцы собираются из частей: тест не ловит сам себя
    bad_samples = (sep + "home" + sep + "x", sep + "tmp" + sep + "a", sep + "Users" + sep + "me", ".".join(["10", "0", "0", "1"]),
                   "x " + "TMP" + "DIR y", "C" + ":" + chr(92) + "Users")
    for sample in bad_samples:
        assert HYGIENE_PATTERNS.search(sample), sample
    for sample in ("tests/fixtures/codex", "0.177.4", "00000000-0000-7000-8000-000000000001", "/bin/bash -lc"):
        assert not HYGIENE_PATTERNS.search(sample), sample
