"""Дашборд: HTTP-сервер, защита записи, жизненный цикл `duo dashboard start|stop|status`.

Что фиксируют тесты:
  * Host проверяется на КАЖДОМ запросе (защита от DNS-rebinding), запись — только с Origin своей страницы и токеном,
    токен вшивается в страницу; блокировка (409) и валидация (400) доходят до клиента;
  * панель не пишет ничего в данные серий: после всех запросов pipeline/ нетронут, кроме пользовательского слоя;
  * `stop` не убивает чужой процесс с переиспользованным pid, убирает файл-остаток от мёртвой панели;
  * `start` → `status` → `stop` как настоящие процессы (порт 0, 127.0.0.1) и остановка не влияет на серию.
Без claude и сети; XDG — во временных каталогах (conftest).
"""

from __future__ import annotations

import fcntl
import http.client
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import pytest

import dashboard_cmd as dc
from tests.unit.test_duo_pipev3 import duo

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
TOOL = {"model": "sonnet", "models": {"executor": "sonnet", "reviewer": "opus"},
        "model_expect": {"opus": "glm-5.4", "sonnet": "glm-5.3", "haiku": "glm-5.3-flash"},
        "duo": {"members_plan": ["socrates2", "feynman2"], "members_impl": ["torvalds2", "meadows2"]},
        "pair": {"reviewer_plan": "feynman2", "reviewer_impl": "torvalds2"}}


def _tool(tmp: Path) -> Path:
    prof = tmp / "prof"
    prof.mkdir(exist_ok=True)
    (prof / "settings.json").write_text(json.dumps({"env": {"ANTHROPIC_DEFAULT_OPUS_MODEL": "glm-5.4[1m]"}}),
                                        encoding="utf-8")
    p = tmp / "tool.json"
    p.write_text(json.dumps({**TOOL, "claude_config_dir": str(prof)}), encoding="utf-8")
    return p


def _project_with_running_series(tmp: Path, held: list) -> Path:
    repo = tmp / "alpha"
    td = repo / "pipeline" / "t1"
    (td / "transcripts").mkdir(parents=True)
    now = time.time()
    (td / "state.json").write_text(json.dumps({
        "task": "t1", "phase": "impl", "mode": "pair", "spent_usd": 1.0, "executor_model": "sonnet",
        "created": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now - 600)), "state_updated_at": now,
        "verdicts": []}), encoding="utf-8")
    (td / "orchestrator.log").write_text("[10:00:00] идёт\n", encoding="utf-8")
    f = open(td / ".lock", "w")
    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    held.append(f)
    duo.save_projects([repo])
    return repo


@pytest.fixture
def srv(tmp_path: Path):
    held: list = []
    repo = _project_with_running_series(tmp_path, held)
    server, token = dc.build_server(duo, {"_config_path": str(_tool(tmp_path))}, "127.0.0.1", 0)
    th = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    th.start()
    port = server.server_address[1]
    yield SimpleNamespace(port=port, token=token, repo=repo, tmp=tmp_path)
    server.shutdown()
    server.server_close()
    th.join(5)
    for f in held:
        f.close()


