"""Дашборд: выбор моделей персонажей режимов на agy (expert / gemini / pair2).

Что фиксируют тесты:
  * список моделей берётся из `agy models` (команда — `expert.agy.command`): варианты одной модели с разным уровнем
    («Gemini 4 Neon» low…xhigh) сворачиваются в семейство, GLM — семейства без уровней; успех кэшируется, сбой — значение
    (панель живёт), прошлый список переживает сбой как устаревший, параллельный опрос не копит процессы;
  * маршрут `/api/agy/models` отвечает 200 даже при сбое сервиса и защищён тем же Host-контролем;
  * `models()["agy"]` показывает по режимам исполнителя и проверяющего с эффективным значением, наследуемым из
    инструмента, блокировками активных серий и переопределениями проектов;
  * сохранение `<режим>.<роль>.model|effort`: только модели из текущего списка, у модели без уровней (GLM) effort пуст,
    `null` сбрасывает и убирает пустые секции, результат читает `load_config` оркестратора; режимы duo/pair выбирают
    только по своим алиасам (модели agy туда не смешиваются); блокировка серией — 409, всё или ничего.
Без настоящего agy и сети: runner подменяется, команда `agy` в тестах запрещена (tests/conftest.py).
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

import dashboard_agy_models as dam
import dashboard_cmd as dc
import dashboard_data as dd
from dashboard_quota import QuotaError
from tests.unit.test_duo_dashboard_data import (  # noqa: F401 — фикстура env нужна pytest в этом модуле
    T,
    _user_file,
    add_project,
    add_series,
    env,
    hold,
    wjson,
)
from tests.unit.test_duo_dashboard_server import _project_with_running_series, _tool, req
from tests.unit.test_duo_pipev3 import duo

MODELS = """\
[route] wrapper is ready
gemini-4-neon-xhigh           Gemini 4 Neon (XHigh)
gemini-4-neon-high            Gemini 4 Neon (High)
gemini-4-neon-medium          Gemini 4 Neon (Medium)
gemini-4-neon-low             Gemini 4 Neon (Low)
gemini-4-carbon-high          Gemini 4 Carbon (High)
claude-opus-5-5-medium        Claude Opus 5.5 (Medium)
glm-5.3-flash                 GLM 5.3 Flash
glm-5.3                       GLM 5.3
glm-5.4                       GLM 5.4
"""


class Runner:
    def __init__(self, out: str = MODELS, rc: int = 0, err: str = ""):
        self.out, self.rc, self.err, self.calls = out, rc, err, []

    def __call__(self, argv, timeout):
        self.calls.append((list(argv), timeout))
        return self.rc, self.out, self.err


class Clock:
    def __init__(self, t: float = 1000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


def service(runner=None, cfg=None, clock=None, **kw) -> dam.AgyModelsService:
    return dam.AgyModelsService(cfg or {}, core=duo, runner=runner or Runner(), now=clock or Clock(), **kw)


# --- семейства -------------------------------------------------------------------------------------------------------


def test_group_families_folds_levels_and_keeps_glm_levelless():
    fams = dam.group_families(at_parse(MODELS))
    names = [f["name"] for f in fams]
    assert names == ["Gemini 4 Neon", "Gemini 4 Carbon", "Claude Opus 5.5", "GLM 5.3 Flash", "GLM 5.3", "GLM 5.4"]
    neon = fams[0]
    assert neon["levels"] == ["low", "medium", "high", "xhigh"] and neon["provider"] == "Gemini"
    assert neon["slugs"] == {"xhigh": "gemini-4-neon-xhigh", "high": "gemini-4-neon-high",
                             "medium": "gemini-4-neon-medium", "low": "gemini-4-neon-low"}
    glm = {f["name"]: f for f in fams if f["provider"].startswith("GLM")}
    assert set(glm) == {"GLM 5.3 Flash", "GLM 5.3", "GLM 5.4"}
    assert all(f["levels"] == [] and list(f["slugs"]) == [""] for f in glm.values())
    assert glm["GLM 5.3"]["slugs"] == {"": "glm-5.3"}                              # 5.3 и 5.3 Flash — разные семейства
    assert [f["provider"] for f in fams if f["name"].startswith("Claude")] == ["Claude"]
    assert dam.provider_of("unknown-model") == "Другие" and dam.group_families([]) == []


def test_find_family_ignores_case_and_separators():
    fams = dam.group_families(at_parse(MODELS))
    assert dam.find_family(fams, "glm-5.3")["name"] == "GLM 5.3"
    assert dam.find_family(fams, "GLM 5.3 flash")["name"] == "GLM 5.3 Flash"
    assert dam.find_family(fams, "gemini 4 neon")["levels"][-1] == "xhigh"
    assert dam.find_family(fams, "GLM 5") is None and dam.find_family(fams, "") is None


def test_find_family_also_accepts_an_exact_slug_of_a_variant():
    """В пользовательском конфиге вписали slug варианта, а не имя семейства — это та же модель."""
    fams = dam.group_families(at_parse(MODELS))
    assert dam.find_family(fams, "gemini-4-neon-xhigh")["name"] == "Gemini 4 Neon"
    assert dam.find_family(fams, "Gemini_4_Neon_Low")["name"] == "Gemini 4 Neon"
    assert dam.find_family(fams, "glm-5.3-flash")["name"] == "GLM 5.3 Flash"            # имя семейства главнее slug
    assert dam.find_family(fams, "gemini-4-neon") is not None and dam.find_family(fams, "gemini-4-neon-ultra") is None


def at_parse(text: str) -> list[dict]:
    import agy_transport as at
    return at.parse_models(text)


# --- сервис списка ---------------------------------------------------------------------------------------------------


def test_service_runs_agy_models_with_configured_command_and_caches_success():
    runner, clock = Runner(), Clock()
    svc = service(runner, {"expert": {"agy": {"command": "wrapped-agy --flag 'a b'"}}}, clock)
    out = svc.get()
    assert out["ok"] and out["state"] == "ok" and not out["stale"] and len(out["families"]) == 6
    assert runner.calls == [(["wrapped-agy", "--flag", "a b", "models"], float(dam.TIMEOUT_SEC))]
    clock.t += dam.TTL_SEC - 1
    assert svc.get() is out and len(runner.calls) == 1                               # внутри TTL — без нового процесса
    clock.t += 2
    svc.get()
    assert len(runner.calls) == 2


def test_service_failure_is_a_value_and_last_list_survives_as_stale():
    runner, clock = Runner(), Clock()
    svc = service(runner, clock=clock)
    first = svc.get()
    runner.out, runner.rc, runner.err = "", 1, "ABORT: нет маршрута"
    clock.t += dam.TTL_SEC + 1
    bad = svc.get()
    assert bad["stale"] and bad["state"] == "unavailable" and bad["families"] == first["families"]
    assert "rc=1" in bad["message"] and "ABORT: нет маршрута" in bad["message"]
    n = len(runner.calls)
    clock.t += dam.FAIL_TTL_SEC - 1
    assert svc.get() is bad and len(runner.calls) == n                               # неудача живёт недолго, но не молотит
    runner.out, runner.rc = MODELS, 0
    clock.t += 2
    assert svc.get()["ok"] and not svc.get()["stale"]
    clock.t += dam.STALE_MAX_SEC + dam.TTL_SEC + 5
    runner.out, runner.rc = "", 1
    gone = svc.get()
    assert not gone["ok"] and gone["families"] == [] and not gone["stale"]          # слишком старый список не выдаём


def test_service_garbage_and_command_errors_never_raise():
    assert service(Runner("", 0)).get()["state"] == "unavailable"                    # rc=0, но моделей нет
    assert service(Runner("onlynoise…\n", 1)).get()["families"] == []

    def boom(argv, timeout):
        raise QuotaError("no_cli", "команда `agy` не найдена")
    out = service(boom).get()
    assert out["state"] == "no_cli" and "agy" in out["message"] and out["families"] == []

    def weird(argv, timeout):
        raise ValueError("странно")
    out = service(weird).get()
    assert out["state"] == "unavailable" and "ValueError" in out["message"]


def test_service_parallel_request_gets_previous_answer_not_a_new_process():
    runner = Runner()
    svc = service(runner)
    assert svc._busy.acquire(blocking=False)                                         # «кто-то уже опрашивает»
    try:
        out = svc.get()
        assert out["state"] == "loading" and out["families"] == [] and not runner.calls
    finally:
        svc._busy.release()
    first = svc.get()
    svc._busy.acquire()
    try:
        svc._result_at = -10 ** 9                                                    # кэш протух, но процесс занят
        assert svc.get() is first and len(runner.calls) == 1
    finally:
        svc._busy.release()


def test_default_runner_is_blocked_in_tests_so_real_agy_is_never_started():
    assert dam.AgyModelsService({}).get()["state"] == "no_cli"


# --- HTTP ------------------------------------------------------------------------------------------------------------


@pytest.fixture
def server(tmp_path):
    held: list = []
    _project_with_running_series(tmp_path, held)
    made = []

    def start(agy_models=None, cfg=None):
        srv, token = dc.build_server(duo, {"_config_path": str(_tool(tmp_path)), **(cfg or {})}, "127.0.0.1", 0,
                                     agy_models=agy_models)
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


def test_route_serves_models_and_is_protected_like_the_rest(server):
    s = server(service())
    code, hdr, body = req(s, "GET", "/api/agy/models")
    out = json.loads(body)
    assert code == 200 and out["ok"] and out["families"][0]["name"] == "Gemini 4 Neon" and hdr.get("Cache-Control") == "no-store"
    assert req(s, "GET", "/api/agy/models", headers={"Host": "evil.example"})[0] == 403
    origin = {"Origin": f"http://127.0.0.1:{s.port}", "X-Duo-Token": s.token}
    assert req(s, "POST", "/api/agy/models", {"x": 1}, origin)[0] == 404             # только чтение


def test_route_failure_never_breaks_the_rest_of_the_panel(server):
    class Boom:
        def get(self):
            raise RuntimeError("зависла команда")
    s = server(Boom())
    code, _, body = req(s, "GET", "/api/agy/models")
    out = json.loads(body)
    assert code == 200 and out["ok"] is False and out["families"] == [] and out["message"]
    assert req(s, "GET", "/api/overview")[0] == 200 and req(s, "GET", "/api/models")[0] == 200
    s2 = server()                                                                    # сервис по умолчанию: `agy` в тестах запрещён
    out2 = json.loads(req(s2, "GET", "/api/agy/models")[2])
    assert out2["state"] == "no_cli" and req(s2, "GET", "/api/overview")[0] == 200


# --- данные панели ---------------------------------------------------------------------------------------------------


class FakeList:
    def __init__(self, models=MODELS, fail: str = ""):
        self.models, self.fail = models, fail

    def get(self):
        if self.fail:
            return {"ok": False, "state": "unavailable", "message": self.fail, "stale": False, "families": []}
        return {"ok": True, "state": "ok", "message": "", "stale": False, "fetched_at": 1.0,
                "families": dam.group_families(at_parse(self.models))}


def with_list(env, models=None) -> FakeList:
    fake = models or FakeList()
    env.data = dd.Data(duo, env.cfg, now=lambda: T, agy_models=fake)
    return fake


def agy_row(env, mode: str, role: str) -> dict:
    block = next(b for b in env.data.models()["agy"] if b["mode"] == mode)
    return next(r for r in block["rows"] if r["role"] == role)


def test_models_agy_block_lists_each_agy_mode_with_inherited_defaults(env):
    add_project(env)
    block = env.data.models()["agy"]
    assert [b["mode"] for b in block] == list(dd.AGY_MODES) == ["expert", "gemini", "pair2"]
    ex, rv = (agy_row(env, "pair2", r) for r in ("executor", "reviewer"))
    assert (ex["model_key"], ex["effort_key"]) == ("pair2.executor.model", "pair2.executor.effort")
    assert (ex["effective_model"], ex["effective_effort"]) == ("GLM 5.3", "") and ex["model_value"] is None
    assert (rv["effective_model"], rv["effective_effort"], rv["label"]) == ("Gemini 4 Neon", "high", "проверяющий neon")
    g = agy_row(env, "gemini", "reviewer")
    assert (g["effective_model"], g["inherited_model"]) == ("Gemini 4 Carbon", "Gemini 4 Carbon")
    assert not any(r["locked"] for b in block for r in b["rows"])
    # режимы duo/pair в этот блок не входят: у них свои алиасы профиля claude
    assert {"duo", "pair", "solo"}.isdisjoint({b["mode"] for b in block})
    modes = env.data.models()["modes"]["pair2"]
    assert [m["label"] for m in modes] == ["GLM 5.3", "Gemini 4 Neon"]               # состав режима — тоже виден


def test_models_agy_block_shows_user_values_and_project_overrides(env):
    add_project(env, project_layer={"pair2": {"reviewer": {"model": "Gemini 4 Carbon"}}})
    wjson(_user_file(), {"pair2": {"executor": {"model": "GLM 5.4"}}})
    ex, rv = agy_row(env, "pair2", "executor"), agy_row(env, "pair2", "reviewer")
    assert ex["model_value"] == "GLM 5.4" and ex["effective_model"] == "GLM 5.4" and ex["inherited_model"] == "GLM 5.3"
    assert rv["project_overrides"] == [{"project": "alpha", "value": "Gemini 4 Carbon", "field": "модель"}]


def test_running_agy_series_locks_its_own_keys_only(env):
    repo = add_project(env)
    hold(env, add_series(repo, "p2", phase="impl", mode="pair2", executor_model=""))
    ex, rv = agy_row(env, "pair2", "executor"), agy_row(env, "pair2", "reviewer")
    assert ex["locked"] and rv["locked"] and ex["locked_by"][0]["task"] == "p2" and ex["locked_by"][0]["mode"] == "pair2"
    assert not agy_row(env, "expert", "executor")["locked"] and not agy_row(env, "gemini", "reviewer")["locked"]
    with_list(env)
    code, out = env.data.save_models({"pair2.reviewer.model": "Gemini 4 Carbon", "gemini.reviewer.effort": "low"})
    assert code == 409 and list(out["locked"]) == ["pair2.reviewer.model"] and not _user_file().exists()
    assert env.data.save_models({"gemini.reviewer.effort": "low"})[0] == 200          # соседний режим свободен


def test_pinned_executor_with_embedded_level_is_free_both_fields(env):
    """Серия закрепила `gemini-4-neon-high`: модель и уровень этого slug уже зашиты в state, поэтому правка настроек
    исполнителя серию не затрагивает — ни одно поле не блокируется (проверяющий этой серии — блокируется)."""
    repo = add_project(env)
    hold(env, add_series(repo, "g1", phase="impl", mode="gemini", executor_model="gemini-4-neon-high"))
    with_list(env)
    ex, rv = agy_row(env, "gemini", "executor"), agy_row(env, "gemini", "reviewer")
    assert not (ex["locked"] or ex["model_locked"] or ex["effort_locked"]) and ex["locked_by"] == []
    assert rv["model_locked"] and rv["effort_locked"] and rv["locked"]
    code, out = env.data.save_models({"gemini.executor.model": "Gemini 4 Carbon", "gemini.executor.effort": "medium"})
    assert code == 200 and out["changed"] == ["gemini.executor.effort", "gemini.executor.model"]


def test_pinned_executor_without_level_frees_model_but_locks_effort_per_field(env):
    """Закреплён slug без уровня (`glm-5.3`): модель свободна, уровень блокируется (его передают флагом на каждом
    вызове). Блокировки раздельные — UI не должен гасить поле модели из-за уровня."""
    repo = add_project(env)
    hold(env, add_series(repo, "p2", phase="impl", mode="pair2", executor_model="glm-5.3"))
    with_list(env)
    ex = agy_row(env, "pair2", "executor")
    assert ex["locked"] and not ex["model_locked"] and ex["effort_locked"]
    assert ex["model_locked_by"] == [] and {b["task"] for b in ex["effort_locked_by"]} == {"p2"}
    assert {b["task"] for b in ex["locked_by"]} == {"p2"}                            # сводное поле осталось
    code, out = env.data.save_models({"pair2.executor.model": "GLM 5.4"})
    assert code == 200 and out["changed"] == ["pair2.executor.model"]                # закреплён серией — менять можно
    code, out = env.data.save_models({"pair2.executor.effort": ""})
    assert code == 409 and list(out["locked"]) == ["pair2.executor.effort"]


def test_project_own_key_does_not_lock_machine_layer_key(env):
    repo = add_project(env, project_layer={"pair2": {"reviewer": {"model": "Gemini 4 Carbon"}}})
    hold(env, add_series(repo, "p2", phase="impl", mode="pair2", executor_model="glm-5.3"))
    with_list(env)
    assert env.data.save_models({"pair2.reviewer.model": "Gemini 4 Neon"})[0] == 200  # серия берёт модель из проекта
    assert env.data.save_models({"pair2.reviewer.effort": "xhigh"})[0] == 409


# --- сохранение -----------------------------------------------------------------------------------------------------


def test_save_agy_choice_is_read_back_by_the_orchestrator(env):
    add_project(env)
    with_list(env)
    code, out = env.data.save_models({"pair2.executor.model": "GLM 5.4", "pair2.reviewer.effort": "xhigh",
                                      "expert.reviewer.model": "gemini 4 carbon"})
    assert code == 200 and out["changed"] == ["expert.reviewer.model", "pair2.executor.model", "pair2.reviewer.effort"]
    assert json.loads(_user_file().read_text(encoding="utf-8")) == {
        "pair2": {"executor": {"model": "GLM 5.4"}, "reviewer": {"effort": "xhigh"}},
        "expert": {"reviewer": {"model": "gemini 4 carbon"}}}
    cfg = duo.load_config(env.tool, repo=None)                                       # то, что увидит следующий run
    p = duo.expert_cfg(cfg, "pair2")
    assert p["executor"] == {"model": "GLM 5.4", "effort": ""} and p["reviewer"]["effort"] == "xhigh"
    assert p["reviewer"]["model"] == "Gemini 4 Neon" and duo.expert_cfg(cfg, "gemini")["reviewer"]["model"] == "Gemini 4 Carbon"
    assert duo.expert_cfg(cfg, "expert")["reviewer"]["model"] == "gemini 4 carbon"
    assert not [x for x in duo.guard_config_problems(cfg) if "pair2" in x or "expert" in x]


def test_save_agy_none_resets_and_prunes_empty_sections(env):
    add_project(env)
    with_list(env)
    wjson(_user_file(), {"_comment": "моё", "pair2": {"executor": {"model": "GLM 5.4"}, "budget_usd": 5},
                         "parallel": {"isolate_cgroup": True}})
    assert env.data.save_models({"pair2.reviewer.effort": "medium"})[0] == 200
    assert env.data.save_models({"pair2.executor.model": None, "pair2.reviewer.effort": None})[0] == 200
    assert json.loads(_user_file().read_text(encoding="utf-8")) == {
        "_comment": "моё", "pair2": {"budget_usd": 5}, "parallel": {"isolate_cgroup": True}}   # чужие ключи на месте
    assert env.data.save_models({"pair2.budget_usd": None})[0] == 400                # не модель — панель не правит
    wjson(_user_file(), {"pair2": {"executor": {"model": "GLM 5.4"}}})
    assert env.data.save_models({"pair2.executor.model": None})[0] == 200
    assert json.loads(_user_file().read_text(encoding="utf-8")) == {}                # пустая секция не остаётся


@pytest.mark.parametrize("changes,fragment", [
    ({"pair2.executor.model": "GPT-9"}, "нет в `agy models`"),
    ({"pair2.executor.model": 5}, "ожидается строка"),
    ({"pair2.executor.model": ""}, "нет в `agy models`"),
    ({"pair2.reviewer.effort": "ultra"}, "уровень 'ultra' неизвестен"),
    ({"pair2.reviewer.effort": 3}, "ожидается строка"),
    ({"pair2.executor.effort": "high"}, "у модели GLM 5.3 нет уровней рассуждений"),     # GLM без уровней
    ({"pair2.reviewer.model": "GLM 5.4"}, "у модели GLM 5.4 нет уровней рассуждений"),   # Neon high → на GLM остался бы effort
    ({"duo.executor.model": "GLM 5.3"}, "неизвестная настройка"),                        # старые режимы — только алиасы
    ({"pair.reviewer.model": "Gemini 4 Neon"}, "неизвестная настройка"),
    ({"solo.model": "GLM 5.3"}, "не из списка"),
    ({"pair2.executor.thinking": "high"}, "неизвестная настройка"),
])
def test_save_agy_rejects_bad_requests_and_writes_nothing(env, changes, fragment):
    add_project(env)
    with_list(env)
    code, out = env.data.save_models(changes)
    assert code == 400 and fragment in out["error"] and not _user_file().exists()


def test_save_agy_model_and_effort_must_be_consistent_together(env):
    add_project(env)
    with_list(env)
    code, out = env.data.save_models({"pair2.reviewer.model": "GLM 5.4", "pair2.reviewer.effort": ""})
    assert code == 200 and json.loads(_user_file().read_text(encoding="utf-8"))["pair2"]["reviewer"] == {
        "model": "GLM 5.4", "effort": ""}                                            # пара согласована одним запросом
    cfg = duo.load_config(env.tool, repo=None)
    assert duo.expert_cfg(cfg, "pair2")["reviewer"]["model"] == "GLM 5.4"
    code, out = env.data.save_models({"pair2.reviewer.effort": "high"})              # теперь модель без уровней уже в файле
    assert code == 400 and "нет уровней рассуждений" in out["error"]
    assert env.data.save_models({"pair2.reviewer.model": "Gemini 4 Neon", "pair2.reviewer.effort": "high"})[0] == 200


def test_save_agy_effort_with_a_slug_in_the_user_config_is_not_rejected(env):
    """В конфиге руками вписан точный slug варианта (`gemini-4-carbon-high`): правка уровня не должна падать в 400
    из-за того, что семейство ищется только по имени."""
    add_project(env)
    with_list(env)
    wjson(_user_file(), {"gemini": {"reviewer": {"model": "gemini-4-carbon-high"}}})
    assert env.data.save_models({"gemini.reviewer.effort": "medium"})[0] == 200
    assert json.loads(_user_file().read_text(encoding="utf-8"))["gemini"]["reviewer"] == {
        "model": "gemini-4-carbon-high", "effort": "medium"}


def test_saving_claude_aliases_does_not_wait_for_the_agy_model_list(env):
    """`agy models` небыстрая команда: сохранение моделей duo/pair её не ждёт; правка ключей agy — запрашивает."""
    add_project(env)

    class Counting(FakeList):
        calls = 0

        def get(self):
            Counting.calls += 1
            return super().get()

    with_list(env, Counting())
    assert env.data.save_models({"models.feynman2": "sonnet"})[0] == 200 and Counting.calls == 0
    assert env.data.save_models({"pair2.reviewer.effort": "xhigh"})[0] == 200 and Counting.calls == 1


def test_executor_comparison_tells_glm_flash_from_glm(env):
    """Серия закреплена на `glm-5.3-flash`, а в настройке «GLM 5.3»: подстрочное сравнение («glm53» ⊂ «glm53flash»)
    скрыло бы подмену — панель обязана показать расхождение."""
    repo = add_project(env)
    add_series(repo, "f1", phase="impl", mode="pair2", executor_model="glm-5.3-flash", executor_model_source="flag")
    add_series(repo, "f2", phase="impl", mode="pair2", executor_model="glm-5.3", executor_model_source="config")
    add_series(repo, "f3", phase="impl", mode="pair2", executor_model="glm-5.4", executor_model_source="flag")
    rows = {r["task"]: r["executor"] for r in env.data.overview()["series"]}
    assert rows["f1"]["differs"] and rows["f3"]["differs"] and not rows["f2"]["differs"]
    assert rows["f2"]["configured"] == "GLM 5.3" and not env.data.executor_info({}, {"executor_model": ""}, "pair2")


def test_models_row_user_label_counts_effort_too_and_has_per_field_locks_shape(env):
    add_project(env)
    wjson(_user_file(), {"gemini": {"reviewer": {"effort": "low"}}})
    row = agy_row(env, "gemini", "reviewer")
    assert row["model_value"] is None and row["effort_value"] == "low"              # UI: «пользователь», а не «по умолчанию»
    assert {k: row[k] for k in ("model_locked", "effort_locked", "locked")} == {
        "model_locked": False, "effort_locked": False, "locked": False}
    assert row["model_locked_by"] == [] and row["effort_locked_by"] == []


def test_ui_uses_per_field_locks_and_slug_aware_family_lookup():
    """app.js (без браузера): поля блокируются независимо, подпись «пользователь» учитывает и effort, slug в конфиге
    находит семейство — иначе список остаётся пустым."""
    js = (Path(dd.__file__).parent / "dashboard_ui" / "app.js").read_text(encoding="utf-8")
    assert "disabled: row.model_locked" in js and "disabled: row.effort_locked" in js
    assert "row.model_value != null || row.effort_value != null" in js
    assert "Object.values(f.slugs" in js and "curFam" in js


def test_save_agy_without_model_list_refuses_models_but_allows_effort_and_reset(env):
    add_project(env)
    with_list(env, FakeList(fail="`agy models` не вернул список моделей (rc=1)"))
    code, out = env.data.save_models({"pair2.executor.model": "GLM 5.4"})
    assert code == 400 and "выбор модели невозможен" in out["error"] and "rc=1" in out["error"]
    assert not _user_file().exists()
    assert env.data.save_models({"pair2.reviewer.effort": "xhigh"})[0] == 200        # уровень списка не требует
    assert env.data.save_models({"pair2.reviewer.effort": None})[0] == 200           # сброс — тоже
    env.data = dd.Data(duo, env.cfg, now=lambda: T)                                  # сервис вообще не подключён
    code, out = env.data.save_models({"pair2.executor.model": "GLM 5.4"})
    assert code == 400 and "не подключён" in out["error"]


def test_save_mixes_claude_aliases_and_agy_keys_in_one_all_or_nothing_request(env):
    repo = add_project(env)
    with_list(env)
    assert env.data.save_models({"models.feynman2": "sonnet", "pair2.reviewer.effort": "medium"})[0] == 200
    cfg = duo.load_config(env.tool, repo=None)
    assert duo.role_model(cfg, "reviewer", "feynman2") == "sonnet" and duo.expert_cfg(cfg, "pair2")["reviewer"]["effort"] == "medium"
    hold(env, add_series(repo, "p", phase="impl", mode="pair"))                       # pair блокирует feynman2, но не pair2
    code, out = env.data.save_models({"models.feynman2": "haiku", "pair2.reviewer.effort": "high"})
    assert code == 409 and list(out["locked"]) == ["models.feynman2"]
    assert duo.expert_cfg(duo.load_config(env.tool, repo=None), "pair2")["reviewer"]["effort"] == "medium"   # ничего не записано


def test_agy_keys_registry_matches_modes_and_roles():
    assert dd.AGY_MODES == duo.AGY_MODES
    assert dd.AGY_KEYS == tuple(f"{m}.{r}.{f}" for m in dd.AGY_MODES for r in ("executor", "reviewer")
                                for f in ("model", "effort"))
    assert dd.agy_key("pair2", "executor", "model") == "pair2.executor.model"
    assert Path(dam.__file__).parent == Path(dd.__file__).parent
