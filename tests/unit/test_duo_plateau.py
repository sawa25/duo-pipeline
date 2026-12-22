"""Н66–Н69 (полевой прогон: «каскад» ревью-цикла, закрытие серии владельцем, untracked-конфликты merge).

Что фиксируют тесты:
  * Н66 P1 — `limits.convergence_plateau` (K ≥ 2 либо null): чистые функции `plateau_k/plateau_rounds/plateau_streak`
    (трассы из задания, сбросы 0/None/выход вниз, окно после `iter_base`, пропуск `errata_cross_check`), стоп
    `halt(kind="convergence")` на заглушках для plan и impl (до доработки: исполнитель не вызывается, трат нет),
    порядок «лимит → бюджет → плато», возобновление старой серии, null — прежнее поведение без чтения истории;
  * Н66 P2 — политика impl (strict): антитредмилл нового блокера и «класс закрыт, кроме: …» (+ ревизия шаблона);
  * Н67 P3 — `merge --owner-closed NOTE`; Н68 P4 — untracked-конфликты в `merge --dry-run` и в реальном merge.
Паттерн test_duo_pipework3.py: git-песочницы в tmp_path, скриптованный транспорт, без LLM и сети.
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path

import pytest

from tests.unit.test_duo_pipemodes import (
    _done_series,
    _human_commit,
    _merge_ns,
    _pcfg,
    _state,
)
from tests.unit.test_duo_pipemodes import _log_text as _series_log
from tests.unit.test_duo_pipev3 import (
    CHAIR_REPORT,
    ScriptedTransport,
    _git,
    _git_out,
    _init_repo,
    duo,
)
from tests.unit.test_duo_pipework2 import CHAIR_ACCEPT, _set_state
from tests.unit.test_duo_pipework3 import (
    _cfg3,
    _impl_task,
    _plan_task,
    _repo_cfg,
    _wait_ns,
)
from tests.unit.test_duo_pipework3 import _state as _td_state

TRACE = [3, 2, 1, 1, 2, 1, 1, 2, 2]          # DoD: workload по кругам


# ---------------------------------------------------------------------------
# отчёты ревью с заданным числом «обязательных»
# ---------------------------------------------------------------------------


def _findings(n: int, latent: int = 0, fmt: str = "numbered") -> str:
    """Раздел «Замечания» с n пунктами «обязательных» (первый — блокер, остальные — существенное);
    первые `latent` помечены «латентно». fmt: «numbered» — нумерованный список (пометка в строке пункта);
    «bold» — Н70: пункты-абзацы с жирными заголовками `**НN. КЛАСС — …**` (пометка — в ТЕЛЕ пункта)."""
    rows = []
    for i in range(1, n + 1):
        kind = "блокер" if i == 1 else "существенное"
        if fmt == "bold":
            note = "Это латентно: на текущей конфигурации недостижимо, потерь данных нет.\n" if i <= latent else ""
            rows.append(f"**Н{i}. {kind.upper()} — тестовое замечание (файл:{i}).**\n"
                        f"Шаги, координаты, сценарий воспроизведения.\n{note}\n")
            continue
        if fmt == "bold_unnumbered":           # «следующий дрейф» формата: жирный заголовок без номера — не распознаётся
            rows.append(f"**{kind.upper()} — тестовое замечание (файл:{i}).**\nТело.\n\n")
            continue
        tail = " (латентно, потерь данных нет)" if i <= latent else ""
        rows.append(f"{i}. Н{i} тестовое (файл:{i}) — {kind} — поправить{tail}.\n")
    return "".join(rows) or "нет.\n"


def _rev_text(n: int, latent: int = 0, fmt: str = "numbered") -> str:
    return CHAIR_REPORT.replace("1. Н1 тестовое (файл:1) — существенное — поправить.\n", _findings(n, latent, fmt))


class PlateauTransport(ScriptedTransport):
    """Председатель выдаёт REVISE с заданным числом обязательных замечаний по очереди `works` (0 — ACCEPT,
    -1 — REVISE при 0 разобранных обязательных);
    после исчерпания очереди — как ScriptedTransport (REVISE с одним замечанием). `modes` — режимы вызовов:
    исполнитель идёт в mode="full"."""

    def __init__(self, works: list[int], fmt: str = "numbered", **kw):
        super().__init__(**kw)
        self.works = list(works)
        self.fmt = fmt                      # формат пунктов в отчётах председателя (Н70: «numbered» | «bold»)
        self.modes: list[str] = []
        self.exec_cost = 0.0                # цена каждого вызова исполнителя (mode="full")
        self.review_cost = 0.0              # цена каждого вызова ревью (участники/председатель)

    def call(self, prompt, *, mode, **kw):
        self.modes.append(mode)
        if "Председатель консилиума" in prompt and not self.responses and self.works:
            n = self.works.pop(0)          # 0 — ACCEPT; -1 — REVISE без обязательных замечаний; n > 0 — REVISE с n
            self.responses = [CHAIR_ACCEPT if n == 0 else _rev_text(max(n, 0), fmt=self.fmt)]
        resp, sess, cost = super().call(prompt, mode=mode, **kw)
        out = (resp, sess, self.exec_cost if mode == "full" else self.review_cost or cost)
        cwd = kw.get("cwd")
        if mode == "full" and cwd:
            # исполнитель «пишет» ВСЕ упомянутые в промпте артефакты (план/отчёт новой версии), как AcceptingTransport
            for rel in re.findall(r"(pipeline/[\w/]+/(?:plan_v\d+|impl_report_v\d+)\.md)", prompt):
                f = Path(cwd) / rel
                if not f.exists():
                    f.write_text(f"# stub {rel}\n", encoding="utf-8")
        return out

    @property
    def executor_calls(self) -> int:
        return self.modes.count("full")


def _cfg_plateau(tmp_path: Path, repo: Path, k, **limits) -> dict:
    cfg = _cfg3(tmp_path, repo, **{"max_plan_iterations": 20, "max_impl_iterations": 20, **limits})
    if k != "absent":
        cfg["limits"]["convergence_plateau"] = k
    return cfg


def _run_plan(tmp_path: Path, works: list[int], k, force: bool = True, fmt: str = "numbered", **limits):
    tmp_path.mkdir(parents=True, exist_ok=True)
    repo = _init_repo(tmp_path)
    td = _plan_task(repo)
    p = duo.Pipeline(_cfg_plateau(tmp_path, repo, k, **limits), "demo")
    t = PlateauTransport(works, fmt=fmt)
    p.t = t
    p.run(force_continue=force)
    return td, _td_state(td), t


def _revs(td: Path, phase: str) -> list[str]:
    return sorted(x.name for x in td.glob(f"rev*_{phase}.md"))


# ---------------------------------------------------------------------------
# чистые функции
# ---------------------------------------------------------------------------


def _first_stop(works: list[int | None], k: int) -> int | None:
    """Номер круга (1-based), на котором детектор впервые срабатывает по префиксам трассы."""
    for n in range(1, len(works) + 1):
        if duo.plateau_streak(works[:n])[0] >= k:
            return n
    return None


@pytest.mark.parametrize("works, k, stop", [
    (TRACE, 4, 6),                            # DoD: серия 1,1,2,1 — 4-й круг подряд в полосе {1,2}
    (TRACE, 3, 5),                            # K=3 — на круг раньше
    ([16, 13, 12, 8], 4, None),               # строгое убывание — серий нет
    ([16, 13, 12, 8, 6, 5, 3], 2, None),
    ([2, 2, 2, 1, 1, 1, 1], 4, 7),            # выход вниз: серия 1,1,1,1 начинается заново
    ([1, 2, 3, 2, 3, 2], 4, 5),               # сдвиг вверх: серия с нового дна 2,3,2,3
    ([4, 3, 3, 3], 4, None),                  # «убывание с задержкой» — не плато
    ([1, 1, 0, 1, 1], 3, None),               # 0 (путь к ACCEPT) сбрасывает
    ([1, 1, None, 1, 1], 3, None),            # None (формат не разобран) сбрасывает
    ([1, 1, 0, 2, 2, 3, 2], 4, 7),            # после сброса копится заново: 2,2,3,2
    ([2, 3], 2, 2),
    ([3, 2], 2, None),                        # спуск не плато
])
def test_plateau_trace_first_stop(works, k, stop):
    assert _first_stop(works, k) == stop


def test_plateau_streak_reports_band_and_length():
    assert duo.plateau_streak([3, 2, 1, 1, 2, 1]) == (4, 1, 2)
    assert duo.plateau_streak([]) == (0, 0, 0) and duo.plateau_streak([0]) == (0, 0, 0)
    assert duo.plateau_streak([5]) == (1, 5, 5)


@pytest.mark.parametrize("value, ok", [
    (None, True), (2, True), (4, True), (1, False), (0, False), (-3, False),
    (True, False), ("4", False), (3.0, False), ([], False),
])
def test_plateau_k_validation(value, ok):
    k, problem = duo.plateau_k({"limits": {"convergence_plateau": value}})
    if value is None:
        assert (k, problem) == (None, None)
    elif ok:
        assert k == value and problem is None
    else:
        assert k is None and "convergence_plateau" in problem


def test_plateau_default_is_off_and_missing_key_is_off():
    assert duo.DEFAULTS["limits"]["convergence_plateau"] is None
    assert duo.plateau_k({}) == (None, None) and duo.plateau_k({"limits": {}}) == (None, None)
    assert duo.plateau_k({"limits": "мусор"}) == (None, None)


def test_bad_plateau_value_is_refused_at_run_like_other_config_errors(tmp_path: Path):
    cfg = {"limits": {"convergence_plateau": 1}}
    probs = duo.guard_config_problems(cfg)
    assert any("convergence_plateau" in x for x in probs)
    assert not [x for x in duo.guard_config_problems({"limits": {"convergence_plateau": 4}})
                if "convergence_plateau" in x]
    repo = _init_repo(tmp_path)
    _plan_task(repo)
    p = duo.Pipeline(_cfg_plateau(tmp_path, repo, True), "demo")
    p.t = PlateauTransport([1])
    with pytest.raises(SystemExit, match="convergence_plateau"):
        p.run(force_continue=True)
    assert p.t.modes == []                                       # ни одного вызова модели


def _mk_hist(td: Path, phase: str, works: list[int | None], fmt: str = "numbered", **extra) -> dict:
    """rev-файлы и verdicts фазы с заданным workload (None — отчёт без раздела «Замечания»; 0 — ACCEPT)."""
    verdicts = []
    for i, w in enumerate(works, 1):
        name = f"rev{i:03d}_{phase}.md"
        if w is None:
            (td / name).write_text("# ревью без раздела\n\nVERDICT: REVISE\n", encoding="utf-8")
            verdicts.append({"rev": name, "phase": phase, "verdict": "REVISE"})
        elif w == 0:
            (td / name).write_text(_rev_text(0).replace("REVISE", "ACCEPT"), encoding="utf-8")
            verdicts.append({"rev": name, "phase": phase, "verdict": "ACCEPT"})
        else:
            (td / name).write_text(_rev_text(w, fmt=fmt), encoding="utf-8")
            verdicts.append({"rev": name, "phase": phase, "verdict": "REVISE"})
    return {"verdicts": verdicts, **extra}


def test_plateau_rounds_reads_workload_from_rev_files(tmp_path: Path):
    td = tmp_path / "t"
    td.mkdir()
    st = _mk_hist(td, "plan", [3, 2, None, 0, 1])
    rounds = duo.plateau_rounds(td, st, "plan")
    assert [w for _, w in rounds] == [3, 2, None, 0, 1]
    assert [n for n, _ in rounds][0] == "rev001_plan.md"
    assert duo.plateau_rounds(td, st, "impl") == []                      # чужая фаза


def test_plateau_rounds_subtracts_latent_and_clamps_at_zero(tmp_path: Path):
    td = tmp_path / "t"
    td.mkdir()
    (td / "rev001_impl.md").write_text(_rev_text(3, latent=2), encoding="utf-8")
    (td / "rev002_impl.md").write_text(_rev_text(2, latent=2), encoding="utf-8")
    st = {"verdicts": [{"rev": "rev001_impl.md", "phase": "impl", "verdict": "REVISE"},
                       {"rev": "rev002_impl.md", "phase": "impl", "verdict": "REVISE"}]}
    assert [w for _, w in duo.plateau_rounds(td, st, "impl")] == [1, 0]   # 3−2 и 2−2 (REVISE при 0 — сброс)


def test_plateau_rounds_skips_errata_cross_check_and_manual_entries(tmp_path: Path):
    td = tmp_path / "t"
    td.mkdir()
    st = _mk_hist(td, "plan", [2, 2, 2])
    st["verdicts"].insert(2, {"rev": "rev002_plan.md", "phase": "plan", "verdict": "REVISE",
                              "source": "errata_cross_check"})
    st["verdicts"].append({"rev": "manual", "phase": "manual", "verdict": "REVISE", "note": "x"})
    assert [w for _, w in duo.plateau_rounds(td, st, "plan")] == [2, 2, 2]


def test_plateau_rounds_window_starts_after_iter_base_and_old_state_has_none(tmp_path: Path):
    td = tmp_path / "t"
    td.mkdir()
    st = _mk_hist(td, "plan", [1, 1, 1, 1, 1])
    assert len(duo.plateau_rounds(td, st, "plan")) == 5                  # старый state без iter_base — всё окно
    st["iter_base"] = {"plan": 3, "impl": 0, "verdicts": 3}              # ручное вмешательство после 3-го ревью
    assert [n for n, _ in duo.plateau_rounds(td, st, "plan")] == ["rev004_plan.md", "rev005_plan.md"]
    st["iter_base"] = {"plan": 3, "verdicts": "мусор"}
    assert len(duo.plateau_rounds(td, st, "plan")) == 5                  # битая база не роняет разбор


def test_plateau_rounds_unreadable_rev_file_is_unknown_not_crash(tmp_path: Path):
    td = tmp_path / "t"
    td.mkdir()
    st = {"verdicts": [{"rev": "rev001_plan.md", "phase": "plan", "verdict": "REVISE"}]}   # файла нет
    assert duo.plateau_rounds(td, st, "plan") == [("rev001_plan.md", None)]


# ---------------------------------------------------------------------------
# e2e на заглушках: стоп до доработки
# ---------------------------------------------------------------------------


def test_plan_plateau_stops_after_fourth_round_in_band_before_revision(tmp_path: Path):
    td, st, t = _run_plan(tmp_path, TRACE, 4)
    assert st["phase"] == "needs_human"
    assert st["halt"]["kind"] == "convergence" and st["halt"]["phase"] == "plan"
    assert st["halt"]["resumable"] is False
    assert _revs(td, "plan") == [f"rev{i:03d}_plan.md" for i in range(1, 7)]      # стоп после 6-го ревью
    assert st["plan_version"] == 6 and not (td / "plan_v7.md").exists()           # 7-я версия не создавалась
    assert t.executor_calls == 5                                                  # доработки по rev001..rev005
    assert "rework" not in st                                                     # маркера доработки нет
    why = st["stop_reason"]
    assert "плато сходимости plan (K=4)" in why and "rev003…rev006: 1–2 обязательных" in why
    assert "rework --task demo --phase plan" in why                               # варианты по Н66
    assert "set-verdict --task demo --verdict ACCEPT" in why and "остановка серии" in why
    assert "merge --task demo --owner-closed" in why
    assert "Сходимость" in why and "rev006 REVISE 1" in why                       # сводка Н48 в конце
    assert "НЕ начата" in why and "ничего не потрачено" in why


def test_plan_plateau_k3_stops_one_round_earlier(tmp_path: Path):
    td, st, t = _run_plan(tmp_path, TRACE, 3)
    assert st["halt"]["kind"] == "convergence"
    assert len(_revs(td, "plan")) == 5 and t.executor_calls == 4
    assert "rev003…rev005: 1–2 обязательных" in st["stop_reason"]


def test_strict_descent_has_no_plateau_stop(tmp_path: Path):
    td, st, _ = _run_plan(tmp_path, [16, 13, 12, 8], 4, max_plan_iterations=4)
    assert st["halt"]["kind"] == "limit"                          # остановил обычный лимит, не плато
    assert "Плато" not in st["stop_reason"] and "плато" not in st["stop_reason"]
    assert len(_revs(td, "plan")) == 4


def test_plateau_off_by_default_behaves_as_before_byte_for_byte(tmp_path: Path):
    """null и отсутствие ключа: на той же трассе серия идёт до лимита, текст остановки без упоминаний плато."""
    for i, k in enumerate((None, "absent")):
        td, st, t = _run_plan(tmp_path / f"c{i}", TRACE, k, max_plan_iterations=7)
        assert st["halt"]["kind"] == "limit" and len(_revs(td, "plan")) == 7
        assert "плато" not in st["stop_reason"].lower() and "convergence" not in st["stop_reason"]
        log = td / "orchestrator.log"
        assert not log.exists() or "плато" not in log.read_text(encoding="utf-8")


def test_workload_zero_does_not_count_as_plateau(tmp_path: Path):
    """REVISE при 0 разобранных обязательных — не плато (это путь к ACCEPT / формат не распознан)."""
    td, st, _ = _run_plan(tmp_path, [1, 1, -1, -1, -1, -1], 3, max_plan_iterations=6)
    assert st["halt"]["kind"] == "limit"
    log = (td / "orchestrator.log").read_text(encoding="utf-8")
    assert "плато" in log and "0 разобранных обязательных" in log   # причина «молчания» видна в логе


def test_accept_is_never_blocked_by_plateau(tmp_path: Path):
    td, st, _ = _run_plan(tmp_path, [2, 2, 2, 0], 4, force=False)
    assert st["phase"] == "impl_pending" and "halt" not in st       # ACCEPT: плато-ветка не активна
    assert st["verdicts"][-1]["verdict"] == "ACCEPT"


def test_plateau_counter_is_separate_per_phase(tmp_path: Path):
    """Свой счётчик у фазы: три круга плана в полосе + ACCEPT, затем первый круг impl — окно impl пусто
    (при общем счётчике 3+1 = K=4 дало бы ложный стоп)."""
    repo = _init_repo(tmp_path)
    td = _plan_task(repo)
    p = duo.Pipeline(_cfg_plateau(tmp_path, repo, 4, max_impl_iterations=1), "demo")
    p.t = PlateauTransport([1, 1, 1, 0, 1])
    p.run(force_continue=True)
    st = _td_state(td)
    assert st["halt"]["kind"] == "limit" and st["halt"]["phase"] == "impl"      # импл остановил обычный лимит
    assert "плато" not in st["stop_reason"].lower()
    assert [v["phase"] for v in st["verdicts"]].count("plan") == 4


def test_impl_plateau_stops_before_revision(tmp_path: Path):
    repo = _init_repo(tmp_path)
    td = _impl_task(repo)
    p = duo.Pipeline(_cfg_plateau(tmp_path, repo, 2), "demo")
    t = PlateauTransport([2, 1, 1, 2])
    p.t = t
    p.run(force_continue=True)
    st = _td_state(td)
    assert st["phase"] == "needs_human" and st["halt"]["kind"] == "convergence" and st["halt"]["phase"] == "impl"
    assert _revs(td, "impl") == ["rev001_impl.md", "rev002_impl.md", "rev003_impl.md"]   # 2,1,1 → K=2 на 3-м
    assert not (td / "impl_report_v4.md").exists() and "rework" not in st
    assert "плато сходимости impl (K=2)" in st["stop_reason"] and "rework --task demo --phase impl" in st["stop_reason"]


def test_plateau_stop_spends_nothing_after_the_review(tmp_path: Path):
    repo = _init_repo(tmp_path)
    td = _plan_task(repo)
    p = duo.Pipeline(_cfg_plateau(tmp_path, repo, 2), "demo")
    # 1-й круг: ревью (0.5) → доработка (0.25) → 2-й круг: ревью (0.5) → стоп; ничего сверх этого
    # (стоимость ревью складывается из вызовов участников/председателя — считаем дельту до/после стопа)
    t = PlateauTransport([2, 2])
    p.t = t
    p.run(force_continue=True)
    st = _td_state(td)
    assert st["halt"]["kind"] == "convergence"
    spent_at_stop = st["spent_usd"]
    p2 = duo.Pipeline(_cfg_plateau(tmp_path, repo, 2), "demo")
    t2 = PlateauTransport([2])
    p2.t = t2
    p2.run(resume=True)                                               # возобновить сама не может (resumable=False)
    assert t2.modes == [] and _td_state(td)["spent_usd"] == spent_at_stop


def test_stop_reason_head_carries_plateau_and_all_three_variants_within_200_chars(tmp_path: Path):
    """Уведомление видит первые 200 символов stop_reason, `wait` — 300: плато, «НЕ начата» и все три варианта
    должны помещаться уже в 200 (проверяем оба окна буквально)."""
    _td, st, _ = _run_plan(tmp_path, TRACE, 4)
    for width in (200, 300):
        head = st["stop_reason"][:width]
        assert "плато сходимости plan (K=4)" in head and "каскад" in head, width
        assert "Доработка по rev006_plan.md НЕ начата" in head, width
        assert "`rework`" in head and "`set-verdict ACCEPT`" in head and "остановка серии" in head, width
    assert st["stop_reason"][:200].startswith("плато сходимости plan (K=4): 4 ревью подряд")


def test_mechanical_errata_revise_does_not_trigger_or_duplicate_plateau_check(tmp_path: Path):
    repo = _init_repo(tmp_path)
    td = _plan_task(repo)
    hist = _mk_hist(td, "plan", [1, 1, -1, 1, 1, 1])                  # реальные круги; 3-й — REVISE без разбираемых
    (td / "rev007_plan.md").write_text("# механическая сверка\n", encoding="utf-8")
    hist["verdicts"].append({"rev": "rev007_plan.md", "phase": "plan", "verdict": "REVISE",
                             "source": "errata_cross_check"})
    _set_state(td, **hist)
    p = duo.Pipeline(_cfg_plateau(tmp_path, repo, 3), "demo")
    st = p.load_state()
    assert p._plateau_stop(st, "plan", td / "rev007_plan.md") is False       # механический круг — пропуск
    assert "halt" not in st and not (td / "orchestrator.log").exists()       # и диагностики/записей нет
    assert p._plateau_stop(st, "plan", td / "rev006_plan.md") is True        # реальный круг по тем же данным — стоп


# ---------------------------------------------------------------------------
# порядок остановок и возобновление
# ---------------------------------------------------------------------------


def test_limit_wins_over_plateau_and_adds_a_note(tmp_path: Path):
    td, st, _ = _run_plan(tmp_path, [1, 1, 1], 3, max_plan_iterations=3)
    assert st["halt"]["kind"] == "limit" and st["halt"]["resumable"] is True      # семантика лимита не меняется
    assert "Плато сходимости тоже достигнуто" in st["stop_reason"] and "K=3" in st["stop_reason"]
    assert st["rework"]["rev"] == "rev003_plan.md"                                # маркер доработки на месте


def test_budget_wins_over_plateau_and_adds_a_note(tmp_path: Path):
    repo = _init_repo(tmp_path)
    td = _plan_task(repo)
    p = duo.Pipeline(_cfg_plateau(tmp_path, repo, 2, budget_usd=1.0), "demo")
    t = PlateauTransport([1, 1])
    t.review_cost = 0.1                      # круг дуо-ревью ≈ 7 вызовов ≈ $0.7: бюджет кончается внутри 2-го круга
    p.t = t
    p.run(force_continue=True)
    st = _td_state(td)
    assert st["halt"]["kind"] == "budget" and st["halt"]["resumable"] is True
    assert "Плато сходимости тоже достигнуто" in st["stop_reason"] and "K=2" in st["stop_reason"]
    assert st["rework"]["phase"] == "plan"                           # маркер доработки на месте: семантика budget прежняя


def test_resume_after_limit_stops_by_plateau_before_revision_without_spending(tmp_path: Path):
    """Старая серия: лимит исчерпан внутри плато; `--resume --add-iterations` не тратит итерацию вслепую."""
    repo = _init_repo(tmp_path)
    td = _plan_task(repo)
    cfg = _cfg_plateau(tmp_path, repo, "absent", max_plan_iterations=3)          # детектор ещё выключен
    p = duo.Pipeline(cfg, "demo")
    p.t = PlateauTransport([1, 2, 1])
    p.run(force_continue=True)
    st = _td_state(td)
    assert st["halt"]["kind"] == "limit" and "rework" in st
    spent = st["spent_usd"]
    cfg2 = _cfg_plateau(tmp_path, repo, 3, max_plan_iterations=3)                 # владелец включил детектор
    p2 = duo.Pipeline(cfg2, "demo")
    t2 = PlateauTransport([1])
    p2.t = t2
    p2.run(resume=True, add_iterations=2)
    st = _td_state(td)
    assert t2.modes == []                                                         # ни доработки, ни ревью
    assert st["halt"]["kind"] == "convergence" and "rework" not in st and st["spent_usd"] == spent
    assert st["plan_version"] == 3 and not (td / "plan_v4.md").exists()
    assert "rev003_plan.md" in st["stop_reason"]


def test_resume_of_old_state_without_new_fields_and_more_than_k_revisions_stops_honestly(tmp_path: Path):
    repo = _init_repo(tmp_path)
    td = _plan_task(repo)
    hist = _mk_hist(td, "plan", [2, 1, 2, 1, 1, 2])                               # >K REVISE в полосе, state без полей Н66
    _set_state(td, phase="needs_human", plan_version=6, plan_iteration=6, **hist,
               halt={"kind": "limit", "phase": "plan", "resumable": True, "at": "x"},
               stop_reason="исчерпан лимит итераций плана (6)",
               rework={"phase": "plan", "rev": "rev006_plan.md", "source": "auto-resume", "note": "n", "at": "x"})
    (td / "plan_v6.md").write_text("# план v6\n", encoding="utf-8")
    p = duo.Pipeline(_cfg_plateau(tmp_path, repo, 4, max_plan_iterations=6), "demo")
    t = PlateauTransport([1])
    p.t = t
    p.run(resume=True, add_iterations=1)
    st = _td_state(td)
    assert t.modes == [] and st["halt"]["kind"] == "convergence"
    assert "5 ревью подряд (rev002…rev006: 1–2 обязательных)" in st["stop_reason"]   # 1,2,1,1,2 — наидлиннейший хвост


def test_set_verdict_revise_after_plateau_starts_a_fresh_window(tmp_path: Path):
    td, st, _ = _run_plan(tmp_path, TRACE, 4)
    assert st["halt"]["kind"] == "convergence"
    cfg = _cfg_plateau(tmp_path, Path(st.get("repo", td.parents[1])), 4)
    duo.cmd_set_verdict(cfg, argparse.Namespace(task="demo", verdict="REVISE", note="продолжаем вопреки плато",
                                                phase=None))
    st = _td_state(td)
    assert st["phase"] == "plan" and "halt" not in st and st["rework"]["rev"] == "rev006_plan.md"
    assert st["iter_base"]["verdicts"] == len(st["verdicts"])
    p = duo.Pipeline(cfg, "demo")
    assert duo.plateau_rounds(td, st, "plan") == []                              # окно плато пусто — счёт заново
    assert p._plateau_resume_stop(st, "plan") is False                           # возобновление не стопорится сразу


def test_rework_after_plateau_starts_a_fresh_window_and_resume_does_not_stop_again(tmp_path: Path):
    """Штатный выход из плато — `rework` с внешним ревью: окно плато и счётчик итераций начинаются заново."""
    td, st, _ = _run_plan(tmp_path, TRACE, 4)
    assert st["halt"]["kind"] == "convergence"
    cfg = _cfg_plateau(tmp_path, Path(td.parents[1]), 4)
    review = tmp_path / "external_review.md"
    review.write_text("# внешнее ревью\n\nПеределать подход целиком.\n\nVERDICT: REVISE\n", encoding="utf-8")
    duo.cmd_rework(cfg, argparse.Namespace(task="demo", phase="plan", review=str(review), force=False,
                                           keep_session=False, run=False, config=str(tmp_path / "cfg.json")))
    st = _td_state(td)
    assert st["phase"] == "plan" and "halt" not in st
    assert st["rework"]["source"] == "rework" and st["rework"]["rev"] == "rev007_plan.md"
    assert st["iter_base"]["verdicts"] == len(st["verdicts"])
    p = duo.Pipeline(cfg, "demo")
    assert duo.plateau_rounds(td, st, "plan") == []                              # прежние круги — в прошлом окне
    assert p._plateau_resume_stop(st, "plan") is False                           # `run` не остановится повторно


def test_set_verdict_accept_after_plateau_exits_normally(tmp_path: Path):
    td, st, _ = _run_plan(tmp_path, TRACE, 4)
    cfg = _cfg_plateau(tmp_path, Path(td.parents[1]), 4)
    duo.cmd_set_verdict(cfg, argparse.Namespace(task="demo", verdict="ACCEPT", note="принято с backlog", phase=None))
    st = _td_state(td)
    assert st["phase"] == "impl_pending" and st["verdicts"][-1]["verdict"] == "ACCEPT"


def test_status_and_wait_show_the_new_kind(tmp_path: Path, capsys):
    td, st, _ = _run_plan(tmp_path, TRACE, 4)
    repo = Path(td.parents[1])
    cfg = _cfg_plateau(tmp_path, repo, 4)
    duo.cmd_status(cfg, argparse.Namespace(task="demo", all=False, json=False))
    out = capsys.readouterr().out
    assert "kind=convergence phase=plan resumable=False" in out and "плато сходимости plan" in out
    wcfg, arts = _repo_cfg(tmp_path / "w")
    (arts / "h").mkdir()
    duo.save_json(arts / "h" / "state.json",
                  {"task": "h", "phase": "needs_human", "state_updated_at": 1.0,
                   "halt": st["halt"], "stop_reason": st["stop_reason"]})
    rc = duo.cmd_wait(wcfg, _wait_ns("h"))
    wout = capsys.readouterr().out
    assert rc == duo.WAIT_EXIT["halted"] and "halt=convergence" in wout and "плато сходимости plan" in wout
    # надзор сам такую остановку не возобновляет: решение за человеком
    assert "convergence" not in duo.sup_cfg(cfg)["auto_resume_kinds"]


def test_halt_notification_carries_the_convergence_kind(tmp_path: Path, monkeypatch):
    sent: list[tuple[str, str]] = []

    def fake(self, title, body):
        sent.append((title, body))
        return True

    monkeypatch.setattr(duo.Pipeline, "_notify", fake)
    td, st, _ = _run_plan(tmp_path, TRACE, 4)
    assert sent and sent[-1][0] == "demo: остановка (convergence)"
    assert sent[-1][1].startswith("плато сходимости plan (K=4)")
    assert st["halt"]["notified"] is True


# ---------------------------------------------------------------------------
# P2: политика ревью impl (strict)
# ---------------------------------------------------------------------------


def test_impl_policy_has_antitreadmill_and_class_closed_rules():
    blk = duo.IMPL_POLICY_CHAIRMAN_BLOCK
    assert "8. Антитредмилл" in blk and "чем он отличен от уже закрытых" in blk
    assert "9. Подтверждая закрытие класса" in blk and "Класс закрыт, кроме: …" in blk and "кроме: ничего" in blk
    assert "в раздел «Замечания» остаток попадает только как новый блокер" in blk


def test_template_rev_is_bumped_to_4_for_the_policy_change():
    assert duo.PROMPT_TEMPLATE_REV == 4


# ---------------------------------------------------------------------------
# P3: merge --owner-closed
# ---------------------------------------------------------------------------


def _ns_merge(task="a", **kw) -> argparse.Namespace:
    d = vars(_merge_ns(task=task, **{k: v for k, v in kw.items() if k in ("dry_run", "yes", "keep", "force")}))
    d["owner_closed"] = kw.get("owner_closed")
    return argparse.Namespace(**d)


def _needs_human(a: duo.Pipeline, kind: str = "convergence") -> None:
    st = a.load_state()
    st["phase"] = "needs_human"
    st["halt"] = {"kind": kind, "phase": "plan", "resumable": False, "at": "x"}
    st["stop_reason"] = "плато сходимости plan (K=4)"
    a.save_state(st)


def test_owner_closed_merges_needs_human_series_and_records_closure(tmp_path: Path, capsys):
    repo = _init_repo(tmp_path)
    cfg = _pcfg(tmp_path, repo)
    a = _done_series(tmp_path, repo, cfg)
    _needs_human(a)
    assert duo.cmd_merge(cfg, _ns_merge()) == 1                      # без флагов — отказ (как раньше)
    refusal = capsys.readouterr().out
    assert "phase=needs_human" in refusal and "--owner-closed" in refusal and "--force" in refusal
    assert duo.cmd_merge(cfg, _ns_merge(owner_closed="  принято владельцем: остаток — backlog  ")) == 0
    out = capsys.readouterr().out
    assert "закрытие владельцем" in out and "слито:" in out
    st = _state(a.task_dir)
    oc = st["owner_closure"]
    assert oc["note"] == "принято владельцем: остаток — backlog" and oc["phase"] == "needs_human"
    assert oc["halt"] == "convergence" and oc["at"] and st["merged"]["new_commits"] is True
    assert st["phase"] == "needs_human"                              # phase серии не меняется
    assert (repo / "feature.txt").read_text(encoding="utf-8") == "фича"
    assert "ЗАКРЫТИЕ ВЛАДЕЛЬЦЕМ" in _series_log(a) and "MERGE:" in _series_log(a)


@pytest.mark.parametrize("note", ["", "   ", "\t\n"])
def test_owner_closed_with_empty_note_is_refused_and_writes_nothing(tmp_path: Path, capsys, note):
    repo = _init_repo(tmp_path)
    cfg = _pcfg(tmp_path, repo)
    a = _done_series(tmp_path, repo, cfg)
    _needs_human(a)
    assert duo.cmd_merge(cfg, _ns_merge(owner_closed=note)) == 1
    assert "непустую пометку" in capsys.readouterr().out
    assert duo.cmd_merge(cfg, _ns_merge(owner_closed=note, dry_run=True)) == 1      # и в dry-run
    assert "owner_closure" not in _state(a.task_dir) and not (repo / "feature.txt").exists()


def test_owner_closed_on_done_series_is_only_a_soft_warning(tmp_path: Path, capsys):
    repo = _init_repo(tmp_path)
    cfg = _pcfg(tmp_path, repo)
    a = _done_series(tmp_path, repo, cfg)
    assert duo.cmd_merge(cfg, _ns_merge(owner_closed="лишняя пометка")) == 0
    out = capsys.readouterr().out
    assert "ВНИМАНИЕ" in out and "owner_closure НЕ записана" in out and "слито:" in out
    assert "owner_closure" not in _state(a.task_dir)


def test_owner_closed_dry_run_does_not_write_and_force_still_works_unchanged(tmp_path: Path, capsys):
    repo = _init_repo(tmp_path)
    cfg = _pcfg(tmp_path, repo)
    a = _done_series(tmp_path, repo, cfg)
    _needs_human(a)
    assert duo.cmd_merge(cfg, _ns_merge(owner_closed="решение", dry_run=True)) == 0
    assert "dry-run: owner_closure не записывается" in capsys.readouterr().out
    assert "owner_closure" not in _state(a.task_dir) and "merged" not in _state(a.task_dir)
    assert duo.cmd_merge(cfg, _ns_merge(force=True)) == 0             # --force как был: без записи причины
    assert "owner_closure" not in _state(a.task_dir) and _state(a.task_dir)["merged"]["new_commits"] is True


def test_owner_closed_namespace_without_the_field_is_the_old_behaviour(tmp_path: Path, capsys):
    """Старые вызовы (Namespace без `owner_closed`) — прежний отказ для не-done серии."""
    repo = _init_repo(tmp_path)
    cfg = _pcfg(tmp_path, repo)
    a = _done_series(tmp_path, repo, cfg)
    _needs_human(a)
    assert duo.cmd_merge(cfg, _merge_ns()) == 1
    assert "phase=needs_human" in capsys.readouterr().out


def test_owner_closure_is_shown_by_status_and_hides_waiting_banner(tmp_path: Path, capsys):
    repo = _init_repo(tmp_path)
    cfg = _pcfg(tmp_path, repo)
    a = _done_series(tmp_path, repo, cfg)
    _needs_human(a)
    st = a.load_state()
    st["state_updated_at"] = 1.0
    a.save_state(st)
    duo.cmd_status(cfg, argparse.Namespace(task="a", all=False, json=False))
    assert "ЖДЁТ ВАС" in capsys.readouterr().out
    assert duo.cmd_merge(cfg, _ns_merge(owner_closed="закрыто владельцем")) == 0
    capsys.readouterr()
    duo.cmd_status(cfg, argparse.Namespace(task="a", all=False, json=False))
    out = capsys.readouterr().out
    assert "ЗАКРЫТА ВЛАДЕЛЬЦЕМ" in out and "закрыто владельцем" in out and "ЖДЁТ ВАС" not in out


def test_cli_parses_owner_closed_flag(tmp_path: Path, monkeypatch):
    repo = _init_repo(tmp_path)
    seen: list[argparse.Namespace] = []
    monkeypatch.setattr(duo, "cmd_merge", lambda cfg, args: seen.append(args) or 0)
    for argv, expect in ((["--owner-closed", "решение владельца"], "решение владельца"), ([], None)):
        monkeypatch.setattr("sys.argv", ["duo", "--repo", str(repo), "merge", "--task", "a", *argv])
        with pytest.raises(SystemExit) as ei:
            duo.main()
        assert ei.value.code == 0
        assert seen[-1].owner_closed == expect


# ---------------------------------------------------------------------------
# P4: untracked-конфликты merge
# ---------------------------------------------------------------------------


def _diverge(repo: Path) -> None:
    _human_commit(repo)                                               # история разошлась — merge-tree, а не ff


def test_dry_run_warns_about_untracked_file_clashing_with_incoming(tmp_path: Path, capsys):
    repo = _init_repo(tmp_path)
    cfg = _pcfg(tmp_path, repo)
    _done_series(tmp_path, repo, cfg)
    _diverge(repo)
    (repo / "feature.txt").write_text("моя локальная копия", encoding="utf-8")       # untracked, совпадает с входящим
    assert duo.cmd_merge(cfg, _ns_merge(dry_run=True)) == 1
    out = capsys.readouterr().out
    assert "ВНИМАНИЕ" in out and "untracked-файлы" in out and "feature.txt" in out
    assert "dry-run: слияние в таком виде НЕ пройдёт" in out and "конфликтов нет" not in out
    assert "сторону автоматически не выбираю" in out
    assert (repo / "feature.txt").read_text(encoding="utf-8") == "моя локальная копия"     # ничего не тронуто


def test_real_merge_stops_with_the_same_list_before_touching_anything(tmp_path: Path, capsys):
    repo = _init_repo(tmp_path)
    cfg = _pcfg(tmp_path, repo)
    a = _done_series(tmp_path, repo, cfg)
    _diverge(repo)
    (repo / "feature.txt").write_text("моя локальная копия", encoding="utf-8")
    head = _git_out(repo, "rev-parse", "HEAD")
    assert duo.cmd_merge(cfg, _ns_merge()) == 1
    out = capsys.readouterr().out
    assert "feature.txt" in out and "untracked-файлы" in out
    assert _git_out(repo, "rev-parse", "HEAD") == head and a.work_path.exists()
    assert "merged" not in _state(a.task_dir)


def test_untracked_clash_is_found_on_a_fast_forward_branch_too(tmp_path: Path, capsys):
    """История НЕ разошлась (слияние было бы fast-forward): `git merge` и тут откажет на untracked-пересечении."""
    repo = _init_repo(tmp_path)
    cfg = _pcfg(tmp_path, repo)
    a = _done_series(tmp_path, repo, cfg)
    (repo / "feature.txt").write_text("моя локальная копия", encoding="utf-8")
    head = _git_out(repo, "rev-parse", "HEAD")
    assert duo.cmd_merge(cfg, _ns_merge(dry_run=True)) == 1
    out = capsys.readouterr().out
    assert "feature.txt" in out and "untracked-файлы" in out and "dry-run: слияние в таком виде НЕ пройдёт" in out
    assert duo.cmd_merge(cfg, _ns_merge()) == 1
    assert _git_out(repo, "rev-parse", "HEAD") == head and a.work_path.exists()
    assert (repo / "feature.txt").read_text(encoding="utf-8") == "моя локальная копия"


def test_dry_run_is_silent_without_untracked_clash(tmp_path: Path, capsys):
    repo = _init_repo(tmp_path)
    cfg = _pcfg(tmp_path, repo)
    _done_series(tmp_path, repo, cfg)
    _diverge(repo)
    (repo / "other-notes.txt").write_text("не пересекается с входящим", encoding="utf-8")
    assert duo.cmd_merge(cfg, _ns_merge(dry_run=True)) == 0
    out = capsys.readouterr().out
    assert "untracked" not in out and "конфликтов нет" in out


def test_ignored_untracked_file_is_not_reported(tmp_path: Path, capsys):
    repo = _init_repo(tmp_path)
    cfg = _pcfg(tmp_path, repo)
    _done_series(tmp_path, repo, cfg)
    _diverge(repo)
    (repo / ".gitignore").write_text(".worktrees/\nfeature.txt\n", encoding="utf-8")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-qm", "ignore")
    (repo / "feature.txt").write_text("игнорируемая копия", encoding="utf-8")
    assert duo.untracked_merge_conflicts(repo, "duo/a") == []


def _series_adding(tmp_path: Path, repo: Path, cfg: dict, rel: str) -> duo.Pipeline:
    a = _done_series(tmp_path, repo, cfg, commit=False)
    f = a.work_path / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("серия", encoding="utf-8")
    _git(a.work_path, "add", rel)
    _git(a.work_path, "commit", "-qm", f"add {rel}")
    return a


def test_untracked_clash_in_subdirectory_and_non_ascii_name(tmp_path: Path):
    repo = _init_repo(tmp_path)
    cfg = _pcfg(tmp_path, repo)
    _series_adding(tmp_path, repo, cfg, "docs/Заметка №1.md")
    _diverge(repo)
    (repo / "docs").mkdir()
    (repo / "docs" / "Заметка №1.md").write_text("локально", encoding="utf-8")
    assert duo.untracked_merge_conflicts(repo, "duo/a") == ["docs/Заметка №1.md"]


def test_untracked_parent_file_vs_incoming_directory_and_reverse(tmp_path: Path):
    repo = _init_repo(tmp_path)
    cfg = _pcfg(tmp_path, repo)
    _series_adding(tmp_path, repo, cfg, "pkg/mod.py")
    _diverge(repo)
    (repo / "pkg").write_text("файл на месте каталога", encoding="utf-8")            # родитель входящего — файл
    assert duo.untracked_merge_conflicts(repo, "duo/a") == ["pkg/mod.py"]
    (repo / "pkg").unlink()
    (repo / "pkg").mkdir()
    (repo / "pkg" / "extra.txt").write_text("x", encoding="utf-8")                   # соседний untracked — не конфликт
    assert duo.untracked_merge_conflicts(repo, "duo/a") == []


def test_untracked_incoming_file_over_untracked_directory(tmp_path: Path):
    repo = _init_repo(tmp_path)
    cfg = _pcfg(tmp_path, repo)
    _series_adding(tmp_path, repo, cfg, "assets")                                    # входящий ФАЙЛ assets
    _diverge(repo)
    (repo / "assets").mkdir()
    (repo / "assets" / "logo.txt").write_text("x", encoding="utf-8")                 # untracked КАТАЛОГ на его месте
    assert duo.untracked_merge_conflicts(repo, "duo/a") == ["assets"]


def test_untracked_check_falls_back_to_branch_additions_and_never_raises(tmp_path: Path):
    repo = _init_repo(tmp_path)
    cfg = _pcfg(tmp_path, repo)
    _done_series(tmp_path, repo, cfg)
    _diverge(repo)
    (repo / "feature.txt").write_text("локально", encoding="utf-8")
    assert duo.untracked_merge_conflicts(repo, "duo/a", "") == ["feature.txt"]        # без OID — по HEAD...ветка
    assert duo.untracked_merge_conflicts(repo, "duo/a", "не-oid\nстрока") == ["feature.txt"]
    assert duo.untracked_merge_conflicts(repo, "нет-такой-ветки") is None             # сбой git ≠ «конфликтов нет»
    assert duo.untracked_merge_conflicts(tmp_path / "нет-репо", "duo/a") is None


def test_content_conflict_and_untracked_clash_are_both_reported_exit_code_unchanged(tmp_path: Path, capsys):
    """Есть и конфликт содержимого, и untracked-пересечение: оба видны сразу (после разрешения первого владелец
    не упирается во второе); содержательный — первым, код выхода прежний."""
    repo = _init_repo(tmp_path)
    cfg = _pcfg(tmp_path, repo)
    a = _done_series(tmp_path, repo, cfg)
    (a.work_path / "README.md").write_text("версия серии", encoding="utf-8")
    _git(a.work_path, "add", "README.md")
    _git(a.work_path, "commit", "-qm", "series readme")
    (repo / "README.md").write_text("версия человека", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-qm", "human readme")
    (repo / "feature.txt").write_text("локально", encoding="utf-8")
    assert duo.cmd_merge(cfg, _ns_merge(dry_run=True)) == 1
    out = capsys.readouterr().out
    assert "КОНФЛИКТЫ" in out and "README.md" in out
    assert "untracked-файлы" in out and "feature.txt" in out
    assert out.index("КОНФЛИКТЫ") < out.index("untracked-файлы")
    assert (repo / "feature.txt").read_text(encoding="utf-8") == "локально"           # дерево не тронуто


def test_git_failure_is_not_reported_as_a_clean_check(tmp_path: Path, capsys, monkeypatch):
    """Сбой git при проверке untracked: dry-run не объявляется чистым (код 1), реальный merge идёт — git сам откажет
    на пересечении, не перезаписывая файлы."""
    repo = _init_repo(tmp_path)
    cfg = _pcfg(tmp_path, repo)
    _done_series(tmp_path, repo, cfg)
    _diverge(repo)
    monkeypatch.setattr(duo, "untracked_merge_conflicts", lambda *a, **k: None)
    assert duo.cmd_merge(cfg, _ns_merge(dry_run=True)) == 1
    out = capsys.readouterr().out
    assert "НЕ подтверждено" in out and "чистым не объявляю" in out and "конфликтов нет" not in out
    assert duo.cmd_merge(cfg, _ns_merge()) == 0
    out = capsys.readouterr().out
    assert "НЕ подтверждено" in out and "слито:" in out


def test_ls_files_failure_gives_none_not_empty(tmp_path: Path, monkeypatch):
    repo = _init_repo(tmp_path)
    cfg = _pcfg(tmp_path, repo)
    _done_series(tmp_path, repo, cfg)
    _diverge(repo)
    real = duo._git_z

    def flaky(r, args):
        return None if args and args[0] == "ls-files" else real(r, args)

    monkeypatch.setattr(duo, "_git_z", flaky)
    assert duo.untracked_merge_conflicts(repo, "duo/a") is None


def test_clash_text_survives_invalid_utf8_names_in_strict_stdout():
    text = duo._untracked_clash_text(Path("/r"), "duo/a", ["dir/\udcff-bad.txt", "ok.txt"], dry_run=True)
    text.encode("utf-8")                                              # строгая кодировка не падает
    assert "ok.txt" in text and "(2)" in text and "dry-run: слияние в таком виде НЕ пройдёт" in text


def test_untracked_clash_with_invalid_utf8_name_is_found(tmp_path: Path):
    import os
    repo = _init_repo(tmp_path)
    cfg = _pcfg(tmp_path, repo)
    bad = b"bad-\xff.txt"                                             # имя не является валидным UTF-8
    a = _done_series(tmp_path, repo, cfg, commit=False)
    with open(os.path.join(os.fsencode(a.work_path), bad), "wb") as f:
        f.write("серия".encode())
    _git(a.work_path, "add", "--", os.fsdecode(bad))
    _git(a.work_path, "commit", "-qm", "bad name")
    _diverge(repo)
    with open(os.path.join(os.fsencode(repo), bad), "wb") as f:
        f.write("локально".encode())
    hit = duo.untracked_merge_conflicts(repo, "duo/a")
    assert hit is not None and len(hit) == 1 and os.fsencode(hit[0]) == bad


def test_owner_closed_crash_between_git_merge_and_state_save_is_repaired_by_rerun(tmp_path: Path, capsys, monkeypatch):
    """Граница гарантии: `merged` и `owner_closure` пишутся ОДНИМ сохранением state, но после реального `git merge`
    процесс может умереть до него. Повтор той же команды достраивает аудит и второй раз ничего не сливает."""
    repo = _init_repo(tmp_path)
    cfg = _pcfg(tmp_path, repo)
    a = _done_series(tmp_path, repo, cfg)
    _needs_human(a)
    real = duo._finish_merge

    def boom(*args, **kwargs):
        raise RuntimeError("процесс умер до save_state")

    monkeypatch.setattr(duo, "_finish_merge", boom)
    with pytest.raises(RuntimeError):
        duo.cmd_merge(cfg, _ns_merge(owner_closed="закрытие владельцем"))
    head = _git_out(repo, "rev-parse", "HEAD")
    assert (repo / "feature.txt").exists() and "owner_closure" not in _state(a.task_dir)   # слито, аудита нет
    monkeypatch.setattr(duo, "_finish_merge", real)
    capsys.readouterr()
    assert duo.cmd_merge(cfg, _ns_merge(owner_closed="закрытие владельцем")) == 0
    assert "нечего сливать" in capsys.readouterr().out
    st = _state(a.task_dir)
    assert st["owner_closure"]["note"] == "закрытие владельцем" and st["merged"]["new_commits"] is False
    assert _git_out(repo, "rev-parse", "HEAD") == head                 # второго merge-коммита нет


def test_owner_closure_removes_the_series_from_waiting_info():
    st = {"phase": "needs_human", "halt": {"kind": "convergence", "at": "2026-12-22T10:00:00"}, "state_updated_at": 1.0}
    assert duo.waiting_info(st) is not None
    assert duo.waiting_info({**st, "owner_closure": {"note": "x", "at": "y", "phase": "needs_human"}}) is None