def req(s, method: str, path: str, body=None, headers: dict | None = None, raw: bytes | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", s.port, timeout=10)
    h = dict(headers or {})
    data = raw
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        h.setdefault("Content-Type", "application/json")
    conn.request(method, path, body=data, headers=h)
    r = conn.getresponse()
    payload = r.read()
    conn.close()
    return r.status, dict(r.getheaders()), payload


def post(s, changes, *, token="auto", origin="auto", **kw):
    h = {}
    if token == "auto":
        h["X-Duo-Token"] = s.token
    elif token is not None:
        h["X-Duo-Token"] = token
    if origin == "auto":
        h["Origin"] = f"http://127.0.0.1:{s.port}"
    elif origin is not None:
        h["Origin"] = origin
    code, _, pl = req(s, "POST", "/api/models", {"changes": changes}, h, **kw)
    return code, json.loads(pl)


# --- чтение ----------------------------------------------------------------------------------------------------


def test_static_pages_carry_token_and_security_headers(srv):
    code, hdr, body = req(srv, "GET", "/")
    html = body.decode("utf-8")
    assert code == 200 and "__DUO_TOKEN__" not in html and srv.token in html
    assert "default-src 'none'" in hdr["Content-Security-Policy"] and hdr["Cache-Control"] == "no-store"
    assert hdr["X-Content-Type-Options"] == "nosniff"
    assert "http://" not in re.sub(r"http://www\.w3\.org", "", html)           # никаких внешних ресурсов (CDN)
    for path, ctype in (("/app.js", "text/javascript"), ("/style.css", "text/css")):
        code, hdr, body = req(srv, "GET", path)
        assert code == 200 and hdr["Content-Type"].startswith(ctype) and body
        assert srv.token.encode() not in body                                   # токен только в HTML страницы
    assert req(srv, "GET", "/favicon.ico")[0] == 204                            # без 404 в консоли браузера
    assert req(srv, "GET", "/index.html")[0] == 404                             # лишних путей к статике нет
    assert req(srv, "GET", "/../duo_pipeline.py")[0] == 404


def test_api_overview_and_models_and_series(srv):
    code, _, body = req(srv, "GET", "/api/overview")
    ov = json.loads(body)
    assert code == 200 and [r["task"] for r in ov["series"]] == ["t1"] and ov["series"][0]["kind"] == "running"
    code, _, body = req(srv, "GET", "/api/models")
    m = json.loads(body)
    assert code == 200 and "models.feynman2" in {r["key"] for r in m["rows"]}
    proj = quote(str(srv.repo))
    code, _, body = req(srv, "GET", f"/api/series?project={proj}&task=t1")
    assert code == 200 and json.loads(body)["task"] == "t1"
    assert req(srv, "GET", f"/api/series?project={proj}&task={quote('нет')}")[0] == 404
    assert req(srv, "GET", "/api/nothing")[0] == 404


def test_foreign_host_header_is_refused_everywhere(srv):
    for method, path in (("GET", "/"), ("GET", "/api/overview"), ("GET", "/app.js"), ("POST", "/api/models")):
        code, _, _ = req(srv, method, path, headers={"Host": "evil.example"}, raw=b"{}" if method == "POST" else None)
        assert code == 403, (method, path)
    assert req(srv, "GET", "/api/overview", headers={"Host": f"localhost:{srv.port}"})[0] == 200    # свои имена — можно
    assert req(srv, "GET", "/api/overview", headers={"Host": f"127.0.0.1:{srv.port + 1}"})[0] == 403  # чужой порт — нет


def test_server_survives_a_broken_series(srv):
    bad = srv.repo / "pipeline" / "bad"
    bad.mkdir()
    (bad / "state.json").write_text("{не json", encoding="utf-8")
    assert req(srv, "GET", "/api/overview")[0] == 200


# --- запись ----------------------------------------------------------------------------------------------------


def test_post_requires_token_origin_and_valid_payload(srv):
    user = duo._user_config_path()
    assert post(srv, {"models.meadows2": "sonnet"}, token=None)[0] == 403
    assert post(srv, {"models.meadows2": "sonnet"}, token="wrong")[0] == 403
    assert post(srv, {"models.meadows2": "sonnet"}, token="tok\u00e9n")[0] == 403      # не-ASCII в заголовке не роняет
    assert post(srv, {"models.meadows2": "sonnet"}, origin="http://evil.example")[0] == 403
    assert post(srv, {"models.meadows2": "sonnet"}, origin=f"http://127.0.0.1:{srv.port + 1}")[0] == 403
    assert not user.exists()                                                    # ни одна отказанная запись не дошла
    code, out = post(srv, {"models.meadows2": "sonnet"})
    assert code == 200 and out["changed"] == ["models.meadows2"]
    assert json.loads(user.read_text(encoding="utf-8")) == {"models": {"meadows2": "sonnet"}}
    assert post(srv, {"models.meadows2": "sonnet"}, origin=None)[0] == 200      # curl без Origin, но с токеном — можно
    assert post(srv, {"models.нет": "sonnet"})[0] == 400
    assert req(srv, "POST", "/api/models", raw=b"{oops", headers={"X-Duo-Token": srv.token})[0] == 400
    assert req(srv, "POST", "/api/models", raw=b"", headers={"X-Duo-Token": srv.token})[0] == 400
    big = json.dumps({"changes": {"models.socrates2": "haiku"}, "pad": "x" * 70000}).encode()   # корректный JSON, но >64 КиБ
    assert req(srv, "POST", "/api/models", raw=big, headers={"X-Duo-Token": srv.token})[0] == 400
    assert "socrates2" not in json.loads(user.read_text(encoding="utf-8")).get("models", {})
    assert req(srv, "POST", "/api/overview", {"a": 1}, {"X-Duo-Token": srv.token})[0] == 404
    for method in ("PUT", "DELETE", "PATCH"):
        assert req(srv, method, "/api/models", {"changes": {}})[0] == 405


def test_post_locked_persona_returns_409_and_writes_nothing(srv):
    code, out = post(srv, {"models.torvalds2": "haiku"})
    assert code == 409 and out["locked"]["models.torvalds2"][0]["task"] == "t1"
    assert not duo._user_config_path().exists()
    assert post(srv, {"models.socrates2": "haiku"})[0] == 200                   # персонаж не из этой серии — свободен


def test_dashboard_never_writes_into_series_data(srv):
    td = srv.repo / "pipeline" / "t1"
    before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in td.iterdir() if p.is_file()}
    for path in ("/api/overview", "/api/models", f"/api/series?project={quote(str(srv.repo))}&task=t1"):
        req(srv, "GET", path)
    post(srv, {"models.socrates2": "haiku"})
    after = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in td.iterdir() if p.is_file()}
    assert after == before and sorted(p.name for p in td.iterdir()) == [".lock", "orchestrator.log", "state.json",
                                                                         "transcripts"]


