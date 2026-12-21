"""Проверка скиллов Cursor без сетевых вызовов."""

import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

from skills.expertastra.scripts import review

APPROVED = {
    "summary": "OK",
    "scope_checked": ["main"],
    "missing": [],
    "not_verified": [],
    "findings": [],
    "resolved": [],
    "materials_end_nonce": "ok",
}
BLOCKED = {
    **APPROVED,
    "findings": [
        {
            "id": "f1",
            "requirement_ref": "R1",
            "place": "main",
            "scenario": "read()",
            "repro": "read() deletes file instead of preserving it",
            "evidence": "read -> delete",
            "consequence": "loss",
            "remedy": "remove delete",
            "basis": "behavior",
            "impact": "data_loss",
            "reach": "routine",
            "origin": "new",
            "pre_existing": False,
            "rare_events": [],
        }
    ],
}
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
        (
            {
                **APPROVED,
                "missing": [dict(kind="material", criterion="R1", need="main", why="no code")],
            },
            3,
        ),
    ],
)
def test_review(monkeypatch, capsys, expert, stage, answer, rc):
    request = "Задача\n" + "я" * 70000
    argv = ["review.py"]
    if (expert, stage) != ("expertastra", "plan"):
        argv += ["--expert", expert, "--stage", stage]
    monkeypatch.setattr(review.secrets, "token_hex", lambda _: "ok")
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(sys, "stdin", io.StringIO(request))
    monkeypatch.setattr(review.shutil, "which", lambda name: name)

    def run(cmd, *, cwd, input, **kwargs):
        assert cwd != Path.cwd()
        if expert == "expertastra":
            assert cmd[:6] == [
                "codex-kz",
                "--sandbox",
                "read-only",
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
        assert prompt.endswith(request + "\nEND-OF-MATERIALS ok\n")
        assert review.STAGES[stage] in prompt
        return subprocess.CompletedProcess(cmd, 0, stdout, "")

    monkeypatch.setattr(subprocess, "run", run)
    assert review.main() == rc
    result = json.loads(capsys.readouterr().out)
    assert result["verdict"] == {0: "APPROVED", 2: "BLOCKED", 3: "INCOMPLETE"}[rc]
    (report,) = result["reports"]
    assert report["verdict"] == result["verdict"]
    assert report["summary"] == answer["summary"]
    assert report["missing"] == (["R1 — main (no code)"] if answer["missing"] else [])
    assert report["findings"] == [dict(f, severity="S1") for f in answer["findings"]]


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
        review.validate(review.agy_result(stream, MODEL), review.SCHEMA)


def test_cli_failure_overrides_approval(monkeypatch, tmp_path):
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(a, 1, agy_stream(APPROVED), "CLI error"),
    )
    with pytest.raises(ValueError, match="CLI error"):
        review.agy("test", tmp_path, MODEL)


def test_file_transfer(monkeypatch, capsys):
    request = "я" * 120000 + "\nзадание в конце"
    monkeypatch.setattr(sys, "argv", ["review.py", "--expert", "expertneon"])
    monkeypatch.setattr(sys, "stdin", io.StringIO(request))
    paths = []

    def run(cmd, *, cwd, input, **kwargs):
        paths.append(cwd)
        packet = (cwd / "materials.md").read_text(encoding="utf-8")
        header = json.loads(input)["message"]["content"]
        assert "materials.md" in header and "задание в конце" not in header
        assert len(header.encode()) <= review.LIMITS["expertneon"]
        assert packet.startswith(request + "\nEND-OF-MATERIALS ")
        deny = json.loads(cmd[cmd.index("--settings") + 1])["permissions"]["deny"]
        assert "read_file(*)" not in deny
        assert {"command(*)", "write_file(*)", "mcp(*)", "read_url(*)"} <= set(deny)
        answer = dict(APPROVED, materials_end_nonce=packet.split()[-1])
        return subprocess.CompletedProcess(cmd, 0, agy_stream(answer), "")

    monkeypatch.setattr(subprocess, "run", run)
    assert review.main() == 0
    assert json.loads(capsys.readouterr().out)["reports"][0]["via_file"]
    assert len(paths) == 1 and not paths[0].exists()


def test_inline_truncation(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["review.py", "--expert", "expertneon"])
    monkeypatch.setattr(sys, "stdin", io.StringIO("план"))
    monkeypatch.setattr(review.secrets, "token_hex", lambda _: "ok")

    def run(cmd, *, cwd, input, **kwargs):
        deny = json.loads(cmd[cmd.index("--settings") + 1])["permissions"]["deny"]
        assert "read_file(*)" in deny
        assert not (cwd / "materials.md").exists()
        stream = agy_stream(APPROVED).replace(
            '"step_update": {}', '"step_update": {"text_delta":"<truncated 542 bytes>"}'
        )
        return subprocess.CompletedProcess(cmd, 0, stream, "")

    monkeypatch.setattr(subprocess, "run", run)
    assert review.main() == 3
    result = json.loads(capsys.readouterr().out)
    assert result["verdict"] == "INCOMPLETE"
    assert result["reports"][0]["error_type"] == "Truncated"
    assert result["next_action"] == "retry_transport"


def test_neon_boundary_and_override():
    def prepare(text, mode="auto"):
        return review.prepare("plan", ["expertneon"], text, [], False, mode)

    n = review.LIMITS["expertneon"] - len(prepare("")[0].encode())
    assert prepare("x" * n)[2] is None
    assert prepare("x" * (n - 1) + "я")[2] is not None
    assert prepare("small", "file")[2] is not None
    with pytest.raises(review.TooLarge):
        prepare("x" * (n + 1), "inline")


