"""`duo dashboard start|stop|status|serve` — локальная веб-панель: серии и выбор моделей персонажей.

Панель — отдельный процесс и НЕ часть пайплайна: оркестратор о ней не знает, её запуск/остановка серии не
затрагивают (она не держит ни одного замка серии и ничего не пишет в pipeline/). Единственная запись панели
в данные — машинный слой конфига (`~/.config/duo-pipeline/config.json`, вне git) при сохранении моделей.

Безопасность: слушает только адрес из dashboard.host (по умолчанию 127.0.0.1); каждый запрос проверяется по
заголовку Host (защита от DNS-rebinding); запись (POST) — только с Origin своей страницы и токеном,
который вшивается в страницу при её отдаче и живёт до остановки сервера.
"""

from __future__ import annotations

import hmac
import json
import os
import secrets
import signal
import subprocess
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from dashboard_agy_models import AgyModelsService
from dashboard_data import Data
from dashboard_quota import QuotaService
from dashboard_quota_agy import AgyQuotaService

UI_DIR = Path(__file__).resolve().parent / "dashboard_ui"
STATIC = {"/": ("index.html", "text/html; charset=utf-8"),
          "/app.js": ("app.js", "text/javascript; charset=utf-8"),
          "/style.css": ("style.css", "text/css; charset=utf-8")}
MAX_BODY = 64 * 1024
LOOPBACK = ("127.0.0.1", "localhost", "::1")
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; "
       "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


# --- состояние процесса панели (вне репозитория) -------------------------------------------------------------


def state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "duo-dashboard"


def state_file() -> Path:
    return state_dir() / "dashboard.json"


def log_file() -> Path:
    return state_dir() / "dashboard.log"


def read_state() -> dict | None:
    try:
        data = json.loads(state_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("pid"), int) else None


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def pid_is_dashboard(pid: int) -> bool:
    """Тот ли это процесс: pid мог быть переиспользован ядром после аварийной смерти панели, а `stop` не должен
    убить чужой процесс. Признак — командная строка `… dashboard serve`."""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False
    args = [a.decode("utf-8", "replace") for a in raw.split(b"\0") if a]
    return "dashboard" in args and "serve" in args


def running_state() -> dict | None:
    """Состояние живой панели либо None (файл-остаток от мёртвой/чужой не считается)."""
    st = read_state()
    if st and pid_alive(st["pid"]) and pid_is_dashboard(st["pid"]):
        return st
    return None


