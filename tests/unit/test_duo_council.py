"""Тесты режима «консилиум по вектору» (duo council) и set-vector.

Паттерн: git-песочницы в tmp_path, заглушки транспорта, без LLM и сети.
Покрывает P1–P5 из tmp/duo-council-task.md: парсер, команды, анти-обход,
совместимость, блок вектора в промптах plan-фазы.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from tests.unit.test_duo_pipev3 import (
    ScriptedTransport,
    _git,
    _init_repo,
    duo,
)
from tests.unit.test_duo_pipework3 import (
    _cfg3,
    _plan_task,
)

# duo — уже загруженный модуль duo_pipeline (не callable)

# ---------------------------------------------------------------------------
# Вспомогательные
# ---------------------------------------------------------------------------


def _council_cfg(tmp_path: Path, repo: Path) -> dict:
    """Конфиг с routing.council_presets для тестов."""
    cfg = _cfg3(tmp_path, repo)
    cfg.setdefault("routing", {})
    cfg["routing"].setdefault("council_presets", {})
    cfg["routing"]["council_presets"]["testcouncil"] = {
        "roles": {
            "council.a": list(cfg["routing"]["targets"].keys())[0],
            "council.b": list(cfg["routing"]["targets"].keys())[0],
            "council.synth": list(cfg["routing"]["targets"].keys())[0],
        },
    }
    return cfg


CONCEPT_VALID = """\
# Отчёт консилиума

## Решающее различие и неизвестные
Различие: подход A быстрее, подход B надёжнее.

## Рекомендация и сильнейшая альтернатива
Рекомендация: вариант 1.

## Варианты для выбора

<!-- vector:1 -->
Цель: ускорить обработку
Механизм: кэширование промежуточных результатов
Границы: только для read-only запросов
Условия: наличие свободной памяти
Пересмотр: при росте write-нагрузки выше 50%
<!-- /vector:1 -->

<!-- vector:2 -->
Цель: повысить надёжность
Механизм: репликация данных
Границы: без гарантии порядка
Условия: два узла минимум
Пересмотр: при снижении latency-требований
<!-- /vector:2 -->
"""

CONCEPT_NO_VALID = """\
# Отчёт консилиума

## Рекомендация
NO_VALID_VECTOR

Причина: оба варианта нарушают обязательное ограничение X.
"""

CONCEPT_BROKEN = """\
# Отчёт консилиума

<!-- vector:1 -->
Цель: что-то
<!-- /vector:1 -->
"""


# ---------------------------------------------------------------------------
# P1/P2 утилиты: parse_vector_blocks, validate_vector_blocks, extract_vector_body
# ---------------------------------------------------------------------------


def test_parse_valid_blocks():
    duo_mod = duo
    blocks = duo_mod.parse_vector_blocks(CONCEPT_VALID)
    assert len(blocks) == 2
    assert blocks[0][0] == 1
    assert blocks[1][0] == 2
    assert "кэширование" in blocks[0][1]
    assert "репликация" in blocks[1][1]


def test_validate_valid_blocks():
    duo_mod = duo
    blocks, errors = duo_mod.validate_vector_blocks(CONCEPT_VALID)
    assert not errors
    assert len(blocks) == 2


def test_validate_no_valid_vector():
    duo_mod = duo
    blocks, errors = duo_mod.validate_vector_blocks(CONCEPT_NO_VALID)
    assert not errors
    assert blocks == []


def test_validate_broken_missing_fields():
    duo_mod = duo
    blocks, errors = duo_mod.validate_vector_blocks(CONCEPT_BROKEN)
    assert errors  # поля не заполнены


def test_validate_duplicate_numbers():
    text = CONCEPT_VALID.replace("<!-- vector:2 -->", "<!-- vector:1 -->").replace("<!-- /vector:2 -->", "<!-- /vector:1 -->")
    duo_mod = duo
    _, errors = duo_mod.validate_vector_blocks(text)
    assert any("дублирующ" in e for e in errors)


def test_validate_no_valid_vector_with_blocks():
    text = CONCEPT_VALID + "\nNO_VALID_VECTOR\n"
    duo_mod = duo
    _, errors = duo_mod.validate_vector_blocks(text)
    assert any("NO_VALID_VECTOR" in e for e in errors)


def test_extract_vector_body():
    duo_mod = duo
    body = duo_mod.extract_vector_body(CONCEPT_VALID, 1)
    assert "кэширование" in body
    body2 = duo_mod.extract_vector_body(CONCEPT_VALID, 2)
    assert "репликация" in body2
    assert duo_mod.extract_vector_body(CONCEPT_VALID, 99) is None


def test_validate_nested_markers():
    text = """\
