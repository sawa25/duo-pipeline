"""Дашборд: плашки квоты подписки Antigravity (`dashboard_quota_agy.py`, маршрут `/api/quota/agy`).

Что фиксируют тесты:
  * вывод `agy usage --json` (в т.ч. со строкой-шумом обёртки перед JSON) превращается в плашки: процент
    ИСПОЛЬЗОВАННОГО (как у z.ai), порядок 5 часов → неделя, группа Gemini первой, время сброса в Москве;
  * ошибка — значение, а не исключение: нет команды / таймаут / код возврата ≠ 0 / нечитаемый вывод названы понятно;
    удачные данные до часа показываются как устаревшие; неудача кэшируется короче успеха;
  * кэш и единственность запуска: параллельный опрос не плодит процессы;
  * команда берётся из `expert.agy.command` (слои конфига), процесс запускается по-настоящему на поддельном скрипте;
  * сбой квоты НЕ ломает панель: `/api/quota/agy` отвечает 200, остальные маршруты работают, z.ai-блок не затронут;
  * конфиг `dashboard.quota.agy` валидируется и зеркалируется в config.json.
Без настоящего agy, модели и сети: runner подменяется, а запуск процесса проверяется на временном скрипте.
"""

from __future__ import annotations

import json
import stat
import threading
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

import dashboard_cmd as dc
import dashboard_quota as dq
import dashboard_quota_agy as dqa
from tests.unit.test_duo_dashboard_server import _project_with_running_series, _tool, req
from tests.unit.test_duo_pipev3 import duo

MSK = ZoneInfo("Europe/Moscow")
NOW = datetime(2026, 12, 13, 13, 0, tzinfo=MSK).timestamp()


def usage_json(gem5h=0.935, gemw=0.819, cl5h=0.543, clw=0.499, noise: str = "") -> str:
    def bucket(bid, window, name, rem, reset):
        return {"id": bid, "name": name, "description": "...", "window": window, "remaining_fraction": rem,
                "reset_time": reset}
    doc = {"conversation_id": "", "status": "SUCCESS", "response": "...", "command": {"name": "usage", "data": {
        "description": "Within each group, models share a weekly limit and a 5-hour limit.",
        "groups": [
            {"name": "Claude and GPT models", "description": "Models within this group: Claude Opus 5.5, Claude Sonnet 5.5",
             "buckets": [bucket("3p-weekly", "weekly", "Weekly Limit Remaining", clw, "2026-12-19T16:46:49Z"),
                         bucket("3p-5h", "5h", "Five Hour Limit Remaining", cl5h, "2026-12-13T13:10:45Z")]},
            {"name": "Gemini Models",
             "description": "Models within this group: Gemini 4 Neon, Gemini 4 Carbon, Gemini 4 Hydrogen",
             "buckets": [bucket("gemini-weekly", "weekly", "Weekly Limit Remaining", gemw, "2026-12-17T16:54:08Z"),
                         bucket("gemini-5h", "5h", "Five Hour Limit Remaining", gem5h, "2026-12-13T13:05:24Z")]}]}}}
    return noise + json.dumps(doc)


