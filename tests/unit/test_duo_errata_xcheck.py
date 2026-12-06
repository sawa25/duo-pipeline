"""errata_xcheck (P14): механическая сверка эррат принятого плана с impl_report ДО ревьюеров.

Чистые функции (извлечение ID, покрытие, вырезание блоков, режим конфига) — напрямую;
сквозные сценарии — через Pipeline.run на pair-заглушках (паттерн test_duo_pipemodes/
pipework2): git-песочница в tmp_path, скриптованный транспорт, модель и сеть не зовутся.
Вход в impl-фазу — готовым state (phase=impl, impl_version=1) с предзаписанными plan_v1.md
и impl_report_v1.md; доработки исполнителя эмулирует ReportTransport (пишет следующую
версию отчёта из очереди).
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from tests.unit.test_duo_pipemodes import PairTransport, _log_text, _pcfg, _state
from tests.unit.test_duo_pipev3 import _head, _init_repo, _mk_task, duo
from tests.unit.test_duo_pipework2 import _set_state

FILL = "дополни таблицу «эрраты → реализация» (строка на каждый ID эрраты) или реализуй недостающее"
NO_TABLE = "в impl_report нет таблицы «эрраты → реализация»"


# --- помощники ----------------------------------------------------------------------


def _plan_with_errata(body: str) -> str:
    """План с разделом эррат: body — строки тела раздела (ID и шум)."""
    return f"# План\n\n## Суть\n\nшаги\n\n## Эрраты к плану\n{body}"


def _table(rows: str) -> str:
    """Отчёт с таблицей «эрраты → реализация»."""
    return f"# Отчёт\n\n| эррата | реализация |\n|---|---|\n{rows}"


def _events(p: duo.Pipeline) -> list[dict]:
    out = []
    for ln in _log_text(p).splitlines():
        if "errata_cross_check {" in ln:
            out.append(json.loads(ln.split("errata_cross_check ", 1)[1]))
    return out


def _impl_series(tmp_path: Path, plan: str, report: str, *, max_impl: int = 4,
                 review: dict | None = None, task: str = "demo"):
    """Песочница серии, входящей в impl-итерацию с готовыми планом v1 и отчётом v1."""
    repo = _init_repo(tmp_path)
    td = _mk_task(repo, task)
    (td / "plan_v1.md").write_text(plan, encoding="utf-8")
    if report is not None:
        (td / "impl_report_v1.md").write_text(report, encoding="utf-8")
    cfg = _pcfg(tmp_path, repo, limits=_limits(max_impl))
    if review is not None:
        cfg["review"] = review
    p = duo.Pipeline(cfg, task, mode="pair")
    _set_state(td, phase="impl", plan_version=1, impl_version=1, impl_iteration=0,
               impl_base_head=_head(repo))
    return repo, td, p


def _limits(max_impl: int) -> dict:
    return {"max_plan_iterations": 4, "max_impl_iterations": max_impl, "budget_usd": 100.0}


class ReportTransport(PairTransport):
    """Исполнитель пишет impl_report_v{N}.md очередными текстами из reports (доработка)."""

    def __init__(self, *a, reports: tuple[str, ...] = (), **kw):
        super().__init__(*a, **kw)
        self.reports = list(reports)

    def call(self, prompt, *, mode, timeout=0, cwd=None, resume_session=None, tag="", **_kw):
        out = super().call(prompt, mode=mode, timeout=timeout, cwd=cwd,
                           resume_session=resume_session, tag=tag)
        if mode == "full" and cwd and self.reports:
            m = re.search(r"(pipeline/[\w/]+/impl_report_v\d+)\.md", prompt)
            if m:
                f = Path(cwd) / f"{m.group(1)}.md"
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text(self.reports.pop(0), encoding="utf-8")
        return out


# --- чистые функции: извлечение ID --------------------------------------------------


def test_extract_ids_basic_and_section_only():
    """ID только из раздела эррат; проза плана выше раздела не считается."""
    plan = "## Суть\nтут Е9 упомянут вскользь\n\n## Эрраты к плану\n- Е1 — поправить\n- Е2 — ещё\n"
    assert duo.extract_errata_ids(duo.errata_section_full(plan)) == {"Е1": "Е1", "Е2": "Е2"}


def test_letter_equivalence():  # D1: Е/E/Э — один ID, канон кириллическая Е
    section = "## Эрраты\n- E1 латинское\n- Е2 кириллическое\n- Э3 оборотное\n"
    ids = duo.extract_errata_ids(section)
    assert sorted(ids) == ["Е1", "Е2", "Е3"]
    assert ids["Е1"] == "E1"                                # первое написание сохранено
    # E1 в плане покрывается кириллическим Е1 в отчёте (в таблице)
    assert duo.errata_covered_ids(_table("| Е1 | x |\n"), ids, "table") == {"Е1"}


def test_token_boundaries_plan():  # Е1a/Е1.1/Е12 не дают Е1; Е12 — самостоятельный ID
    ids = duo.extract_errata_ids("## Эрраты\n- Е1a подпункт не эррата\n- Е1.1 версия не эррата\n"
                                 "- Е12 отдельная\n")
    assert ids == {"Е12": "Е12"}


def test_trailing_period_recognized():  # D2: «**Е1.**» и «Е1.» — ID; Е1.2 — нет
    ids = duo.extract_errata_ids("## Эрраты\n- **Е1.** поправить\n- текст Е2. Конец\n- Е3.2 нет\n")
    assert sorted(ids) == ["Е1", "Е2"]


def test_yo_in_right_boundary():  # «Е1ёж» не даёт Е1: Ёё в правой границе, симметрично (?<!\w) слева
    assert duo.extract_errata_ids("## Эрраты\n- Е1ёж попугаев\n- Е2 ок\n") == {"Е2": "Е2"}


def test_fences_are_ignored():  # ID внутри ``` в плане не извлекается; в отчёте не покрывает
    section = "## Эрраты\n- Е1 — вне блока\n\n```\nЕ2 — внутри блока\n```\n- Е3 — после\n"
    assert sorted(duo.extract_errata_ids(section)) == ["Е1", "Е3"]
    report = _table("| Е1 в таблице | x |\n") + "\n```\nЕ2\n```\n"
    assert duo.errata_covered_ids(report, ["Е1", "Е2"], "table") == {"Е1"}


def test_fence_closes_with_same_marker():
    """``` не закрывается ~~~: содержимое между ними остаётся вырезанным."""
    kept = duo.strip_errata_blocks("```\nЕ1\n~~~\nЕ2\n```\nЕ3 видно")
    assert "Е3" in kept and "Е1" not in kept and "Е2" not in kept


def test_html_markers_ignored():  # маркеры duo:errata и комментарии (в т.ч. внутристрочные) — не содержимое
    section = ("## Эрраты\n<!-- duo:errata rev001_plan.md sha256:xx -->\n"
               "1. `Е1` — поправить\n"
               "2. Е2 — ещё (ср. <!-- черновая нумерация Е7 -->)\n"
               "<!-- многострочный\nЕ8 спрятан\nкомментарий -->\n"
               "4. Е3 — после\n")
    # внутристрочный комментарий отбрасывает строку ЦЕЛИКОМ (§5(г)): Е2 и фантомный Е7 исчезли
    assert duo.extract_errata_ids(section) == {"Е1": "Е1", "Е3": "Е3"}
    # симметрично в отчёте: ячейка с комментарием не покрывает (строка таблицы отброшена)
    report = _table("| Е2 | сделано |\n| x | <!-- Е1: не сделано --> |\n")
    assert duo.errata_covered_ids(report, ["Е1", "Е2"], "table") == {"Е2"}
    assert duo.errata_covered_ids("текст <!-- Е1 внутри -->", ["Е1"], "mention") == set()


def test_unclosed_fence_drops_to_eof():  # fail-safe: незакрытый блок не протекает
    assert duo.extract_errata_ids("## Эрраты\n- Е1 видно\n```\nЕ2 в открытом блоке\n") == {"Е1": "Е1"}


