"""Золотые хэши промптов ревью (рефакторинг маршрутизации моделей по харнессам, критерий A1).

Хэши сняты с кода ДО правок маршрутизации: промпты legacy-путей (pair, duo R1/R2/R3/председатель, expert, gemini,
pair2) и повторных запросов (заглушка, пустое ревью) после рефакторинга обязаны совпасть ПОБАЙТОВО. Сбор — через
настоящий `DuoReviewer.review` на скриптованном транспорте; пути временного каталога нормализуются.

Если текст промпта правится осознанно — обнови GOLDEN (и `PROMPT_TEMPLATE_REV` в оркестраторе: ключ кэша раундов
должен измениться).

Что именно снимает GOLDEN: `collect` строит cfg БЕЗ ключа `review` (как `_cfg` дуэт-тестов; `load_config` с дефолтами
config.json не вызывается), поэтому `plan_triage_enabled`/`impl_strict_enabled` ложны, и ВСЕ записи GOLDEN — байты промптов
БЕЗ политик приёмки (legacy). Правки текстов политик (п.7 impl «покрытие тестами», п.9 plan «не расширяй ТЗ», блок покрытия в
отчёте исполнителя) эти записи НЕ меняют — их неизменность и есть доказательство, что legacy-пути не тронуты. Промпты С
политиками (то, что получают серии по умолчанию: дефолт `triage`/`strict`) снимает отдельный набор GOLDEN_POLICY, legacy-промпты
исполнителя — GOLDEN_EXECUTOR_LEGACY (ниже); набор имён = прежние ∪ новые, пересечений нет.
Исключение — чек-лист commit_plan фазы impl: он печатается при ЛЮБЫХ `review.*` (политики ни при чём), поэтому его правка (Н65,
19.12.2026) меняет impl-записи и в GOLDEN, и в GOLDEN_POLICY; пересъём помечен у каждой записи `# Н65: было → стало`.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from tests.unit.test_duo_pipev3 import CHAIR_REPORT, ScriptedTransport, _cfg, _init_repo, duo

ACCEPT_REPORT = CHAIR_REPORT.replace("VERDICT: REVISE", "VERDICT: ACCEPT")


class StatsTransport(ScriptedTransport):
    """Транспорт, у которого проверяющий «ничего не читал» (tool_use = 0): включает guard пустого ревью."""

    def reset_call_stats(self) -> None:
        pass

    def take_call_stats(self) -> dict:
        return {"tool_uses": 0, "tools": {}}


def _norm(prompt: str, tmp_path: Path) -> str:
    return prompt.replace(str(tmp_path), "<TMP>")


def _digest(prompts: list[str], tmp_path: Path) -> list[str]:
    return sorted(hashlib.sha256(_norm(p, tmp_path).encode("utf-8")).hexdigest() for p in prompts)


def _artifact(repo: Path, rel: str) -> None:
    f = repo / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    if not f.exists():
        f.write_text("stub-артефакт (golden)\n", encoding="utf-8")


def _reviewer(tmp_path: Path, transport, *, agy_mode: str = "", cfg_over: dict | None = None):
    repo = _init_repo(tmp_path)
    cfg = _cfg(tmp_path, repo, **(cfg_over or {}))
    td = tmp_path / "td"
    td.mkdir()
    r = duo.DuoReviewer(cfg, transport, td, repo)
    if agy_mode:
        r.expert_mode = True
        r.agy_mode = agy_mode
    return r, repo, td


def _review(r, repo, td, members, phase="plan", rel="pipeline/demo/plan_v1.md"):
    _artifact(repo, rel)
    return r.review(artifact_rel=rel, phase=phase, task_text="текст задачи", members=members, rounds=3,
                    rev_file=td / "rev001.md", guard=duo.GitGuard(repo), artifacts_rel="pipeline/demo")


def collect(tmp_path: Path, review: dict | None = None) -> dict[str, list[str]]:
    """Сценарий → отсортированный список sha256 промптов (порядок вызовов дуэта зависит от потоков).
    review=None — cfg без ключа `review` (политик нет); иначе — секция `review` дуэт-конфига (политики приёмки)."""
    out: dict[str, list[str]] = {}
    over = None if review is None else {"review": review}

    def run(name: str, transport, members, *, phase="plan", rel="pipeline/demo/plan_v1.md", agy_mode="",
            expect_error=None):
        sub = tmp_path / name
        sub.mkdir()
        r, repo, td = _reviewer(sub, transport, agy_mode=agy_mode, cfg_over=over)
        if expect_error:
            with pytest.raises(expect_error):
                _review(r, repo, td, members, phase, rel)
        else:
            _review(r, repo, td, members, phase, rel)
        out[name] = _digest(transport.calls, sub)

    run("duo_plan", ScriptedTransport(), ["alpha", "beta"])
    run("duo_impl", ScriptedTransport(), ["alpha", "beta"], phase="impl", rel="pipeline/demo/impl_report_v1.md")
    run("pair_plan", ScriptedTransport([ACCEPT_REPORT]), ["alpha"])
    run("pair_impl", ScriptedTransport([ACCEPT_REPORT]), ["alpha"], phase="impl",
        rel="pipeline/demo/impl_report_v1.md")
    run("pair_stub_retry", ScriptedTransport(["", ACCEPT_REPORT]), ["alpha"])
    run("pair_empty_guard", StatsTransport([ACCEPT_REPORT, ACCEPT_REPORT]), ["alpha"],
        expect_error=duo.EmptyReviewError)
    for mode in ("expert", "gemini", "pair2"):
        run(f"{mode}_plan", ScriptedTransport([ACCEPT_REPORT]), [mode], agy_mode=mode)
        run(f"{mode}_impl", ScriptedTransport([ACCEPT_REPORT]), [mode], agy_mode=mode, phase="impl",
            rel="pipeline/demo/impl_report_v1.md")
        run(f"{mode}_stub_retry", ScriptedTransport(["", ACCEPT_REPORT]), [mode], agy_mode=mode)
        run(f"{mode}_empty_guard", StatsTransport([ACCEPT_REPORT, ACCEPT_REPORT]), [mode], agy_mode=mode,
            expect_error=duo.EmptyReviewError)
    return out


# Пересъём 19.12.2026 (Н65, PROMPT_TEMPLATE_REV 2 → 3): чек-лист commit_plan ревью фазы impl получил исключение для служебных артефактов
# серии (`DuoReviewer._checks_blocks`; печатается при ЛЮБЫХ `review.*`, поэтому затронут и этот legacy-набор). Изменились РОВНО impl-записи
# с этим чек-листом, у каждой — один хэш (метка `# Н65: было → стало`, префиксы sha256): duo_impl (председатель; R1–R3 участников прежние),
# pair_impl, expert_impl, gemini_impl, pair2_impl. НЕ изменились: все plan-фазовые записи, *_stub_retry и *_empty_guard (они plan-фазы).
GOLDEN: dict[str, list[str]] = {
    "duo_plan": [
        "09ff5dc9279ce4c0606862421261530d0fe239cbbbf96b74b20d6dee117c346e",
        "62d74361d88991ec3a4e7bb3a16c887bee414c001ed2aca053ca0be7eabb2f62",
        "6bec7579e93fe44d356158166f294c1e240eb5622b7ab4eb76b76b8f0f676140",
        "898cfdfc219ef4c75ad96cecc5e8cd6349d6522749b89567d6aff19dd8ba1fb7",
        "d0088c31c57d4396ce51506ec5b20bd8c3fe6fd415832fbcc38953196dbcb522",
        "d0088c31c57d4396ce51506ec5b20bd8c3fe6fd415832fbcc38953196dbcb522",
        "fdc612075739476370c88a68be4ec82b2b02647a33742eb54d950152c462a6d3",
    ],
    # Н65: 3777bceb → 960f5a2d
    "duo_impl": [
        "3b4d3ea136da25b2abb598e9a2c260ca5b5cce83a2b8e42d08ac3cac33ff6485",
        "62d74361d88991ec3a4e7bb3a16c887bee414c001ed2aca053ca0be7eabb2f62",
        "89241f63de720268bc9c31a2d3682b834fbe99be9a91540fd3553777ed55f7f6",
        "898cfdfc219ef4c75ad96cecc5e8cd6349d6522749b89567d6aff19dd8ba1fb7",
        "960f5a2dbf219528af635eca92fc10b50d917b27a01f8d3660083cb38cb4398d",
        "d0088c31c57d4396ce51506ec5b20bd8c3fe6fd415832fbcc38953196dbcb522",
        "d0088c31c57d4396ce51506ec5b20bd8c3fe6fd415832fbcc38953196dbcb522",
    ],
    "pair_plan": [
        "d9da7d3db1f57f07b9fb67c8ca4f12eb9f31fd176d064b74015e70c0d76239b4",
    ],
    # Н65: d8aa1ce1 → f848041c
    "pair_impl": [
        "f848041c5a8871a4d8348a578489a6fc6c9e580e906ba4c3205f2b5d9ce456cf",
    ],
    "pair_stub_retry": [
        "6e09eaa3ce53835068e67d9233bfa3ba3fc49fc65b115287027b7117fc419e95",
        "d9da7d3db1f57f07b9fb67c8ca4f12eb9f31fd176d064b74015e70c0d76239b4",
    ],
    "pair_empty_guard": [
        "6bc17532f8e9374ab1dc2e596ed4ed4c9d33bb168ccec19a137a541723672e3b",
        "d9da7d3db1f57f07b9fb67c8ca4f12eb9f31fd176d064b74015e70c0d76239b4",
    ],
    "expert_plan": [
        "54d57dd3c5eb6d79f21b44ce5e8ffee70922bd49261b7897b99755b71d5ecc43",
    ],
    # Н65: bea9e3de → ff63386e
    "expert_impl": [
        "ff63386e84a7aaa62ee4447c2cb0d6f83fad698f6924cd3c5b44323db9060eea",
    ],
    "expert_stub_retry": [
        "3a57b20f678b7f754fcbdbd0eebe5423e636b8a974b5be775efb1fdb35d760f0",
        "54d57dd3c5eb6d79f21b44ce5e8ffee70922bd49261b7897b99755b71d5ecc43",
    ],
    "expert_empty_guard": [
        "2e1efeaff651ef632635ce4221c1d8b47221e45b1f743426bbd90d867bf9424b",
        "54d57dd3c5eb6d79f21b44ce5e8ffee70922bd49261b7897b99755b71d5ecc43",
    ],
    "gemini_plan": [
        "ae9fd6e6abc5726a2eb9fc6ac8c7c5aed296b62d8214febc9b5d21ce93bb9e2a",
    ],
    # Н65: cfd80d88 → f4aa2141
    "gemini_impl": [
        "f4aa2141abbb4e60a8fd0d9bd4ef30190d853be04da96705932ae96513f9bd5e",
    ],
    "gemini_stub_retry": [
        "ae9fd6e6abc5726a2eb9fc6ac8c7c5aed296b62d8214febc9b5d21ce93bb9e2a",
        "e51e1c547344667b97c59b6b02b64ab2b79ebf2ded0538c1ea0aa19d80003c01",
    ],
    "gemini_empty_guard": [
        "9a17e1465b9744406ec47eefaec9353a63f0b618b1e3f7f9cc32a222211852a7",
        "ae9fd6e6abc5726a2eb9fc6ac8c7c5aed296b62d8214febc9b5d21ce93bb9e2a",
    ],
    "pair2_plan": [
        "eef219ad7dd056a980ba505c4f155bf14e5c9b5b1aa2081badcfcfc0159aa621",
    ],
    # Н65: 1196af1c → 2e19b2a7
    "pair2_impl": [
        "2e19b2a70dc8f0f3363a190e20f2523d4fb8a5add322acd1f12eefef072d2482",
    ],
    "pair2_stub_retry": [
        "74a66be7672468a504eba7e082917882b61abf2d522084bc603bbbf82c84cc02",
        "eef219ad7dd056a980ba505c4f155bf14e5c9b5b1aa2081badcfcfc0159aa621",
    ],
    "pair2_empty_guard": [
        "eef219ad7dd056a980ba505c4f155bf14e5c9b5b1aa2081badcfcfc0159aa621",
        "f92ad7a54ffd5dbc4d8d2de391072bc4a3b9ab436c31c318e4f93e4003fcaa3d",
    ],
}


def test_review_prompts_are_byte_identical_to_the_snapshot_taken_before_routing(tmp_path: Path):
    got = collect(tmp_path)
    assert set(got) == set(GOLDEN), sorted(set(got) ^ set(GOLDEN))
    for name in got:
        assert got[name] == GOLDEN[name], f"промпты сценария {name} изменились"


# ---------------------------------------------------------------------------
# Политики приёмки (review.plan_policy="triage", review.impl_policy="strict" — дефолты config.json)
# ---------------------------------------------------------------------------

LEGACY_REVIEW = {"plan_policy": "legacy", "impl_policy": "legacy"}
POLICY_REVIEW = {"plan_policy": "triage", "impl_policy": "strict"}
# Прежние 18 сценариев GOLDEN — литералом: расширение набора не должно молча переименовать или потерять ни одного.
PRIOR_SCENARIOS = frozenset({
    "duo_plan", "duo_impl", "pair_plan", "pair_impl", "pair_stub_retry", "pair_empty_guard",
    "expert_plan", "expert_impl", "expert_stub_retry", "expert_empty_guard",
    "gemini_plan", "gemini_impl", "gemini_stub_retry", "gemini_empty_guard",
    "pair2_plan", "pair2_impl", "pair2_stub_retry", "pair2_empty_guard",
})
POLICY_PICK = {"duo_plan": "duo_plan_triage", "duo_impl": "duo_impl_strict", "pair_plan": "pair_plan_triage",
               "pair_impl": "pair_impl_strict", "expert_plan": "expert_plan_triage", "expert_impl": "expert_impl_strict"}
# коды анкоров новых пунктов (тексты — в test_duo_plan_policy.py)
COVERAGE_ANCHOR, SCOPE_ANCHOR, COVERAGE_EXEC_ANCHOR = "не доказательство покрытия", "Не расширяй ТЗ", "отдельным блоком покрытие"


def _h(text: str, tmp_path: Path) -> list[str]:
    return [hashlib.sha256(_norm(text, tmp_path).encode("utf-8")).hexdigest()]


def collect_policy(tmp_path: Path) -> dict[str, list[str]]:
    """Промпты ревью с политиками: председатель/проверяющий pair/эксперт (claude-словарь блока: legacy-expert без routing),
    блоки `_checks_blocks` для claude- и нейтрального (участник routed-серии на agy) председателя, промпты исполнителя."""
    from tests.unit.test_duo_plan_policy import _executor_impl_prompts, _executor_prompt

    (tmp_path / "all").mkdir()
    base = collect(tmp_path / "all", POLICY_REVIEW)
    out = {new: base[old] for old, new in POLICY_PICK.items()}
    sub = tmp_path / "checks"
    sub.mkdir()
    r, _repo, _td = _reviewer(sub, ScriptedTransport(), cfg_over={"review": POLICY_REVIEW})
    out["checks_plan_triage_claude"] = _h(r._checks_blocks("plan", "pipeline/demo/plan_v1.md", "alpha"), sub)
    r.routing = {"assignments": {"reviewer:alpha": {"driver": "agy"}}}            # участник routed-серии на agy: нейтральный словарь
    out["checks_plan_triage_neutral"] = _h(r._checks_blocks("plan", "pipeline/demo/plan_v1.md", "alpha"), sub)
    out["checks_impl_strict"] = _h(r._checks_blocks("impl", "pipeline/demo/impl_report_v1.md", "alpha"), sub)
    ex = tmp_path / "executor"
    ex.mkdir()
    p_impl, p_rev = _executor_impl_prompts(ex, review=POLICY_REVIEW)
    out["executor_implement_strict"], out["executor_revise_impl_strict"] = _h(p_impl, ex), _h(p_rev, ex)
    out["executor_revise_plan_triage"] = _h(_executor_prompt(ex, review=POLICY_REVIEW), ex)
    return out


def collect_executor_legacy(tmp_path: Path, over: dict) -> dict[str, list[str]]:
    from tests.unit.test_duo_plan_policy import _executor_impl_prompts, _executor_prompt

    p_impl, p_rev = _executor_impl_prompts(tmp_path, **over)
    return {"executor_implement": _h(p_impl, tmp_path), "executor_revise_impl": _h(p_rev, tmp_path),
            "executor_revise_plan": _h(_executor_prompt(tmp_path, **over), tmp_path)}


# Версия шаблонов, при которой снят GOLDEN_POLICY: правишь хэши политик — бампай PROMPT_TEMPLATE_REV и это число вместе.
GOLDEN_TEMPLATE_REV = 4

# Снято ПОСЛЕ правок «покрытие изменённого поведения тестами» (п.7 impl + блок отчёта исполнителя) и «не расширяй ТЗ»
# (п.9 plan; заглушка → п.10; нейтральный блок пересобран по новому якорю). Прежних значений у этих записей нет: политик в GOLDEN нет.
# Н65 (19.12.2026, PROMPT_TEMPLATE_REV 3): impl-записи пересняты из-за исключения «служебные артефакты серии» в чек-листе commit_plan
# (метки `# Н65: было → стало`: duo_impl_strict — председатель, pair/expert_impl_strict, checks_impl_strict); plan-записи
# (duo_plan_triage, pair/expert_plan_triage, checks_plan_*) и executor_* НЕ изменились.
# Н66 (22.12.2026, PROMPT_TEMPLATE_REV 4): политика impl (strict) получила п.8 (антитредмилл нового блокера) и п.9 («класс закрыт,
# кроме: …»): пересняты РОВНО impl-записи с блоком председателя/проверяющего — duo_impl_strict (один хэш: председатель; R1–R3 участников
# прежние), pair_impl_strict, expert_impl_strict, checks_impl_strict (метки `# Н66: было → стало`); plan-записи, executor_* и legacy-наборы
# (GOLDEN, GOLDEN_EXECUTOR_LEGACY) НЕ изменились.
# Что изменилось против состояния ДО правок политик (префиксы sha256, те же сценарии на старом коде): duo_plan_triage — ровно один хэш
# (председатель: 5f4b740b → 199372e9; R1–R3 участников без изменений); duo_impl_strict — ровно один (председатель: 3e3ca012 → a45eb37b);
# pair_*/expert_*/checks_*/executor_implement|revise_impl_strict — единственный хэш каждого сменился (п.7 impl, п.9/10 plan, блок
# покрытия исполнителя); executor_revise_plan_triage (5f222978) — НЕ изменился: правила правки плана этой правкой не затронуты.
GOLDEN_POLICY: dict[str, list[str]] = {
    "duo_plan_triage": [
        "0a43c83693481f81d5875e71763862c93178f5772c2fdc16eedccaf8c4e93e40",
        "199372e96fb096969158e1797c488d83a1bcf029417e8e8abb148cef1d7ff46f",
        "62d74361d88991ec3a4e7bb3a16c887bee414c001ed2aca053ca0be7eabb2f62",
        "898cfdfc219ef4c75ad96cecc5e8cd6349d6522749b89567d6aff19dd8ba1fb7",
        "a95d0b086dea26bfbb3eea0a56d229363db6d0354dc5be69d7d59c2954978658",
        "d0088c31c57d4396ce51506ec5b20bd8c3fe6fd415832fbcc38953196dbcb522",
        "d0088c31c57d4396ce51506ec5b20bd8c3fe6fd415832fbcc38953196dbcb522",
    ],
    # Н65: a45eb37b → aaa56f51
    # Н66: aaa56f51 → e1e7fc92 (председатель; п.8–9 политики impl; в отсортированном списке он теперь последний)
    "duo_impl_strict": [
        "3b4d3ea136da25b2abb598e9a2c260ca5b5cce83a2b8e42d08ac3cac33ff6485",
        "62d74361d88991ec3a4e7bb3a16c887bee414c001ed2aca053ca0be7eabb2f62",
        "89241f63de720268bc9c31a2d3682b834fbe99be9a91540fd3553777ed55f7f6",
        "898cfdfc219ef4c75ad96cecc5e8cd6349d6522749b89567d6aff19dd8ba1fb7",
        "d0088c31c57d4396ce51506ec5b20bd8c3fe6fd415832fbcc38953196dbcb522",
        "d0088c31c57d4396ce51506ec5b20bd8c3fe6fd415832fbcc38953196dbcb522",
        "e1e7fc928165b30826130025e281d22afd9bc1193da98ec379c7b46d2ac189a9",
    ],
    "pair_plan_triage": ["8da0d463c0b02c1b07aa50375b64d06957d8635e8c7a6ef0849057ed0286aa56"],
    # Н65: 2993d8d0 → 19b5e53f
    # Н66: 19b5e53f → 44bf8635
    "pair_impl_strict": [
        "44bf8635d8b9c00ad77ce99a744f84fcbc017a6b4e875fde8e8001e437fcdbb0",
    ],
    "expert_plan_triage": ["c44710eb87debef69f6e750daaad9131176dc961e949864eeb32367a99dd3dc4"],
    # Н65: 426efbc3 → 53f22556
    # Н66: 53f22556 → 1458b3cd
    "expert_impl_strict": [
        "1458b3cd70b11118dd4baf72e0d355e1e91aa9766454e1c0542ce7e2ecf709fa",
    ],
    "checks_plan_triage_claude": ["0c2ea10d10d1cd0922eeca2a5fa62f020114ee361e7f14e8d5bb47a18dbe447c"],
    "checks_plan_triage_neutral": ["379d32b78e88317e9c40ff50eb2a6b8ba502998e731ed38e9e333dd7630808bd"],
    # Н65: d5a3d4fb → 9785c58b
    # Н66: 9785c58b → e15d8294
    "checks_impl_strict": [
        "e15d82941a0565fbe30a7652cffdd06eea722199a8a789049a1bed47dcb1b9b4",
    ],
    "executor_implement_strict": ["6bb3951a2eeab77cbec568aec21fa6ebe3d0697c11d9f8b391efd1614e93f91d"],
    "executor_revise_impl_strict": ["8b1454c13f64badfd506009203471eddde123d4ebb64b0d0dca026d67b9d0c4e"],
    "executor_revise_plan_triage": ["5f222978c216a3bbfbf82522414b5f7b59a455f3a4f9999e10dfa9a495d0e640"],
}

# Снято на ЧИСТОМ HEAD ДО правок политик (cfg без `review` и `review: legacy` дают те же байты): правки блоков strict/triage
# legacy-путь исполнителя тронуть не должны. Эти записи не пересчитывать при правках текстов политик.
GOLDEN_EXECUTOR_LEGACY: dict[str, list[str]] = {
    "executor_implement": ["a60eeb0ee07b554c7483aaf0bc70750a1239887a4970d74455d2b8bc5a299380"],
    "executor_revise_impl": ["3a6e3560551ea09fe7416908ad4b4983650bc0eb25120fc237dd3f333eed9b5f"],
    "executor_revise_plan": ["e42f1cf1b93a64ac4b57f5c02c305852e4bb323ea38a9d76fda70d6fce8107fc"],
}


def test_explicit_legacy_review_gives_the_same_bytes_as_the_snapshot(tmp_path: Path):
    """Явный `review: legacy/legacy` (то, что ставит пользователь, отключая политики) = cfg без ключа: те же 18 сценария, те же хэши."""
    got = collect(tmp_path, LEGACY_REVIEW)
    assert set(got) == set(GOLDEN)
    for name in got:
        assert got[name] == GOLDEN[name], f"legacy-вариант сценария {name} отличается от прежних байт"


def test_legacy_executor_prompts_are_untouched_by_the_policy_edits(tmp_path: Path):
    for i, over in enumerate(({}, {"review": None}, {"review": LEGACY_REVIEW})):
        sub = tmp_path / f"case{i}"
        sub.mkdir()
        assert collect_executor_legacy(sub, over) == GOLDEN_EXECUTOR_LEGACY, over


def test_policy_prompts_match_the_snapshot(tmp_path: Path):
    got = collect_policy(tmp_path)
    assert set(got) == set(GOLDEN_POLICY), sorted(set(got) ^ set(GOLDEN_POLICY))
    for name in got:
        assert got[name] == GOLDEN_POLICY[name], f"промпты политик (сценарий {name}) изменились"


def test_scenario_sets_extend_the_previous_one_without_overlap():
    """Набор имён после расширения = прежний (legacy) ∪ policy ∪ legacy-исполнитель; прежние 18 имени не тронуты."""
    assert set(GOLDEN) == PRIOR_SCENARIOS and len(PRIOR_SCENARIOS) == 18
    names = [set(GOLDEN), set(GOLDEN_POLICY), set(GOLDEN_EXECUTOR_LEGACY)]
    assert not (names[0] & names[1]) and not (names[0] & names[2]) and not (names[1] & names[2])
    assert all(n.endswith(("_triage", "_strict")) or n.startswith("checks_") for n in GOLDEN_POLICY)


def test_policy_items_reach_only_the_chairman_and_the_single_reviewer(tmp_path: Path):
    """Из ВСЕХ вызовов модели сценария (R1–R3 участников, председатель, проверяющий pair) новые пункты — только в одном: у председателя / проверяющего."""
    cases = (("duo_impl", ["alpha", "beta"], "impl", COVERAGE_ANCHOR), ("duo_plan", ["alpha", "beta"], "plan", SCOPE_ANCHOR),
             ("pair_impl", ["alpha"], "impl", COVERAGE_ANCHOR), ("pair_plan", ["alpha"], "plan", SCOPE_ANCHOR))
    for name, members, phase, anchor in cases:
        sub = tmp_path / name
        sub.mkdir()
        transport = ScriptedTransport([ACCEPT_REPORT] if len(members) == 1 else None)
        r, repo, td = _reviewer(sub, transport, cfg_over={"review": POLICY_REVIEW})
        _review(r, repo, td, members, phase, "pipeline/demo/impl_report_v1.md" if phase == "impl" else "pipeline/demo/plan_v1.md")
        carrying = [c for c in transport.calls if anchor in c]
        assert len(carrying) == 1, (name, len(transport.calls), len(carrying))
        assert "Политика приёмки" in carrying[0]
        other = SCOPE_ANCHOR if anchor == COVERAGE_ANCHOR else COVERAGE_ANCHOR
        assert not any(other in c or COVERAGE_EXEC_ANCHOR in c for c in transport.calls)


def test_template_rev_is_bumped_together_with_the_policy_snapshot():
    """Хэши GOLDEN_POLICY сняты при версии шаблонов GOLDEN_TEMPLATE_REV: меняешь тексты политик — бампай обе версии (иначе раунды
    дуэта, оплаченные по старому тексту, подхватятся после `--resume`)."""
    assert duo.PROMPT_TEMPLATE_REV == GOLDEN_TEMPLATE_REV
