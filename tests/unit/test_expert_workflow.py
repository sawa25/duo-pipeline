"""Автономные проверки. CLI экспертов не вызываются."""

import fcntl
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from skills.expertastra.scripts import review as r


def finding(**kwargs):
    base = dict(
        id="B1",
        place="save",
        requirement_ref="R1",
        scenario="read state",
        evidence="read calls save()",
        consequence="state changed",
        remedy="guard",
        rare_events=[],
        basis="behavior",
        impact="contract",
        reach="routine",
        origin="new",
        pre_existing=False,
    )
    return {**base, **kwargs}


def reply(nonce="ok", **kwargs):
    return dict(
        summary="result",
        scope_checked=["state"],
        not_verified=[],
        materials_end_nonce=nonce,
        **kwargs,
    )


def review_reply(*findings, nonce="ok", resolved=()):
    return reply(nonce, missing=[], findings=list(findings), resolved=list(resolved))


def advice(nonce="ok"):
    option = dict(
        name="A",
        mechanism="local",
        pros=["simple"],
        cons=["limited"],
        cost="low",
        risks="drift",
        reversibility="easy",
        choose_if="offline",
        avoid_if="sync",
    )
    return reply(
        nonce,
        assumptions=[],
        criteria=["latency"],
        excluded=[],
        alternatives=[option],
        recommendation="A",
        switch_if="sync",
        experiment="test offline",
        questions=[],
    )


def fake(prompt, directory, schema_def, timeout, read_materials=False):
    path = directory / "materials.md"
    assert path.exists() == read_materials
    material = path.read_text(encoding="utf-8") if path.exists() else prompt
    nonce = material.split()[-1]
    return advice(nonce) if schema_def is r.ADVICE else review_reply(nonce=nonce)