def test_section_read_beyond_prompt_cap():
    """ID за пределами ERRATA_PROMPT_CAP извлекается (потолок — только у промптового блока)."""
    section = "## Эрраты\n" + "- пункт без идентификатора\n" * 4000 + "- Е9 хвост раздела\n"
    assert len(section) > duo.ERRATA_PROMPT_CAP
    assert duo.extract_errata_ids(section) == {"Е9": "Е9"}


# --- чистые функции: покрытие -------------------------------------------------------


def test_token_boundaries_report():  # D3: Е12 и Е1.2 не покрывают Е1; Е1a (подпункт) покрывает
    tbl = _table("| x | Е1a подпункт |\n")
    assert duo.errata_covered_ids(tbl, ["Е1"], "table") == {"Е1"}
    for text in ("| x | Е12 |\n", "| x | Е1.2 |\n"):
        assert duo.errata_covered_ids(_table(text), ["Е1"], "table") == set()
    assert duo.extract_errata_ids("Е4а") == {}           # суффикс — только в отчёте, не в плане


def test_cell_with_multiple_ids():  # «Е1, Е2» в одной ячейке покрывает оба
    report = _table("| группа | Е1, Е2 |\n")
    assert duo.errata_covered_ids(report, ["Е1", "Е2"], "table") == {"Е1", "Е2"}


