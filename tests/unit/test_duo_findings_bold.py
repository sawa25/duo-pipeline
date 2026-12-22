"""Н70: `rev_findings` читает и жирные заголовки-абзацы замечаний (`**Н1. БЛОКЕР — …**`), и нумерованный список.

Полевой разрыв «фикстура ≠ поле»: ревьюер codex пишет пункты жирными заголовками, а парсер знал только
нумерованные/маркированные строки, поэтому у КАЖДОГО REVISE-круга workload был 0, счётчик плато сбрасывался
каждый круг, и детектор Н66 молчал. Тесты ниже — синтетический текст той же формы (без имён проектов/файлов)
и интеграция с плато/сводкой сходимости; нумерованный формат при этом разбирается как раньше.

Паттерн test_duo_plateau.py: заглушки транспорта, git-песочницы в tmp_path, без LLM и сети.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.unit.test_duo_plateau import (
    PlateauTransport,
    _findings,
    _mk_hist,
    _revs,
    _run_plan,
    duo,
)

BOLD_FIELD = """# rev — ревью кода

## 0. Вердикт
Доработать.

## 1. Замечания

**Н1. БЛОКЕР — кэш возвращает устаревшее значение при частичном попадании.**
Шаги: заполнить кэш, затем запросить диапазон шире закэшированного.
Ожидание: свежие данные; факт: старые. Файл: src/cache.py:42.

**Н2. БЛОКЕР — миграция не откатывается при сбое на втором шаге.**
Сценарий: сбой на втором шаге миграции, повторный запуск.
Это латентно: на текущей конфигурации недостижимо, потерь данных нет.

**Н3. Существенное — нет теста на пустой кэш.**
Нужен тест: вход — пустой кэш, ожидание — пустой результат.

**Н4. BACKLOG — переименовать внутреннюю переменную.**
Не блокирует приёмку.

**Н5. Косметика — опечатка в тексте сообщения.**
Исправить при случае.

**Н6. Существенное (BACKLOG) — вынести повторяющийся код в функцию.**
Улучшение на будущее.

## 2. Что проверено и подтвердилось
- ключевые утверждения проверены по коду; блокер из прошлого круга закрыт, существенное — тоже.

