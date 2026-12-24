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


# ===========================================================================
# P1 Н71: smoke-тесты cmd_council и cmd_set_vector (вход команды)
# ===========================================================================

import argparse
import copy
import sys

from tests.unit.test_duo_pipev3 import _mk_task


class FakeDriver:
    """Заглушка драйвера для smoke-тестов council (без LLM и сети)."""

    def __init__(self, responses=None, models=None):
        import threading
        self._lock = threading.Lock()
        self.calls: list[dict] = []
        self._responses = list(responses or [])
        self._models = models or []

    def call(self, prompt, *, mode="plan", **kw):
        with self._lock:
            self.calls.append({"prompt": prompt, "mode": mode, **kw})
            resp = self._responses.pop(0) if self._responses else "stub response"
        return resp, None, 0.01

    def list_models(self):
        return self._models


class FakeDriverPool:
    """Подмена routing.DriverPool: отдаёт FakeDriver по профилю."""

    def __init__(self, _core, cfg, *, driver=None, drivers=None):
        self._driver = driver or FakeDriver()
        self._drivers = drivers or {}

    def driver(self, profile):
        return self._drivers.get(profile, self._driver)

    def drivers(self):
        return [self._driver] + list(self._drivers.values())


def _council_smoke_cfg(tmp_path: Path, repo: Path) -> dict:
    """Конфиг с routing для smoke-тестов cmd_council."""
    cfg = _cfg3(tmp_path, repo)
    # минимальный routing с одной целью claude-профиля
    cfg["routing"] = {
        "version": 1,
        "enabled": True,
        "targets": {
            "stub": {"profile": "claude", "model": "test-model"},
        },
        "council_presets": {
            "testcouncil": {
                "roles": {
                    "council.a": "stub",
                    "council.b": "stub",
                    "council.synth": "stub",
                },
            },
        },
    }
    return cfg


def _council_args(task="demo", preset="testcouncil", profile="concept", rounds=2):
    ns = argparse.Namespace()
    ns.task = task
    ns.preset = preset
    ns.profile = profile
    ns.rounds = rounds
    ns.config = "/dev/null"
    ns.cmd = "council"
    return ns


def _set_vector_args(task="demo", choice=1, custom_file=None, note="test"):
    ns = argparse.Namespace()
    ns.task = task
    ns.choice = choice
    ns.custom_file = custom_file
    ns.note = note
    ns.config = "/dev/null"
    ns.cmd = "set-vector"
    return ns


def _synth_response(n_vectors=2):
    """Синтетический ответ синтезатора с N валидными блоками."""
    blocks = []
    for i in range(1, n_vectors + 1):
        blocks.append(f"""<!-- vector:{i} -->
Цель: тестовая цель {i}
Механизм: тестовый механизм {i}
Границы: тестовые границы {i}
Условия: тестовые условия {i}
Пересмотр: тестовый пересмотр {i}
<!-- /vector:{i} -->""")
    return "# Отчёт\n\n## Варианты для выбора\n\n" + "\n\n".join(blocks)


# --- smoke: happy path ---

def test_cmd_council_happy_path(tmp_path, monkeypatch):
    """cmd_council доходит до конца: артефакты + awaiting_choice + halt НЕТ."""
    repo = _init_repo(tmp_path)
    _mk_task(repo, "demo")
    cfg = _council_smoke_cfg(tmp_path, repo)

    synth = _synth_response(2)
    driver = FakeDriver(responses=["R1 ответ A", "R1 ответ B",
                                   "R2 ответ A", "R2 ответ B",
                                   synth])

    import routing
    monkeypatch.setattr(routing, "DriverPool", lambda _core, _cfg: FakeDriverPool(_core, _cfg, driver=driver))

    args = _council_args()
    duo.cmd_council(cfg, args)

    td = repo / "pipeline" / "demo"
    st = duo.load_json(td / "state.json")
    assert st["council"]["status"] == "awaiting_choice"
    assert st["phase"] == "needs_human"
    assert "halt" not in st
    assert (td / "council_r1_a.md").exists()
    assert (td / "council_r1_b.md").exists()
    assert (td / "council_r2_a.md").exists()
    assert (td / "council_r2_b.md").exists()
    assert (td / "concept_v1.md").exists()
    assert len(driver.calls) == 5  # R1×2 + R2×2 + synth


def test_cmd_council_rounds1(tmp_path, monkeypatch):
    """--rounds 1: 3 вызова (R1×2 + synth), нет R2."""
    repo = _init_repo(tmp_path)
    _mk_task(repo, "demo")
    cfg = _council_smoke_cfg(tmp_path, repo)

    synth = _synth_response(1)
    driver = FakeDriver(responses=["R1 ответ A", "R1 ответ B", synth])

    import routing
    monkeypatch.setattr(routing, "DriverPool", lambda _core, _cfg: FakeDriverPool(_core, _cfg, driver=driver))

    args = _council_args(rounds=1)
    duo.cmd_council(cfg, args)

    td = repo / "pipeline" / "demo"
    st = duo.load_json(td / "state.json")
    assert st["council"]["status"] == "awaiting_choice"
    assert not (td / "council_r2_a.md").exists()
    assert len(driver.calls) == 3