def test_single_pipe_line_not_table():  # одиночная строка с | — не таблица
    prose = "# Отчёт\n\nсвел в одну строку:\n\n| Е1 |\n\nпрочее\n"
    assert duo.errata_covered_ids(prose, ["Е1"], "table") == set()
    assert duo.errata_covered_ids(prose, ["Е1"], "mention") == {"Е1"}


def test_prose_does_not_cover_in_table_mode():
    report = "# Отчёт\n\nЕ1 упомянут в прозе, но таблицы нет\n"
    assert duo.errata_covered_ids(report, ["Е1"], "table") == set()
    assert duo.errata_covered_ids(report, ["Е1"], "mention") == {"Е1"}


def test_errata_xcheck_mode_resolution():
    assert duo.errata_xcheck_mode({}) == ("table", False)
    assert duo.errata_xcheck_mode({"review": "junk"}) == ("table", False)      # review не dict
    assert duo.errata_xcheck_mode({"review": {}}) == ("table", False)          # нет ключа
    assert duo.errata_xcheck_mode({"review": {"errata_cross_check": "mention"}}) == ("mention", False)
    assert duo.errata_xcheck_mode({"review": {"errata_cross_check": "off"}}) == ("off", False)
    assert duo.errata_xcheck_mode({"review": {"errata_cross_check": "chaos"}}) == ("table", True)
    assert duo.DEFAULTS["review"]["errata_cross_check"] == "table"            # слой включён по умолчанию


# --- сквозные сценарии ---------------------------------------------------------------


def test_no_errata_section_layer_silent(tmp_path: Path):  # 1: потока как до P14, событий нет
    repo, td, p = _impl_series(tmp_path, "# План\n\nбез раздела эррат\n", _table("| Е1 | x |\n"))
    t = PairTransport()
    p.t = t
    p.run(force_continue=True)
    assert _state(td)["phase"] == "done"
    assert len(t.reviewer_prompts) == 1                     # ревьюер вызван как обычно
    assert _events(p) == []                                 # событий нет
    assert "errata_xcheck" not in _state(td)                # ключ в state не создаётся