def test_probe_does_not_disturb_orchestrator_flock(srv):
    """Панель не должна мешать стартующему `run`: пока она опрашивает серии, `LOCK_EX|LOCK_NB` другого процесса
    на ЧУЖОМ свободном замке берётся без отказа (панель не держит замков даже на мгновение)."""
    free = srv.repo / "pipeline" / "free"
    free.mkdir()
    (free / "state.json").write_text(json.dumps({"task": "free", "phase": "plan", "created": "2026-01-01T00:00:00",
                                                 "state_updated_at": 1.0}), encoding="utf-8")
    (free / ".lock").write_text("", encoding="utf-8")
    stop = threading.Event()
    fails: list = []

    def hammer():
        while not stop.is_set():
            req(srv, "GET", "/api/overview")

    t = threading.Thread(target=hammer, daemon=True)
    t.start()
    try:
        for _ in range(200):
            with open(free / ".lock", "w") as f:
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    fails.append(1)
    finally:
        stop.set()
        t.join(5)
    assert not fails


# --- состояние процесса панели --------------------------------------------------------------------------------


def _fake_dashboard_proc() -> subprocess.Popen:
    """Процесс, у которого в командной строке есть `dashboard serve` (как у настоящей панели)."""
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "dashboard", "serve"],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def test_pid_is_dashboard_checks_command_line():
    assert not dc.pid_is_dashboard(os.getpid())                                 # pytest — не панель
    assert not dc.pid_is_dashboard(2**22 + 12345)                               # такого процесса нет
    p = _fake_dashboard_proc()
    try:
        deadline = time.time() + 5
        while time.time() < deadline and not dc.pid_is_dashboard(p.pid):
            time.sleep(0.05)
        assert dc.pid_is_dashboard(p.pid)
    finally:
        p.kill()
        p.wait(5)


def test_state_file_roundtrip_and_garbage():
    assert dc.read_state() is None and dc.running_state() is None
    dc.write_state({"pid": os.getpid(), "host": "127.0.0.1", "port": 9, "started_at": 1.0})
    assert dc.read_state()["port"] == 9
    assert dc.running_state() is None                                           # pid жив, но это не панель
    dc.state_file().write_text("мусор", encoding="utf-8")
    assert dc.read_state() is None
    dc.state_file().write_text(json.dumps({"pid": "x"}), encoding="utf-8")
    assert dc.read_state() is None
    assert dc.url_of({"host": "::1", "port": 5}) == "http://[::1]:5/" and dc.url_of({"port": 7}) == "http://127.0.0.1:7/"


def test_stop_with_nothing_or_stale_state(capsys):
    assert dc.cmd_stop() == 0 and "не запущена" in capsys.readouterr().out
    dc.write_state({"pid": 2**22 + 777, "host": "127.0.0.1", "port": 1, "started_at": 1.0})
    assert dc.cmd_stop() == 0 and not dc.state_file().exists()                  # остаток от мёртвой панели убран
    assert "убран файл состояния" in capsys.readouterr().out


def test_stop_refuses_to_kill_a_foreign_process_with_reused_pid(capsys):
    foreign = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], stdin=subprocess.DEVNULL)
    try:
        dc.write_state({"pid": foreign.pid, "host": "127.0.0.1", "port": 1, "started_at": 1.0})
        assert dc.cmd_stop() == 1
        assert foreign.poll() is None                                           # чужой процесс жив
        assert "не панель" in capsys.readouterr().err and not dc.state_file().exists()
    finally:
        foreign.kill()
        foreign.wait(5)


def test_stop_terminates_a_real_dashboard_process(capsys):
    p = _fake_dashboard_proc()
    try:
        deadline = time.time() + 5
        while time.time() < deadline and not dc.pid_is_dashboard(p.pid):
            time.sleep(0.05)
        dc.write_state({"pid": p.pid, "host": "127.0.0.1", "port": 1, "started_at": time.time()})
        assert dc.cmd_status() == 0 and "панель работает" in capsys.readouterr().out
        assert dc.cmd_stop() == 0 and p.wait(5) == -signal.SIGTERM
        assert not dc.state_file().exists() and dc.cmd_status() == 3
    finally:
        if p.poll() is None:
            p.kill()
            p.wait(5)