def write_state(info: dict) -> None:
    state_dir().mkdir(parents=True, exist_ok=True)
    tmp = state_file().with_name(f".dashboard.json.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, state_file())


def url_of(info: dict) -> str:
    host = info.get("host") or "127.0.0.1"
    return f"http://{'[' + host + ']' if ':' in host else host}:{info.get('port')}/"


# --- HTTP ------------------------------------------------------------------------------------------------------


def make_handler(core, cfg: dict, token: str, hosts: set[str], origins: set[str], quota=None, agy_quota=None,
                 agy_models=None):
    class Handler(BaseHTTPRequestHandler):
        server_version = "duo-dashboard"
        protocol_version = "HTTP/1.0"           # без keep-alive: непрочитанное тело отказа не портит следующий запрос

        def log_message(self, fmt, *args):                      # тишина: журнал панели — только ошибки
            return

        # ----- утилиты ----------------------------------------------------------------------------------
        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", CSP)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, code: int, obj) -> None:
            self._send(code, json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8"),
                       "application/json; charset=utf-8")

        def _host_ok(self) -> bool:
            return (self.headers.get("Host") or "").strip().lower() in hosts

        def _data(self) -> Data:
            return Data(core, cfg, agy_models=agy_models)

        # ----- GET --------------------------------------------------------------------------------------
        def do_GET(self):                                       # имя задано http.server
            if not self._host_ok():
                return self._json(403, {"error": "неверный заголовок Host"})
            u = urlparse(self.path)
            if u.path == "/favicon.ico":                        # браузер просит сам; ответ без тела, без 404 в консоли
                self.send_response(204)
                self.send_header("Cache-Control", "max-age=86400")
                self.end_headers()
                return
            if u.path in STATIC:
                name, ctype = STATIC[u.path]
                try:
                    body = (UI_DIR / name).read_bytes()
                except OSError:
                    return self._json(404, {"error": f"нет файла интерфейса {name}"})
                if name == "index.html":
                    body = body.replace(b"__DUO_TOKEN__", token.encode("ascii"))
                return self._send(200, body, ctype)
            try:
                if u.path == "/api/overview":
                    return self._json(200, self._data().overview())
                if u.path == "/api/models":
                    return self._json(200, self._data().models())
                if u.path == "/api/quota":
                    return self._json(200, quota_snapshot(quota))
                if u.path == "/api/quota/agy":
                    return self._json(200, quota_snapshot(agy_quota, groups=True))
                if u.path == "/api/agy/models":
                    return self._json(200, agy_models_snapshot(agy_models))
                if u.path == "/api/series":
                    q = parse_qs(u.query)
                    row = self._data().series_detail((q.get("project") or [""])[0], (q.get("task") or [""])[0])
                    return self._json(200, row) if row else self._json(404, {"error": "серия не найдена"})
            except Exception:                                   # панель не должна падать от одной плохой серии
                traceback.print_exc()
                return self._json(500, {"error": "внутренняя ошибка панели (подробности — в её журнале)"})
            return self._json(404, {"error": "нет такого пути"})

        # ----- POST -------------------------------------------------------------------------------------
        def do_POST(self):
            if not self._host_ok():
                return self._json(403, {"error": "неверный заголовок Host"})
            if urlparse(self.path).path != "/api/models":
                return self._json(404, {"error": "нет такого пути"})
            origin = self.headers.get("Origin")
            if origin is not None and origin.lower() not in origins:
                return self._json(403, {"error": "чужой Origin"})
            if not hmac.compare_digest((self.headers.get("X-Duo-Token") or "").encode("utf-8", "replace"),
                                       token.encode("ascii")):
                return self._json(403, {"error": "нет токена панели — обновите страницу"})
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = -1
            if not 0 < n <= MAX_BODY:
                return self._json(400, {"error": "тело запроса пусто или больше 64 КиБ"})
            try:
                payload = json.loads(self.rfile.read(n).decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                return self._json(400, {"error": "ожидается JSON"})
            changes = payload.get("changes") if isinstance(payload, dict) else None
            try:
                code, out = self._data().save_models(changes)
            except Exception:
                traceback.print_exc()
                return self._json(500, {"error": "внутренняя ошибка панели (подробности — в её журнале)"})
            self._json(code, out)

        def do_PUT(self):
            self._json(405, {"error": "метод не поддерживается"})

        do_DELETE = do_PATCH = do_PUT

    return Handler


def quota_snapshot(quota, groups: bool = False) -> dict:
    """Ответ /api/quota (z.ai, `windows`) и /api/quota/agy (Antigravity, `groups`). Квота — побочная информация:
    любой сбой превращается в «недоступно» ТОЛЬКО для неё (HTTP 200), чтобы остальная панель не зависела ни от
    Chrome, ни от перегруженного сервиса z.ai, ни от медленной команды agy."""
    try:
        return quota.get()
    except Exception:
        traceback.print_exc()
        return {"enabled": True, "ok": False, "state": "unavailable", "stale": False,
                **({"groups": []} if groups else {"windows": []}),
                "message": "внутренняя ошибка получения квоты (подробности — в журнале панели)"}


def agy_models_snapshot(service) -> dict:
    """Ответ /api/agy/models: список моделей Antigravity CLI для выбора в режимах expert/gemini/pair2. Как и квота —
    побочная информация: любой сбой — «недоступно» (HTTP 200) только для этого блока."""
    try:
        return service.get()
    except Exception:
        traceback.print_exc()
        return {"ok": False, "state": "unavailable", "stale": False, "families": [],
                "message": "внутренняя ошибка получения списка моделей (подробности — в журнале панели)"}


def build_server(core, cfg: dict, host: str, port: int, quota=None,
                 agy_quota=None, agy_models=None) -> tuple[ThreadingHTTPServer, str]:
    """Сервер и токен записи. Для порта 0 допустимые Host/Origin считаются по фактическому порту."""
    token = secrets.token_urlsafe(24)
    if quota is None:
        quota = QuotaService(cfg)
    if agy_quota is None:
        agy_quota = AgyQuotaService(cfg, core=core)
    if agy_models is None:
        agy_models = AgyModelsService(cfg, core=core)

    class Srv(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    hosts: set[str] = set()
    origins: set[str] = set()
    handler = make_handler(core, cfg, token, hosts, origins, quota, agy_quota, agy_models)
    srv = Srv((host, port), handler)
    real = srv.server_address[1]
    names = {host, *LOOPBACK} if host in LOOPBACK else {host}
    for h in names:
        hp = f"[{h}]:{real}" if ":" in h else f"{h}:{real}"
        hosts.add(hp.lower())
        origins.add(f"http://{hp}".lower())
    return srv, token


def serve(core, cfg: dict, host: str, port: int) -> int:
    running = running_state()
    if running:
        print(f"панель уже запущена: {url_of(running)} (pid {running['pid']})")
        return 0
    try:
        srv, _token = build_server(core, cfg, host, port)
    except OSError as e:
        print(f"ОШИБКА: не удалось занять {host}:{port} — {e}. Другой порт: --port N или dashboard.port в конфиге",
              file=sys.stderr)
        return 1
    real = srv.server_address[1]
    info = {"pid": os.getpid(), "host": host, "port": real, "started_at": time.time()}
    write_state(info)
    if host not in LOOPBACK:
        print(f"ВНИМАНИЕ: панель слушает {host}, а не localhost — страница доступна по сети; запись настроек "
              f"защищена токеном, чтение данных серий — нет", file=sys.stderr, flush=True)

    def stop(*_):
        threading.Thread(target=srv.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    print(f"дашборд: {url_of(info)} (pid {os.getpid()}); остановка: duo dashboard stop", flush=True)
    try:
        srv.serve_forever(poll_interval=0.25)
    finally:
        srv.server_close()
        cur = read_state()
        if cur and cur.get("pid") == os.getpid():
            try:
                state_file().unlink()
            except OSError:
                pass
    return 0


# --- команды -----------------------------------------------------------------------------------------------------


def _spawn_default(argv: list[str]) -> subprocess.Popen:
    state_dir().mkdir(parents=True, exist_ok=True)
    out = open(log_file(), "ab")
    try:
        return subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                start_new_session=True, close_fds=True)
    finally:
        out.close()


def cmd_start(core, cfg: dict, host: str, port: int, spawn=None, wait_sec: float = 8.0) -> int:
    running = running_state()
    if running:
        print(f"панель уже запущена: {url_of(running)} (pid {running['pid']})")
        return 0
    argv = [sys.executable, str(Path(core.SCRIPT_DIR) / "duo_pipeline.py"),
            "--config", str(cfg.get("_config_path") or core.DEFAULT_CONFIG),
            "dashboard", "serve", "--host", host, "--port", str(port)]
    proc = (spawn or _spawn_default)(argv)
    deadline = time.time() + wait_sec
    while time.time() < deadline:
        st = read_state()
        if st and st.get("pid") == getattr(proc, "pid", None) and pid_alive(st["pid"]):
            print(f"панель запущена: {url_of(st)} (pid {st['pid']}); остановка: duo dashboard stop")
            return 0
        if proc.poll() is not None:
            break
        time.sleep(0.1)
    tail = ""
    try:
        tail = "\n".join(log_file().read_text(encoding="utf-8", errors="replace").splitlines()[-8:])
    except OSError:
        pass
    print(f"ОШИБКА: панель не поднялась за {wait_sec:g} с; журнал {log_file()}:\n{tail}", file=sys.stderr)
    return 1


def cmd_stop(wait_sec: float = 5.0) -> int:
    st = read_state()
    if not st:
        print("панель не запущена")
        return 0
    pid = st["pid"]
    if not pid_alive(pid):
        state_file().unlink(missing_ok=True)
        print(f"панель не запущена (убран файл состояния от pid {pid})")
        return 0
    if not pid_is_dashboard(pid):
        print(f"pid {pid} из файла состояния — не панель (номер переиспользован); процесс не тронут, "
              f"файл состояния удалён", file=sys.stderr)
        state_file().unlink(missing_ok=True)
        return 1
    os.kill(pid, signal.SIGTERM)
    deadline = time.time() + wait_sec
    while time.time() < deadline and pid_alive(pid):
        time.sleep(0.1)
    if pid_alive(pid):
        os.kill(pid, signal.SIGKILL)
    state_file().unlink(missing_ok=True)
    print(f"панель остановлена (pid {pid})")
    return 0


def cmd_status() -> int:
    st = running_state()
    if st:
        age = int(time.time() - float(st.get("started_at") or time.time()))
        print(f"панель работает: {url_of(st)} (pid {st['pid']}, {age // 3600} ч {age % 3600 // 60:02d} мин)")
        return 0
    print("панель не запущена: duo dashboard start")
    return 3


def cmd_dashboard(cfg: dict, args, core) -> int:
    dsh = {**core.DEFAULTS["dashboard"], **(cfg.get("dashboard") or {})}
    if args.host:
        dsh["host"] = args.host
    if args.port is not None:
        dsh["port"] = args.port
    bad = [b for b in core.guard_config_problems({"dashboard": dsh}) if b.startswith("dashboard")]
    if bad:
        print("ОШИБКА: " + "; ".join(bad), file=sys.stderr)
        return 2
    if args.action == "serve":
        return serve(core, cfg, dsh["host"], dsh["port"])
    if args.action == "start":
        return cmd_start(core, cfg, dsh["host"], dsh["port"])
    if args.action == "stop":
        return cmd_stop()
    return cmd_status()