def test_missing_report_layer_silent_halt_as_before(tmp_path: Path):  # 3.1: нет отчёта — слоя нет
    repo, td, p = _impl_series(tmp_path, _plan_with_errata("- Е1 — поправить\n"), None)
    t = PairTransport()
    p.t = t
    p.run(force_continue=True)
    st = _state(td)
    assert st["phase"] == "needs_human" and st["halt"]["kind"] == "artifact_missing"
    assert t.calls == [] and _events(p) == []               # ни модели, ни событий слоя


def test_full_coverage_pass(tmp_path: Path):  # 2 + Е1(i): pass — первая ветка, ревьюеры зовутся
    ids = "".join(f"- Е{n} — пункт\n" for n in range(1, 11))
    row = "| " + ", ".join(f"Е{n}" for n in range(1, 11)) + " | всё |"
    repo, td, p = _impl_series(tmp_path, _plan_with_errata(ids), _table(row))
    t = PairTransport()
    p.t = t
    p.run(force_continue=True)
    ev = _events(p)
    assert [e["verdict"] for e in ev] == ["pass"] and ev[0]["checked"] == 10
    assert ev[0]["covered"] == 10 and ev[0]["missing"] == [] and ev[0]["attempt"] == 1
    assert len(t.reviewer_prompts) == 1 and _state(td)["phase"] == "done"


def test_partial_coverage_auto_revise(tmp_path: Path):  # 3: авто-REVISE без ревьюеров
    plan = _plan_with_errata("".join(f"- Е{n} — пункт\n" for n in range(1, 6)))
    report = _table("| Е1 | x |\n| Е2 | y |\n| Е3 | z |\n") + "\nЕ4 и Е5 упомянуты в прозе\n"
    fixed = _table("".join(f"| Е{n} | сделано |\n" for n in range(1, 6)))
    repo, td, p = _impl_series(tmp_path, plan, report)
    t = ReportTransport(reports=(fixed,), verdicts=["ACCEPT"])
    p.t = t
    p.run(force_continue=True)
    rev = (td / "rev001_impl.md").read_text(encoding="utf-8")
    assert "Эрраты, не найденные в отчёте: Е4, Е5." in rev       # точный список
    assert duo.DuoReviewer._parse_verdict(rev) == "REVISE"      # машинная последняя строка
    ev = _events(p)
    assert [e["verdict"] for e in ev] == ["revise", "pass"]
    assert ev[0]["missing"] == ["Е4", "Е5"] and ev[0]["checked"] == 5 and ev[0]["covered"] == 3
    st = _state(td)
    src = [v for v in st["verdicts"] if v.get("source") == "errata_cross_check"]
    assert len(src) == 1 and src[0]["rev"] == "rev001_impl.md" and src[0]["verdict"] == "REVISE"
    assert len(st["review_telemetry"]) == 1 and st["spent_usd"] == 0.0   # ревью не было
    assert st["impl_iteration"] == 2 and st["impl_version"] == 2         # +1 за виток цикла
    assert len(t.reviewer_prompts) == 1 and st["phase"] == "done"        # ревью — только на pass


def test_no_table_message(tmp_path: Path):  # 4: таблиц нет — текст «нет таблицы»
    plan = _plan_with_errata("- Е1 — поправить\n- Е2 — ещё\n")
    report = "# Отчёт\n\nЕ1 и Е2 описаны прозой, таблицы нет\n"
    fixed = _table("| Е1 | x |\n| Е2 | y |\n")
    repo, td, p = _impl_series(tmp_path, plan, report)
    t = ReportTransport(reports=(fixed,), verdicts=["ACCEPT"])
    p.t = t
    p.run(force_continue=True)
    rev = (td / "rev001_impl.md").read_text(encoding="utf-8")
    assert NO_TABLE in rev and FILL not in rev