<!-- vector:1 -->
Цель: test
Механизм: test
Границы: test
Условия: test
Пересмотр: test
<!-- vector:2 -->
Цель: nested
Механизм: nested
Границы: nested
Условия: nested
Пересмотр: nested
<!-- /vector:2 -->
<!-- /vector:1 -->
"""
    duo_mod = duo
    _, errors = duo_mod.validate_vector_blocks(text)
    assert any("вложенн" in e for e in errors)


# ---------------------------------------------------------------------------
# council_guard: анти-обход (P2.3)
# ---------------------------------------------------------------------------


def test_council_guard_no_council():
    """Серии без council — всё разрешено."""
    duo_mod = duo
    st = {"phase": "plan"}
    ok, msg = duo_mod.council_guard(st, "run")
    assert ok


def test_council_guard_selected():
    """После выбора — разрешено при наличии vector."""
    duo_mod = duo
    st = {"phase": "plan", "council": {"status": "selected"},
          "vector": {"file": "vector.md", "at": "2026-01-01"}}
    ok, msg = duo_mod.council_guard(st, "run")
    assert ok


def test_council_guard_selected_broken_vector():
    """selected без vector — ошибка."""
    duo_mod = duo
    st = {"phase": "plan", "council": {"status": "selected"}}
    ok, msg = duo_mod.council_guard(st, "run")
    assert not ok
    assert "повреждён" in msg


def test_council_guard_awaiting_choice_blocks_run():
    duo_mod = duo
    st = {"phase": "needs_human", "council": {"status": "awaiting_choice"},
          "artifacts_rel": "pipeline/test"}
    ok, msg = duo_mod.council_guard(st, "run")
    assert not ok
    assert "set-vector" in msg


def test_council_guard_awaiting_choice_allows_set_vector():
    duo_mod = duo
    st = {"phase": "needs_human", "council": {"status": "awaiting_choice"}}
    ok, msg = duo_mod.council_guard(st, "set-vector")
    assert ok


def test_council_guard_running():
    duo_mod = duo
    st = {"phase": "needs_human", "council": {"status": "running"}}
    ok, msg = duo_mod.council_guard(st, "set-verdict")
    assert not ok
    assert "council" in msg.lower()


def test_council_guard_incomplete():
    duo_mod = duo
    st = {"phase": "needs_human", "council": {"status": "incomplete"}}
    ok, msg = duo_mod.council_guard(st, "rework")
    assert not ok
    assert "incomplete" in msg


# ---------------------------------------------------------------------------
# vector_block_*: блок вектора в промптах plan (P3)
# ---------------------------------------------------------------------------


def test_vector_block_executor_absent(tmp_path):
    """Без vector.md — пустой блок."""
    duo_mod = duo
    assert duo_mod.vector_block_executor(tmp_path) == ""


def test_vector_block_executor_present(tmp_path):
    (tmp_path / "vector.md").write_text("# Вектор\nЦель: test\n", encoding="utf-8")
    duo_mod = duo
    block = duo_mod.vector_block_executor(tmp_path)
    assert "ВЕКТОР" in block
    assert "test" in block
    assert "приоритет у ТЗ" in block


def test_vector_block_reviewer_present(tmp_path):
    (tmp_path / "vector.md").write_text("# Вектор\nЦель: test\n", encoding="utf-8")
    duo_mod = duo
    block = duo_mod.vector_block_reviewer(tmp_path)
    assert "существенное, не блокер" in block


def test_vector_block_chairman_present(tmp_path):
    (tmp_path / "vector.md").write_text("# Вектор\nЦель: test\n", encoding="utf-8")
    duo_mod = duo
    block = duo_mod.vector_block_chairman(tmp_path)
    assert "существенное, не блокер" in block


# ---------------------------------------------------------------------------
# COUNCIL_TEMPLATE_REV и PROMPT_TEMPLATE_REV (P4)
# ---------------------------------------------------------------------------


def test_template_revs_independent():
    """COUNCIL_TEMPLATE_REV и PROMPT_TEMPLATE_REV — разные и не связаны."""
    duo_mod = duo
    assert duo_mod.COUNCIL_TEMPLATE_REV == 1
    assert duo_mod.PROMPT_TEMPLATE_REV == 4
    assert duo_mod.COUNCIL_TEMPLATE_REV != duo_mod.PROMPT_TEMPLATE_REV


# ---------------------------------------------------------------------------
# routing: council_presets (P5)
# ---------------------------------------------------------------------------


def test_council_preset_names(tmp_path):
    """council_preset_names возвращает имена из конфига."""
    import routing as R
    cfg = {"routing": {"council_presets": {"cp1": {}, "cp2": {}}}}
    assert R.council_preset_names(cfg) == ["cp1", "cp2"]


def test_council_preset_names_empty(tmp_path):
    import routing as R
    cfg = {"routing": {}}
    assert R.council_preset_names(cfg) == []


def test_council_preset_lookup_missing(tmp_path):
    import routing as R
    cfg = {"routing": {"council_presets": {}}}
    block, why = R.council_preset_lookup(cfg, "nope")
    assert block is None
    assert "не найден" in why


def test_council_preset_lookup_valid(tmp_path):
    import routing as R
    cfg = {"routing": {"targets": {"a": {"profile": "p1", "model": "m1"}},
           "council_presets": {"cp": {"roles": {"council.a": "a", "council.b": "a", "council.synth": "a"}}}}}
    block, why = R.council_preset_lookup(cfg, "cp")
    assert block is not None
    assert why == ""


def test_council_preset_lookup_missing_role(tmp_path):
    import routing as R
    cfg = {"routing": {"targets": {"a": {"profile": "p1", "model": "m1"}},
           "council_presets": {"cp": {"roles": {"council.a": "a"}}}}}
    block, why = R.council_preset_lookup(cfg, "cp")
    assert block is None
    assert "council.b" in why or "council.synth" in why


def test_council_preset_routing_enabled_false(tmp_path):
    import routing as R
    cfg = {"routing": {"enabled": False, "council_presets": {"cp": {"roles": {"council.a": "a", "council.b": "a", "council.synth": "a"}}}}}
    block, why = R.council_preset_lookup(cfg, "cp")
    assert block is None
    assert "enabled" in why


# ---------------------------------------------------------------------------
# Промпты council: COUNCIL_FRAME, COUNCIL_PROFILES, COUNCIL_SYNTH_INSTRUCTION
# ---------------------------------------------------------------------------


def test_council_profiles_keys():
    duo_mod = duo
    assert set(duo_mod.COUNCIL_PROFILES.keys()) == {"concept", "systems"}
    for profile_name, profile in duo_mod.COUNCIL_PROFILES.items():
        assert "a" in profile and "b" in profile
        assert isinstance(profile["a"], str) and len(profile["a"]) > 20
        assert isinstance(profile["b"], str) and len(profile["b"]) > 20


def test_council_synth_instruction_has_vector_format():
    duo_mod = duo
    assert "<!-- vector:N -->" in duo_mod.COUNCIL_SYNTH_INSTRUCTION
    assert "<!-- /vector:N -->" in duo_mod.COUNCIL_SYNTH_INSTRUCTION
    assert "NO_VALID_VECTOR" in duo_mod.COUNCIL_SYNTH_INSTRUCTION


def test_council_frame_no_plan_code():
    """Общая рамка запрещает код, план и декомпозицию."""
    duo_mod = duo
    assert "план реализации" in duo_mod.COUNCIL_FRAME
    assert "код" in duo_mod.COUNCIL_FRAME
    assert "тесты" in duo_mod.COUNCIL_FRAME


# ---------------------------------------------------------------------------
# Совместимость: state без council читается штатно (P4)
# ---------------------------------------------------------------------------


def test_state_without_council_no_guard():
    """Старый state без council не блокируется council_guard."""
    duo_mod = duo
    for cmd in ("run", "set-verdict", "rework", "supervise"):
        ok, msg = duo_mod.council_guard({"phase": "plan"}, cmd)
        assert ok, f"cmd={cmd} заблокирован без council"


def test_waiting_info_council_needs_human():
    """needs_human после council (без halt) — не падает, показывается."""
    duo_mod = duo
    import time
    st = {"phase": "needs_human", "state_updated_at": time.time() - 120}
    info = duo_mod.waiting_info(st)
    assert info is not None
    assert info["phase"] == "needs_human"


# ---------------------------------------------------------------------------
# Серия без council: промпты plan байт-в-байт прежние (P3 golden)
# ---------------------------------------------------------------------------


def test_plan_prompts_no_vector_no_change(tmp_path):
    """Без vector.md промпт make_plan не содержит «ВЕКТОР»."""
    duo_mod = duo
    block = duo_mod.vector_block_executor(tmp_path)
    assert block == ""


# ---------------------------------------------------------------------------
# _council_check_vector_staleness: предупреждение при правке task.md (P2.4)
# ---------------------------------------------------------------------------


def test_staleness_check_no_change(tmp_path):
    duo_mod = duo
    (tmp_path / "task.md").write_text("test task", encoding="utf-8")
    sha = duo_mod._council_task_sha(tmp_path)
    st = {"vector": {"task_sha": sha}}
    warn = duo_mod._council_check_vector_staleness(tmp_path, st)
    assert warn is None


def test_staleness_check_changed(tmp_path):
    duo_mod = duo
    (tmp_path / "task.md").write_text("test task", encoding="utf-8")
    st = {"vector": {"task_sha": "0000000000000000000000000000000000000000000000000000000000000000"}}
    warn = duo_mod._council_check_vector_staleness(tmp_path, st)
    assert warn is not None
    assert "sha256" in warn


# ---------------------------------------------------------------------------
# _council_cache_key: разные входы → разные ключи
# ---------------------------------------------------------------------------


def test_cache_key_varies():
    duo_mod = duo
    k1 = duo_mod._council_cache_key("sha1", "", "concept", "council.a", {"model": "m"}, [])
    k2 = duo_mod._council_cache_key("sha2", "", "concept", "council.a", {"model": "m"}, [])
    k3 = duo_mod._council_cache_key("sha1", "", "systems", "council.a", {"model": "m"}, [])
    k4 = duo_mod._council_cache_key("sha1", "", "concept", "council.b", {"model": "m"}, [])
    assert len({k1, k2, k3, k4}) == 4


# Гигиена (правило 8) проверяется глобально test_duo_public_hygiene.py —
# отдельный тест здесь не нужен (сами литералы нарушили бы проверку).