class Runner:
    """Подмена запуска CLI: очередь ответов (rc, stdout, stderr) либо исключение; считает вызовы."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls: list[list[str]] = []

    def __call__(self, argv, timeout):
        self.calls.append(list(argv))
        a = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(a, Exception):
            raise a
        return a


class Clock:
    def __init__(self, t=NOW):
        self.t = t

    def __call__(self):
        return self.t


def service(runner, clock=None, cfg=None):
    return dqa.AgyQuotaService(cfg or {}, runner=runner, now=clock or Clock())


# --- разбор и плашки ---------------------------------------------------------------------------------------------


def test_cards_show_used_percent_order_and_moscow_times():
    runner = Runner((0, "[route] обёртка пишет строку перед JSON\n" + usage_json(), ""))
    out = service(runner).get()
    assert out["ok"] and out["state"] == "ok" and not out["stale"] and out["tz_label"] == "МСК"
    assert [g["label"] for g in out["groups"]] == ["Gemini", "Claude и GPT"]            # Gemini — первой
    gem, claude = out["groups"]
    assert [w["key"] for w in gem["windows"]] == ["5h", "weekly"]                       # 5 часов раньше недели
    five, week = gem["windows"]
    assert (five["label"], five["percent"], five["remaining_percent"]) == ("5 часов", 6.5, 93.5)   # использовано, не остаток
    assert five["reset_local"] == "16:05" and abs(five["reset_at"] - datetime(2026, 12, 13, 13, 5, 24,
                                                                             tzinfo=ZoneInfo("UTC")).timestamp()) < 1
    assert (week["label"], week["percent"], week["reset_local"]) == ("неделя", 18.1, "17.12 19:54")
    assert gem["models"] == ["Gemini 4 Neon", "Gemini 4 Carbon", "Gemini 4 Hydrogen"]
    assert (claude["windows"][0]["percent"], claude["windows"][1]["percent"]) == (45.7, 50.1)
    assert runner.calls == [["agy", "usage", "--json"]]


def test_exhausted_window_is_flagged_and_clamped():
    out = service(Runner((0, usage_json(gem5h=0.0, gemw=-0.2, cl5h=1.7), ""))).get()
    five, week = out["groups"][0]["windows"]
    assert (five["percent"], five["exhausted"]) == (100.0, True)
    assert (week["percent"], week["exhausted"]) == (100.0, True)                        # отрицательный остаток не ломает шкалу
    assert out["groups"][1]["windows"][0]["percent"] == 0.0 and not out["groups"][1]["windows"][0]["exhausted"]


def test_unknown_group_and_window_are_shown_not_dropped():
    doc = json.loads(usage_json())
    doc["command"]["data"]["groups"].append({"name": "New Models", "description": "Models within this group: X",
                                             "buckets": [{"window": "daily", "remaining_fraction": 0.25,
                                                          "reset_time": "2026-12-14T00:00:00Z"}]})
    out = service(Runner((0, json.dumps(doc), ""))).get()
    new = out["groups"][-1]
    assert new["label"] == "New Models" and new["windows"][0]["label"] == "daily" and new["windows"][0]["percent"] == 75.0
    assert new["windows"][0]["reset_local"] == "14.12 03:00"


def test_reset_in_other_timezone_follows_config():
    cfg = {"dashboard": {"quota": {"timezone": "Europe/Berlin"}}}
    out = service(Runner((0, usage_json(), "")), cfg=cfg).get()
    assert out["tz"] == "Europe/Berlin" and out["groups"][0]["windows"][0]["reset_local"] == "14:05"


# --- ошибки как значения -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("answer, state, fragment", [
    (FileNotFoundError("x"), "no_cli", None),
    ((1, "", "ABORT: нет маршрута"), "unavailable", "ABORT: нет маршрута"),
    ((0, "это не JSON", ""), "unavailable", "не вернул квоту"),
    ((0, json.dumps({"command": {"data": {"groups": []}}}), ""), "unavailable", "пустой список"),
    (RuntimeError("boom"), "unavailable", "внутренняя ошибка"),
])
def test_failures_are_values_with_readable_messages(answer, state, fragment):
    def run(argv, timeout):
        if isinstance(answer, FileNotFoundError):
            raise dq.QuotaError("no_cli", "команда `agy` не найдена")
        if isinstance(answer, Exception):
            raise answer
        return answer
    out = service(run).get()
    assert out["ok"] is False and out["state"] == state and out["groups"] == [] and out["message"]
    if fragment:
        assert fragment in out["message"]


def test_stale_data_survive_a_failure_for_an_hour_then_disappear():
    clock = Clock()
    runner = Runner((0, usage_json(), ""), (1, "", "сеть"))
    svc = service(runner, clock)
    assert svc.get()["ok"]
    clock.t += 301                                                                      # кэш успеха истёк
    out = svc.get()
    assert out["stale"] and out["state"] == "unavailable" and out["ok"] and out["groups"][0]["windows"]
    assert out["fetched_at"] == NOW                                                     # время ПОСЛЕДНЕГО успеха
    clock.t = NOW + 3600 + 400
    out2 = svc.get()
    assert out2["groups"] == [] and not out2["stale"] and out2["ok"] is False


def test_cache_success_lives_refresh_sec_and_failure_is_shorter():
    clock = Clock()
    runner = Runner((0, usage_json(), ""))
    svc = service(runner, clock)
    svc.get()
    clock.t += 299
    svc.get()
    assert len(runner.calls) == 1                                                       # внутри refresh_sec — без запуска
    clock.t += 2
    svc.get()
    assert len(runner.calls) == 2
    bad = Runner((1, "", "x"))
    svc2 = service(bad, clock)
    svc2.get()
    clock.t += dqa.FAIL_TTL_SEC - 1
    svc2.get()
    assert len(bad.calls) == 1
    clock.t += 2
    svc2.get()
    assert len(bad.calls) == 2                                                          # неудача перепроверяется чаще 5 минут


def test_one_launch_at_a_time_parallel_callers_get_previous_or_loading():
    gate, started = threading.Event(), threading.Event()
    n = {"calls": 0}

    def slow(argv, timeout):
        n["calls"] += 1
        started.set()
        gate.wait(5)
        return 0, usage_json(), ""
    svc = service(slow)
    box: dict = {}
    th = threading.Thread(target=lambda: box.update(first=svc.get()))
    th.start()
    assert started.wait(5)
    second = svc.get()                                                                  # пока идёт запуск
    assert second["state"] == "loading" and second["groups"] == [] and second["enabled"]
    gate.set()
    th.join(5)
    assert box["first"]["ok"] and n["calls"] == 1


def test_disabled_service_never_runs_the_command():
    runner = Runner((0, usage_json(), ""))
    svc = service(runner, cfg={"dashboard": {"quota": {"agy": {"enabled": False}}}})
    assert svc.get() == {"enabled": False} and runner.calls == []


# --- команда и настоящий запуск процесса -----------------------------------------------------------------------


def test_command_comes_from_expert_agy_command_with_args(tmp_path):
    assert dqa.command_argv({}) == ["agy"]
    cfg = {"expert": {"agy": {"command": "mycli --flag 'a b'"}}}
    assert dqa.command_argv(cfg) == ["mycli", "--flag", "a b"]
    assert dqa.command_argv(cfg, core=duo) == ["mycli", "--flag", "a b"]               # через слои DEFAULTS/машинный слой
    assert dqa.command_argv({"expert": {"agy": {"command": ""}}}, core=duo) == ["agy"]
    assert dqa.command_argv({"expert": "мусор"}) == ["agy"]
    runner = Runner((0, usage_json(), ""))
    service(runner, cfg=cfg).get()
    assert runner.calls == [["mycli", "--flag", "a b", "usage", "--json"]]


def _script(tmp_path: Path, body: str) -> str:
    p = tmp_path / "fake-agy"
    p.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    p.chmod(p.stat().st_mode | stat.S_IXUSR)
    return str(p)


def test_real_process_with_noisy_wrapper_output(tmp_path):
    js = usage_json().replace("'", "")
    exe = _script(tmp_path, f"echo '[route] уже в нужном режиме' >&2\necho '[route] строка в stdout'\ncat <<'EOF'\n{js}\nEOF\n")
    svc = dqa.AgyQuotaService({"expert": {"agy": {"command": exe}}}, runner=dqa.run_subprocess, now=Clock())
    out = svc.get()
    assert out["ok"] and out["groups"][0]["windows"][0]["percent"] == 6.5


def test_real_process_errors_are_named(tmp_path):
    missing = dqa.AgyQuotaService({"expert": {"agy": {"command": str(tmp_path / "нет-такого")}}},
                                  runner=dqa.run_subprocess, now=Clock()).get()
    assert missing["state"] == "no_cli" and "expert.agy.command" in missing["message"]
    failing = dqa.AgyQuotaService({"expert": {"agy": {"command": _script(tmp_path, "echo 'ABORT: нет маршрута' >&2\nexit 1\n")}}},
                                  runner=dqa.run_subprocess, now=Clock()).get()
    assert failing["state"] == "unavailable" and "rc=1" in failing["message"] and "ABORT" in failing["message"]
    with pytest.raises(dq.QuotaError) as ei:
        dqa.run_subprocess([_script(tmp_path, "sleep 5\n")], 0.3)
    assert ei.value.state == "unavailable" and "не ответил" in ei.value.message


def test_default_runner_is_blocked_in_tests_so_real_agy_is_never_started():
    out = dqa.AgyQuotaService({}).get()                                                  # без runner: умолчание из conftest
    assert out["state"] == "no_cli"


# --- HTTP -------------------------------------------------------------------------------------------------------------


class FakeQuota:
    def __init__(self, result=None, exc=None):
        self.result, self.exc = result, exc

    def get(self):
        if self.exc:
            raise self.exc
        return self.result


@pytest.fixture
def server(tmp_path):
    held: list = []
    _project_with_running_series(tmp_path, held)
    made = []

    def start(quota=None, agy=None, cfg=None):
        srv, token = dc.build_server(duo, {"_config_path": str(_tool(tmp_path)), **(cfg or {})}, "127.0.0.1", 0,
                                     quota, agy)
        th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        th.start()
        made.append((srv, th))
        return SimpleNamespace(port=srv.server_address[1], token=token)

    yield start
    for srv, th in made:
        srv.shutdown()
        srv.server_close()
        th.join(5)
    for f in held:
        f.close()


def test_route_serves_agy_quota_independently_of_zai(server):
    s = server(quota=FakeQuota({"enabled": True, "ok": True, "windows": [{"key": "5h"}]}),
               agy=FakeQuota({"enabled": True, "ok": True, "groups": [{"label": "Gemini"}]}))
    code, hdr, body = req(s, "GET", "/api/quota/agy")
    assert code == 200 and json.loads(body)["groups"] == [{"label": "Gemini"}] and hdr.get("Cache-Control") == "no-store"
    assert json.loads(req(s, "GET", "/api/quota")[2])["windows"] == [{"key": "5h"}]       # z.ai-маршрут не затронут
    assert req(s, "GET", "/api/quota/agy", headers={"Host": "evil.example"})[0] == 403
    assert req(s, "POST", "/api/quota/agy", {"x": 1}, {"Origin": f"http://127.0.0.1:{s.port}", "X-Duo-Token": s.token})[0] == 404


def test_agy_quota_failure_never_breaks_the_rest_of_the_panel(server):
    s = server(agy=FakeQuota(exc=RuntimeError("зависла команда")))
    code, _, body = req(s, "GET", "/api/quota/agy")
    out = json.loads(body)
    assert code == 200 and out["state"] == "unavailable" and out["groups"] == [] and out["message"]
    assert "windows" not in out
    assert req(s, "GET", "/api/overview")[0] == 200 and req(s, "GET", "/api/quota")[0] == 200


def test_default_agy_service_follows_config(server):
    s = server(cfg={"dashboard": {"quota": {"agy": {"enabled": False}}}})
    assert json.loads(req(s, "GET", "/api/quota/agy")[2]) == {"enabled": False}
    s2 = server(cfg={"expert": {"agy": {"command": "agy-на-этой-машине"}}})
    out = json.loads(req(s2, "GET", "/api/quota/agy")[2])
    assert out["enabled"] and out["state"] == "no_cli" and req(s2, "GET", "/api/overview")[0] == 200


# --- конфиг -----------------------------------------------------------------------------------------------------------


def test_config_validation_of_agy_quota_section():
    good = {"dashboard": {"quota": {"agy": {"enabled": True, "refresh_sec": 300, "timeout_sec": 40, "_comment": "x"}}}}
    assert duo.guard_config_problems(good) == []
    bad = duo.guard_config_problems({"dashboard": {"quota": {"agy": {"enabled": "yes", "refresh_sec": 1, "timeout_sec": 999}}}})
    for key in ("quota.agy.enabled", "quota.agy.refresh_sec", "quota.agy.timeout_sec"):
        assert any(key in b for b in bad), key
    assert any("dashboard.quota.agy" in b for b in duo.guard_config_problems({"dashboard": {"quota": {"agy": "x"}}}))
    assert any("quota.agy.refresh_sec" in b
               for b in duo.guard_config_problems({"dashboard": {"quota": {"agy": {"refresh_sec": True}}}}))


def test_defaults_and_shipped_config_agree_with_the_service():
    d = duo.DEFAULTS["dashboard"]["quota"]["agy"]
    assert d == dqa.DEFAULTS == {"enabled": True, "refresh_sec": 300, "timeout_sec": 40}
    shipped = json.loads((Path(__file__).resolve().parent.parent.parent / "config.json").read_text("utf-8"))
    q = shipped["dashboard"]["quota"]["agy"]
    assert {k: v for k, v in q.items() if not k.startswith("_")} == d