class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.args = SimpleNamespace(
            expert="expertastra",
            stage="implementation",
            journal=None,
            neon_input="auto",
            preflight=False,
            owner_closing=None,
            timeout=600,
            part=[],
            integration=None,
        )
        self.experts = patch.dict(r.EXPERTS, dict.fromkeys(r.EXPERTS, fake))
        self.experts.start()
        self.addCleanup(self.experts.stop)

    def test_advice_with_goal_only(self):
        self.args.stage = "advice"
        self.args.expert = "both"
        result = r.run_round(self.args, "менять даты без сборки", [])
        self.assertEqual(result["verdict"], "ADVISED")
        self.assertNotEqual(r.EXIT[result["verdict"]], r.EXIT["APPROVED"])
        self.assertEqual(len(result["reports"]), 2)
        self.assertEqual(len({x["sha256"] for x in result["reports"]}), 1)

    def test_one_sided_advice(self):
        result = advice()
        result["alternatives"][0]["cons"] = []
        with self.assertRaises(ValueError):
            r.assess(result, r.ADVICE, "ok", set())

    def test_conditional_advice(self):
        result = advice()
        result["questions"] = ["OS?"]
        self.assertEqual(r.assess(result, r.ADVICE, "ok", set()), "ADVISED")
        result = advice()
        result["alternatives"] = []
        self.assertEqual(r.assess(result, r.ADVICE, "ok", set()), "INCOMPLETE")

    def test_partial_failure(self):
        self.args.expert = "both"

        def blocked(prompt, *args, **kwargs):
            return review_reply(finding(), nonce=prompt.split()[-1])

        def broken(*args, **kwargs):
            raise ValueError("invalid")

        r.EXPERTS["expertastra"] = blocked
        r.EXPERTS["expertneon"] = broken
        first = r.run_round(self.args, "task", [])
        self.assertEqual(first["verdict"], "INCOMPLETE")
        self.assertEqual(first["open"]["full"][0]["id"], "1-expertastra-B1")
        r.EXPERTS["expertastra"] = fake
        second = r.run_round(self.args, "retry", [first])
        self.assertEqual(second["open"], first["open"])
        self.assertEqual(len(second["convergence"]), 2)
        stop = r.run_round(self.args, "retry", [first, second])
        self.assertEqual(stop["verdict"], "ESCALATE")

    def test_journal_lock_and_expert_identity(self):
        self.args.journal = self.root / "rounds.jsonl"
        r.execute(self.args, "task")
        self.assertEqual(self.args.journal.stat().st_mode & 0o077, 0)
        with self.args.journal.open() as log:
            fcntl.flock(log, fcntl.LOCK_EX)
            with self.assertRaises(ValueError):
                r.execute(self.args, "new")
        self.args.expert = "expertneon"
        with self.assertRaises(ValueError):
            r.execute(self.args, "new")

    def test_no_self_approval(self):
        with self.assertRaises(ValueError):
            r.assess(dict(review_reply(), verdict="APPROVED"), r.SCHEMA, "ok", set())

    def test_classification(self):
        for reach, events, expected in [
            ("routine", [], "S1"),
            ("race", [], "S2"),
            ("fault", ["io"], "S2"),
            ("chain", ["io", "offline"], "S3"),
            ("outside", [], "S3"),
        ]:
            item = finding(reach=reach, rare_events=events)
            self.assertEqual(r.severity(item), expected)
            status = r.assess(review_reply(item), r.SCHEMA, "ok", set())
            self.assertEqual(status, "BLOCKED" if expected in {"S1", "S2"} else "APPROVED")
        self.assertEqual(r.severity(finding(impact="polish")), "S4")
        with self.assertRaises(ValueError):
            r.severity(finding(reach="chain", rare_events=["io", "IO"]))

    def test_truncation_and_critical_gaps(self):
        self.assertEqual(r.assess(advice(), r.ADVICE, "different", set()), "INCOMPLETE")
        answer = review_reply(finding())
        answer["missing"] = [
            dict(kind="material", criterion="R1", need="entry point", why="only caller")
        ]
        self.assertEqual(r.assess(answer, r.SCHEMA, "ok", set()), "INCOMPLETE")
        self.assertEqual(r.assess(review_reply(), r.SCHEMA, "ok", {"B1"}), "INCOMPLETE")

    def test_disputed_finding(self):
        self.args.expert = "both"

        def blocked(*args, **kwargs):
            ans = fake(*args, **kwargs)
            ans["findings"] = [finding()]
            return ans

        r.EXPERTS["expertneon"] = blocked
        result = r.run_round(self.args, "code", [])
        self.assertEqual(result["verdict"], "BLOCKED")
        key = result["open"]["full"][0]["id"]
        self.assertEqual(r.run_round(self.args, "new", [result])["verdict"], "INCOMPLETE")
        done = review_reply(resolved=[dict(id=key, outcome="fixed", evidence="guard before save")])
        self.assertEqual(r.assess(done, r.SCHEMA, "ok", {key}), "APPROVED")

    def test_contract_needs_a_real_failure_or_required_deliverable(self):
        for basis, expected in (("assurance", "S3"), ("behavior", "S1"), ("deliverable", "S1")):
            item = finding(basis=basis)
            self.assertEqual(r.severity(item), expected)
        self.assertEqual(r.severity(finding(basis="assurance", reach="race")), "S3")

    def test_budget_includes_incomplete_and_signals_before_edits(self):
        def missing(prompt, *args, **kwargs):
            ans = fake(prompt, *args, **kwargs)
            ans["missing"] = [dict(kind="material", criterion="R1", need="code", why="no input")]
            return ans

        r.EXPERTS["expertastra"] = missing
        first = r.run_round(self.args, "part", [])
        self.assertEqual(first["next_action"], "supply_context")
        r.EXPERTS["expertastra"] = fake
        second = r.run_round(self.args, "full", [first])
        self.assertEqual(second["round"], 2)
        r.EXPERTS["expertastra"] = missing
        third = r.run_round(self.args, "new", [first, second])
        self.assertEqual(third["next_action"], "stop_owner")
        r.EXPERTS["expertastra"] = self.fail
        self.assertEqual(
            r.run_round(self.args, "more", [first, second, third])["verdict"], "ESCALATE"
        )

    def test_decision_and_closing_after_incomplete(self):
        def disputed(*args, **kwargs):
            ans = fake(*args, **kwargs)
            ans["missing"] = [
                dict(kind="decision", criterion="R1", need="owner", why="R1 conflicts with R2")
            ]
            return ans

        r.EXPERTS["expertastra"] = disputed
        first = r.run_round(self.args, "task", [])
        self.assertEqual(first["verdict"], "INCOMPLETE")
        self.assertEqual(first["next_action"], "stop_owner")
        self.args.owner_closing = "owner 1"
        closing = r.run_round(self.args, "revision", [first])
        self.assertEqual(closing["verdict"], "INCOMPLETE")
        self.assertEqual(r.run_round(self.args, "again", [first, closing])["verdict"], "ESCALATE")

    def test_confirmed_closures_survive_other_part_failure(self):
        paths = [self.root / k for k in ("a", "b", "ab")]
        for p in paths:
            p.write_text(p.name)
        self.args.part, self.args.integration = paths[:2], paths[2]

        def blocked(prompt, *args, **kwargs):
            return review_reply(finding(), nonce=prompt.split()[-1])

        r.EXPERTS["expertastra"] = blocked
        first = r.run_round(self.args, "start", [])

        def recheck(prompt, *args, **kwargs):
            if "— part2" in prompt:
                raise ValueError("bad response")
            return review_reply(
                nonce=prompt.split()[-1],
                resolved=[
                    dict(
                        id="1-expertastra-B1",
                        outcome="downgraded",
                        evidence="hypothetical mutation only",
                    )
                ],
            )

        r.EXPERTS["expertastra"] = recheck
        second = r.run_round(self.args, "new", [first])
        self.assertEqual(second["verdict"], "INCOMPLETE")
        self.assertEqual(set(second["open"]), {"part2"})
        self.assertEqual(len(second["closed_ids"]), 2)

    def test_regression_offsets_closed_id(self):
        def review(prompt, *args, **kwargs):
            if "1-expertastra-B1" not in prompt:
                return review_reply(finding(), nonce=prompt.split()[-1])
            return review_reply(
                finding(id="B2", origin="fix_regression"),
                nonce=prompt.split()[-1],
                resolved=[dict(id="1-expertastra-B1", outcome="fixed", evidence="guard")],
            )

        r.EXPERTS["expertastra"] = review
        first = r.run_round(self.args, "start", [])
        second = r.run_round(self.args, "new", [first])
        self.assertEqual(second["verdict"], "BLOCKED")
        self.assertEqual(second["next_action"], "stop_owner")
        self.assertTrue(second["stalled"])

    def test_unknown_resolution_keeps_other_findings(self):
        answer = review_reply(
            finding(), resolved=[dict(id="typo", outcome="refuted", evidence="wrong branch")]
        )
        self.assertEqual(r.assess(answer, r.SCHEMA, "ok", {"previous"}), "INCOMPLETE")
        self.assertEqual(answer["findings"][0]["severity"], "S1")
        self.assertIn("typo", " ".join(answer["missing"]))
        self.assertIn("previous", " ".join(answer["missing"]))

    def test_utf8_and_file(self):
        self.args.expert = "expertneon"
        result = r.run_round(self.args, "я" * 100000, [])
        self.assertTrue(result["reports"][0]["via_file"])
        with self.assertRaises(r.TooLarge):
            r.run_round(self.args, "я" * 400000, [])

    def test_multipart_preflight(self):
        paths = [self.root / key for key in ("a", "b", "ab")]
        for path in paths:
            path.write_text(path.name, encoding="utf-8")
        self.args.part = paths[:2]
        with self.assertRaises(ValueError):
            r.run_round(self.args, "scope", [])
        self.args.integration = paths[2]
        self.assertEqual(len(r.run_round(self.args, "scope", [])["reports"]), 3)
        paths[2].write_text("x" * 800000, encoding="utf-8")
        r.EXPERTS["expertastra"] = self.fail
        with self.assertRaises(r.TooLarge):
            r.run_round(self.args, "scope", [])

    def test_budget(self):
        self.args.journal = self.root / "rounds.jsonl"
        history = []
        for i in range(3):
            history.append(r.execute(self.args, f"revision {i}"))
        self.assertEqual(
            [json.loads(x) for x in self.args.journal.read_text().splitlines()], history
        )
        self.assertEqual(r.run_round(self.args, "v4", history)["verdict"], "ESCALATE")
        self.args.owner_closing = "owner message"
        history.append(r.run_round(self.args, "v4", history))
        self.assertEqual(r.run_round(self.args, "v5", history)["verdict"], "ESCALATE")

    def test_no_progress(self):
        def repeated(prompt, *args, **kwargs):
            item = (
                finding(id="1-expertastra-B1", origin="repeat")
                if "1-expertastra-B1" in prompt
                else finding()
            )
            return review_reply(item, nonce=prompt.split()[-1])

        r.EXPERTS["expertastra"] = repeated
        first = r.run_round(self.args, "code", [])
        second = r.run_round(self.args, "code2", [first])
        self.assertTrue(second["stalled"])
        self.assertEqual(r.run_round(self.args, "v3", [first, second])["verdict"], "ESCALATE")


if __name__ == "__main__":
    unittest.main()
