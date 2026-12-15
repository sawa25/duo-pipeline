"""Н47 (ключ кэша раундов дуэта): модель/effort/драйвер, версия шаблонов, политика доступа и состояние дерева.

Кэш завершённых раундов R1–R3 живёт между остановкой (квота/транспорт) и `--resume`. Раньше ключ не знал про
назначения участников и рабочее дерево: смена модели или правка кода между остановкой и продолжением подхватывала
чужие раунды. Здесь — отпечаток дерева (`tree_fingerprint`) и поля ключа (`_rounds_key`)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tests.unit.test_duo_fieldfix10 import _duo_td, _Flaky
from tests.unit.test_duo_pipev3 import ScriptedTransport, _init_repo, _review, duo

ARTS = "pipeline/demo"


def _fp(repo: Path, arts: str = ARTS) -> str | None:
    return duo.tree_fingerprint(repo, arts)


# --- tree_fingerprint ---------------------------------------------------------------------------


def test_fingerprint_is_stable_and_follows_tracked_changes(tmp_path: Path):
    repo = _init_repo(tmp_path)
    base = _fp(repo)
    assert base and _fp(repo) == base                                    # детерминирован
    (repo / "README.md").write_text("изменено", encoding="utf-8")
    changed = _fp(repo)
    assert changed and changed != base                                   # правка отслеживаемого файла
    (repo / "README.md").write_text("hello", encoding="utf-8")
    assert _fp(repo) == base                                             # вернули как было — тот же отпечаток


def test_fingerprint_sees_untracked_content_not_only_names(tmp_path: Path):
    repo = _init_repo(tmp_path)
    (repo / "new.py").write_text("aaaa", encoding="utf-8")
    first = _fp(repo)
    (repo / "new.py").write_text("bbbb", encoding="utf-8")               # то же имя и размер, другое содержимое
    assert _fp(repo) != first


def test_fingerprint_ignores_artifacts_dir_but_not_neighbours(tmp_path: Path):
    repo = _init_repo(tmp_path)
    (repo / "pipeline" / "demo").mkdir(parents=True)
    (repo / "pipeline" / "demo" / "state.json").write_text("{}", encoding="utf-8")
    base = _fp(repo)
    (repo / "pipeline" / "demo" / "state.json").write_text('{"n": 1}', encoding="utf-8")
    (repo / "pipeline" / "demo" / "orchestrator.log").write_text("x", encoding="utf-8")
    assert _fp(repo) == base                                             # артефакты серии меняются на каждом шаге
    (repo / "pipeline" / "other.md").write_text("чужой", encoding="utf-8")
    assert _fp(repo) != base                                             # сосед того же каталога — часть дерева


def test_fingerprint_exclude_is_literal_not_a_glob(tmp_path: Path):
    """Каталог артефактов с `[`/`*` в имени исключается буквально — не как маска, затрагивающая соседей."""
    repo = _init_repo(tmp_path)
    (repo / "pipeline" / "d[e]mo").mkdir(parents=True)
    (repo / "pipeline" / "demo").mkdir(parents=True)
    (repo / "pipeline" / "d[e]mo" / "a.md").write_text("1", encoding="utf-8")
    (repo / "pipeline" / "demo" / "b.md").write_text("1", encoding="utf-8")
    base = _fp(repo, "pipeline/d[e]mo")
    (repo / "pipeline" / "d[e]mo" / "a.md").write_text("2", encoding="utf-8")
    assert _fp(repo, "pipeline/d[e]mo") == base                          # исключили именно его
    (repo / "pipeline" / "demo" / "b.md").write_text("2", encoding="utf-8")
    assert _fp(repo, "pipeline/d[e]mo") != base                          # `d[e]mo` как маска «demo» — НЕ исключает


def test_fingerprint_handles_odd_names_symlinks_and_fifo(tmp_path: Path):
    repo = _init_repo(tmp_path)
    (repo / "с пробелом и\nпереводом.txt").write_text("1", encoding="utf-8")
    (repo / "link").symlink_to("README.md")
    os.mkfifo(repo / "pipe")                                             # git FIFO не перечисляет — читать нечего
    first = _fp(repo)
    assert first                                                         # не повис на FIFO, отпечаток есть
    (repo / "link").unlink()
    (repo / "link").symlink_to("other-target")                           # ссылка хэшируется по тексту, без перехода
    assert _fp(repo) != first


def test_fingerprint_unavailable_for_big_file_big_diff_and_non_repo(tmp_path: Path, monkeypatch):
    repo = _init_repo(tmp_path)
    (repo / "big.bin").write_bytes(b"x" * 64)
    monkeypatch.setattr(duo, "TREE_FP_MAX_FILE", 10)
    assert _fp(repo) is None                                             # неотслеживаемый файл крупнее потолка
    monkeypatch.undo()
    (repo / "big.bin").unlink()
    (repo / "README.md").write_text("y" * 100, encoding="utf-8")
    monkeypatch.setattr(duo, "TREE_FP_MAX_DIFF", 10)
    assert _fp(repo) is None                                             # дифф отслеживаемых крупнее потолка
    monkeypatch.undo()
    plain = tmp_path / "plain"
    plain.mkdir()
    assert duo.tree_fingerprint(plain, ARTS) is None                     # не git-репозиторий


def test_fingerprint_streams_large_files_without_loading_them(tmp_path: Path, monkeypatch):
    repo = _init_repo(tmp_path)
    (repo / "data.bin").write_bytes(os.urandom(300_000))
    monkeypatch.setattr(duo, "TREE_FP_CHUNK", 4096)                      # много блоков: потоковый путь отработал
    a = _fp(repo)
    assert a and _fp(repo) == a


# --- _rounds_key --------------------------------------------------------------------------------


def _key(rv, **over) -> str:
    A, B = duo.load_member(rv.cfg, "alpha"), duo.load_member(rv.cfg, "beta")
    args = {"phase": "plan", "artifact_rel": "pipeline/demo/plan_v1.md", "task_text": "текст", "rounds": 3,
            "rejected": "", "errata": "", "pack": None, "artifacts_rel": ARTS, **over}
    return rv._rounds_key(args["phase"], args["artifact_rel"], args["task_text"], A, B, args["rounds"],
                          args["rejected"], args["errata"], args["pack"], args["artifacts_rel"])


def _rv(tmp_path: Path, **cfg_over):
    repo, td, cfg = _duo_td(tmp_path)
    (repo / "pipeline" / "demo").mkdir(parents=True, exist_ok=True)
    (repo / "pipeline" / "demo" / "plan_v1.md").write_text("план\n", encoding="utf-8")
    cfg.update(cfg_over)
    return repo, duo.DuoReviewer(cfg, ScriptedTransport(), td, repo)


def test_key_changes_with_model_effort_templates_access_and_tree(tmp_path: Path, monkeypatch):
    repo, rv = _rv(tmp_path)
    base = _key(rv)
    assert _key(rv) == base                                              # детерминирован

    rv.cfg["models"] = {"reviewer": "haiku"}                             # другая модель проверяющего
    assert _key(rv) != base
    rv.cfg.pop("models")
    assert _key(rv) == base

    rv.cfg["effort"] = {rv.cfg["model"]: "high"}                         # другой effort
    assert _key(rv) != base
    rv.cfg.pop("effort")

    monkeypatch.setattr(duo, "PROMPT_TEMPLATE_REV", duo.PROMPT_TEMPLATE_REV + 1)   # правка шаблонов раундов
    assert _key(rv) != base
    monkeypatch.undo()
    monkeypatch.setattr(duo, "ROUNDS_KEY_VERSION", duo.ROUNDS_KEY_VERSION - 1)     # кэш по старому алгоритму
    assert _key(rv) != base
    monkeypatch.undo()

    (repo / "code.py").write_text("x = 1\n", encoding="utf-8")           # дерево вне каталога артефактов
    assert _key(rv) != base


def test_key_identity_follows_profile_binding(tmp_path: Path):
    """Профиль привязал алиас к другой реальной модели — ключ другой (раньше смена модели внутри CLI не замечалась)."""
    cdir = tmp_path / "claude-cfg"
    cdir.mkdir()
    (cdir / "settings.json").write_text(json.dumps({"env": {"ANTHROPIC_DEFAULT_SONNET_MODEL": "m-one"}}),
                                        encoding="utf-8")
    _repo, rv = _rv(tmp_path, model="sonnet")
    rv.cfg["claude_config_dir"] = str(cdir)
    one = _key(rv)
    (cdir / "settings.json").write_text(json.dumps({"env": {"ANTHROPIC_DEFAULT_SONNET_MODEL": "m-two"}}),
                                        encoding="utf-8")
    assert _key(rv) != one


def test_key_unbound_alias_warns_once_and_is_documented(tmp_path: Path):
    _repo, rv = _rv(tmp_path, model="sonnet")
    sig = rv._assign_sig("alpha")
    assert sig["identity"] is None and sig["driver"] == "claude"
    _key(rv)
    _key(rv)
    log = (rv.task_dir / "orchestrator.log").read_text(encoding="utf-8")
    assert log.count("не определена профилем claude") == 1               # предупреждение один раз на алиас


def test_key_is_unique_when_tree_fingerprint_unavailable(tmp_path: Path, monkeypatch):
    _repo, rv = _rv(tmp_path)
    monkeypatch.setattr(duo, "tree_fingerprint", lambda *_a, **_k: None)
    assert _key(rv) != _key(rv)                                          # кэш не переиспользуется
    assert "отпечаток рабочего дерева недоступен" in (rv.task_dir / "orchestrator.log").read_text(encoding="utf-8")


def test_key_routed_plan_assignment_and_access_participate(tmp_path: Path):
    _repo, rv = _rv(tmp_path)
    base = _key(rv)
    asg = {"driver": "agy", "profile": None, "model": "slug-a", "effort": "high", "style": "persona",
           "resolved": {"model": "slug-a", "level": "high"}}
    rv.routing = {"assignments": {"reviewer:alpha": dict(asg), "reviewer:beta": dict(asg)},
                  "access": {"agy_reviewer": "files"}}
    routed = _key(rv)
    assert routed != base
    rv.routing["assignments"]["reviewer:beta"]["model"] = "slug-b"
    assert _key(rv) != routed                                            # модель одного участника — другой ключ
    rv.routing["assignments"]["reviewer:beta"]["model"] = "slug-a"
    assert _key(rv) == routed
    rv.routing["access"] = {"agy_reviewer": "none"}
    assert _key(rv) != routed                                            # политика доступа
    rv.routing["assignments"].pop("reviewer:beta")
    assert _key(rv) not in (routed, base)                                # нет назначения — отдельное состояние ключа


# --- сквозное: остановка по квоте → правка дерева → resume ---------------------------------------


def test_resume_does_not_reuse_rounds_after_worktree_change(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(duo.time, "sleep", lambda s: None)
    repo, td, cfg = _duo_td(tmp_path)
    t = _Flaky("Председатель консилиума")
    with pytest.raises(duo.QuotaExhaustedError):
        _review(tmp_path, repo, cfg, t, task_dir=td)
    assert {"r1", "r2", "r3"} <= set(duo.load_json(td / "transcripts" / duo.ROUNDS_CACHE_NAME))
    (repo / "changed_between_stop_and_resume.py").write_text("print(1)\n", encoding="utf-8")
    t.broken = False
    before = len(t.calls)
    _v, _c, tel = _review(tmp_path, repo, cfg, t, task_dir=td)
    assert "rounds_restored" not in tel and len(t.calls) - before == 7   # вход другой — честный полный цикл


def test_resume_reuses_rounds_when_only_artifacts_dir_changed(tmp_path: Path, monkeypatch):
    """state.json/логи серии меняются между остановкой и продолжением — это НЕ повод пересчитывать раунды."""
    monkeypatch.setattr(duo.time, "sleep", lambda s: None)
    repo, td, cfg = _duo_td(tmp_path)
    t = _Flaky("Председатель консилиума")
    with pytest.raises(duo.QuotaExhaustedError):
        _review(tmp_path, repo, cfg, t, task_dir=td)
    (repo / "pipeline" / "demo" / "state.json").write_text('{"halt": "quota"}', encoding="utf-8")
    t.broken = False
    before = len(t.calls)
    _v, _c, tel = _review(tmp_path, repo, cfg, t, task_dir=td)
    assert tel["rounds_restored"] == ["r1", "r2", "r3"] and len(t.calls) - before == 1

