"""Остановка по квоте: понятное сообщение «что случилось, когда сброс, как и когда продолжить».

Три случая по времени до сброса (`quota_resume_hint`): уже наступил / в пределах `quota.max_wait_sec`
(5-часовое окно: `--wait-quota` ждёт сам) / дальше потолка (недельное окно: `--wait-quota` откажется, серия
не потеряна — надзор с auto_resume, ручной `--resume` после сброса, планировщик ОС). И нет метки сброса.
"""

from __future__ import annotations

import argparse
import time

import pytest

from tests.unit.test_duo_pipemodes import _pcfg
from tests.unit.test_duo_pipev3 import _init_repo, _mk_task, duo

NOW = 1_800_000_000.0                       # фиксированное «сейчас»: ветки не зависят от настенных часов


@pytest.mark.parametrize("sec, want", [
    (0, "≈ 0 мин"), (29, "≈ 0 мин"), (31, "≈ 1 мин"), (45 * 60, "≈ 45 мин"),
    (2 * 3600 + 45 * 60, "≈ 2 ч 45 мин"), (47 * 3600, "≈ 47 ч 00 мин"), (52 * 3600, "≈ 2 сут 4 ч"),
    (-100, "≈ 0 мин"),
])
def test_format_duration(sec, want):
    assert duo.format_duration(sec) == want


def test_hint_when_reset_already_passed():
    h = duo.quota_resume_hint({}, "t1", NOW - 100, now=NOW)         # метка + запас 90 с уже позади
    assert "сброс уже наступил" in h and "`run --task t1 --resume`" in h and "--wait-quota" not in h


def test_hint_short_window_points_to_wait_quota_and_supervisor():
    h = duo.quota_resume_hint({}, "t1", NOW + 2 * 3600, now=NOW)
    assert h.startswith("до сброса ≈ 2 ч") and "--resume --wait-quota" in h
    assert "auto_resume" in h and "max_resumes" in h and "откажется" not in h
    assert duo.quota_resume_hint({}, "t1", NOW + 2 * 3600, now=NOW, lead=False).startswith("Повторы до сброса")


def test_hint_long_window_explains_refusal_and_gives_ways_out():
    """Недельное окно: `--wait-quota` откажется — сообщение говорит об этом заранее и даёт три выхода."""
    h = duo.quota_resume_hint({}, "t1", NOW + 3 * 86400, now=NOW)
    assert "≈ 3 сут" in h and "quota.max_wait_sec=6 ч" in h and "откажется" in h
    assert "НЕ потеряна" in h and "auto_resume" in h and "`run --task t1 --resume`" in h and "at/cron" in h
    bare = duo.quota_resume_hint({}, "t1", NOW + 3 * 86400, now=NOW, lead=False)   # отказ --wait-quota: без вводной
    assert bare.startswith("Серия НЕ потеряна") and "откажется" not in bare


def test_hint_threshold_follows_config_and_margin():
    cfg = {"quota": {"max_wait_sec": 600, "resume_margin_sec": 0}}
    assert "откажется" not in duo.quota_resume_hint(cfg, "t", NOW + 600, now=NOW)       # ровно на пороге — ждём
    assert "откажется" in duo.quota_resume_hint(cfg, "t", NOW + 601, now=NOW)           # чуть дальше — отказ
    # запас после сброса входит в ожидание: 590 с + 90 с запаса > 600 с
    assert "откажется" in duo.quota_resume_hint({"quota": {"max_wait_sec": 600}}, "t", NOW + 590, now=NOW)


def test_hint_without_reset_label_is_not_a_dead_end():
    h = duo.quota_resume_hint({}, "t1", None, now=NOW)
    assert "не названо" in h and "`run --task t1 --resume`" in h and "не возобновляет" in h


def test_hint_uses_wall_clock_by_default():
    assert "до сброса" in duo.quota_resume_hint({}, "t", time.time() + 3600)


def test_quota_left_is_a_short_live_line():
    assert duo.quota_left({}, "t", NOW + 3 * 3600 + 30, now=NOW) == "до сброса ≈ 3 ч 02 мин"   # + запас 90 с
    assert "можно продолжать" in duo.quota_left({}, "t", NOW - 1000, now=NOW)
    assert "не названо" in duo.quota_left({}, "t", None, now=NOW)


def test_status_shows_live_hint_for_quota_halt(tmp_path, capsys):
    repo = _init_repo(tmp_path)
    td = _mk_task(repo)                                                   # серия «demo», pair
    st = duo.load_json(td / "state.json")
    st.update({"phase": "needs_human", "stop_reason": "квота",
               "halt": {"kind": "transport", "phase": "impl", "resumable": True, "cause": "quota",
                        "reset_at": time.time() + 3 * 86400}})
    duo.save_json(td / "state.json", st)
    duo.cmd_status(_pcfg(tmp_path, repo), argparse.Namespace(task="demo", json=False, all=False))
    out = capsys.readouterr().out
    assert "причина: квота провайдера; сброс" in out and "до сброса ≈ 3 сут" in out


def test_wait_quota_refusal_carries_the_way_out(tmp_path, monkeypatch):
    from tests.unit.test_duo_fieldfix10 import RESET_UTC, _quota_pipeline
    p = _quota_pipeline(tmp_path, {"kind": "transport", "phase": "plan", "resumable": True, "cause": "quota",
                                   "reset_at": RESET_UTC}, quota={"max_wait_sec": 600})
    monkeypatch.setattr(duo, "time", type("T", (), {"time": staticmethod(lambda: RESET_UTC - 7200),
                                                    "sleep": staticmethod(lambda s: None)}))
    with pytest.raises(SystemExit) as ei:
        p._wait_quota_reset()
    msg = str(ei.value)
    assert "ОТКАЗ" in msg and "НЕ потеряна" in msg and "auto_resume" in msg and "--resume" in msg
    assert msg.count("quota.max_wait_sec") == 1                              # без повтора «это дольше потолка»