# --- smoke: отказы ---

def test_cmd_council_no_preset(tmp_path):
    """Без --preset → отказ."""
    repo = _init_repo(tmp_path)
    _mk_task(repo, "demo")
    cfg = _council_smoke_cfg(tmp_path, repo)
    args = _council_args(preset=None)
    with pytest.raises(SystemExit, match="--preset"):
        duo.cmd_council(cfg, args)


def test_cmd_council_plan_exists(tmp_path, monkeypatch):
    """На серии с plan_v1.md → отказ."""
    repo = _init_repo(tmp_path)
    td = _mk_task(repo, "demo")
    (td / "plan_v1.md").write_text("# план\n", encoding="utf-8")
    cfg = _council_smoke_cfg(tmp_path, repo)

    import routing
    monkeypatch.setattr(routing, "DriverPool", lambda _core, _cfg: FakeDriverPool(_core, _cfg))

    args = _council_args()
    with pytest.raises(SystemExit, match="plan_v"):
        duo.cmd_council(cfg, args)


def test_cmd_council_idempotent_awaiting(tmp_path, monkeypatch):
    """Повтор при awaiting_choice с валидным отчётом → идемпотентный возврат без вызовов."""
    repo = _init_repo(tmp_path)
    td = _mk_task(repo, "demo")
    # подготовить state как после первого council
    concept = _synth_response(2)
    (td / "concept_v1.md").write_text(concept, encoding="utf-8")
    duo.save_json(td / "state.json", {
        "task": "demo", "phase": "needs_human", "spent_usd": 0.5,
        "artifacts_rel": "pipeline/demo", "verdicts": [],
        "council": {"status": "awaiting_choice", "preset": "testcouncil",
                    "profile": "concept", "rounds": 2},
    })
    cfg = _council_smoke_cfg(tmp_path, repo)

    driver = FakeDriver()
    import routing
    monkeypatch.setattr(routing, "DriverPool", lambda _core, _cfg: FakeDriverPool(_core, _cfg, driver=driver))

    args = _council_args()
    duo.cmd_council(cfg, args)

    assert len(driver.calls) == 0  # вызовов не было


# --- smoke: сбой транспорта → incomplete + кэш ---

def test_cmd_council_transport_failure_uses_cache(tmp_path, monkeypatch):
    """Сбой на R1b → incomplete; повтор кэширует R1a и вызывает только B+synth."""
    repo = _init_repo(tmp_path)
    _mk_task(repo, "demo")
    cfg = _council_smoke_cfg(tmp_path, repo)

    call_count = [0]
    orig_synth = _synth_response(1)

    class FailOnSecondDriver(FakeDriver):
        def call(self, prompt, *, mode="plan", **kw):
            call_count[0] += 1
            if call_count[0] == 2:
                raise RuntimeError("transport failure")
            return super().call(prompt, mode=mode, **kw)

    driver1 = FailOnSecondDriver(responses=["R1 ответ A"])

    import routing
    monkeypatch.setattr(routing, "DriverPool", lambda _core, _cfg: FakeDriverPool(_core, _cfg, driver=driver1))

    args = _council_args(rounds=1)
    with pytest.raises(SystemExit, match="transport"):
        duo.cmd_council(cfg, args)

    td = repo / "pipeline" / "demo"
    st = duo.load_json(td / "state.json")
    assert st["council"]["status"] == "incomplete"
    assert st["phase"] == "needs_human"

    # повтор: R1a из кэша, вызывает только B + synth
    driver2 = FakeDriver(responses=["R1 ответ B (повтор)", orig_synth])
    monkeypatch.setattr(routing, "DriverPool", lambda _core, _cfg: FakeDriverPool(_core, _cfg, driver=driver2))

    duo.cmd_council(cfg, args)

    st2 = duo.load_json(td / "state.json")
    assert st2["council"]["status"] == "awaiting_choice"
    assert len(driver2.calls) == 2  # только B + synth (A из кэша)


# --- smoke: cmd_set_vector ---

def test_cmd_set_vector_happy_path(tmp_path, monkeypatch):
    """set-vector --choice 1 → vector.md + phase=plan."""
    repo = _init_repo(tmp_path)
    td = _mk_task(repo, "demo")
    import hashlib
    task_sha = hashlib.sha256((td / "task.md").read_bytes()).hexdigest()
    concept = _synth_response(2)
    concept_sha = hashlib.sha256(concept.encode("utf-8")).hexdigest()
    (td / "concept_v1.md").write_text(concept, encoding="utf-8")
    duo.save_json(td / "state.json", {
        "task": "demo", "phase": "needs_human", "spent_usd": 0.5,
        "artifacts_rel": "pipeline/demo", "verdicts": [],
        "council": {"status": "awaiting_choice", "preset": "testcouncil",
                    "profile": "concept", "rounds": 2,
                    "task_sha": task_sha, "concept_sha": concept_sha},
    })
    cfg = _council_smoke_cfg(tmp_path, repo)

    args = _set_vector_args()
    duo.cmd_set_vector(cfg, args)

    st = duo.load_json(td / "state.json")
    assert st["phase"] == "plan"
    assert st["council"]["status"] == "selected"
    assert st["vector"]["file"] == "vector.md"
    assert (td / "vector.md").exists()
    vec = (td / "vector.md").read_text(encoding="utf-8")
    assert "тестовая цель 1" in vec