def test_skip_no_ids_warns(tmp_path: Path):  # 9 + Е2: attempt инкрементируется и в state
    repo, td, p = _impl_series(tmp_path, _plan_with_errata("- поправить формулировку без ID\n"),
                               _table("| а | b |\n"))
    t = PairTransport()
    p.t = t
    p.run(force_continue=True)
    ev = _events(p)
    assert [e["verdict"] for e in ev] == ["skip_no_ids"]
    assert ev[0]["attempt"] == 1 and ev[0]["checked"] == 0      # Е2: событие с номером
    assert "эрраты без ID — контроль на ревьюерах" in _log_text(p)
    st = _state(td)
    assert st["errata_xcheck"] == {"no_progress": 0, "last_missing": [], "attempt": 1}  # Е2
    assert len(t.reviewer_prompts) == 1 and st["phase"] == "done"


def test_fuse_two_revokes_then_limit(tmp_path: Path):  # 10а: 2 авто-REVISE, третья — ревьюеры
    plan = _plan_with_errata("".join(f"- Е{n} — пункт\n" for n in range(1, 4)))
    repo, td, p = _impl_series(tmp_path, plan, "# Отчёт\n\nпусто\n", max_impl=9)
    t = ReportTransport(reports=("# отчёт v2 — снова пусто\n", "# отчёт v3 — опять пусто\n"))
    p.t = t
    p.run(force_continue=True)
    ev = _events(p)
    assert [e["verdict"] for e in ev] == ["revise", "revise", "limit"]
    assert [e["attempt"] for e in ev] == [1, 2, 3]
    assert "проверок подряд без прогресса" in _log_text(p)      # WARNING лимита
    st = _state(td)
    assert len([v for v in st["verdicts"] if v.get("source") == "errata_cross_check"]) == 2
    assert len(t.reviewer_prompts) == 1                          # ревьюеры — только после limit
    assert st["errata_xcheck"]["no_progress"] == 3 and st["phase"] == "done"


def test_progress_chain_no_limit(tmp_path: Path):  # 10б: 5→3→1→0 — лимит не срабатывает
    plan = _plan_with_errata("".join(f"- Е{n} — пункт\n" for n in range(1, 6)))
    r2 = _table("| Е1 | x |\n| Е2 | y |\n")                       # 3 непокрытых
    r3 = _table("".join(f"| Е{n} | x |\n" for n in range(1, 5)))  # 1 непокрытый
    r4 = _table("".join(f"| Е{n} | x |\n" for n in range(1, 6)))  # 0
    repo, td, p = _impl_series(tmp_path, plan, "# Отчёт\n\nпусто\n", max_impl=9)
    t = ReportTransport(reports=(r2, r3, r4), verdicts=["ACCEPT"])
    p.t = t
    p.run(force_continue=True)
    ev = _events(p)
    assert [e["verdict"] for e in ev] == ["revise", "revise", "revise", "pass"]
    assert [e["missing"] for e in ev[:3]] == [["Е1", "Е2", "Е3", "Е4", "Е5"],
                                              ["Е3", "Е4", "Е5"], ["Е5"]]
    assert not [e for e in ev if e["verdict"] == "limit"]     # лимит не срабатывает
    assert _state(td)["errata_xcheck"]["no_progress"] == 0 and "без прогресса" not in _log_text(p)


def test_pass_resets_no_progress(tmp_path: Path):  # 10в + Е1: pass сбрасывает счётчик
    plan = _plan_with_errata("- Е1 — поправить\n- Е2 — ещё\n")
    full = _table("| Е1 | x |\n| Е2 | y |\n")
    repo, td, p = _impl_series(tmp_path, plan, "# Отчёт\n\nпусто\n", max_impl=9)
    t = ReportTransport(reports=(full, "# отчёт v3 — снова пусто\n", full),
                        verdicts=["REVISE", "ACCEPT"])
    p.t = t
    p.run(force_continue=True)
    ev = _events(p)
    # miss → revise; full → pass; обычное ревью дало REVISE; miss → снова revise (НЕ limit);
    # full → pass; ревью ACCEPT
    assert [e["verdict"] for e in ev] == ["revise", "pass", "revise", "pass"]
    assert len([v for v in _state(td)["verdicts"] if v.get("source") == "errata_cross_check"]) == 2
    assert len(t.reviewer_prompts) == 2 and _state(td)["phase"] == "done"


