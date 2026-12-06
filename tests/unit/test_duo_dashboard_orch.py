"""Дашборд: правки оркестратора (пользовательский слой, журнал вызовов, пассивная проверка жизни).

Что фиксируют тесты:
  * load_config: DEFAULTS ← config.json инструмента ← пользовательский слой (XDG) ← проектный .duo/config.json;
    битый пользовательский слой — отказ с путём, а не трейсбек;
  * журнал вызовов `transcripts/_usage.jsonl`: строка на КАЖДЫЙ вызов (результат, ответ-ошибка, idle-kill, нет
    result), токены и цена по моделям из `modelUsage`/`usage`, без журнала — ничего не пишется, сбой записи ход
    серии не меняет (одно предупреждение), параллельные записи не рвут строки;
  * classify_task(alive=…) не берёт flock.
Паттерн test_duo_fieldfix8: фейковый процесс claude, без LLM и сети.
"""

from __future__ import annotations

import fcntl
import json
import threading
import time
import types
from pathlib import Path

import pytest

from tests.unit.test_duo_fieldfix4 import _SlowProc
from tests.unit.test_duo_pipev3 import _cfg, _init_repo, _mk_task, duo

USAGE_RES = {
    "type": "result", "session_id": "s-1", "total_cost_usd": 0.75, "result": "готово", "is_error": False,
    "duration_ms": 12345, "num_turns": 3,
    "usage": {"input_tokens": 1000, "output_tokens": 200, "cache_read_input_tokens": 5000,
              "cache_creation_input_tokens": 300},
    "modelUsage": {
        "glm-5.4": {"inputTokens": 900, "outputTokens": 150, "cacheReadInputTokens": 4000,
                    "cacheCreationInputTokens": 300, "costUSD": 0.7},
        "glm-5.3-flash": {"inputTokens": 100, "outputTokens": 50, "cacheReadInputTokens": 1000,
                          "cacheCreationInputTokens": 0, "costUSD": 0.05},
    },
}


def _write_json(path: Path, data) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def _lines(path: Path) -> list[dict]:
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


# --- пользовательский слой конфига ------------------------------------------------------------------


