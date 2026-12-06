"""Квота подписки GLM Coding Plan для дашборда: окна «5 часов / неделя / MCP» и время их сброса.

Источник — вкладка z.ai, залогиненная в Chrome с удалённой отладкой (по умолчанию порт 9223). Дашборд не знает
ни пароля, ни токена: он подключается к вкладке по DevTools-протоколу (только на 127.0.0.1, только к вкладке с
`https://z.ai/…`) и выполняет в ней один `fetch` страницы к её же API квоты. Токен остаётся внутри страницы —
наружу, в журнал и в ответ панели попадают только проценты и времена сброса.

Сервис z.ai нередко перегружен или не отвечает, поэтому всё здесь устроено «чтобы не мешать панели»:
  * таймауты на каждом шаге, один запрос за раз (параллельные опросы получают прошлый ответ);
  * ошибка — это ЗНАЧЕНИЕ (`state` + понятное сообщение), а не исключение: панель покажет «сервис недоступен»
    только для блока квоты, остальное работает; удачные данные до 1 часа показываются как устаревшие;
  * кэш: успех живёт `refresh_sec`, неудача — не дольше 30 с (не долбим перегруженный сервис);
  * без Chrome/вкладки/входа — тихое состояние (`no_chrome`/`no_tab`/`not_logged_in`), без повторных попыток внутри окна.

Только stdlib: минимальный клиент WebSocket (RFC 6455) вшит сюда же — Chrome отдаёт CDP только по нему.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import socket
import struct
import threading
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
QUOTA_URL = "https://api.z.ai/api/monitor/usage/quota/limit"
USAGE_PAGE = "https://z.ai/manage-apikey/coding-plan/personal/usage"
STALE_MAX_SEC = 3600
FAIL_TTL_SEC = 30
DEFAULTS = {"enabled": True, "chrome_port": 9223, "refresh_sec": 60, "timeout_sec": 8, "timezone": "Europe/Moscow"}

# Окно квоты → (ключ, подпись). Коды `unit` выведены из ответа API на странице «Usage» (3 — часы, 6 — недели):
# незнакомое окно не теряется, а показывается под нейтральным именем.
KNOWN_TOKEN_WINDOWS = {(3, 5): ("5h", "5 часов"), (6, 1): ("week", "неделя")}
ORDER = {"5h": 0, "week": 1, "mcp": 2}

# Выполняется В СТРАНИЦЕ z.ai. Подставляется только целое число (таймаут); токен из localStorage не покидает страницу.
PAGE_SCRIPT = """(async () => {
  const names = Object.keys(localStorage).filter((k) => /token/i.test(k) && /^eyJ/.test(localStorage.getItem(k) || ''));
  names.sort((a, b) => (/open-platform/.test(b) ? 1 : 0) - (/open-platform/.test(a) ? 1 : 0));
  if (!names.length) return {err: 'no_token'};
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), __TIMEOUT_MS__);
  try {
    let last = {err: 'no_reply'};
    for (const k of names.slice(0, 3)) {
      const r = await fetch('__URL__', {credentials: 'include', signal: ctl.signal,
        headers: {'Authorization': localStorage.getItem(k), 'Accept-Language': 'en-US,en'}});
      const text = await r.text();
      let j = null;
      try { j = JSON.parse(text); } catch (_) { j = null; }
      last = {status: r.status, code: j && j.code, msg: j && typeof j.msg === 'string' ? j.msg.slice(0, 200) : null,
              data: j && j.code === 200 && j.data ? j.data : null};
      if (last.data) return last;
    }
    return last;
  } catch (e) {
    return {err: e && e.name === 'AbortError' ? 'timeout' : 'fetch_failed'};
  } finally { clearTimeout(timer); }
})()"""


class QuotaError(Exception):
    """Квоту получить не удалось; `state` — машинное имя причины, `message` — для человека."""

    def __init__(self, state: str, message: str):
        super().__init__(message)
        self.state = state
        self.message = message


# --- минимальный WebSocket-клиент (только то, что нужно CDP) ----------------------------------------------------


class WsClient:
    def __init__(self, url: str, timeout: float):
        u = urlparse(url)
        if u.scheme != "ws" or u.hostname not in ("127.0.0.1", "localhost", "::1"):
            raise OSError(f"отказ: адрес отладки не локальный ({u.scheme}://{u.hostname})")
        self.timeout = timeout
        self.sock = socket.create_connection((u.hostname, u.port or 80), timeout=timeout)
        self.buf = b""
        try:
            self._handshake(u, timeout)
        except BaseException:
            self.close()
            raise

    def _handshake(self, u, timeout: float) -> None:
        key = base64.b64encode(os.urandom(16)).decode()
        path = u.path + (f"?{u.query}" if u.query else "")
        self.sock.sendall((f"GET {path or '/'} HTTP/1.1\r\nHost: {u.hostname}:{u.port or 80}\r\nUpgrade: websocket\r\n"
                           f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        head = self._read_until(b"\r\n\r\n", time.monotonic() + timeout)
        lines = head.decode("latin-1").split("\r\n")
        if " 101 " not in lines[0]:
            raise OSError(f"рукопожатие отклонено: {lines[0][:80]}")
        want = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
        got = {ln.split(":", 1)[0].strip().lower(): ln.split(":", 1)[1].strip() for ln in lines[1:] if ":" in ln}
        if got.get("sec-websocket-accept") != want:
            raise OSError("рукопожатие: неверный Sec-WebSocket-Accept")

    def _fill(self, deadline: float) -> None:
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("таймаут ожидания ответа Chrome")
        self.sock.settimeout(left)
        chunk = self.sock.recv(65536)
        if not chunk:
            raise OSError("Chrome закрыл соединение")
        self.buf += chunk

    def _read_until(self, marker: bytes, deadline: float) -> bytes:
        while marker not in self.buf:
            self._fill(deadline)
        head, _, self.buf = self.buf.partition(marker)
        return head

    def _read_n(self, n: int, deadline: float) -> bytes:
        while len(self.buf) < n:
            self._fill(deadline)
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def send_text(self, text: str) -> None:
        data = text.encode("utf-8")
        mask = os.urandom(4)
        n = len(data)
        head = bytes([0x81])
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", n)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self.sock.settimeout(self.timeout)
        self.sock.sendall(head + mask + masked)

    def recv_text(self, deadline: float) -> str:
        msg = b""
        while True:
            b1, b2 = self._read_n(2, deadline)
            fin, op, ln = b1 & 0x80, b1 & 0x0F, b2 & 0x7F
            if ln == 126:
                ln = struct.unpack(">H", self._read_n(2, deadline))[0]
            elif ln == 127:
                ln = struct.unpack(">Q", self._read_n(8, deadline))[0]
            if ln > 8 * 1024 * 1024:
                raise OSError("слишком большой кадр от Chrome")
            payload = self._read_n(ln, deadline)
            if op == 8:
                raise OSError("Chrome закрыл соединение")
            if op in (9, 10):                                   # ping/pong: ответ не нужен, нам хватает короткой сессии
                continue
            msg += payload
            if fin:
                return msg.decode("utf-8", "replace")

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


# --- Chrome / вкладка z.ai -------------------------------------------------------------------------------------


def find_zai_tab(port: int, timeout: float) -> dict:
    """Вкладка `https://z.ai/…` в Chrome с отладкой на 127.0.0.1:port. Чужие вкладки не читаются и не перечисляются
    наружу: берётся только страница с точным хостом z.ai."""
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=min(timeout, 3.0))
        try:
            conn.request("GET", "/json/list")
            resp = conn.getresponse()
            body = resp.read(2_000_000)
        finally:
            conn.close()
        tabs = json.loads(body.decode("utf-8", "replace"))
    except (OSError, ValueError, http.client.HTTPException) as e:
        raise QuotaError("no_chrome", f"Chrome с удалённой отладкой (порт {port}) не отвечает: "
                                      f"{type(e).__name__}") from e
    for t in tabs if isinstance(tabs, list) else []:
        if not isinstance(t, dict) or t.get("type") != "page":
            continue
        u = urlparse(str(t.get("url") or ""))
        if u.scheme == "https" and u.hostname == "z.ai" and t.get("webSocketDebuggerUrl"):
            return t
    raise QuotaError("no_tab", f"в Chrome нет вкладки z.ai — откройте {USAGE_PAGE} и войдите")


def cdp_evaluate(ws_url: str, expression: str, timeout: float):
    """Runtime.evaluate с ожиданием promise; значение возвращается по значению. Любой сбой — QuotaError."""
    deadline = time.monotonic() + timeout
    try:
        ws = WsClient(ws_url, timeout)
    except OSError as e:
        raise QuotaError("unavailable", f"не удалось подключиться к вкладке z.ai: {e}") from e
    try:
        ws.send_text(json.dumps({"id": 1, "method": "Runtime.evaluate", "params": {
            "expression": expression, "awaitPromise": True, "returnByValue": True}}))
        while True:
            msg = json.loads(ws.recv_text(deadline))
            if msg.get("id") == 1:
                break
    except (OSError, ValueError) as e:                           # TimeoutError — подкласс OSError
        raise QuotaError("unavailable", f"вкладка z.ai не ответила: {type(e).__name__}") from e
    finally:
        ws.close()
    res = msg.get("result") or {}
    if msg.get("error") or "exceptionDetails" in res:
        raise QuotaError("unavailable", "вкладка z.ai отказалась выполнить запрос (страница перезагружается?)")
    return (res.get("result") or {}).get("value")


def fetch_raw(port: int, timeout: float) -> dict:
    """Ответ API квоты, снятый изнутри вкладки z.ai: {status, code, msg, data} либо {err}."""
    tab = find_zai_tab(port, timeout)
    script = PAGE_SCRIPT.replace("__TIMEOUT_MS__", str(max(1000, int(timeout * 1000))))
    script = script.replace("__URL__", QUOTA_URL)
    out = cdp_evaluate(tab["webSocketDebuggerUrl"], script, timeout + 1.5)    # запас: страница сама оборвёт fetch по timeout
    if not isinstance(out, dict):
        raise QuotaError("unavailable", "страница z.ai вернула пустой ответ")
    return out


# --- разбор ответа ----------------------------------------------------------------------------------------------


def resolve_tz(name: str):
    """(tzinfo, подпись). Неизвестное имя — ValueError (конфиг проверяет это при старте панели)."""
    if name == "Europe/Moscow":
        label = "МСК"
    else:
        label = name
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name), label
    except Exception as e:                                       # нет базы tzdata или неизвестное имя
        if name == "Europe/Moscow":
            return timezone(timedelta(hours=3), "MSK"), label    # у Москвы нет перехода на летнее время
        raise ValueError(f"неизвестный часовой пояс {name!r}") from e


def fmt_moment(ts: float, tz, now: float) -> str:
    dt = datetime.fromtimestamp(ts, tz)
    today = datetime.fromtimestamp(now, tz).date()
    return dt.strftime("%H:%M") if dt.date() == today else dt.strftime("%d.%m %H:%M")


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def parse_windows(data: dict, tz, now: float) -> list[dict]:
    """data.limits → окна квоты (5 часов, неделя, MCP, прочие) со временем сброса в поясе tz."""
    out: list[dict] = []
    extra = 0
    for lim in data.get("limits") or []:
        if not isinstance(lim, dict):
            continue
        typ, unit, number = lim.get("type"), lim.get("unit"), lim.get("number")
        if typ == "TOKENS_LIMIT" and (unit, number) in KNOWN_TOKEN_WINDOWS:
            key, label = KNOWN_TOKEN_WINDOWS[(unit, number)]
        elif typ == "TIME_LIMIT":
            key, label = "mcp", "MCP (веб-поиск, чтение)"
        else:
            key, label = f"other{extra}", f"{typ or '?'} {number}×{unit}"
            extra += 1
        reset_ms = _num(lim.get("nextResetTime"))
        reset_at = reset_ms / 1000.0 if reset_ms else None
        limit, used, rest = _num(lim.get("usage")), _num(lim.get("currentValue")), _num(lim.get("remaining"))
        percent = _num(lim.get("percentage"))
        if percent is None and limit and used is not None:
            percent = round(100.0 * used / limit, 1)
        details = [{"name": str(d.get("modelCode") or "?"), "used": _num(d.get("usage")) or 0}
                   for d in lim.get("usageDetails") or [] if isinstance(d, dict)]
        out.append({"key": key, "label": label, "percent": percent, "reset_at": reset_at,
                    "reset_local": fmt_moment(reset_at, tz, now) if reset_at else "",
                    "used": used, "limit": limit, "remaining": rest, "details": details})
    out.sort(key=lambda w: (ORDER.get(w["key"], 9), w["key"]))
    return out


def _auth_failure(raw: dict) -> bool:
    msg = str(raw.get("msg") or "").lower()
    return raw.get("status") in (401, 403) or any(w in msg for w in ("authentication", "token", "login", "unauthor"))


def interpret(raw: dict, tz, now: float) -> tuple[list[dict], str]:
    """Сырой ответ страницы → (окна, уровень плана) либо QuotaError с понятной причиной."""
    err = raw.get("err")
    if err == "no_token":
        raise QuotaError("not_logged_in", "на z.ai не выполнен вход (в странице нет токена) — войдите в Chrome")
    if err == "timeout":
        raise QuotaError("unavailable", "сервис z.ai не ответил вовремя (перегружен?)")
    if err:
        raise QuotaError("unavailable", "запрос к сервису z.ai не удался (сеть/перегрузка)")
    data = raw.get("data")
    if not isinstance(data, dict):
        if _auth_failure(raw):
            raise QuotaError("not_logged_in", "z.ai отклонил вход — обновите страницу z.ai в Chrome и войдите заново")
        status = raw.get("status")
        raise QuotaError("unavailable", f"сервис z.ai ответил без данных (HTTP {status}, код {raw.get('code')})")
    windows = parse_windows(data, tz, now)
    if not windows:
        raise QuotaError("unavailable", "сервис z.ai вернул пустой список лимитов")
    return windows, str(data.get("level") or "")


# --- сервис с кэшем ---------------------------------------------------------------------------------------------


class QuotaService:
    """`get()` — готовый к выдаче словарь для /api/quota; никогда не бросает исключений."""

    def __init__(self, cfg: dict | None = None, *, fetcher=None, now=time.time):
        dash = (cfg or {}).get("dashboard")
        q = dash.get("quota") if isinstance(dash, dict) and isinstance(dash.get("quota"), dict) else {}
        self.conf = {**DEFAULTS, **{k: v for k, v in q.items() if not str(k).startswith("_")}}
        self.fetcher = fetcher or fetch_raw
        self.now = now
        try:
            self.tz, self.tz_label = resolve_tz(str(self.conf["timezone"]))
        except ValueError:
            self.tz, self.tz_label = resolve_tz("Europe/Moscow")
        self._lock = threading.Lock()                   # состояние кэша
        self._busy = threading.Lock()                   # один запрос к Chrome/z.ai за раз
        self._result: dict | None = None
        self._result_at = 0.0
        self._result_ttl = 0.0
        self._last_ok: dict | None = None               # последние удачные окна: показываются как устаревшие

    def _payload(self, windows: list[dict], level: str, fetched_at: float, error: QuotaError | None) -> dict:
        return {"enabled": True, "ok": bool(windows), "state": error.state if error else "ok",
                "message": error.message if error else "", "stale": bool(error and windows), "fetched_at": fetched_at,
                "level": level, "tz": str(self.conf["timezone"]), "tz_label": self.tz_label, "windows": windows,
                "chrome_port": self.conf["chrome_port"]}

    def _refresh(self) -> dict:
        now = self.now()
        try:
            raw = self.fetcher(int(self.conf["chrome_port"]), float(self.conf["timeout_sec"]))
            windows, level = interpret(raw, self.tz, now)
        except QuotaError as e:
            return self._failure(e, now)
        except Exception as e:                           # не должно случаться; панель из-за квоты падать не вправе
            return self._failure(QuotaError("unavailable", f"внутренняя ошибка разбора квоты: {type(e).__name__}"), now)
        res = self._payload(windows, level, now, None)
        with self._lock:
            self._last_ok = res
            self._result, self._result_at = res, now
            self._result_ttl = max(5.0, float(self.conf["refresh_sec"]))
        return res

    def _failure(self, err: QuotaError, now: float) -> dict:
        with self._lock:
            last = self._last_ok
            if last and now - last["fetched_at"] <= STALE_MAX_SEC:
                res = self._payload(last["windows"], last["level"], last["fetched_at"], err)
            else:
                res = self._payload([], "", now, err)
            self._result, self._result_at = res, now
            self._result_ttl = min(float(self.conf["refresh_sec"]), FAIL_TTL_SEC)
        return res

    def get(self) -> dict:
        if not self.conf["enabled"]:
            return {"enabled": False}
        now = self.now()
        with self._lock:
            hit = self._result if self._result and now - self._result_at < self._result_ttl else None
            stale = self._result
        if hit is not None:
            return hit
        if not self._busy.acquire(blocking=False):      # кто-то уже опрашивает: не копим очередь за перегруженным сервисом
            return stale or {"enabled": True, "ok": False, "state": "loading", "message": "запрос квоты идёт…",
                             "stale": False, "windows": [], "fetched_at": None, "level": "",
                             "tz": str(self.conf["timezone"]), "tz_label": self.tz_label,
                             "chrome_port": self.conf["chrome_port"]}
        try:
            return self._refresh()
        finally:
            self._busy.release()
