"""Изоляция тестов от машины (duoportable R8): автouse-фикстура на КАЖДЫЙ тест.

Ни один тест не читает и не пишет живые ~/.config/duo-pipeline/projects.json
(реестр проектов) и ~/.local/state/duo-supervisor/state.json (состояние надзора):
XDG-переменные указывают во временный каталог теста. DUO_REPO из окружения
машины убран — иначе он подменял бы разрешение корня в resolve_repo(). Машинные настройки
(DUO_GATES_CPUS) тоже убраны — иначе они подменяли бы умолчания гейтов.

Панель квоты дашборда по умолчанию стучится в Chrome на :9223 — в тестах умолчание сводится к порту 1
(там никто не слушает), чтобы случайный запрос не коснулся настоящего браузера машины. Панель квоты Antigravity
запускает `agy usage --json`, список моделей режимов agy — `agy models`: в тестах по умолчанию «команды нет» (свои
тесты подставляют runner явно).

CLAUDE_* env-рычаги машины (CLAUDE_STREAM_IDLE_TIMEOUT_MS, CLAUDE_CODE_MAX_OUTPUT_TOKENS и т.п. —
экспортируются для длинных прогонов исполнителя) снимаются: тесты env-сборки задают свои значения,
ассерты «X not in env» не должны зависеть от окружения машины.
"""

from __future__ import annotations

import os

import pytest

import dashboard_agy_models
import dashboard_quota
import dashboard_quota_agy


@pytest.fixture(autouse=True)
def _xdg_isolation(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    monkeypatch.delenv("DUO_REPO", raising=False)
    monkeypatch.delenv("DUO_GATES_CPUS", raising=False)
    for var in list(os.environ):
        if var.startswith("CLAUDE_"):
            monkeypatch.delenv(var, raising=False)
    monkeypatch.setitem(dashboard_quota.DEFAULTS, "chrome_port", 1)

    def _no_agy(argv, timeout):
        raise dashboard_quota.QuotaError("no_cli", "в тестах настоящий agy не запускается")
    monkeypatch.setattr(dashboard_quota_agy, "_run", _no_agy)
    monkeypatch.setattr(dashboard_agy_models, "_run", _no_agy)
