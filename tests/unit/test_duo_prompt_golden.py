"""Золотые хэши промптов ревью (рефакторинг маршрутизации моделей по харнессам, критерий A1).

Хэши сняты с кода ДО правок маршрутизации: промпты legacy-путей (pair, duo R1/R2/R3/председатель, expert, gemini,
pair2) и повторных запросов (заглушка, пустое ревью) после рефакторинга обязаны совпасть ПОБАЙТОВО. Сбор — через
настоящий `DuoReviewer.review` на скриптованном транспорте; пути временного каталога нормализуются.

Если текст промпта правится осознанно — обнови GOLDEN (и `PROMPT_TEMPLATE_REV` в оркестраторе: ключ кэша раундов
должен измениться).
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


def collect(tmp_path: Path) -> dict[str, list[str]]:
    """Сценарий → отсортированный список sha256 промптов (порядок вызовов дуэта зависит от потоков)."""
    out: dict[str, list[str]] = {}

    def run(name: str, transport, members, *, phase="plan", rel="pipeline/demo/plan_v1.md", agy_mode="",
            expect_error=None):
        sub = tmp_path / name
        sub.mkdir()
        r, repo, td = _reviewer(sub, transport, agy_mode=agy_mode)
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
    "duo_impl": [
        "3777bceb1e8605c42180e232e6674c2a08c3e6e31f9c8c6c807852dfbd94b046",
        "3b4d3ea136da25b2abb598e9a2c260ca5b5cce83a2b8e42d08ac3cac33ff6485",
        "62d74361d88991ec3a4e7bb3a16c887bee414c001ed2aca053ca0be7eabb2f62",
        "89241f63de720268bc9c31a2d3682b834fbe99be9a91540fd3553777ed55f7f6",
        "898cfdfc219ef4c75ad96cecc5e8cd6349d6522749b89567d6aff19dd8ba1fb7",
        "d0088c31c57d4396ce51506ec5b20bd8c3fe6fd415832fbcc38953196dbcb522",
        "d0088c31c57d4396ce51506ec5b20bd8c3fe6fd415832fbcc38953196dbcb522",
    ],
    "pair_plan": [
        "d9da7d3db1f57f07b9fb67c8ca4f12eb9f31fd176d064b74015e70c0d76239b4",
    ],
    "pair_impl": [
        "d8aa1ce16642a4150a01649bf6aac8f95ba6268c63961d4137b5b0bb94704569",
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
    "expert_impl": [
        "bea9e3dea5b7dac9a79c90c7d9b96cb610b09a50487e9b25d145f24514389e88",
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
    "gemini_impl": [
        "cfd80d888ceec0121cccc6c3b75ef042e890f36fbe6c49e3dc1dea5f37d72a0b",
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
    "pair2_impl": [
        "1196af1c41e9187653aea69099116d4e77ca19e73a3afeb6c189d310b07c3ba3",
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
