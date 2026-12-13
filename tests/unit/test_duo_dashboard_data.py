"""Дашборд: данные (обзор серий, журнал вызовов, матрица моделей, блокировки, сохранение).

Что фиксируют тесты:
  * «жива ли серия» определяется по /proc/locks БЕЗ flock (подмена flock на исключение не мешает);
  * обзор: режим, состояние, фаза/последняя строка лога, время старта и затраченное, деньги и токены по моделям
    из журнала вызовов, запасной источник для старых серий (строки МОДЕЛИ), битый проект не валит остальные;
  * блокировка ровно тех персонажей, которые используют активные серии (running/starting/dead и halted, которые
    надзор возобновит сам); исполнитель закреплён в серии и не блокируется, пока не закреплён у живой;
  * сохранение: валидация, всё-или-ничего, слияние с существующим файлом, битый файл не затирается,
    результат читает load_config оркестратора.
Без claude и сети; реестр/конфиг/состояние — только во временных каталогах (XDG из conftest).
"""

from __future__ import annotations

import fcntl
import json
import os
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

import dashboard_data as dd
from tests.unit.test_duo_pipev3 import duo

T = 1_800_000_000.0                                    # фиксированное «сейчас» для расчёта времени

TOOL = {
    "model": "sonnet",
    "models": {"executor": "sonnet", "reviewer": "opus", "chairman": "sonnet", "socrates2": "sonnet"},
    "effort": {"opus": "high"},
    "model_expect": {"opus": "glm-5.4", "sonnet": "glm-5.3", "haiku": "glm-5.3-flash"},
    "duo": {"members_plan": ["socrates2", "feynman2"], "members_impl": ["torvalds2", "meadows2"], "rounds": 3},
    "pair": {"reviewer_plan": "feynman2", "reviewer_impl": "torvalds2"},
    "solo": {"model": "haiku"},
    "supervisor": {"auto_resume": True, "auto_resume_kinds": ["transport", "crash"]},
}


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts).isoformat(timespec="seconds")


def wjson(path: Path, data) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


