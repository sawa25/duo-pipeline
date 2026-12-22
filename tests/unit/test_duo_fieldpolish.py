"""fieldpolish: полировка по двум полевым прогонам 19.12.2026 (часть тестов; Н63 и сводка гейта — в test_duo_gates.py).

Н64  надзор молчал про needs_human БЕЗ `halt` (эскалация, лимит вызовов solo): у `classify_task` это `idle`, а тик
     пропускал все `idle`, кроме impl_pending. Теперь — `notice` «ЭСКАЛАЦИЯ — решение за человеком», один на событие
     (`phase_event_key` в слоте `noticed`), в т.ч. на baseline-тике и без потолка возраста; `halt` не пишется,
     авто-возобновления нет, `max_resumes` не тратится.
Н65  чек-лист commit_plan ревью фазы impl: служебные артефакты серии в `<artifacts_dir>/<task>/` группами покрываться не
     обязаны. Чек-лист печатается при любых `review.*`, поэтому меняются ВСЕ impl-промпты ревью (golden пересняты,
     `PROMPT_TEMPLATE_REV` 3); промпты исполнителя и plan-фазы — нет.
Паттерн: git-песочницы в tmp_path, подменный транспорт, без LLM; состояние надзора — только в tmp_path.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from tests.unit.test_duo_pipev3 import ScriptedTransport, _cfg, _init_repo, _mk_task, duo
from tests.unit.test_duo_pipework2 import _set_state
from tests.unit.test_duo_plan_policy import _executor_impl_prompts, _executor_prompt
from tests.unit.test_duo_prompt_golden import (
    ACCEPT_REPORT,
    GOLDEN_TEMPLATE_REV,
    POLICY_REVIEW,
    _review,
    _reviewer,
)

# --- Н64: надзор и needs_human без halt -----------------------------------------------------------

TITLE_TAIL = ": ЭСКАЛАЦИЯ — решение за человеком"
ESCALATION_REASON = "эскалация: plan не сходится 1 итераций — см. escalation.md"


class _Sup:
    """Тик надзора на подменах: уведомления, spawn и состояние надзора (всё — в tmp_path)."""

    def __init__(self, tmp_path: Path, cfg: dict):
        self.cfg = cfg
        self.notes: list[tuple[str, str]] = []
        self.spawned: list[str] = []
        self.kw = {"state_path": tmp_path / "sup.json", "spawn": self.spawned.append,
                   "notify": lambda title, body: self.notes.append((title, body)),
                   "env_check": lambda cfg: None}

    def tick(self, now: float | None = None, **over) -> list[dict]:
        return duo.supervise_tick(self.cfg, now=time.time() if now is None else now, **{**self.kw, **over})

    @property
    def state(self) -> dict:
        return duo.load_json(self.kw["state_path"])


def _escalated_series(tmp_path: Path) -> tuple[Path, Path, dict]:
    """Настоящая эскалация (`_escalation_question`): серия встаёт в needs_human БЕЗ `halt`."""
    repo = _init_repo(tmp_path)
    td = _mk_task(repo)
    (td / "plan_v1.md").write_text("# план v1\n", encoding="utf-8")
    cfg = _cfg(tmp_path, repo, limits={"max_plan_iterations": 9, "max_impl_iterations": 4,
                                        "budget_usd": 100.0, "escalation_after": 1})
    p = duo.Pipeline(cfg, "demo")
    p.t = ScriptedTransport()
    _set_state(td, plan_version=1, plan_iteration=0)
    p.run(force_continue=True)
    st = duo.load_json(td / "state.json")
    assert st["phase"] == "needs_human" and st["escalated_phase"] == "plan" and not st.get("halt")   # предпосылка
    cfg["notify"] = {"desktop": True}
    return repo, td, cfg


def _nh_series(tmp_path: Path, **fields) -> tuple[Path, Path, dict]:
    repo = _init_repo(tmp_path)
    td = _mk_task(repo)
    _set_state(td, phase="needs_human", state_updated_at=time.time() - 30, **fields)
    cfg = _cfg(tmp_path, repo)
    cfg["notify"] = {"desktop": True}
    return repo, td, cfg


def test_supervisor_notifies_about_a_real_escalation_on_the_very_first_tick(tmp_path: Path):
    repo, td, cfg = _escalated_series(tmp_path)
    before = (td / "state.json").read_bytes()
    sup = _Sup(tmp_path, cfg)
    acts = sup.tick()                                             # baseline-тик (состояния надзора ещё нет)
    assert [a["action"] for a in acts] == ["notice"] and acts[0]["kind"] == "needs_human"
    assert len(sup.notes) == 1                                    # РОВНО одно уведомление
    title, body = sup.notes[0]
    assert title == f"duo {repo.name}/demo{TITLE_TAIL}"
    st = duo.load_json(td / "state.json")
    assert st["stop_reason"] in body and "потрачено $" in body    # причина и траты — в тексте уведомления
    assert acts[0]["reason"] == f"ЭСКАЛАЦИЯ — решение за человеком: {st['stop_reason']}"
    assert acts[0]["notify"].startswith("принято демоном уведомлений")   # десктоп — тот же канал, что у «ГОТОВО»
    # семантика не тронута: серию не возобновляли, halt не писали, потолок возобновлений не тратили
    assert sup.spawned == [] and (td / "state.json").read_bytes() == before
    assert not duo.load_json(td / "state.json").get("halt")
    assert not sup.state[f"{repo}::demo"].get("resumes")


def test_supervisor_escalation_notice_is_sent_once_per_event(tmp_path: Path):
    _, _, cfg = _escalated_series(tmp_path)
    sup = _Sup(tmp_path, cfg)
    assert len(sup.tick()) == 1
    now = time.time()
    for k in range(1, 6):                                         # тики каждые 2 минуты — тишина
        assert sup.tick(now=now + 120 * k) == []
    assert len(sup.notes) == 1


def test_supervisor_escalation_notice_ignores_age_and_baseline(tmp_path: Path):
    # решение за человеком нужно СЕЙЧАС, когда бы надзор ни увидел серию: ни baseline, ни потолок «≤ 1 ч» не гасят
    repo, td, cfg = _nh_series(tmp_path, stop_reason="solo: исчерпан лимит вызовов (24)")
    _set_state(td, state_updated_at=time.time() - 3 * 86400)      # трое суток назад
    sup = _Sup(tmp_path, cfg)
    acts = sup.tick()
    assert [a["action"] for a in acts] == ["notice"] and len(sup.notes) == 1
    assert sup.notes[0][0] == f"duo {repo.name}/demo{TITLE_TAIL}"
    assert "solo: исчерпан лимит вызовов (24)" in sup.notes[0][1]


def test_supervisor_escalation_notice_survives_a_missing_stop_reason(tmp_path: Path):
    _, _, cfg = _nh_series(tmp_path)                              # причина в state не записана
    sup = _Sup(tmp_path, cfg)
    assert [a["action"] for a in sup.tick()] == ["notice"]
    assert "причина в state не записана" in sup.notes[0][1]


def test_supervisor_needs_human_with_halt_keeps_the_old_alert_without_a_second_notice(tmp_path: Path):
    repo, td, cfg = _nh_series(tmp_path, stop_reason="лимит итераций имплементации",
                               halt={"kind": "limit", "phase": "impl", "resumable": True, "at": "x"})
    sup = _Sup(tmp_path, cfg)
    acts = sup.tick()
    assert [(a["kind"], a["action"]) for a in acts] == [("halted", "alert")]     # прежний путь halted
    assert [t for t, _ in sup.notes] == [f"duo {repo.name}/demo: halted"]        # одно уведомление, не «ЭСКАЛАЦИЯ»
    assert not any(TITLE_TAIL in t for t, _ in sup.notes)
    again = sup.tick(now=time.time() + 120)                       # прежнее поведение: запись есть, но уже без алерта
    assert [(a["kind"], a["action"]) for a in again] == [("halted", "none")] and len(sup.notes) == 1
    assert sup.spawned == []                                      # limit — решение человека, как и прежде


def test_supervisor_after_human_intervention_events_are_unchanged(tmp_path: Path):
    repo, td, cfg = _escalated_series(tmp_path)
    sup = _Sup(tmp_path, cfg)
    assert [a["action"] for a in sup.tick()] == ["notice"]
    # человек вмешался (`set-verdict`/`--resume`): серия пошла дальше и закончилась — обычное «ГОТОВО», ровно одно
    _set_state(td, phase="done", spent_usd=7.5, stop_reason="", escalated_phase=None, state_updated_at=time.time())
    acts = sup.tick(now=time.time() + 120)
    assert [a["action"] for a in acts] == ["notice"] and acts[0]["kind"] == "done"
    assert sup.notes[-1][0] == f"duo {repo.name}/demo: ГОТОВО (impl принят)"
    assert sup.tick(now=time.time() + 240) == [] and len(sup.notes) == 2
    # новая эскалация того же задания — другое событие (иные траты/версии): уведомляется заново
    _set_state(td, phase="needs_human", spent_usd=9.1, impl_version=2, stop_reason=ESCALATION_REASON,
               state_updated_at=time.time())
    acts = sup.tick(now=time.time() + 360)
    assert [a["action"] for a in acts] == ["notice"] and sup.notes[-1][0].endswith(TITLE_TAIL)
    assert len(sup.notes) == 3


def test_supervisor_escalation_dedup_is_keyed_by_phase_event_key(tmp_path: Path):
    # граница дедупликации: ключ события — phase_event_key (фаза, траты в центах, версии), НЕ текст причины. Та же
    # остановка с тем же ключом — молчим, иной текст причины нового уведомления не рождает; новое уведомление
    # гарантировано, только когда меняется число ключа (траты/версии)
    _, td, cfg = _nh_series(tmp_path, stop_reason="причина А", spent_usd=3.0, plan_version=1)
    sup = _Sup(tmp_path, cfg)
    assert len(sup.tick()) == 1
    _set_state(td, stop_reason="причина Б")                       # то же событие, иной текст
    assert sup.tick(now=time.time() + 120) == [] and len(sup.notes) == 1
    _set_state(td, spent_usd=3.5)                                 # изменились траты — уже новое событие
    assert len(sup.tick(now=time.time() + 240)) == 1 and len(sup.notes) == 2


def test_supervisor_escalation_dry_run_notifies_nobody_and_writes_nothing(tmp_path: Path):
    _, _, cfg = _escalated_series(tmp_path)
    sup = _Sup(tmp_path, cfg)
    acts = sup.tick(dry_run=True)
    assert [a["action"] for a in acts] == ["notice"] and acts[0]["notify"] == "dry-run: не отправляется"
    assert sup.notes == [] and not sup.kw["state_path"].exists()


def test_supervisor_escalation_uses_every_enabled_channel(tmp_path: Path):
    repo, _, cfg = _nh_series(tmp_path, stop_reason=ESCALATION_REASON)
    cfg["notify"] = {"desktop": False, "command": ["tell-me", "{title}"]}
    sent: list[tuple[str, str]] = []
    sup = _Sup(tmp_path, cfg)
    acts = sup.tick(notify_cmd=lambda c, title, body: sent.append((title, body)) or "доставлено (команда `tell-me` rc=0)")
    assert [a["action"] for a in acts] == ["notice"] and sup.notes == []
    assert sent == [(f"duo {repo.name}/demo{TITLE_TAIL}", f"{ESCALATION_REASON}; потрачено $0.00")]
    assert "команда: доставлено" in acts[0]["notify"]
    cfg["notify"] = {}                                            # каналов нет: событие всё равно учтено, текст прежний
    _set_state(tmp_path / "repo" / "pipeline" / "demo", spent_usd=1.0)
    acts = sup.tick(now=time.time() + 120)
    assert acts[0]["notify"] == "выключено (notify.desktop=false)"


def test_supervisor_still_ignores_other_idle_series(tmp_path: Path):
    # idle, который человеку делать нечего: серия ни разу не запускалась, давний «труп» — по-прежнему тишина
    repo = _init_repo(tmp_path)
    for name, fields in (("fresh", {"phase": "plan"}),
                         ("corpse", {"phase": "impl", "state_updated_at": time.time() - 3 * 86400}),
                         ("pending", {"phase": "impl_pending", "state_updated_at": time.time() - 7200})):
        _set_state(_mk_task(repo, name), **fields)
    cfg = _cfg(tmp_path, repo)
    cfg["notify"] = {"desktop": True}
    sup = _Sup(tmp_path, cfg)
    assert sup.tick() == [] and sup.tick(now=time.time() + 120) == [] and sup.notes == []


# --- Н65: исключение «служебные артефакты серии» в чек-листе commit_plan ---------------------------

EXCEPTION_ANCHOR = "Исключение для пп. (2)–(3): служебные артефакты серии в `pipeline/<task>/`"


def _blocks(tmp_path: Path, phase: str, **cfg_over) -> str:
    r, _repo, _td = _reviewer(tmp_path, ScriptedTransport(), cfg_over=cfg_over or None)
    rel = "pipeline/demo/impl_report_v1.md" if phase == "impl" else "pipeline/demo/plan_v1.md"
    return r._checks_blocks(phase, rel, "alpha")


@pytest.mark.parametrize("review", [None, {"plan_policy": "legacy", "impl_policy": "legacy"}, POLICY_REVIEW])
def test_impl_checklist_carries_the_series_artifacts_exception(tmp_path: Path, review):
    text = _blocks(tmp_path, "impl", **({} if review is None else {"review": review}))
    assert EXCEPTION_ANCHOR in text
    # прежние три пункта и категория замечания на месте: правка только ДОБАВЛЯЕТ исключение
    for kept in ("секция `## commit_plan`", "(1) секция существует", "(2) полнота", "(3) непересекаемость",
                 "замечание (существенное)"):
        assert kept in text
    # исключение не отменяет проверку задачи: полнота/непересекаемость остаются для файлов задачи
    assert "только для файлов задачи" in text and "commit-by-plan" in text
    assert text.index("(3) непересекаемость") < text.index(EXCEPTION_ANCHOR)


@pytest.mark.parametrize("review", [None, POLICY_REVIEW])
def test_plan_phase_has_no_commit_plan_exception(tmp_path: Path, review):
    text = _blocks(tmp_path, "plan", **({} if review is None else {"review": review}))
    assert "commit_plan" not in text and "служебные артефакты серии" not in text


@pytest.mark.parametrize("arts, shown", [("work", "work"), ("work/", "work"), ("./work", "work"),
                                         ("docs/series", "docs/series"), ("", "pipeline")])
def test_exception_names_the_configured_artifacts_dir(tmp_path: Path, arts, shown):
    text = _blocks(tmp_path, "impl", artifacts_dir=arts)
    assert f"служебные артефакты серии в `{shown}/<task>/`" in text
    assert "`pipeline/<task>/`" not in text or shown == "pipeline"


def test_exception_reaches_exactly_the_reviewer_prompt(tmp_path: Path):
    # дуэт: исключение — ровно в одном вызове модели (председатель); R1–R3 участников его не получают
    def sandbox(name: str, transport):
        sub = tmp_path / name
        sub.mkdir()
        return _reviewer(sub, transport)

    t = ScriptedTransport()
    r, repo, td = sandbox("duo", t)
    _review(r, repo, td, ["alpha", "beta"], phase="impl", rel="pipeline/demo/impl_report_v1.md")
    assert sum("служебные артефакты серии" in p for p in t.calls) == 1
    # единственный проверяющий (pair): один вызов — и он с исключением
    t2 = ScriptedTransport([ACCEPT_REPORT])
    r2, repo2, td2 = sandbox("pair", t2)
    _review(r2, repo2, td2, ["alpha"], phase="impl", rel="pipeline/demo/impl_report_v1.md")
    assert len(t2.calls) == 1 and EXCEPTION_ANCHOR in t2.calls[0]
    # план-фаза — без исключения
    t3 = ScriptedTransport([ACCEPT_REPORT])
    r3, repo3, td3 = sandbox("plan", t3)
    _review(r3, repo3, td3, ["alpha"])
    assert not any("служебные артефакты серии" in p for p in t3.calls)


def test_executor_prompts_do_not_carry_the_reviewer_exception(tmp_path: Path):
    p_impl, p_rev = _executor_impl_prompts(tmp_path, review=POLICY_REVIEW)
    assert "служебные артефакты серии" not in p_impl + p_rev + _executor_prompt(tmp_path, review=POLICY_REVIEW)


def test_template_rev_is_bumped_for_the_reviewer_text_change():
    assert duo.PROMPT_TEMPLATE_REV == GOLDEN_TEMPLATE_REV == 4     # Н66: п.8–9 политики impl
