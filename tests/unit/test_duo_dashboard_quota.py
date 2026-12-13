"""Дашборд: панель квоты подписки GLM (`dashboard_quota.py`, маршрут `/api/quota`).

Что фиксируют тесты:
  * разбор ответа API: окна «5 часов / неделя / MCP», порядок, время сброса в Москве, мусор в limits не роняет;
  * причина недоступности названа понятно (нет Chrome / нет вкладки z.ai / нет входа / сервис перегружен);
  * ошибка — значение, а не исключение: кэш (успех живёт refresh_sec, неудача ≤ 30 с), устаревшие данные до 1 часа,
    один запрос за раз (параллельные получают «идёт запрос», а не очередь);
  * CDP-клиент работает по настоящему сокету с поддельным Chrome: подключается только к вкладке с хостом z.ai
    (look-alike и http отвергаются), выдерживает ping/события/фрагменты/большие кадры, таймаут и обрыв — QuotaError;
  * сбой квоты НЕ ломает панель: `/api/quota` отвечает 200 с состоянием, остальные маршруты работают;
  * конфиг `dashboard.quota` валидируется.
Без claude, без настоящего Chrome и сети: поддельный Chrome — локальный сокет на 127.0.0.1 (порт 0).
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import socket
import struct
import threading
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

import dashboard_cmd as dc
import dashboard_quota as dq
from tests.unit.test_duo_dashboard_server import _project_with_running_series, _tool, req
from tests.unit.test_duo_pipev3 import duo

MSK = ZoneInfo("Europe/Moscow")


def ts(y, mo, d, h, mi, s=0) -> float:
    return datetime(y, mo, d, h, mi, s, tzinfo=MSK).timestamp()


NOW = ts(2026, 12, 4, 15, 0)


def limits_data(**over) -> dict:
    data = {"level": "max", "limits": [
        {"type": "TOKENS_LIMIT", "unit": 6, "number": 1, "percentage": 26,
         "nextResetTime": int(ts(2026, 12, 10, 18, 50, 55) * 1000)},
        {"type": "TIME_LIMIT", "unit": 5, "number": 1, "usage": 4000, "currentValue": 212, "remaining": 3788,
         "percentage": 5, "nextResetTime": int(ts(2026, 12, 14, 20, 56, 23) * 1000),
         "usageDetails": [{"modelCode": "search-prime", "usage": 190}, {"modelCode": "web-reader", "usage": 22}]},
        {"type": "TOKENS_LIMIT", "unit": 3, "number": 5, "percentage": 1,
         "nextResetTime": int(ts(2026, 12, 4, 18, 6, 15) * 1000)},
    ]}
    data.update(over)
    return data


def raw_ok(**over) -> dict:
    return {"status": 200, "code": 200, "msg": "ok", "data": limits_data(**over)}


# --- разбор ответа -------------------------------------------------------------------------------------------


def test_parse_windows_order_and_moscow_times():
    tz, label = dq.resolve_tz("Europe/Moscow")
    assert label == "МСК" and tz.utcoffset(datetime(2026, 12, 4)).total_seconds() == 3 * 3600
    wins = dq.parse_windows(limits_data(), tz, NOW)
    assert [w["key"] for w in wins] == ["5h", "week", "mcp"]
    five, week, mcp = wins
    assert (five["label"], five["percent"], five["reset_local"]) == ("5 часов", 1, "18:06")      # сегодня — без даты
    assert (week["label"], week["percent"], week["reset_local"]) == ("неделя", 26, "10.12 18:50")
    assert abs(five["reset_at"] - ts(2026, 12, 4, 18, 6, 15)) < 1
    assert (mcp["used"], mcp["limit"], mcp["remaining"]) == (212, 4000, 3788) and mcp["reset_local"] == "14.12 20:56"
    assert mcp["details"] == [{"name": "search-prime", "used": 190}, {"name": "web-reader", "used": 22}]


def test_parse_windows_tolerates_garbage_and_unknown_windows():
    tz, _ = dq.resolve_tz("Europe/Moscow")
    data = {"limits": ["мусор", None, 7, {"type": "TOKENS_LIMIT", "unit": 9, "number": 2, "percentage": 40},
                       {"type": "TIME_LIMIT", "usage": 100, "currentValue": 25, "nextResetTime": "завтра"},
                       {"type": "TOKENS_LIMIT", "unit": 3, "number": 5, "percentage": True}]}
    wins = dq.parse_windows(data, tz, NOW)
    keys = [w["key"] for w in wins]
    assert keys[:2] == ["5h", "mcp"] and keys[2].startswith("other")
    by = {w["key"]: w for w in wins}
    assert by["5h"]["percent"] is None                                   # bool — не число
    assert by["mcp"]["percent"] == 25.0 and by["mcp"]["reset_at"] is None and by["mcp"]["reset_local"] == ""
    assert by[keys[2]]["percent"] == 40                                  # неизвестное окно не теряется


def test_fmt_moment_day_boundary_and_tz_errors():
    late = ts(2026, 12, 4, 23, 50)
    assert dq.fmt_moment(ts(2026, 12, 5, 0, 10), MSK, late) == "05.12 00:10"
    assert dq.fmt_moment(ts(2026, 12, 4, 23, 55), MSK, late) == "23:55"
    with pytest.raises(ValueError):
        dq.resolve_tz("Нет/Такого")


def test_interpret_names_each_failure_reason():
    tz, _ = dq.resolve_tz("Europe/Moscow")

    def state(raw):
        with pytest.raises(dq.QuotaError) as e:
            dq.interpret(raw, tz, NOW)
        return e.value.state, e.value.message

    assert state({"err": "no_token"})[0] == "not_logged_in"
    st, msg = state({"err": "timeout"})
    assert st == "unavailable" and "не ответил" in msg
    assert state({"err": "fetch_failed"})[0] == "unavailable"
    assert state({"status": 200, "code": 1001, "msg": "Authentication parameter not received", "data": None})[0] == "not_logged_in"
    assert state({"status": 401, "code": None, "msg": None, "data": None})[0] == "not_logged_in"
    st, msg = state({"status": 503, "code": None, "msg": None, "data": None})
    assert st == "unavailable" and "503" in msg
    assert state({"status": 200, "code": 200, "data": {"limits": []}})[0] == "unavailable"
    windows, level = dq.interpret(raw_ok(), tz, NOW)
    assert len(windows) == 3 and level == "max"


# --- сервис: кэш, устаревание, один запрос за раз --------------------------------------------------------------


class Clock:
    def __init__(self, t=NOW):
        self.t = t

    def __call__(self):
        return self.t


def service(script, clock=None, **conf):
    """Сервис с подставным fetcher: script — список ответов (dict → успех, Exception → бросить)."""
    clock = clock or Clock()
    calls = []

    def fetcher(port, timeout):
        calls.append((port, timeout))
        item = script[min(len(calls) - 1, len(script) - 1)]
        if isinstance(item, Exception):
            raise item
        return item

    svc = dq.QuotaService({"dashboard": {"quota": conf}}, fetcher=fetcher, now=clock)
    return svc, calls, clock


def test_service_success_cached_for_refresh_sec_then_refetched():
    svc, calls, clock = service([raw_ok()], refresh_sec=60, chrome_port=4321, timeout_sec=5, _comment="x")
    a = svc.get()
    assert a["ok"] and a["state"] == "ok" and not a["stale"] and a["tz_label"] == "МСК" and a["level"] == "max"
    assert [w["key"] for w in a["windows"]] == ["5h", "week", "mcp"]
    clock.t += 59
    assert svc.get() is a and len(calls) == 1
    assert calls[0] == (4321, 5.0)
    clock.t += 2
    svc.get()
    assert len(calls) == 2
    json.dumps(a, ensure_ascii=False)                                    # ответ сериализуем


def test_service_failure_is_a_value_cached_30s_not_an_exception():
    svc, calls, clock = service([dq.QuotaError("no_chrome", "нет Chrome"), raw_ok()], refresh_sec=120)
    a = svc.get()
    assert not a["ok"] and a["state"] == "no_chrome" and a["windows"] == [] and "Chrome" in a["message"]
    clock.t += 29
    assert svc.get() is a and len(calls) == 1                            # перегруженный сервис не долбим
    clock.t += 2
    b = svc.get()
    assert len(calls) == 2 and b["ok"] and b["state"] == "ok"            # оправились — данные пошли


def test_service_stale_while_error_then_dropped_after_an_hour():
    svc, calls, clock = service([raw_ok(), dq.QuotaError("unavailable", "перегружен")], refresh_sec=60)
    first = svc.get()
    clock.t += 61
    b = svc.get()
    assert b["ok"] and b["stale"] and b["state"] == "unavailable" and b["fetched_at"] == first["fetched_at"]
    assert [w["key"] for w in b["windows"]] == ["5h", "week", "mcp"]
    clock.t += dq.STALE_MAX_SEC + 1
    c = svc.get()
    assert not c["ok"] and c["windows"] == [] and not c["stale"]         # час прошёл: старые цифры уже лгут


def test_service_unexpected_exceptions_never_escape_and_disabled_makes_no_calls():
    svc, calls, _ = service([ValueError("кривой разбор"), {"data": {"limits": [{"type": "TIME_LIMIT"}]}}])
    a = svc.get()
    assert a["state"] == "unavailable" and "ValueError" in a["message"]
    off, calls_off, _ = service([raw_ok()], enabled=False)
    assert off.get() == {"enabled": False} and calls_off == []
    bad_tz = dq.QuotaService({"dashboard": {"quota": {"timezone": "Нет/Такого"}}}, fetcher=lambda p, t: raw_ok())
    assert bad_tz.get()["tz_label"] == "МСК"                              # неверный пояс не роняет панель


def test_service_single_flight_second_caller_does_not_queue():
    gate, entered = threading.Event(), threading.Event()
    calls = []

    def fetcher(port, timeout):
        calls.append(1)
        entered.set()
        gate.wait(5)
        return raw_ok()

    svc = dq.QuotaService({}, fetcher=fetcher, now=Clock())
    out = {}
    th = threading.Thread(target=lambda: out.setdefault("a", svc.get()))
    th.start()
    assert entered.wait(5)
    t0 = time.monotonic()
    other = svc.get()                                                    # пока первый ждёт ответа z.ai
    assert time.monotonic() - t0 < 1.0 and other["state"] == "loading" and other["windows"] == []
    gate.set()
    th.join(5)
    assert out["a"]["ok"] and len(calls) == 1


# --- поддельный Chrome (CDP по настоящему сокету) -----------------------------------------------------------


class FakeChrome:
    """/json/list + WebSocket с одним Runtime.evaluate. mode: ok|fragmented|big|hang|exception|close|bad_accept."""

    def __init__(self, *, value=None, mode="ok", url="https://z.ai/manage-apikey/coding-plan/personal/usage",
                 tab_type="page"):
        self.value, self.mode, self.url, self.tab_type = value, mode, url, tab_type
        self.ws_paths: list[str] = []
        self.expressions: list[str] = []
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.release = threading.Event()
        threading.Thread(target=self._loop, daemon=True).start()

    def close(self):
        self.release.set()
        self.sock.close()

    def _loop(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    @staticmethod
    def _frame(op: int, payload: bytes, fin: bool = True) -> bytes:
        n = len(payload)
        head = bytes([(0x80 if fin else 0) | op])
        if n < 126:
            head += bytes([n])
        elif n < 65536:
            head += bytes([126]) + struct.pack(">H", n)
        else:
            head += bytes([127]) + struct.pack(">Q", n)
        return head + payload

    @staticmethod
    def _recv_n(conn, n, buf):
        while len(buf) < n:
            chunk = conn.recv(65536)
            if not chunk:
                raise OSError("closed")
            buf += chunk
        return buf[:n], buf[n:]

    def _read_client_frame(self, conn, buf: bytes) -> str:
        head, buf = self._recv_n(conn, 2, buf)
        ln = head[1] & 0x7F
        if ln == 126:
            ext, buf = self._recv_n(conn, 2, buf)
            ln = struct.unpack(">H", ext)[0]
        elif ln == 127:
            ext, buf = self._recv_n(conn, 8, buf)
            ln = struct.unpack(">Q", ext)[0]
        assert head[1] & 0x80, "клиент обязан маскировать кадры"
        mask, buf = self._recv_n(conn, 4, buf)
        data, buf = self._recv_n(conn, ln, buf)
        return bytes(b ^ mask[i % 4] for i, b in enumerate(data)).decode("utf-8")

    def _serve(self, conn):
        try:
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                data += chunk
            head, _, rest = data.partition(b"\r\n\r\n")
            text = head.decode("latin-1")
            path = text.split(" ")[1]
            if path == "/json/list":
                ws = f"ws://127.0.0.1:{self.port}/devtools/page/"
                tabs = [{"type": "page", "url": "https://mail.example.org/inbox", "webSocketDebuggerUrl": ws + "other"},
                        {"type": self.tab_type, "url": self.url, "webSocketDebuggerUrl": ws + "zai"}]
                body = json.dumps(tabs).encode()
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n"
                             b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
                return
            self.ws_paths.append(path)
            key = re.search(r"Sec-WebSocket-Key: (\S+)", text, re.I).group(1)
            accept = base64.b64encode(hashlib.sha1((key + dq.WS_GUID).encode()).digest()).decode()
            if self.mode == "bad_accept":
                accept = "AAAA"
            conn.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                          f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode())
            req_ = json.loads(self._read_client_frame(conn, rest))
            self.expressions.append(req_["params"]["expression"])
            if self.mode == "close":
                return
            if self.mode == "hang":
                self.release.wait(10)
                return
            conn.sendall(self._frame(0x9, b"ping"))                                      # ping и посторонние события
            conn.sendall(self._frame(0x1, json.dumps({"method": "Runtime.executionContextCreated"}).encode()))
            if self.mode == "exception":
                reply = {"id": req_["id"], "result": {"exceptionDetails": {"text": "boom"}}}
            else:
                value = self.value if self.mode != "big" else {"data": {"pad": "я" * 70000}, **(self.value or {})}
                reply = {"id": req_["id"], "result": {"result": {"type": "object", "value": value}}}
            payload = json.dumps(reply, ensure_ascii=False).encode("utf-8")
            if self.mode == "fragmented":
                mid = len(payload) // 2
                conn.sendall(self._frame(0x1, payload[:mid], fin=False) + self._frame(0x0, payload[mid:]))
            else:
                conn.sendall(self._frame(0x1, payload))
            time.sleep(0.05)
        except OSError:
            pass
        finally:
            conn.close()


@pytest.fixture
def chrome():
    made: list[FakeChrome] = []

    def make(**kw) -> FakeChrome:
        c = FakeChrome(**kw)
        made.append(c)
        return c

    yield make
    for c in made:
        c.close()


def test_cdp_fetch_returns_page_value_and_touches_only_zai_tab(chrome):
    fc = chrome(value=raw_ok())
    got = dq.fetch_raw(fc.port, 5)
    assert got["data"]["level"] == "max"
    assert fc.ws_paths == ["/devtools/page/zai"]                         # вкладка почты не тронута
    expr = fc.expressions[0]
    assert dq.QUOTA_URL in expr and "__" not in expr.replace("__proto__", "")        # плейсхолдеры подставлены
    assert "Bearer" not in expr and not re.search(r"eyJ[\w-]{10,}", expr)    # токен в скрипт не подставляется


@pytest.mark.parametrize("mode", ["fragmented", "big"])
def test_cdp_handles_fragments_and_large_frames(chrome, mode):
    fc = chrome(value=raw_ok(), mode=mode)
    got = dq.fetch_raw(fc.port, 5)
    assert got["data"]["limits"] and got["code"] == 200


def test_cdp_end_to_end_through_service(chrome):
    fc = chrome(value=raw_ok())
    svc = dq.QuotaService({"dashboard": {"quota": {"chrome_port": fc.port, "timeout_sec": 5}}})
    out = svc.get()
    assert out["ok"] and [w["key"] for w in out["windows"]] == ["5h", "week", "mcp"]
    assert out["chrome_port"] == fc.port
    assert all(w["reset_local"] for w in out["windows"])
    assert "token" not in json.dumps(out).lower()


def test_cdp_no_chrome_listening():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    free = s.getsockname()[1]
    s.close()
    svc = dq.QuotaService({"dashboard": {"quota": {"chrome_port": free, "timeout_sec": 2}}})
    out = svc.get()
    assert not out["ok"] and out["state"] == "no_chrome" and str(free) in out["message"]


@pytest.mark.parametrize("url,tab_type", [
    ("https://z.ai.evil.example/manage", "page"),          # look-alike хоста
    ("https://example.org/z.ai", "page"),                 # z.ai только в пути
    ("http://z.ai/manage", "page"),                       # не https
    ("https://z.ai/sw.js", "service_worker"),             # не страница
])
def test_cdp_requires_exact_https_zai_page_tab(chrome, url, tab_type):
    fc = chrome(value=raw_ok(), url=url, tab_type=tab_type)
    svc = dq.QuotaService({"dashboard": {"quota": {"chrome_port": fc.port, "timeout_sec": 2}}})
    out = svc.get()
    assert out["state"] == "no_tab" and not out["ok"] and fc.ws_paths == []


@pytest.mark.parametrize("mode", ["exception", "close", "bad_accept"])
def test_cdp_page_failures_become_unavailable(chrome, mode):
    fc = chrome(value=raw_ok(), mode=mode)
    out = dq.QuotaService({"dashboard": {"quota": {"chrome_port": fc.port, "timeout_sec": 2}}}).get()
    assert not out["ok"] and out["state"] == "unavailable" and out["message"]


def test_cdp_hanging_page_times_out(chrome):
    fc = chrome(value=raw_ok(), mode="hang")
    t0 = time.monotonic()
    out = dq.QuotaService({"dashboard": {"quota": {"chrome_port": fc.port, "timeout_sec": 1}}}).get()
    assert out["state"] == "unavailable" and time.monotonic() - t0 < 6


def test_cdp_page_reports_not_logged_in_and_overload(chrome):
    c1 = chrome(value={"err": "no_token"})
    c2 = chrome(value={"err": "timeout"})
    assert dq.QuotaService({"dashboard": {"quota": {"chrome_port": c1.port}}}).get()["state"] == "not_logged_in"
    assert dq.QuotaService({"dashboard": {"quota": {"chrome_port": c2.port}}}).get()["state"] == "unavailable"


def test_ws_client_refuses_non_local_addresses_without_connecting(monkeypatch):
    attempts: list = []

    def no_network(*a, **kw):
        attempts.append(a)
        raise OSError("сеть в тестах запрещена")

    monkeypatch.setattr(dq.socket, "create_connection", no_network)
    for url in ("ws://example.org:9222/devtools/page/x", "ws://10.1.2.3:9222/x", "wss://127.0.0.1:9222/x"):
        with pytest.raises(OSError) as e:
            dq.WsClient(url, 1)
        assert "не локальный" in str(e.value), url
    assert attempts == []                                                # отказ до любой попытки соединения


# --- HTTP-маршрут ----------------------------------------------------------------------------------------------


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

    def start(quota=None, cfg=None):
        srv, token = dc.build_server(duo, {"_config_path": str(_tool(tmp_path)), **(cfg or {})}, "127.0.0.1", 0, quota)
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


def test_route_serves_quota_and_checks_host(server):
    s = server(FakeQuota({"enabled": True, "ok": True, "windows": [{"key": "5h"}]}))
    code, hdr, body = req(s, "GET", "/api/quota")
    assert code == 200 and json.loads(body)["windows"] == [{"key": "5h"}]
    assert hdr.get("Cache-Control") == "no-store"
    assert req(s, "GET", "/api/quota", headers={"Host": "evil.example"})[0] == 403
    assert req(s, "POST", "/api/quota", {"x": 1}, {"Origin": f"http://127.0.0.1:{s.port}", "X-Duo-Token": s.token})[0] == 404


def test_quota_failure_never_breaks_the_rest_of_the_panel(server):
    s = server(FakeQuota(exc=RuntimeError("перегрузка")))
    code, _, body = req(s, "GET", "/api/quota")
    out = json.loads(body)
    assert code == 200 and out["state"] == "unavailable" and out["windows"] == [] and out["message"]
    assert req(s, "GET", "/api/overview")[0] == 200 and req(s, "GET", "/api/models")[0] == 200


def test_default_service_follows_config_and_disabled_hides_panel(server):
    s = server(cfg={"dashboard": {"quota": {"enabled": False}}})
    assert json.loads(req(s, "GET", "/api/quota")[2]) == {"enabled": False}
    s2 = server(cfg={})                                                  # умолчание сведено conftest к порту 1: Chrome нет
    out = json.loads(req(s2, "GET", "/api/quota")[2])
    assert out["enabled"] and out["state"] == "no_chrome" and req(s2, "GET", "/api/overview")[0] == 200


# --- конфиг ----------------------------------------------------------------------------------------------------


def test_config_validation_of_quota_section():
    good = {"dashboard": {"quota": {"enabled": True, "chrome_port": 9223, "refresh_sec": 60, "timeout_sec": 8,
                                    "timezone": "Europe/Moscow", "_comment": "x"}}}
    assert duo.guard_config_problems(good) == []
    assert duo.guard_config_problems({"dashboard": {"quota": {"timezone": "Europe/Berlin"}}}) == []
    bad = duo.guard_config_problems({"dashboard": {"quota": {
        "enabled": "yes", "chrome_port": 0, "refresh_sec": 1, "timeout_sec": 99, "timezone": "Нет/Такого"}}})
    for key in ("quota.enabled", "quota.chrome_port", "quota.refresh_sec", "quota.timeout_sec", "quota.timezone"):
        assert any(key in b for b in bad), key
    assert any("dashboard.quota" in b for b in duo.guard_config_problems({"dashboard": {"quota": "x"}}))
    assert any("quota.chrome_port" in b for b in duo.guard_config_problems({"dashboard": {"quota": {"chrome_port": True}}}))


def test_tool_defaults_and_config_json_carry_the_quota_section():
    d = {k: v for k, v in duo.DEFAULTS["dashboard"]["quota"].items() if k != "agy"}   # `agy` — плашки Antigravity (свой тест)
    assert d == {"enabled": True, "chrome_port": 9223, "refresh_sec": 60, "timeout_sec": 8, "timezone": "Europe/Moscow"}
    assert {k: v for k, v in dq.DEFAULTS.items() if k != "chrome_port"} == {k: v for k, v in d.items() if k != "chrome_port"}
    shipped = json.loads((Path(__file__).resolve().parent.parent.parent / "config.json").read_text("utf-8"))
    q = shipped["dashboard"]["quota"]
    assert {k: v for k, v in q.items() if not k.startswith("_") and k != "agy"} == d