@pytest.fixture
def env(tmp_path: Path):
    prof = tmp_path / "prof"
    wjson(prof / "settings.json", {"env": {
        "ANTHROPIC_DEFAULT_OPUS_MODEL": "glm-5.4[1m]", "ANTHROPIC_DEFAULT_SONNET_MODEL": "glm-5.3[1m]",
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": "glm-5.3-flash[1m]", "ANTHROPIC_AUTH_TOKEN": "секрет-не-показывать"}})
    tool = wjson(tmp_path / "tool.json", {**TOOL, "claude_config_dir": str(prof)})
    cfg = {"_config_path": str(tool)}
    e = SimpleNamespace(tmp=tmp_path, tool=tool, cfg=cfg, held=[], repos={})
    e.data = dd.Data(duo, cfg, now=lambda: T)
    yield e
    for f in e.held:
        f.close()


def add_project(env, name: str = "alpha", project_layer: dict | None = None, **top) -> Path:
    repo = env.tmp / name
    repo.mkdir(exist_ok=True)
    if project_layer is not None:
        wjson(repo / ".duo" / "config.json", project_layer)
    env.repos[name] = repo
    duo.save_projects([*duo.load_projects(), repo])
    return repo


def add_series(repo: Path, task: str, *, phase="plan", mode="pair", log: str = "", age: float = 5.0,
               created_ago: float = 3600.0, **extra) -> Path:
    td = repo / "pipeline" / task
    (td / "transcripts").mkdir(parents=True, exist_ok=True)
    st = {"task": task, "phase": phase, "spent_usd": 1.5, "created": iso(T - created_ago),
          "state_updated_at": T - age, "verdicts": [], "executor_model": "sonnet", **extra}
    if mode:
        st["mode"] = mode
    wjson(td / "state.json", st)
    (td / "orchestrator.log").write_text(log or "[10:00:00] старт\n[10:05:00] идёт ревью\n", encoding="utf-8")
    return td


def hold(env, td: Path) -> None:
    f = open(td / ".lock", "w")
    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    env.held.append(f)


def locked_keys(env) -> set[str]:
    return {r["key"] for r in env.data.models()["rows"] if r["locked"]}


# --- passive lock probe ----------------------------------------------------------------------------------


def test_lock_holder_detects_held_lock_without_flock(tmp_path: Path, monkeypatch):
    td = tmp_path / "t"
    td.mkdir()
    assert dd.lock_holder(td) == (False, None)                       # файла .lock нет
    (td / ".lock").write_text("", encoding="utf-8")
    assert dd.lock_holder(td) == (False, None)                       # файл есть, никто не держит
    f = open(td / ".lock", "w")
    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        def boom(*a, **k):
            raise AssertionError("панель взяла flock")
        monkeypatch.setattr(fcntl, "flock", boom)
        assert dd.lock_holder(td) == (True, os.getpid())             # без единого вызова flock
    finally:
        monkeypatch.undo()
        f.close()
    assert dd.lock_holder(td) == (False, None)


def _fake_locks(tmp_path: Path, td: Path, *, pid: int, dev: str | None = None, kind="WRITE", waiter=False) -> str:
    st = os.stat(td / ".lock")
    dev = dev or f"{os.major(st.st_dev):x}:{os.minor(st.st_dev):x}"
    arrow = "-> " if waiter else ""
    p = tmp_path / "locks"
    p.write_text(f"3: {arrow}FLOCK  ADVISORY  {kind} {pid} {dev}:{st.st_ino} 0 EOF\n", encoding="utf-8")
    return str(p)


def test_lock_holder_ignores_readers_waiters_and_foreign_inodes(tmp_path: Path):
    td = tmp_path / "t"
    td.mkdir()
    (td / ".lock").write_text("", encoding="utf-8")
    assert dd.lock_holder(td, _fake_locks(tmp_path, td, pid=4242)) == (True, 4242)
    assert dd.lock_holder(td, _fake_locks(tmp_path, td, pid=4242, kind="READ")) == (False, None)
    assert dd.lock_holder(td, _fake_locks(tmp_path, td, pid=4242, waiter=True)) == (False, None)
    assert dd.lock_holder(td, str(tmp_path / "нет-такого-файла")) == (None, None)
    junk = tmp_path / "junk"
    junk.write_text("мусор\n3: FLOCK ADVISORY WRITE x y\n3: FLOCK ADVISORY WRITE 1 a:b\n", encoding="utf-8")
    assert dd.lock_holder(td, str(junk)) == (False, None)


def test_lock_holder_loose_inode_match_needs_open_file(tmp_path: Path):
    td = tmp_path / "t"
    td.mkdir()
    (td / ".lock").write_text("", encoding="utf-8")
    other_dev = _fake_locks(tmp_path, td, pid=os.getpid(), dev="ff:ff")        # устройство не сошлось (как на btrfs)
    assert dd.lock_holder(td, other_dev) == (False, None)                      # файл у процесса НЕ открыт
    f = open(td / ".lock", "w")
    try:
        assert dd.lock_holder(td, other_dev) == (True, os.getpid())            # открыт — совпадение принято
    finally:
        f.close()


def test_data_alive_falls_back_to_orchestrator_probe_without_proc_locks(tmp_path: Path, monkeypatch):
    d = dd.Data(duo, {}, proc_locks=str(tmp_path / "нет"))
    td = tmp_path / "t"
    td.mkdir()
    (td / ".lock").write_text("", encoding="utf-8")
    monkeypatch.setattr(duo, "lock_held", lambda p: True)
    assert d.alive(td) == (True, None)


# --- чтение файлов ------------------------------------------------------------------------------------------


def test_tail_lines_edge_cases(tmp_path: Path):
    assert dd.tail_lines(tmp_path / "нет") == []
    p = tmp_path / "log"
    p.write_bytes("a\n\n   \nb\nпоследняя без перевода".encode())
    assert dd.tail_lines(p) == ["a", "b", "последняя без перевода"]
    assert dd.tail_lines(p, n=1) == ["последняя без перевода"]
    p.write_bytes(b"\xff\xfe bad bytes\nok\n")
    assert dd.tail_lines(p)[-1] == "ok"
    big = tmp_path / "big"
    big.write_text("\n".join(f"строка {i} " + "я" * 50 for i in range(5000)) + "\n", encoding="utf-8")
    got = dd.tail_lines(big, n=3, max_bytes=2000)
    assert got[-1].startswith("строка 4999") and len(got) == 3
    assert all(g.startswith("строка ") for g in got)                 # оборванная первая строка хвоста отброшена


MODELS_LINE = ("[12:26:40] МОДЕЛИ: исполнитель: sonnet → glm-5.3[1m]; ревьюер feynman2: opus → glm-5.4[1m], "
               "effort high; ревьюер torvalds2: opus → glm-5.4[1m], effort high; председатель: sonnet")


def test_parse_models_log(tmp_path: Path):
    p = tmp_path / "orchestrator.log"
    p.write_text("[1] прочее\n" + MODELS_LINE + "\n" + MODELS_LINE + "\n", encoding="utf-8")
    got = dd.parse_models_log(p)
    assert [(e["who"], e["alias"], e["model"], e["effort"]) for e in got] == [
        ("исполнитель", "sonnet", "glm-5.3", ""), ("ревьюер feynman2", "opus", "glm-5.4", "high"),
        ("ревьюер torvalds2", "opus", "glm-5.4", "high"), ("председатель", "sonnet", "", "")]   # без повторов
    assert dd.parse_models_log(tmp_path / "нет") == []


def test_aggregate_ledger_models_roles_and_failures():
    rows = [
        {"role": "reviewer", "persona": "feynman2", "alias": "opus", "model": "glm-5.4[1m]", "ok": True,
         "cost_usd": 0.75, "wall_ms": 2000, "epoch": 100.0,
         "models": {"glm-5.4": {"in": 900, "out": 150, "cache_read": 4000, "cache_write": 300, "cost_usd": 0.7},
                    "glm-5.3-flash": {"in": 100, "out": 50, "cache_read": 0, "cache_write": 0, "cost_usd": 0.05}}},
        {"role": "executor", "persona": "", "alias": "sonnet", "model": "glm-5.3", "ok": False, "cost_usd": 0.3,
         "wall_ms": 1000, "epoch": 50.0, "models": {}},                       # оборванный вызов: только цена
        {"role": "chairman", "alias": "sonnet", "model": "glm-5.3", "ok": True, "cost_usd": 0.1, "epoch": 200.0,
         "models": {"glm-5.3[1m]": {"in": 10, "out": 5, "cost_usd": 0.1}}},
    ]
    a = dd.aggregate_ledger(rows)
    assert a["calls"] == 3 and a["failed"] == 1 and a["cost_usd"] == 1.15 and a["wall_sec"] == 3.0
    assert a["tokens"] == {"in": 1010, "out": 205, "cache_read": 4000, "cache_write": 300}
    assert (a["first_at"], a["last_at"]) == (50.0, 200.0)
    by = {m["model"]: m for m in a["models"]}
    assert set(by) == {"glm-5.4", "glm-5.3-flash", "glm-5.3"}
    assert by["glm-5.4"]["aliases"] == ["opus"] and by["glm-5.4"]["roles"] == {"feynman2": 1}
    assert by["glm-5.3"]["calls"] == 2 and by["glm-5.3"]["failed"] == 1 and by["glm-5.3"]["cost_usd"] == 0.4
    roles = {r["role"]: r for r in a["roles"]}
    assert roles["feynman2"]["cost_usd"] == 0.75 and roles["feynman2"]["models"] == ["glm-5.4", "glm-5.3-flash"]
    assert a["models"][0]["model"] == "glm-5.4"                              # по убыванию цены


def test_ledger_summary_cache_follows_file_changes(tmp_path: Path):
    p = tmp_path / "_usage.jsonl"
    assert dd.ledger_summary(p) is None
    p.write_text(json.dumps({"role": "executor", "cost_usd": 1.0, "models": {}}) + "\n", encoding="utf-8")
    assert dd.ledger_summary(p)["calls"] == 1
    with open(p, "a", encoding="utf-8") as f:
        f.write("{оборванная строка\n" + json.dumps({"role": "executor", "cost_usd": 2.0, "models": {}}) + "\n")
    assert dd.ledger_summary(p)["calls"] == 2 and dd.ledger_summary(p)["cost_usd"] == 3.0   # битая строка пропущена


# --- обзор ---------------------------------------------------------------------------------------------------------


USAGE_ROW = {"role": "executor", "persona": "", "alias": "sonnet", "model": "glm-5.3", "ok": True, "cost_usd": 0.5,
             "wall_ms": 60000, "epoch": T - 100,
             "models": {"glm-5.3": {"in": 100, "out": 20, "cache_read": 1000, "cache_write": 10, "cost_usd": 0.5}}}


def test_overview_series_fields_time_and_money(env):
    repo = add_project(env)
    live = add_series(repo, "live", phase="impl", mode="duo", created_ago=7200,
                      log="[12:00:00] IMPL: исполнитель правит\n[12:07:00] PLAN ревью #2 (rev002)\n",
                      inflight={"step": "impl_v1", "at": "12:06:00"})
    hold(env, live)
    (live / "transcripts" / "_usage.jsonl").write_text(json.dumps(USAGE_ROW) + "\n", encoding="utf-8")
    done = add_series(repo, "finished", phase="done", mode="pair", created_ago=7200, age=100,
                      waiting_since=T - 3600, spent_usd=4.0, budget_extra_usd=5.0, plan_iteration=1, impl_iteration=2)
    old = add_series(repo, "legacy", phase="solo", mode=None, age=200000, created_ago=300000,
                     log=MODELS_LINE + "\n[1] хвост\n")
    ov = env.data.overview()
    rows = {r["task"]: r for r in ov["series"]}
    assert [r["task"] for r in ov["series"]][0] == "live"                       # идущие — сверху
    lv = rows["live"]
    assert lv["kind"] == "running" and lv["alive"] and lv["pid"] == os.getpid() and lv["mode"] == "duo"
    assert lv["phase"] == "impl" and lv["last_line"] == "[12:07:00] PLAN ревью #2 (rev002)"
    assert lv["inflight"] == {"kind": "executor", "what": "impl_v1", "since": "12:06:00"}
    assert lv["live"] is True and lv["elapsed_sec"] == 7200 and lv["started_at"] == T - 7200   # до «сейчас»
    assert lv["usage"]["calls"] == 1 and lv["usage"]["tokens"]["out"] == 20
    assert lv["usage"]["models"][0]["model"] == "glm-5.3" and lv["usage"]["coverage"] == 0.333
    assert lv["models_log"] == []                                                # есть журнал — лог не нужен
    dn = rows["finished"]
    assert dn["kind"] == "done" and dn["live"] is False and dn["elapsed_sec"] == 3600   # до waiting_since
    assert dn["budget_usd"] == duo.DEFAULTS["limits"]["budget_usd"] + 5.0 and dn["usage"] is None
    assert dn["plan_iteration"] == 1 and dn["impl_iteration"] == 2
    lg = rows["legacy"]
    assert lg["mode"] == "solo" and lg["mode_inferred"] is True and lg["usage"] is None
    assert [e["model"] for e in lg["models_log"]][:2] == ["glm-5.3", "glm-5.4"]
    assert ov["totals"]["series"] == 3 and ov["totals"]["running"] == 1
    assert ov["totals"]["tokens"]["out"] == 20 and ov["totals"]["spent_usd"] == round(1.5 + 4.0 + 1.5, 4)


def test_overview_halt_dead_and_idle_states(env):
    repo = add_project(env)
    add_series(repo, "halt", phase="needs_human", mode="pair",
               halt={"kind": "transport", "cause": "quota", "at": iso(T - 60), "resumable": True})
    add_series(repo, "dead", phase="impl", age=4000)
    add_series(repo, "wait", phase="impl_pending", waiting_since=T - 600)
    rows = {r["task"]: r for r in env.data.overview()["series"]}
    assert rows["halt"]["kind"] == "halted" and rows["halt"]["halt"] == {"kind": "transport", "cause": "quota"}
    assert rows["dead"]["kind"] == "dead" and rows["wait"]["kind"] == "idle"
    assert rows["wait"]["elapsed_sec"] == 3000                                   # 3600 с жизни − 600 с ожидания


def test_overview_survives_broken_projects_and_garbage(env):
    good = add_project(env, "good")
    add_series(good, "ok")
    (good / "pipeline" / "bad").mkdir()
    (good / "pipeline" / "bad" / "state.json").write_text("{не json", encoding="utf-8")
    (good / "pipeline" / "list").mkdir()
    (good / "pipeline" / "list" / "state.json").write_text("[]", encoding="utf-8")
    broken = add_project(env, "broken")
    (broken / ".duo").mkdir()
    (broken / ".duo" / "config.json").write_text("{плохой json", encoding="utf-8")
    gone = env.tmp / "gone"
    duo.save_projects([*duo.load_projects(), gone])
    ov = env.data.overview()
    assert [r["task"] for r in ov["series"]] == ["ok"]
    errs = {e["project"]: e["error"] for e in ov["errors"]}
    assert errs[str(gone)] == "каталога нет" and "некорректный JSON" in errs[str(broken)]


def test_series_executor_pinned_by_flag_differs_from_current_setting(env):
    """Случай «в настройках везде 5.3, а серия работала на 5.4»: исполнитель закреплён флагом запуска, и
    дашборд говорит об этом прямо, а не только суммой по моделям."""
    repo = add_project(env)
    add_series(repo, "byflag", phase="done", mode="pair", executor_model="opus", executor_model_source="flag")
    add_series(repo, "old", phase="done", mode="duo", executor_model="opus")                 # без признака источника
    add_series(repo, "same", phase="done", mode="pair", executor_model="sonnet", executor_model_source="config")
    add_series(repo, "solo1", phase="done", mode="solo", executor_model="haiku")
    add_series(repo, "solo2", phase="done", mode="solo", executor_model="opus", executor_model_source="flag")
    rows = {r["task"]: r["executor"] for r in env.data.overview()["series"]}
    assert rows["byflag"] == {"alias": "opus", "label": "glm-5.4 (opus)", "source": "flag", "configured": "sonnet",
                              "configured_label": "glm-5.3 (sonnet)", "differs": True}
    assert rows["old"]["differs"] and rows["old"]["source"] == ""                             # у старой серии — сравнение
    assert not rows["same"]["differs"] and not rows["solo1"]["differs"]                       # solo.model = haiku
    assert rows["solo2"]["differs"] and rows["solo2"]["configured"] == "haiku"
    add_series(repo, "none", phase="plan", mode="pair", executor_model="")
    assert next(r for r in env.data.overview()["series"] if r["task"] == "none")["executor"] is None


def test_models_lists_unfinished_series_pinned_to_another_executor(env):
    repo = add_project(env)
    add_series(repo, "hist", phase="done", mode="pair", executor_model="opus", executor_model_source="flag")
    add_series(repo, "wait", phase="impl_pending", mode="pair", executor_model="opus", executor_model_source="flag",
               waiting_since=T - 600)
    add_series(repo, "fine", phase="impl_pending", mode="pair", executor_model="sonnet", waiting_since=T - 600)
    pinned = env.data.models()["executor_pinned_other"]
    assert [(x["task"], x["alias"], x["configured"], x["source"], x["kind"]) for x in pinned] == [
        ("wait", "opus", "sonnet", "flag", "idle")]                                           # завершённые — история
    assert pinned[0]["label"] == "glm-5.4 (opus)" and pinned[0]["configured_label"] == "glm-5.3 (sonnet)"
    rows = {r["key"]: r for r in env.data.models()["rows"]}
    assert "--executor-model" in rows["models.executor"]["note"] and "--executor-model" in rows["solo.model"]["note"]


def test_expert_series_row_executor_budget_and_no_model_locks(env):
    """Режим expert (agy): режим показывается как есть, исполнитель — slug из `agy models` против имени в
    настройке (без регистра и разделителей), бюджет без лимита не рисуется, claude-настройки серию не блокируют."""
    repo = add_project(env)
    ok = add_series(repo, "x1", phase="impl", mode="expert", executor_model="gemini-4-neon-high",
                    executor_model_source="config")
    add_series(repo, "x2", phase="done", mode="expert", executor_model="gemini-4-carbon-high",
               executor_model_source="flag")
    hold(env, ok)
    rows = {r["task"]: r for r in env.data.overview()["series"]}
    assert rows["x1"]["mode"] == "expert" and not rows["x1"]["mode_inferred"]
    assert rows["x1"]["budget_usd"] == 0.0                                       # expert.budget_usd = null — без лимита
    assert rows["x1"]["executor"] == {"alias": "gemini-4-neon-high", "label": "gemini-4-neon-high",
                                      "source": "config", "configured": "Gemini 4 Neon",
                                      "configured_label": "Gemini 4 Neon (high)", "differs": False}
    assert rows["x2"]["executor"]["differs"] and rows["x2"]["executor"]["source"] == "flag"
    # уровень зашит в slug: настройка expert.executor.effort после старта серии на неё не влияет — расхождение видно
    add_series(repo, "x3", phase="impl", mode="expert", executor_model="gemini-4-neon-low", executor_model_source="config")
    assert {r["task"]: r for r in env.data.overview()["series"]}["x3"]["executor"]["differs"]
    assert locked_keys(env) == set()                                             # идущая expert-серия моделей claude не держит
    # ключи режима — свои (`expert.<роль>.<поле>`): незакреплённый исполнитель держит и модель, и effort; у закреплённого
    # серией slug модель свободна, а effort — только если уровень зашит в slug (`…-high`: конфиг на него не влияет);
    # slug без уровня (GLM, Claude) получает effort флагом на каждом вызове — правка действует на живую серию
    own = {f"expert.{r}.{f}" for r in ("executor", "reviewer") for f in ("model", "effort")}
    assert env.data.used_keys({}, {}, "expert", {"executor_model": ""}, "running") == own
    assert env.data.used_keys({}, {}, "expert", {"executor_model": "gemini-4-neon-high"}, "running") \
        == own - {"expert.executor.model", "expert.executor.effort"}
    assert env.data.used_keys({}, {}, "expert", {"executor_model": "claude-opus-5-5-thinking"}, "running") \
        == own - {"expert.executor.model"}
    # ключ, который серия берёт из СВОЕГО проектного слоя, правка машинного слоя не затрагивает
    keys = env.data.used_keys({}, {"expert": {"reviewer": {"model": "X"}}}, "expert", {"executor_model": "z"}, "running")
    assert "expert.reviewer.model" not in keys and "expert.reviewer.effort" in keys


def test_gemini_series_row_has_its_own_budget_and_executor_comparison(env):
    """Режим gemini — тот же транспорт agy, что у expert, но свои настройки: бюджет и исполнитель берутся из секции
    `gemini`, а не expert; режим показывается как есть и моделей claude не блокирует."""
    repo = add_project(env, project_layer={"expert": {"budget_usd": 50},
                                           "gemini": {"budget_usd": 7, "executor": {"effort": "medium"}}})
    ok = add_series(repo, "g1", phase="impl", mode="gemini", executor_model="gemini-4-neon-medium",
                    executor_model_source="config")
    add_series(repo, "g2", phase="impl", mode="gemini", executor_model="gemini-4-neon-high", executor_model_source="flag")
    hold(env, ok)
    rows = {r["task"]: r for r in env.data.overview()["series"]}
    assert rows["g1"]["mode"] == "gemini" and not rows["g1"]["mode_inferred"]
    assert rows["g1"]["budget_usd"] == 7.0                                       # gemini.budget_usd, а не expert.budget_usd
    assert rows["g1"]["executor"] == {"alias": "gemini-4-neon-medium", "label": "gemini-4-neon-medium",
                                      "source": "config", "configured": "Gemini 4 Neon",
                                      "configured_label": "Gemini 4 Neon (medium)", "differs": False}
    assert rows["g2"]["executor"]["differs"]                                     # slug high против настройки medium
    assert dd.Data.series_mode({"mode": "gemini"}) == ("gemini", False)
    assert dd.AGY_MODES == duo.AGY_MODES
    assert locked_keys(env) == set()                                             # идущая gemini-серия моделей claude не держит
    assert env.data.used_keys({}, {}, "gemini", {"executor_model": "gemini-4-neon-high"}, "running") == {
        "gemini.reviewer.model", "gemini.reviewer.effort"}                       # исполнитель закреплён со встроенным уровнем


def test_series_detail_has_log_tail_roles_and_verdicts(env):
    repo = add_project(env)
    log = "\n".join(f"[10:{i:02d}:00] строка {i}" for i in range(40)) + "\n"
    td = add_series(repo, "x", log=log, verdicts=[{"rev": "rev001_plan.md", "phase": "plan", "verdict": "ACCEPT"}],
                    stop_reason="причина")
    (td / "transcripts" / "_usage.jsonl").write_text(json.dumps(USAGE_ROW) + "\n", encoding="utf-8")
    d = env.data.series_detail(str(repo), "x")
    assert len(d["log_tail"]) == 30 and d["log_tail"][-1].endswith("строка 39")
    assert d["verdicts"][0]["verdict"] == "ACCEPT" and d["stop_reason"] == "причина"
    assert d["roles"][0]["role"] == "executor"
    assert env.data.series_detail(str(repo), "нет") is None and env.data.series_detail("/нет", "x") is None


# --- модели и блокировки ----------------------------------------------------------------------------------------


def test_models_matrix_rows_labels_sources_and_no_secrets(env):
    add_project(env)
    m = env.data.models()
    assert [x["alias"] for x in m["models"]] == ["opus", "sonnet", "haiku"]
    assert [x["label"] for x in m["models"]] == ["glm-5.4 (opus)", "glm-5.3 (sonnet)", "glm-5.3-flash (haiku)"]
    rows = {r["key"]: r for r in m["rows"]}
    assert list(rows)[:3] == ["solo.model", "models.executor", "models.chairman"] and list(rows)[-1] == "models.reviewer"
    for p in ("socrates2", "feynman2", "torvalds2", "meadows2"):
        assert f"models.{p}" in rows
    assert rows["models.feynman2"]["label"] == "Фейнман-2 (feynman2)"
    assert rows["models.feynman2"]["modes"] == {"pair": ["план"], "duo": ["план"]}
    assert rows["models.torvalds2"]["modes"] == {"pair": ["код"], "duo": ["код"]}
    assert rows["models.socrates2"]["modes"] == {"duo": ["план"]}
    assert rows["solo.model"]["modes"] == {"solo": []}
    f = rows["models.feynman2"]
    assert f["effective"] == "opus" and f["effective_label"] == "glm-5.4 (opus)" and f["effort"] == "high"
    assert f["source"] == "по умолчанию (общий ключ)" and f["value"] is None
    s = rows["models.socrates2"]
    assert s["effective"] == "sonnet" and s["source"] == "инструмент" and s["effort"] == ""
    assert rows["solo.model"]["effective"] == "haiku"
    assert "секрет-не-показывать" not in json.dumps(m, ensure_ascii=False)       # токены профиля наружу не идут


def test_models_matrix_user_layer_and_drift(env):
    add_project(env)
    wjson(duo._user_config_path(), {"models": {"feynman2": "sonnet"}, "solo": {"model": "sonnet"}})
    rows = {r["key"]: r for r in env.data.models()["rows"]}
    assert rows["models.feynman2"]["value"] == "sonnet" and rows["models.feynman2"]["source"] == "пользователь"
    assert rows["models.feynman2"]["effective"] == "sonnet" and rows["solo.model"]["effective"] == "sonnet"
    assert rows["models.feynman2"]["inherited"] == "opus"                         # куда вернётся «по умолчанию»
    # профиль стенда расходится с ожидаемым → drift
    wjson(Path(json.loads(env.tool.read_text())["claude_config_dir"]) / "settings.json",
          {"env": {"ANTHROPIC_DEFAULT_OPUS_MODEL": "glm-5.3[1m]"}})
    m = env.data.models()
    assert m["drift"] == ["glm-5.3 (opus)"]


def test_models_broken_user_layer_is_reported(env):
    add_project(env)
    p = duo._user_config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("{битый", encoding="utf-8")
    m = env.data.models()
    assert "некорректный JSON" in m["error"] and m["rows"] == []


def test_lock_running_pair_series_locks_only_its_personas(env):
    repo = add_project(env)
    td = add_series(repo, "p", phase="impl", mode="pair")
    hold(env, td)
    assert locked_keys(env) == {"models.feynman2", "models.torvalds2", "models.reviewer"}
    row = next(r for r in env.data.models()["rows"] if r["key"] == "models.torvalds2")
    assert row["locked_by"] == [{"project": "alpha", "project_path": str(repo), "task": "p", "mode": "pair",
                                 "kind": "running", "phase": "impl"}]


def test_lock_running_duo_locks_members_and_chairman_not_executor(env):
    repo = add_project(env)
    hold(env, add_series(repo, "d", phase="plan", mode="duo"))
    assert locked_keys(env) == {"models.socrates2", "models.feynman2", "models.torvalds2", "models.meadows2",
                                "models.chairman", "models.reviewer"}
    assert "models.executor" not in locked_keys(env) and "solo.model" not in locked_keys(env)


def test_lock_solo_pinned_vs_unpinned_executor(env):
    repo = add_project(env)
    td = add_series(repo, "s", phase="solo", mode="solo")                       # executor_model закреплён
    hold(env, td)
    assert locked_keys(env) == set()
    st = json.loads((td / "state.json").read_text())
    st.pop("executor_model")
    wjson(td / "state.json", st)
    assert locked_keys(env) == {"solo.model"}                                   # живая серия ещё не закрепила модель
    td2 = add_series(repo, "p", phase="plan", mode="pair", executor_model="")
    hold(env, td2)
    assert "models.executor" in locked_keys(env)


def test_lock_dead_series_without_pinned_executor_locks_executor_key(env):
    repo = add_project(env)
    add_series(repo, "gone", phase="plan", mode="pair", executor_model="", age=4000)   # умерла до закрепления модели
    assert locked_keys(env) == {"models.feynman2", "models.torvalds2", "models.reviewer", "models.executor"}


def test_lock_follows_series_state_kind(env):
    repo = add_project(env)
    add_series(repo, "done", phase="done", mode="duo")
    add_series(repo, "wait", phase="impl_pending", mode="duo", waiting_since=T - 600)
    assert locked_keys(env) == set()                                            # done и ждущая человека — не блокируют
    soft = {r["key"]: r["soft"] for r in env.data.models()["rows"]}
    assert soft["models.chairman"][0]["task"] == "wait" and soft["models.chairman"][0]["kind"] == "idle"
    add_series(repo, "dead", phase="impl", mode="pair", age=4000)               # умерла без остановки — надзор вернёт
    assert {"models.feynman2", "models.torvalds2"} <= locked_keys(env)
    add_series(repo, "fresh", phase="plan", mode="duo", age=2)                  # свежий state без процесса — старт
    assert "models.chairman" in locked_keys(env)


def test_lock_halted_only_when_supervisor_would_resume_it(env):
    repo = add_project(env)
    halt = {"kind": "transport", "cause": "quota", "at": iso(T - 60), "resumable": True}
    add_series(repo, "h", phase="needs_human", mode="pair", halt=halt)
    assert {"models.feynman2", "models.torvalds2"} <= locked_keys(env)           # transport авто-возобновляется
    add_series(repo, "h", phase="needs_human", mode="pair", halt={**halt, "kind": "limit"})
    assert locked_keys(env) == set()                                             # лимит — решение человека
    soft = {r["key"]: r["soft"] for r in env.data.models()["rows"]}
    assert soft["models.feynman2"][0]["kind"] == "halted"                        # …но предупреждение есть
    # надзор с выключенным auto_resume ничего не возобновит сам
    wjson(env.tool, {**json.loads(env.tool.read_text()), "supervisor": {"auto_resume": False}})
    add_series(repo, "h", phase="needs_human", mode="pair", halt=halt)
    assert locked_keys(env) == set()
    # давняя остановка — не шумим
    add_series(repo, "h", phase="needs_human", mode="pair", halt={**halt, "kind": "limit", "at": iso(T - 9 * 86400)})
    assert all(not r["soft"] for r in env.data.models()["rows"])


def test_lock_ignores_keys_owned_by_project_layer(env):
    repo = add_project(env, project_layer={"models": {"feynman2": "haiku"}})
    hold(env, add_series(repo, "p", phase="impl", mode="pair"))
    assert locked_keys(env) == {"models.torvalds2", "models.reviewer"}           # feynman2 берётся из проекта
    row = next(r for r in env.data.models()["rows"] if r["key"] == "models.feynman2")
    assert row["project_overrides"] == [{"project": "alpha", "value": "haiku"}] and not row["locked"]


def test_lock_persona_with_own_key_does_not_lock_reviewer_default(env):
    repo = add_project(env)
    wjson(env.tool, {**json.loads(env.tool.read_text()), "duo": {"members_plan": ["socrates2"],
                                                                 "members_impl": ["socrates2"], "rounds": 1}})
    hold(env, add_series(repo, "d", phase="plan", mode="duo"))
    assert locked_keys(env) == {"models.socrates2", "models.chairman"}          # socrates2 имеет свой ключ


def test_modes_view_lists_who_is_on_which_model(env):
    add_project(env)
    modes = env.data.models()["modes"]
    assert [(e["role"], e["label"]) for e in modes["solo"]] == [("исполнитель", "glm-5.3-flash (haiku)")]
    assert [e["role"] for e in modes["pair"]] == ["исполнитель", "Фейнман-2: план", "Торвальдс-2: код"]
    assert [e["role"] for e in modes["duo"]] == ["исполнитель", "Сократ-2: план", "Фейнман-2: план",
                                                 "Торвальдс-2: код", "Медоуз-2: код", "председатель"]
    assert modes["duo"][1]["label"] == "glm-5.3 (sonnet)" and modes["pair"][1]["effort"] == "high"
    assert [(e["role"], e["label"], e["effort"]) for e in modes["expert"]] == [
        ("исполнитель (agy)", "Gemini 4 Neon", "high"), ("проверяющий expert (agy)", "Claude Opus 5.5", "medium")]
    assert [(e["role"], e["key"], e["label"], e["effort"]) for e in modes["gemini"]] == [
        ("исполнитель (agy)", "gemini.executor.model", "Gemini 4 Neon", "high"),
        ("проверяющий carbon (agy)", "gemini.reviewer.model", "Gemini 4 Carbon", "high")]


# --- сохранение --------------------------------------------------------------------------------------------------------


def _user_file() -> Path:
    return duo._user_config_path()


def test_save_writes_user_layer_and_orchestrator_reads_it(env):
    add_project(env)
    code, out = env.data.save_models({"models.feynman2": "sonnet", "solo.model": "opus"})
    assert code == 200 and out["changed"] == ["models.feynman2", "solo.model"]
    assert json.loads(_user_file().read_text(encoding="utf-8")) == {"models": {"feynman2": "sonnet"},
                                                                    "solo": {"model": "opus"}}
    cfg = duo.load_config(env.tool, repo=None)                                   # то, что увидит следующий run
    assert duo.role_model(cfg, "reviewer", "feynman2") == "sonnet" and cfg["solo"]["model"] == "opus"
    assert duo.role_model(cfg, "reviewer", "torvalds2") == "opus"               # соседи не тронуты
    assert not [p for p in _user_file().parent.iterdir() if p.name != "config.json" and p.name != "projects.json"]


def test_save_merges_with_existing_keys_and_none_resets(env):
    add_project(env)
    wjson(_user_file(), {"_comment": "моё", "models": {"torvalds2": "haiku"}, "parallel": {"isolate_cgroup": True}})
    assert env.data.save_models({"models.feynman2": "sonnet"})[0] == 200
    data = json.loads(_user_file().read_text(encoding="utf-8"))
    assert data == {"_comment": "моё", "models": {"torvalds2": "haiku", "feynman2": "sonnet"},
                    "parallel": {"isolate_cgroup": True}}                        # чужие ключи на месте
    assert env.data.save_models({"models.feynman2": None, "models.torvalds2": None})[0] == 200
    assert json.loads(_user_file().read_text(encoding="utf-8")) == {"_comment": "моё",
                                                                    "parallel": {"isolate_cgroup": True}}


def test_save_noop_does_not_touch_the_file(env):
    add_project(env)
    code, out = env.data.save_models({"models.feynman2": None})
    assert code == 200 and out["changed"] == [] and not _user_file().exists()
    wjson(_user_file(), {"models": {"feynman2": "sonnet"}})
    before = _user_file().read_bytes()
    assert env.data.save_models({"models.feynman2": "sonnet"})[1]["changed"] == []
    assert _user_file().read_bytes() == before


@pytest.mark.parametrize("changes,fragment", [
    ({}, "непустой объект"), ([], "непустой объект"), (None, "непустой объект"),
    ({"models.нет-такого": "opus"}, "неизвестная настройка"),
    ({"limits.budget_usd": "opus"}, "неизвестная настройка"),                    # панель правит только модели
    ({"models.feynman2": "gpt-9"}, "не из списка"),
    ({"models.feynman2": 5}, "не из списка"),
])
def test_save_rejects_bad_requests(env, changes, fragment):
    add_project(env)
    code, out = env.data.save_models(changes)
    assert code == 400 and fragment in out["error"] and not _user_file().exists()


def test_save_refuses_locked_personas_all_or_nothing(env):
    repo = add_project(env)
    hold(env, add_series(repo, "p", phase="impl", mode="pair"))
    code, out = env.data.save_models({"models.feynman2": "sonnet", "models.meadows2": "sonnet"})
    assert code == 409 and list(out["locked"]) == ["models.feynman2"]
    assert out["locked"]["models.feynman2"][0]["task"] == "p"
    assert not _user_file().exists()                                            # свободный meadows2 тоже не записан
    assert env.data.save_models({"models.meadows2": "sonnet"})[0] == 200        # а отдельно — пожалуйста


def test_save_locked_noop_is_not_an_error(env):
    repo = add_project(env)
    wjson(_user_file(), {"models": {"feynman2": "sonnet"}})
    hold(env, add_series(repo, "p", phase="impl", mode="pair"))
    assert env.data.save_models({"models.feynman2": "sonnet"})[0] == 200


def test_save_does_not_overwrite_broken_user_layer(env):
    add_project(env)
    _user_file().parent.mkdir(parents=True, exist_ok=True)
    _user_file().write_text("{битый", encoding="utf-8")
    code, out = env.data.save_models({"models.feynman2": "sonnet"})
    assert code == 422 and "не перезаписывает" in out["error"]
    assert _user_file().read_text(encoding="utf-8") == "{битый"


def test_save_reports_write_failure(env, monkeypatch):
    add_project(env)

    def boom(path, data):
        raise OSError("диск только для чтения")
    monkeypatch.setattr(duo, "save_json", boom)
    code, out = env.data.save_models({"models.feynman2": "sonnet"})
    assert code == 500 and "диск только для чтения" in out["error"]


def test_concurrent_saves_do_not_lose_each_others_keys(env):
    """Запросы сервера идут из разных потоков: чтение слоя → проверка → запись под одним замком панели."""
    import threading
    add_project(env)
    cycle = ["sonnet", "haiku", "opus"]
    lost: list = []

    def worker(key: str, persona: str):
        for i in range(60):
            val = cycle[i % 3]
            code, _ = env.data.save_models({key: val})
            got = json.loads(_user_file().read_text(encoding="utf-8")).get("models", {}).get(persona)
            if code != 200 or got != val:
                lost.append((key, i, code, got, val))

    ts = [threading.Thread(target=worker, args=(f"models.{p}", p)) for p in ("socrates2", "meadows2")]
    [t.start() for t in ts]
    [t.join(60) for t in ts]
    assert not lost


def test_save_reads_checks_and_writes_under_one_panel_lock(env, monkeypatch):
    add_project(env)
    seen: list[bool] = []
    orig_layers, orig_save, orig_act = env.data.layers, duo.save_json, env.data.activity
    monkeypatch.setattr(env.data, "layers", lambda: (seen.append(dd._SAVE_LOCK.locked()), orig_layers())[1])
    monkeypatch.setattr(env.data, "activity", lambda: (seen.append(dd._SAVE_LOCK.locked()), orig_act())[1])
    monkeypatch.setattr(duo, "save_json", lambda path, data: (seen.append(dd._SAVE_LOCK.locked()), orig_save(path, data))[1])
    assert env.data.save_models({"models.meadows2": "sonnet"})[0] == 200
    assert seen == [True, True, True] and not dd._SAVE_LOCK.locked()


def test_overview_and_models_never_probe_with_flock(env, monkeypatch):
    """Ни обзор, ни матрица, ни сохранение не берут flock серии: проба LOCK_SH панели могла бы дать стартующему
    `run` ложное «уже выполняется» (оркестратор берёт `.lock` через LOCK_EX|LOCK_NB)."""
    repo = add_project(env)
    hold(env, add_series(repo, "p", phase="impl", mode="pair"))
    add_series(repo, "q", phase="plan", mode="duo", age=4000)

    def boom(*a, **k):
        raise AssertionError("панель взяла flock")
    monkeypatch.setattr(fcntl, "flock", boom)
    kinds = {r["task"]: r["kind"] for r in env.data.overview()["series"]}
    assert kinds == {"p": "running", "q": "dead"}
    assert "models.feynman2" in locked_keys(env)
    assert env.data.save_models({"models.meadows2": "sonnet"})[0] == 409          # duo q (dead) держит meadows2
    assert env.data.series_detail(str(repo), "p")["kind"] == "running"


def test_available_models_survive_unreadable_profile(env):
    wjson(env.tool, {**json.loads(env.tool.read_text()), "claude_config_dir": str(env.tmp / "нет-профиля")})
    models = env.data.models()["models"]
    assert [m["alias"] for m in models] == ["opus", "sonnet", "haiku"]
    assert models[0]["label"] == "glm-5.4 (opus)" and models[0]["drift"] is False     # имя — из model_expect


def test_time_budget_guard_uses_wall_clock_default():
    d = dd.Data(duo, {})
    assert abs(d.now() - time.time()) < 5