VERDICT: REVISE
"""


def _workload(text: str) -> int | None:
    f = duo.rev_findings(text)
    return None if f is None else f["blocker"] + f["major"] - f["latent"]


# ---------------------------------------------------------------------------
# P1: разбор жирных заголовков
# ---------------------------------------------------------------------------


def test_bold_headings_are_counted_with_latent_taken_from_the_body():
    f = duo.rev_findings(BOLD_FIELD)
    assert f == {"blocker": 2, "major": 1, "cosmetic": 1, "latent": 1}      # DoD Н70
    assert _workload(BOLD_FIELD) == 2


@pytest.mark.parametrize("header, kind", [
    ("**Н1. БЛОКЕР — текст.**", "blocker"),
    ("**1. Блокер — текст.**", "blocker"),                      # без «Н»
    ("**H02. Существенное — текст.**", "major"),                # латинская H и ведущий ноль
    ("**Н003. существенное — текст**", "major"),
    ("**Н3.** Существенное — текст без закрытия в заголовке", "major"),   # `**` закрыт сразу после точки
    ("**Н4) Косметика — текст.**", "cosmetic"),                 # скобка вместо точки
    ("***Н5. БЛОКЕР — текст.***", "blocker"),                   # жирный курсив
    ("  **Н6. БЛОКЕР — текст.**", "blocker"),                   # отступ до 3 пробелов
    ("**Н7. БЛОКЕР** — текст вне жирного, существенное тоже упомянуто", "blocker"),   # первое вхождение — блокер
    ("**Н8. Существенное, а не блокер — текст.**", "major"),    # первое по позиции вхождение
])
def test_bold_heading_variants_and_class_by_first_anchor(header: str, kind: str):
    f = duo.rev_findings(f"## 1. Замечания\n{header}\nтело\n")
    assert f is not None and f[kind] == 1 and sum(f[k] for k in ("blocker", "major", "cosmetic")) == 1, f


@pytest.mark.parametrize("line", [
    "**Блокер — без номера**",                    # нет номера — не пункт
    "**Итог 1. блокер**",                         # слово до номера — не пункт
    "**Н1 БЛОКЕР — нет точки после номера**",
    "    **Н1. БЛОКЕР — четыре пробела: код-блок**",
    "Н1. БЛОКЕР — без жирного и без списка",
])
def test_not_a_bold_item_is_not_counted(line: str):
    assert duo.rev_findings(f"## 1. Замечания\n{line}\nтело\n") == {"blocker": 0, "major": 0, "cosmetic": 0, "latent": 0}


def test_class_anchor_is_only_in_the_heading_not_in_the_body():
    text = ("## 1. Замечания\n"
            "**Н1. Существенное — нет проверки границ.**\n"
            "Похоже на блокер для релиза, но это существенное нарушение контракта; косметики тут нет.\n")
    assert duo.rev_findings(text) == {"blocker": 0, "major": 1, "cosmetic": 0, "latent": 0}


def test_classless_bold_heading_is_not_counted_but_ends_the_previous_block():
    text = ("## 1. Замечания\n"
            "**Н1. Существенное — первое.**\nтело без пометки\n\n"
            "**Н2. Комментарий — без класса.**\nэто латентно и недостижимо\n")
    assert duo.rev_findings(text) == {"blocker": 0, "major": 1, "cosmetic": 0, "latent": 0}


def test_none_phrase_in_bold_heading_is_not_a_finding():
    text = ("## 1. Замечания\n**Н1. Блокеров нет.**\nвсё проверено\n**Н2. Существенных нет**\n"
            "**Н3. Существенное: нет.**\n**Н4. Блокер — отсутствует**\n")
    assert duo.rev_findings(text) == {"blocker": 0, "major": 0, "cosmetic": 0, "latent": 0}


def test_no_test_phrase_after_the_class_is_a_finding_not_a_none_statement():
    """«Существенное — нет теста …»: «нет» начинает описание дефекта (пример из задания), это обычное замечание."""
    text = ("## 1. Замечания\n"
            "**Н2. Существенное — нет теста на пустой кэш.**\nтело\n"
            "**Н3. БЛОКЕР — нет проверки границ.**\nтело\n")
    assert duo.rev_findings(text) == {"blocker": 1, "major": 1, "cosmetic": 0, "latent": 0}


def test_no_findings_section_is_still_none_and_empty_text_too():
    assert duo.rev_findings("**Н1. БЛОКЕР — текст.**\nтело\n") is None            # раздела «Замечания» нет
    assert duo.rev_findings("") is None


# --- латентность и BACKLOG ----------------------------------------------------------------------------


def test_latent_is_checked_in_heading_and_body_of_the_block_only():
    text = ("## 1. Замечания\n"
            "**Н1. БЛОКЕР — раз.**\nтело обычное\n\n"
            "**Н2. БЛОКЕР — два (латентно).**\nтело обычное\n\n"
            "**Н3. Существенное — три.**\nэто недостижимо сейчас\n\n"
            "**Н4. Существенное — четыре.**\nтело обычное\n")
    f = duo.rev_findings(text)
    assert f == {"blocker": 2, "major": 2, "cosmetic": 0, "latent": 2}      # Н2 — в заголовке, Н3 — в теле; на Н1/Н4 не «протекло»
    assert _workload(text) == 2


def test_latent_mark_on_cosmetic_bold_item_is_not_counted():
    text = "## 1. Замечания\n**Н1. Косметика — опечатка.**\nлатентно, не воспроизводится\n"
    assert duo.rev_findings(text) == {"blocker": 0, "major": 0, "cosmetic": 1, "latent": 0}


def test_backlog_heading_is_not_mandatory_and_not_counted_as_blocker_or_major():
    text = ("## 1. Замечания\n"
            "**Н1. БЛОКЕР (BACKLOG) — в следующую итерацию.**\nтело\n"
            "**Н2. Существенное — backlog.**\nтело\n"
            "**Н3. Существенное — настоящее.**\nтело\n")
    assert duo.rev_findings(text) == {"blocker": 0, "major": 1, "cosmetic": 0, "latent": 0}


def test_backlog_applies_to_bold_headings_only_numbered_items_stay_as_before():
    """Нумерованный формат не меняется (Н70 — только толерантность чтения): «backlog» в строке пункта его не гасит."""
    text = "## 1. Замечания\n1. Н1 — существенное (backlog) — x.\n"
    assert duo.rev_findings(text) == {"blocker": 0, "major": 1, "cosmetic": 0, "latent": 0}


# --- блоки и смешанные файлы ------------------------------------------------------------------------


def test_mixed_file_bold_and_numbered_items_are_counted_in_one_tally():
    text = ("## 1. Замечания\n"
            "**Н1. БЛОКЕР — жирный абзац.**\nтело\n\n"
            "2. Н2 — существенное — нумерованный пункт.\n"
            "**Н3. Существенное — снова жирный.**\nэто латентно\n"
            "- Н4 — блокер — маркированный пункт.\n")
    assert duo.rev_findings(text) == {"blocker": 2, "major": 2, "cosmetic": 0, "latent": 1}


def test_numbered_item_with_class_ends_the_bold_block_and_its_latent_text_is_not_stolen():
    text = ("## 1. Замечания\n"
            "**Н1. БЛОКЕР — жирный.**\nтело обычное\n"
            "2. Н2 — существенное — нумерованный: латентно.\n")
    f = duo.rev_findings(text)
    assert f == {"blocker": 1, "major": 1, "cosmetic": 0, "latent": 1}      # латентность — именно у Н2, не у Н1


def test_nested_steps_without_class_stay_in_the_bold_block_body():
    text = ("## 1. Замечания\n"
            "**Н1. БЛОКЕР — гонка при записи.**\n"
            "Сценарий:\n"
            "1. открыть файл;\n"
            "2. записать данные;\n"
            "- затем закрыть.\n"
            "Это латентно: сейчас недостижимо.\n")
    assert duo.rev_findings(text) == {"blocker": 1, "major": 0, "cosmetic": 0, "latent": 1}   # шаги не рвут блок


def test_subheading_closes_the_open_bold_block():
    text = ("## 1. Замечания\n"
            "**Н1. БЛОКЕР — раз.**\nтело\n"
            "### Заметки\nэто латентно и недостижимо\n")
    assert duo.rev_findings(text) == {"blocker": 1, "major": 0, "cosmetic": 0, "latent": 0}


def test_bold_block_ends_at_the_next_second_level_section():
    text = ("## 1. Замечания\n**Н1. БЛОКЕР — раз.**\nтело\n\n"
            "## 2. Что проверено\nэто латентно и недостижимо\n\n**Н2. БЛОКЕР — вне раздела.**\n")
    assert duo.rev_findings(text) == {"blocker": 1, "major": 0, "cosmetic": 0, "latent": 0}


def test_numbered_format_is_parsed_as_before_body_latent_is_still_ignored():
    """Регресс: у нумерованного пункта класс и латентность — по строке пункта (тело не читается), как до Н70."""
    text = ("## 1. Замечания\n"
            "1. Н1 — блокер — потеря данных.\n"
            "   Это латентно (в теле — не считается).\n"
            "2. Н2 — существенное — x (латентно).\n")
    assert duo.rev_findings(text) == {"blocker": 1, "major": 1, "cosmetic": 0, "latent": 1}


# ---------------------------------------------------------------------------
# интеграция: плато, сводка сходимости, полевой кейс
# ---------------------------------------------------------------------------


def test_synthetic_bold_reports_give_the_same_workload_as_numbered_ones(tmp_path: Path):
    for fmt in ("numbered", "bold"):
        d = tmp_path / fmt
        d.mkdir()
        st = _mk_hist(d, "plan", [3, 2, 1, 2, 0, 2], fmt=fmt)
        assert [w for _, w in duo.plateau_rounds(d, st, "plan")] == [3, 2, 1, 2, 0, 2], fmt
    d = tmp_path / "latent"
    d.mkdir()
    (d / "rev001_plan.md").write_text("## 1. Замечания\n" + _findings(3, latent=2, fmt="bold"), encoding="utf-8")
    st = {"verdicts": [{"rev": "rev001_plan.md", "phase": "plan", "verdict": "REVISE"}]}
    assert [w for _, w in duo.plateau_rounds(d, st, "plan")] == [1]                  # 3 − 2 латентных


def test_trace_2_2_1_2_reads_identically_in_both_formats(tmp_path: Path):
    """Трасса 4 кругов 2,2,1,2 (задание Н70): в обоих форматах читается одинаково. Решение о стопе — по правилу полосы
    Н66 (серия от «дна»: хвост 1,2 — длина 2), поэтому при K=4 стопа на 4-м круге нет, при K=2 — есть."""
    for fmt in ("numbered", "bold"):
        d = tmp_path / fmt
        d.mkdir()
        st = _mk_hist(d, "plan", [2, 2, 1, 2], fmt=fmt)
        works = [w for _, w in duo.plateau_rounds(d, st, "plan")]
        assert works == [2, 2, 1, 2], fmt
        assert duo.plateau_streak(works) == (2, 1, 2), fmt


def test_bold_and_numbered_reports_stop_the_same_series_at_the_same_round(tmp_path: Path):
    stops = {}
    for fmt in ("numbered", "bold"):
        td, st, t = _run_plan(tmp_path / fmt, [3, 2, 1, 1, 2, 1], 4, fmt=fmt)
        assert st["phase"] == "needs_human" and st["halt"]["kind"] == "convergence", fmt
        assert _revs(td, "plan") == [f"rev00{i}_plan.md" for i in range(1, 7)], fmt
        assert "rework" not in st and not (td / "plan_v7.md").exists(), fmt          # доработка по rev006 не начата
        assert "плато сходимости plan (K=4): 4 ревью подряд (rev003…rev006: 1–2 обязательных)" in st["stop_reason"]
        stops[fmt] = (st["halt"]["kind"], st["stop_reason"], t.executor_calls)
    assert stops["bold"] == stops["numbered"]                                       # формат на исход не влияет


def test_field_case_five_bold_revise_rounds_no_unrecognized_format_reset_in_log(tmp_path: Path):
    """Полевой кейс Н70: 5 REVISE подряд с жирными пунктами. До правки каждый круг давал workload 0 и в журнале —
    «0 разобранных обязательных … счётчик сброшен»; теперь счётчик растёт по числам и стоп приходит на K-м круге."""
    td, st, _ = _run_plan(tmp_path, [3, 2, 1, 2, 1], 3, fmt="bold", max_plan_iterations=9)
    log = (td / "orchestrator.log").read_text(encoding="utf-8")
    assert "0 разобранных обязательных" not in log and "счётчик плато сброшен" not in log
    assert st["halt"]["kind"] == "convergence" and len(_revs(td, "plan")) == 5      # хвост 1,2,1 — K=3 на 5-м круге


def test_unrecognized_next_format_drift_still_leaves_the_visible_diagnostic(tmp_path: Path):
    """Страховка от СЛЕДУЮЩЕГО дрейфа: заголовки без номера не распознаются — детектор молчит, но не тихо."""
    td, st, _ = _run_plan(tmp_path, [2, 2, 2, 2], 3, fmt="bold_unnumbered", max_plan_iterations=4)
    log = (td / "orchestrator.log").read_text(encoding="utf-8")
    assert "REVISE при 0 разобранных обязательных (формат пунктов не распознан" in log and "счётчик плато сброшен" in log
    assert st["halt"]["kind"] == "limit"                       # плато не сработало (workload 0), лимит — как раньше


def test_convergence_summary_on_bold_reports_has_real_numbers_not_zeros(tmp_path: Path):
    rows = [("rev001_impl.md", "REVISE", "## 1. Замечания\n" + _findings(3, fmt="bold")),
            ("rev002_impl.md", "REVISE", "## 1. Замечания\n" + _findings(2, latent=1, fmt="bold"))]
    st = {"verdicts": [], "review_telemetry": []}
    for name, verdict, body in rows:
        (tmp_path / name).write_text(body, encoding="utf-8")
        st["verdicts"].append({"rev": name, "phase": "impl", "verdict": verdict})
        st["review_telemetry"].append({"phase": "impl", "cost_usd": 1.5})
    text = duo.convergence_summary(tmp_path, st, "impl")
    assert "rev001 REVISE 3 $1.50 → rev002 REVISE 2 $1.50" in text          # обязательных≈ блокер+существенных (без вычета)
    assert "REVISE 0" not in text and "число обязательных убывает" in text and "rev002: 1" in text


def test_default_fixture_format_is_still_numbered():
    """Страховка фикстуры: по умолчанию `_rev_text`/транспорт — прежний нумерованный формат (старые тесты не правились)."""
    assert _findings(2).startswith("1. Н1 тестовое") and "**" not in _findings(2)
    assert _findings(2, fmt="bold").startswith("**Н1. БЛОКЕР")
    assert PlateauTransport([1]).fmt == "numbered"