def test_preflight(monkeypatch, tmp_path, capsys):
    path = tmp_path / "journal"
    monkeypatch.setattr(
        sys, "argv", ["review.py", "--expert", "both", "--preflight", "--journal", str(path)]
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO("я" * 100000))
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("unexpected CLI"))
    assert review.main() == 0
    result = json.loads(capsys.readouterr().out)
    assert "verdict" not in result
    assert result["sizes"]["full"]["expertneon"]["file_bytes"] > 200000
    assert result["sizes"]["full"]["expertastra"]["file_bytes"] == 0
    assert not path.exists()


def test_advisory_cli_policy_is_pinned(monkeypatch, tmp_path, capsys):
    log = tmp_path / "policy.jsonl"

    def run(*options):
        monkeypatch.setattr(sys, "argv", ["review.py", "--journal", str(log), *options])
        monkeypatch.setattr(sys, "stdin", io.StringIO("material"))
        rc = review.main()
        return rc, json.loads(capsys.readouterr().out)

    def finding(prompt, *args, **kwargs):
        return {
            **BLOCKED,
            "findings": [dict(BLOCKED["findings"][0])],
            "materials_end_nonce": prompt.split()[-1],
        }

    monkeypatch.setitem(review.EXPERTS, "expertastra", finding)
    for flags in (
        ["--advisory", "S1,S2"],
        ["--advisory-ref", "R"],
        ["--advisory", "S3", "--advisory-ref", "R"],
        ["--advisory", "S1", "--advisory-ref", " "],
    ):
        with pytest.raises(ValueError):
            run(*flags)
    rc, row = run("--advisory", "S1,S2", "--advisory-ref", "R")
    assert rc == 0 and row["verdict"] == "APPROVED"
    assert row["open"] == {} and row["counts"]["S1"] == 1
    assert row["identity"]["advisory"] == {"levels": ["S1", "S2"], "ref": "R"}
    assert row["advisory_open"] == row["convergence"][-1]["advisory_open"]
    assert row["advisory_open"][0]["repro"] == BLOCKED["findings"][0]["repro"]
    assert row["advisory_open"][0]["id"] == "1-expertastra-f1"
    for flags in (
        [],
        ["--advisory", "S1", "--advisory-ref", "R"],
        ["--advisory", "S1,S2", "--advisory-ref", "different"],
    ):
        with pytest.raises(ValueError):
            run(*flags)
    rc, row = run("--advisory", "S2,S1", "--advisory-ref", "R")
    assert rc == 0 and row["convergence"][-1]["workload"] == 0
    assert not row["stalled"]
    assert len(log.read_text().splitlines()) == 2


def test_advisory_does_not_waive_other_levels_or_decisions():
    def answer():
        return {**BLOCKED, "findings": [dict(BLOCKED["findings"][0])]}

    assert review.assess(answer(), review.SCHEMA, "ok", set(), ["S2"]) == "BLOCKED"
    disputed = answer()
    disputed["missing"] = [dict(kind="decision", criterion="R1", need="owner", why="conflict")]
    assert review.assess(disputed, review.SCHEMA, "ok", set(), ["S1"]) == "INCOMPLETE"


def test_timeout_retry_with_no_cached_answers_is_one_round(monkeypatch, tmp_path, capsys):
    path = tmp_path / "rounds.jsonl"
    monkeypatch.setattr(sys, "argv", ["review.py", "--journal", str(path)])

    def fail(*args, **kwargs):
        raise subprocess.TimeoutExpired("expert", 30)

    monkeypatch.setitem(review.EXPERTS, "expertastra", fail)
    monkeypatch.setattr(sys, "stdin", io.StringIO("task"))
    assert review.main() == 3
    pending = json.loads(capsys.readouterr().out)
    assert pending["not_verified"][0]["error_type"] == "TimeoutExpired"
    assert pending["reports"][0]["failure_stage"] == "call"

    def success(prompt, *args, **kwargs):
        return dict(APPROVED, materials_end_nonce=prompt.split()[-1])

    monkeypatch.setitem(review.EXPERTS, "expertastra", success)
    monkeypatch.setattr(sys, "stdin", io.StringIO("task"))
    assert review.main() == 0
    assert len(json.loads(capsys.readouterr().out)["convergence"]) == 1


def test_retry_does_not_close_previous_blocker_without_all_evidence(monkeypatch, tmp_path, capsys):
    log = tmp_path / "journal"
    monkeypatch.setattr(sys, "argv", ["review.py", "--journal", str(log), "--expert", "both"])

    def first(prompt, *args, **kwargs):
        return dict(
            BLOCKED, findings=[dict(BLOCKED["findings"][0])], materials_end_nonce=prompt.split()[-1]
        )

    def approve(prompt, *args, **kwargs):
        return dict(APPROVED, materials_end_nonce=prompt.split()[-1])

    monkeypatch.setitem(review.EXPERTS, "expertastra", first)
    monkeypatch.setitem(review.EXPERTS, "expertneon", approve)
    monkeypatch.setattr(sys, "stdin", io.StringIO("v1"))
    assert review.main() == 2
    old = json.loads(capsys.readouterr().out)["open"]

    def resolved(prompt, *args, **kwargs):
        return dict(
            approve(prompt),
            resolved=[dict(id=old["full"][0]["id"], outcome="fixed", evidence="guard")],
        )

    monkeypatch.setitem(review.EXPERTS, "expertastra", resolved)
    monkeypatch.setitem(review.EXPERTS, "expertneon", lambda *args, **kwargs: None)
    for action in ("retry_transport", "stop_owner"):
        monkeypatch.setattr(sys, "stdin", io.StringIO("v2"))
        assert review.main() == 3
        row = json.loads(capsys.readouterr().out)
        assert row["next_action"] == action
        assert row["open"] == old
        assert row["closed_ids"] == []
