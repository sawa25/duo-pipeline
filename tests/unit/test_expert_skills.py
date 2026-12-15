"""Проверка скиллов Cursor без сетевых вызовов."""

import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

from skills.expertastra.scripts import review

APPROVED = {
    "verdict": "APPROVED",
    "summary": "OK",
    "blockers": [],
    "issues": [],
    "improvements": [],
}
BLOCKED = {**APPROVED, "verdict": "BLOCKED", "blockers": ["Неверный результат"]}
MODEL = "gemini-4-neon-high"


def agy_stream(answer, model=MODEL, status="SUCCESS"):
    events = [
        {"event": "init", "init": {"model": model}},
        {"event": "step_update", "step_update": {}},
        {
            "event": "result",
            "result": {
                "status": status,
                "response": json.dumps(APPROVED) * 2,
                "structured_output": answer,
            },
        },
    ]
    return "[route] уже в режиме ge\n" + "".join(json.dumps(event) + "\n" for event in events)


@pytest.mark.parametrize("expert", ["expertastra", "expertneon"])
@pytest.mark.parametrize("stage", ["plan", "implementation"])
@pytest.mark.parametrize(
    "answer,rc",
    [
        (APPROVED, 0),
        (BLOCKED, 2),
        ({**APPROVED, "verdict": "INCOMPLETE"}, 3),
    ],
)
def test_review(monkeypatch, capsys, expert, stage, answer, rc):
    request = "Задача\n" + "я" * 70000
    argv = ["review.py"]
    if (expert, stage) != ("expertastra", "plan"):
        argv += ["--expert", expert, "--stage", stage]
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(sys, "stdin", io.StringIO(request))
    monkeypatch.setattr(review.shutil, "which", lambda name: name)

    def run(cmd, *, cwd, input, **kwargs):
        assert cwd != Path.cwd()
        if expert == "expertastra":
            assert cmd[:6] == [
                "codex-kz",
                "--sandbox",
                "workspace-write",
                "--ask-for-approval",
                "never",
                "exec",
            ]
            assert cmd[-1] == "-"
            output = Path(cmd[cmd.index("--output-last-message") + 1])
            assert output.parent == cwd
            output.write_text(json.dumps(answer), encoding="utf-8")
            prompt = input
            stdout = ""
        else:
            assert cmd[:3] == ["agy-ge", "--model", MODEL]
            assert "--json-schema" in cmd
            assert "--disable-slash-commands" in cmd
            assert input.count("\n") == 1
            prompt = json.loads(input)["message"]["content"]
            stdout = agy_stream(answer)
        assert prompt.endswith(request)
        assert review.STAGES[stage] in prompt
        return subprocess.CompletedProcess(cmd, 0, stdout, "")

    monkeypatch.setattr(subprocess, "run", run)
    assert review.main() == rc
    assert json.loads(capsys.readouterr().out) == answer


@pytest.mark.parametrize(
    "stream",
    [
        "",
        agy_stream(APPROVED, model="another-model"),
        agy_stream(APPROVED, status="ERROR"),
        agy_stream(APPROVED).splitlines()[-1],
        agy_stream(BLOCKED) + agy_stream(APPROVED),
        agy_stream(None),
        agy_stream({**APPROVED, "blockers": ["ошибка"]}),
    ],
)
def test_invalid_neon_response_cannot_approve(stream):
    with pytest.raises(ValueError):
        review.validate(review.agy_result(stream, MODEL))


def test_cli_failure_overrides_approval(monkeypatch, tmp_path):
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(a, 1, agy_stream(APPROVED), "CLI error"),
    )
    with pytest.raises(ValueError, match="CLI error"):
        review.agy("test", tmp_path, MODEL)