def test_user_config_path_follows_xdg(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert duo._user_config_path() == tmp_path / "xdg" / "duo-pipeline" / "config.json"


def test_load_config_layer_order_tool_user_project(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    tool = _write_json(tmp_path / "tool.json", {"models": {"reviewer": "opus", "chairman": "sonnet"}})
    repo = tmp_path / "proj"
    repo.mkdir()
    # только инструмент
    cfg = duo.load_config(tool, repo=repo)
    assert cfg["models"]["reviewer"] == "opus" and cfg["_user_config_path"] is None
    # + пользовательский слой перекрывает инструмент, но соседние ключи (chairman) остаются
    user = _write_json(duo._user_config_path(), {"models": {"reviewer": "sonnet", "feynman2": "haiku"}})
    cfg = duo.load_config(tool, repo=repo)
    assert cfg["models"]["reviewer"] == "sonnet" and cfg["models"]["feynman2"] == "haiku"
    assert cfg["models"]["chairman"] == "sonnet" and cfg["_user_config_path"] == str(user)
    # + проектный слой сильнее пользовательского
    _write_json(repo / ".duo" / "config.json", {"models": {"reviewer": "opus"}})
    cfg = duo.load_config(tool, repo=repo)
    assert cfg["models"]["reviewer"] == "opus" and cfg["models"]["feynman2"] == "haiku"


def test_load_config_user_layer_applies_without_repo_too(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    _write_json(duo._user_config_path(), {"solo": {"model": "sonnet"}})
    cfg = duo.load_config(None, repo=None)
    assert cfg["solo"]["model"] == "sonnet"


def test_load_config_broken_user_layer_is_clean_exit(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    p = duo._user_config_path()
    p.parent.mkdir(parents=True)
    p.write_text("{не json", encoding="utf-8")
    with pytest.raises(SystemExit) as e:
        duo.load_config(None, repo=None)
    assert str(p) in str(e.value) and "некорректный JSON" in str(e.value)


def test_dashboard_defaults_and_validation():
    assert {k: v for k, v in duo.DEFAULTS["dashboard"].items() if k != "quota"} == {"host": "127.0.0.1", "port": 8765}
    assert "quota" in duo.DEFAULTS["dashboard"]                           # панель квоты — тесты в test_duo_dashboard_quota.py
    assert duo.guard_config_problems({"dashboard": {"host": "127.0.0.1", "port": 0}}) == []
    bad = duo.guard_config_problems({"dashboard": {"host": "", "port": 70000}})
    assert any("dashboard.port" in b for b in bad) and any("dashboard.host" in b for b in bad)
    assert any("dashboard.port" in b for b in duo.guard_config_problems({"dashboard": {"port": "80"}}))
    assert any("dashboard.port" in b for b in duo.guard_config_problems({"dashboard": {"port": True}}))
    assert any("dashboard должен" in b for b in duo.guard_config_problems({"dashboard": []}))


# --- журнал вызовов: разбор result ---------------------------------------------------------------------


def test_usage_by_model_prefers_model_usage():
    got = duo.usage_by_model(USAGE_RES, "fallback", 0.75)
    assert set(got) == {"glm-5.4", "glm-5.3-flash"}
    assert got["glm-5.4"] == {"in": 900, "out": 150, "cache_read": 4000, "cache_write": 300, "cost_usd": 0.7}
    assert got["glm-5.3-flash"]["cost_usd"] == 0.05


def test_usage_by_model_falls_back_to_usage_on_given_model():
    res = {"usage": USAGE_RES["usage"]}
    got = duo.usage_by_model(res, "glm-5.3", 0.5)
    assert got == {"glm-5.3": {"in": 1000, "out": 200, "cache_read": 5000, "cache_write": 300, "cost_usd": 0.5}}


def test_usage_by_model_tolerates_garbage():
    assert duo.usage_by_model({}, "m", 0.0) == {}
    assert duo.usage_by_model({"usage": "x", "modelUsage": []}, "m", 0.0) == {}
    got = duo.usage_by_model({"modelUsage": {"m": {"inputTokens": "7", "outputTokens": -3, "costUSD": "bad"},
                                             "skip": 5}}, "x", 0.0)
    assert got == {"m": {"in": 7, "out": 0, "cache_read": 0, "cache_write": 0, "cost_usd": 0.0}}
    assert duo._int0(True) == 0 and duo._int0(None) == 0 and duo._int0("12") == 12


def test_usage_by_model_snake_case_cost_key():
    got = duo.usage_by_model({"modelUsage": {"m": {"input_tokens": 3, "cost_usd": 0.2}}}, "x", 0.0)
    assert got["m"]["in"] == 3 and got["m"]["cost_usd"] == 0.2


# --- журнал вызовов: транспорт --------------------------------------------------------------------------


def _glm(tmp_path: Path, log: Path | None, **cfg_extra):
    glm = duo.ClaudeGlm({"claude_config_dir": str(tmp_path / "prof"), "model": "m",
                         "models": {"reviewer": "opus", "executor": "sonnet"}, **cfg_extra})
    glm.usage_log = log
    return glm


def test_call_writes_ledger_line_on_result(tmp_path: Path, monkeypatch):
    _write_json(tmp_path / "prof" / "settings.json", {"env": {"ANTHROPIC_DEFAULT_OPUS_MODEL": "glm-5.4[1m]"}})
    monkeypatch.setattr(duo.subprocess, "Popen", lambda *a, **k: _SlowProc([USAGE_RES], 0.0))
    log = tmp_path / "td" / "transcripts" / "_usage.jsonl"
    glm = _glm(tmp_path, log, effort={"opus": "high"})
    text, sid, cost = glm.call("промпт", mode="plan", timeout=30, role="reviewer", persona="feynman2",
                               tag="rev-1")
    assert (text, sid, cost) == ("готово", "s-1", 0.75)                       # возврат call() не изменился
    (rec,) = _lines(log)
    assert rec["v"] == 1 and rec["role"] == "reviewer" and rec["persona"] == "feynman2" and rec["tag"] == "rev-1"
    assert rec["alias"] == "opus" and rec["model"] == "glm-5.4[1m]" and rec["effort"] == "high"
    assert rec["ok"] is True and rec["outcome"] == "result" and rec["cost_usd"] == 0.75
    assert rec["duration_ms"] == 12345 and rec["num_turns"] == 3 and rec["session_id"] == "s-1"
    assert rec["models"]["glm-5.4"]["out"] == 150 and rec["wall_ms"] >= 0 and rec["mode"] == "plan"
    assert rec["ts"] and rec["epoch"] > 1e9


def test_call_ledger_marks_api_error_result(tmp_path: Path, monkeypatch):
    ev = {"type": "result", "session_id": "s", "total_cost_usd": 0.0, "result": "API Error: 529 overloaded",
          "is_error": True, "api_error_status": 529}
    monkeypatch.setattr(duo.subprocess, "Popen", lambda *a, **k: _SlowProc([ev], 0.0))
    log = tmp_path / "u.jsonl"
    _glm(tmp_path, log).call("p", mode="plan", timeout=30, role="chairman")
    (rec,) = _lines(log)
    assert rec["outcome"] == "result_error" and rec["ok"] is False and rec["models"] == {}


def test_call_ledger_without_model_usage_uses_usage_on_profile_model(tmp_path: Path, monkeypatch):
    _write_json(tmp_path / "prof" / "settings.json", {"env": {"ANTHROPIC_DEFAULT_SONNET_MODEL": "glm-5.3"}})
    ev = {"type": "result", "session_id": "s", "total_cost_usd": 0.4, "result": "ok",
          "usage": {"input_tokens": 10, "output_tokens": 20}}
    monkeypatch.setattr(duo.subprocess, "Popen", lambda *a, **k: _SlowProc([ev], 0.0))
    log = tmp_path / "u.jsonl"
    _glm(tmp_path, log).call("p", mode="full", timeout=30, role="executor")
    (rec,) = _lines(log)
    assert rec["models"] == {"glm-5.3": {"in": 10, "out": 20, "cache_read": 0, "cache_write": 0,
                                         "cost_usd": 0.4}}


def test_call_ledger_on_no_result_event(tmp_path: Path, monkeypatch):
    ev = {"type": "assistant", "message": {"id": "m1", "content": [{"type": "text", "text": "обрыв"}]}}
    monkeypatch.setattr(duo.subprocess, "Popen", lambda *a, **k: _SlowProc([ev], 0.0))
    log = tmp_path / "u.jsonl"
    with pytest.raises(duo.ClaudeTransportError):
        _glm(tmp_path, log).call("p", mode="plan", timeout=30, role="reviewer", persona="torvalds2")
    (rec,) = _lines(log)
    assert rec["outcome"] == "no_result" and rec["ok"] is False and rec["persona"] == "torvalds2"
    assert rec["cost_usd"] == 0.0 and rec["models"] == {}


class _HangProc:
    """claude, который молчит: stdout блокируется, kill() его освобождает."""

    def __init__(self):
        self._stop = threading.Event()
        self.stdout = self
        self.stderr = types.SimpleNamespace(read=lambda: "")
        self.killed = False

    def __iter__(self):
        self._stop.wait(5)
        return iter(())

    def poll(self):
        return None if not self.killed else -9

    def kill(self):
        self.killed = True
        self._stop.set()


def test_call_ledger_on_idle_kill(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(duo, "TRANSPORT_POLL_SEC", 0.02)
    monkeypatch.setattr(duo.subprocess, "Popen", lambda *a, **k: _HangProc())
    log = tmp_path / "u.jsonl"
    with pytest.raises(duo.ClaudeTransportError, match="таймаут неактивности"):
        _glm(tmp_path, log).call("p", mode="plan", timeout=0.1, role="reviewer")
    (rec,) = _lines(log)
    assert rec["outcome"] == "idle_kill" and rec["ok"] is False


def test_call_without_usage_log_writes_nothing(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(duo.subprocess, "Popen", lambda *a, **k: _SlowProc([USAGE_RES], 0.0))
    glm = _glm(tmp_path, None)
    assert glm.call("p", mode="plan", timeout=30)[0] == "готово"
    assert not list(tmp_path.rglob("*.jsonl"))


def test_call_ledger_failure_does_not_change_the_call(tmp_path: Path, monkeypatch, capsys):
    blocker = tmp_path / "blocker"
    blocker.write_text("файл, а не каталог", encoding="utf-8")
    log = blocker / "sub" / "_usage.jsonl"                  # родитель — файл: запись невозможна
    monkeypatch.setattr(duo.subprocess, "Popen", lambda *a, **k: _SlowProc([USAGE_RES], 0.0))
    glm = _glm(tmp_path, log)
    for _ in range(3):
        assert glm.call("p", mode="plan", timeout=30) == ("готово", "s-1", 0.75)
    err = capsys.readouterr().err
    assert err.count("ЖУРНАЛ ВЫЗОВОВ") == 1 and "на ход серии не влияет" in err        # предупреждение одно


def test_append_usage_record_reports_error_text_and_none_path(tmp_path: Path):
    assert duo.append_usage_record(None, {"a": 1}) is None
    assert duo.append_usage_record(tmp_path / "ok.jsonl", {"a": 1}) is None
    err = duo.append_usage_record(tmp_path / "ok.jsonl" / "x", {"a": 1})
    assert err and "Error" in err
    assert duo.append_usage_record(tmp_path / "t.jsonl", {"a": object()}) is not None   # не сериализуется


def test_append_usage_record_threads_do_not_tear_lines(tmp_path: Path):
    log = tmp_path / "par.jsonl"
    big = "я" * 3000                                         # кириллица: строка заметно длиннее 4 КиБ в байтах

    def work(n: int):
        for i in range(25):
            assert duo.append_usage_record(log, {"w": n, "i": i, "pad": big}) is None

    ths = [threading.Thread(target=work, args=(n,)) for n in range(8)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    rows = _lines(log)                                       # любая порванная строка = JSONDecodeError
    assert len(rows) == 200 and {(r["w"], r["i"]) for r in rows} == {(n, i) for n in range(8) for i in range(25)}


def test_pipeline_points_transport_at_series_ledger(tmp_path: Path):
    repo = _init_repo(tmp_path)
    td = _mk_task(repo)
    p = duo.Pipeline(_cfg(tmp_path, repo), "demo")
    assert p.t.usage_log == td / "transcripts" / duo.USAGE_LOG_NAME == td / "transcripts" / "_usage.jsonl"


# --- classify_task: пассивная проверка жизни ------------------------------------------------------------


def _task(tmp_path: Path, phase: str = "plan", age: float = 10.0) -> Path:
    td = tmp_path / "pipeline" / "t"
    td.mkdir(parents=True)
    _write_json(td / "state.json", {"task": "t", "phase": phase, "state_updated_at": time.time() - age})
    return td


def test_classify_task_alive_argument_skips_flock_probe(tmp_path: Path, monkeypatch):
    td = _task(tmp_path)
    monkeypatch.setattr(duo, "lock_held", lambda *_: (_ for _ in ()).throw(AssertionError("проба замка")))
    assert duo.classify_task(td, alive=True)["kind"] == "running"
    assert duo.classify_task(td, alive=False)["kind"] == "starting"            # свежий state, замка нет
    assert duo.classify_task(td, alive=False)["alive"] is False


def test_classify_task_default_still_probes_the_lock(tmp_path: Path):
    td = _task(tmp_path, age=1000.0)
    assert duo.classify_task(td)["kind"] == "dead"
    fd = open(td / ".lock", "w")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert duo.classify_task(td)["kind"] == "running"                      # прежнее поведение не тронуто
    finally:
        fd.close()