def test_start_reports_success_and_failure_via_injected_spawn(capsys):
    captured: dict = {}

    def good(argv):
        captured["argv"] = argv
        p = _fake_dashboard_proc()
        dc.write_state({"pid": p.pid, "host": "127.0.0.1", "port": 4321, "started_at": time.time()})
        captured["proc"] = p
        return p

    try:
        deadline_ok = dc.cmd_start(duo, {"_config_path": "/x/tool.json"}, "127.0.0.1", 4321, spawn=good, wait_sec=5)
        assert deadline_ok == 0 and "http://127.0.0.1:4321/" in capsys.readouterr().out
        argv = captured["argv"]
        assert argv[1].endswith("duo_pipeline.py") and argv[-6:] == ["dashboard", "serve", "--host", "127.0.0.1",
                                                                      "--port", "4321"]
        assert argv[argv.index("--config") + 1] == "/x/tool.json"
        deadline = time.time() + 5
        while time.time() < deadline and not dc.pid_is_dashboard(captured["proc"].pid):
            time.sleep(0.05)
        assert dc.cmd_start(duo, {}, "127.0.0.1", 4321, spawn=good) == 0          # уже запущена: второй не поднимаем
        assert "уже запущена" in capsys.readouterr().out
    finally:
        captured["proc"].kill()
        captured["proc"].wait(5)
        dc.state_file().unlink(missing_ok=True)

    def dies(argv):
        return subprocess.Popen([sys.executable, "-c", "pass"])
    assert dc.cmd_start(duo, {}, "127.0.0.1", 4321, spawn=dies, wait_sec=5) == 1
    assert "не поднялась" in capsys.readouterr().err


def test_cmd_dashboard_validates_host_and_port(capsys):
    ns = SimpleNamespace(action="status", host=None, port=99999)
    assert dc.cmd_dashboard({}, ns, duo) == 2 and "dashboard.port" in capsys.readouterr().err
    assert dc.cmd_dashboard({}, SimpleNamespace(action="status", host=" ", port=None), duo) == 2
    assert dc.cmd_dashboard({"dashboard": {"port": "80"}}, SimpleNamespace(action="status", host=None, port=None),
                            duo) == 2
    assert dc.cmd_dashboard({}, SimpleNamespace(action="status", host=None, port=None), duo) == 3


def test_serve_reports_busy_port(capsys):
    busy, _ = dc.build_server(duo, {}, "127.0.0.1", 0)
    try:
        port = busy.server_address[1]
        assert dc.serve(duo, {}, "127.0.0.1", port) == 1 and "не удалось занять" in capsys.readouterr().err
        assert not dc.state_file().exists()
    finally:
        busy.server_close()


# --- настоящий жизненный цикл: отдельные процессы ----------------------------------------------------------------


def _cli(tool: Path, *args: str, env=None) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(REPO_ROOT / "duo_pipeline.py"), "--config", str(tool), *args],
                          capture_output=True, text=True, timeout=60, env=env, cwd=str(REPO_ROOT))


def test_start_status_stop_as_real_processes_do_not_touch_a_running_series(tmp_path: Path):
    held: list = []
    repo = _project_with_running_series(tmp_path, held)
    tool = _tool(tmp_path)
    td = repo / "pipeline" / "t1"
    before = (td / "state.json").read_bytes()
    env = {**os.environ, "XDG_CONFIG_HOME": str(tmp_path / "xdg-config"), "XDG_STATE_HOME": str(tmp_path / "xdg-state"),
           "PYTHONDONTWRITEBYTECODE": "1"}
    try:
        r = _cli(tool, "dashboard", "start", "--port", "0", env=env)
        assert r.returncode == 0, r.stdout + r.stderr
        url = re.search(r"http://127\.0\.0\.1:\d+/", r.stdout).group(0)
        assert _cli(tool, "dashboard", "status", env=env).returncode == 0
        again = _cli(tool, "dashboard", "start", "--port", "0", env=env)
        assert again.returncode == 0 and "уже запущена" in again.stdout
        with urllib.request.urlopen(url + "api/overview", timeout=10) as resp:
            ov = json.loads(resp.read())
        assert [x["kind"] for x in ov["series"]] == ["running"]                 # серию видит, замок не трогает
        with urllib.request.urlopen(url, timeout=10) as resp:
            assert b"duo" in resp.read().lower()
        stop = _cli(tool, "dashboard", "stop", env=env)
        assert stop.returncode == 0 and "остановлена" in stop.stdout
        assert _cli(tool, "dashboard", "status", env=env).returncode == 3
        with pytest.raises(OSError):
            urllib.request.urlopen(url + "api/overview", timeout=3)
        assert (td / "state.json").read_bytes() == before                        # серия не заметила ни старт, ни стоп
        probe = open(td / ".lock")
        with pytest.raises(BlockingIOError):                                     # замок серии по-прежнему держит «оркестратор»
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        probe.close()
    finally:
        _cli(tool, "dashboard", "stop", env=env)
        for f in held:
            f.close()