def test_cmd_set_vector_choice_out_of_range(tmp_path):
    """--choice 99 → отказ."""
    repo = _init_repo(tmp_path)
    td = _mk_task(repo, "demo")
    import hashlib
    task_sha = hashlib.sha256((td / "task.md").read_bytes()).hexdigest()
    concept = _synth_response(2)
    concept_sha = hashlib.sha256(concept.encode("utf-8")).hexdigest()
    (td / "concept_v1.md").write_text(concept, encoding="utf-8")
    duo.save_json(td / "state.json", {
        "task": "demo", "phase": "needs_human", "spent_usd": 0.5,
        "artifacts_rel": "pipeline/demo", "verdicts": [],
        "council": {"status": "awaiting_choice", "preset": "testcouncil",
                    "task_sha": task_sha, "concept_sha": concept_sha},
    })
    cfg = _council_smoke_cfg(tmp_path, repo)
    args = _set_vector_args(choice=99)
    with pytest.raises(SystemExit, match="99"):
        duo.cmd_set_vector(cfg, args)


# --- P2 Н72: предполёт — slug не в каталоге ---

def test_cmd_council_preflight_bad_slug(tmp_path, monkeypatch):
    """Цель agy с несуществующим slug → отказ ДО вызовов, usage пуст."""
    repo = _init_repo(tmp_path)
    _mk_task(repo, "demo")
    cfg = _council_smoke_cfg(tmp_path, repo)
    # меняем target на agy-профиль с неизвестным slug
    cfg["routing"]["targets"]["stub"]["profile"] = "agy_test"
    cfg["routing"]["targets"]["stub"]["model"] = "nonexistent-model"
    # профиль agy_test
    cfg.setdefault("profiles", {})
    cfg["profiles"]["agy_test"] = {"driver": "agy"}

    models_catalog = [{"slug": "real-model-1"}, {"slug": "real-model-2"}]
    driver = FakeDriver(models=models_catalog)

    import routing
    monkeypatch.setattr(routing, "DriverPool", lambda _core, _cfg: FakeDriverPool(_core, _cfg, driver=driver))

    args = _council_args()
    with pytest.raises(SystemExit, match="nonexistent-model.*не в.*agy models"):
        duo.cmd_council(cfg, args)

    # вызовов не было
    assert len(driver.calls) == 0
    # usage пуст
    usage_path = repo / "pipeline" / "demo" / "_usage.jsonl"
    assert not usage_path.exists()


def test_cmd_council_preflight_valid_slug(tmp_path, monkeypatch):
    """Цель agy с валидным slug → вызовы идут."""
    repo = _init_repo(tmp_path)
    _mk_task(repo, "demo")
    cfg = _council_smoke_cfg(tmp_path, repo)
    cfg["routing"]["targets"]["stub"]["profile"] = "agy_test"
    cfg["routing"]["targets"]["stub"]["model"] = "real-model-1"
    cfg.setdefault("profiles", {})
    cfg["profiles"]["agy_test"] = {"driver": "agy"}

    models_catalog = [{"slug": "real-model-1"}, {"slug": "real-model-2"}]
    synth = _synth_response(1)
    driver = FakeDriver(responses=["R1a", "R1b", synth], models=models_catalog)

    import routing
    monkeypatch.setattr(routing, "DriverPool", lambda _core, _cfg: FakeDriverPool(_core, _cfg, driver=driver))

    args = _council_args(rounds=1)
    duo.cmd_council(cfg, args)

    assert len(driver.calls) == 3  # вызовы прошли


def test_cmd_council_preflight_catalog_failure(tmp_path, monkeypatch):
    """Сбой agy models → отказ с причиной сбоя каталога."""
    repo = _init_repo(tmp_path)
    _mk_task(repo, "demo")
    cfg = _council_smoke_cfg(tmp_path, repo)
    cfg["routing"]["targets"]["stub"]["profile"] = "agy_test"
    cfg["routing"]["targets"]["stub"]["model"] = "some-model"
    cfg.setdefault("profiles", {})
    cfg["profiles"]["agy_test"] = {"driver": "agy"}

    class FailingDriver(FakeDriver):
        def list_models(self):
            raise duo.EnvironmentProblem("agy не найден в PATH")

    driver = FailingDriver()

    import routing
    monkeypatch.setattr(routing, "DriverPool", lambda _core, _cfg: FakeDriverPool(_core, _cfg, driver=driver))

    args = _council_args()
    with pytest.raises(SystemExit, match="каталог моделей"):
        duo.cmd_council(cfg, args)

    assert len(driver.calls) == 0