def test_mention_mode_covers_prose(tmp_path: Path):  # 11а: проза покрывает
    repo, td, p = _impl_series(tmp_path, _plan_with_errata("- Е1 — поправить\n- Е2 — ещё\n"),
                               "# Отчёт\n\nЕ1 сделано в функции a, Е2 — в функции b\n",
                               review={"errata_cross_check": "mention"})
    t = PairTransport()
    p.t = t
    p.run(force_continue=True)
    assert [e["verdict"] for e in _events(p)] == ["pass"]
    assert len(t.reviewer_prompts) == 1 and _state(td)["phase"] == "done"


def test_off_mode_silent(tmp_path: Path):  # 11б: слой выключен — событий нет
    repo, td, p = _impl_series(tmp_path, _plan_with_errata("- Е1 — поправить\n"),
                               "# Отчёт\n\nни таблицы, ни упоминания\n",
                               review={"errata_cross_check": "off"})
    t = PairTransport()
    p.t = t
    p.run(force_continue=True)
    assert _events(p) == [] and "errata_xcheck" not in _state(td)
    assert len(t.reviewer_prompts) == 1 and _state(td)["phase"] == "done"


def test_legacy_state_defaults_to_table(tmp_path: Path):  # 15а: старый state и конфиг без ключа
    repo, td, p = _impl_series(tmp_path, _plan_with_errata("- Е1 — поправить\n"),
                               "# Отчёт\n\nЕ1 только в прозе\n")
    assert "review" not in p.cfg and "errata_xcheck" not in _state(td)   # старые state/конфиг
    t = ReportTransport(reports=(_table("| Е1 | x |\n"),), verdicts=["ACCEPT"])
    p.t = t
    p.run(force_continue=True)
    assert [e["verdict"] for e in _events(p)] == ["revise", "pass"]      # семантика table
    assert _state(td)["errata_xcheck"]["attempt"] == 2


def test_unknown_mode_warns_and_defaults(tmp_path: Path):  # 15б: table + один WARNING
    repo, td, p = _impl_series(tmp_path, _plan_with_errata("- Е1 — поправить\n"),
                               "# Отчёт\n\nпусто\n", review={"errata_cross_check": "chaos"})
    t = ReportTransport(reports=(_table("| Е1 | x |\n"),), verdicts=["ACCEPT"])
    p.t = t
    p.run(force_continue=True)
    assert _log_text(p).count("не распознан") == 1                 # ровно один WARNING на запуск
    assert "работаю как" in _log_text(p)
    assert [e["verdict"] for e in _events(p)] == ["revise", "pass"]  # поведение table


def test_boundary_limit_after_auto_revise(tmp_path: Path):  # граница итерации после авто-REVISE
    """Лимит на границе (pipework3) с нашими вердиктами без телеметрии: convergence_summary
    не падает, остановка оставляет маркер rework на наш rev-файл."""
    plan = _plan_with_errata("- Е1 — поправить\n- Е2 — ещё\n")
    repo, td, p = _impl_series(tmp_path, plan, "# Отчёт\n\nпусто\n", max_impl=2)
    t = ReportTransport(reports=("# отчёт v2 — снова пусто\n",))
    p.t = t
    p.run(force_continue=True)
    st = _state(td)
    assert st["phase"] == "needs_human" and st["halt"]["kind"] == "limit"
    assert st["rework"]["rev"] == "rev002_impl.md"
    assert sorted(f.name for f in td.glob("rev00*_impl.md")) == ["rev001_impl.md", "rev002_impl.md"]
    assert "Сходимость" in _log_text(p)                          # сводка построена и не упала
