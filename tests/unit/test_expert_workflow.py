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
        repro="read() changes state instead of preserving it",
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
        self.assertEqual(first["verdict"], "BLOCKED")
        self.assertEqual(first["next_action"], "check_blockers")
        self.assertEqual(first["open"]["full"][0]["id"], "1-expertastra-B1")
        r.EXPERTS["expertastra"] = fake
        second = r.run_round(self.args, "retry", [first])
        self.assertEqual(second["open"], first["open"])
        self.assertEqual(len(second["convergence"]), 2)
        self.assertEqual(second["next_action"], "supply_context")
        third = r.run_round(self.args, "retry", [first, second])
        self.assertEqual(third["next_action"], "stop_owner")
        stop = r.run_round(self.args, "retry", [first, second, third])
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
        with self.assertRaises(r.Truncated):
            r.assess(advice(), r.ADVICE, "different", set())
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
        self.assertEqual(second["next_action"], "check_blockers")
        self.assertTrue(second["stalled"])
        self.assertTrue(second["convergence"][-1]["churn"])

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
        self.assertEqual(second["next_action"], "check_blockers")
        third = r.run_round(self.args, "v3", [first, second])
        self.assertEqual(third["next_action"], "stop_owner")
        self.assertIn("не сходится", third["reason"])
        self.assertEqual(
            r.run_round(self.args, "v4", [first, second, third])["verdict"], "ESCALATE"
        )

    def journal(self, stage="implementation", expert="both"):
        self.args.journal = self.root / "rounds.jsonl"
        self.args.expert = expert
        self.args.stage = stage

    def test_retry_only_failed_expert_same_material_and_budget(self):
        self.journal()
        calls = []

        def broken(*args, **kwargs):
            calls.append("astra")
            raise ValueError("invalid")

        r.EXPERTS["expertastra"] = broken
        first = r.execute(self.args, "v1")
        self.assertEqual(first["next_action"], "retry_transport")
        self.assertEqual(first["content_verdict"], "APPROVED")
        self.assertEqual(first["convergence"], [])
        self.assertEqual(first["reports"][0]["verdict"], "NO_SIGNAL")
        self.assertTrue(first["reports"][0]["transport_failure"])
        self.assertEqual(first["not_verified"][0]["error_type"], "ValueError")
        with self.assertRaisesRegex(ValueError, "тот же пакет"):
            r.execute(self.args, "v2")
        self.assertEqual(calls, ["astra"])
        r.EXPERTS["expertastra"] = fake
        r.EXPERTS["expertneon"] = self.fail
        second = r.execute(self.args, "v1")
        self.assertEqual(second["reports"][1], first["reports"][1])
        self.assertEqual(second["verdict"], "APPROVED")
        self.assertEqual(second["round"], 1)
        self.assertEqual(len(second["convergence"]), 1)
        self.assertEqual(second["not_verified"], [])
        r.EXPERTS["expertastra"] = broken
        r.EXPERTS["expertneon"] = fake
        partial = r.execute(self.args, "v2")
        self.assertEqual(partial["verdict"], "APPROVED")
        self.assertEqual(partial["next_action"], "done")
        self.assertIn("нестабилен", partial["reason"])
        self.assertEqual(partial["not_verified"], first["not_verified"])

    def test_two_transport_failures_stop_without_approval(self):
        self.journal()

        def broken(*args, **kwargs):
            raise OSError("offline")

        for name in r.EXPERTS:
            r.EXPERTS[name] = broken
        first = r.execute(self.args, "v1")
        self.assertEqual(first["next_action"], "retry_transport")
        second = r.execute(self.args, "v1")
        self.assertEqual(second["verdict"], "INCOMPLETE")
        self.assertEqual(second["next_action"], "stop_owner")
        self.assertIn("нестабилен", second["reason"])
        self.assertEqual(second["convergence"], [])
        self.assertEqual(len(second["not_verified"]), 2)
        self.assertEqual(r.execute(self.args, "v1")["verdict"], "ESCALATE")
        self.assertEqual(len(self.args.journal.read_text().splitlines()), 2)

    def test_partial_approval_only_after_retry(self):
        self.journal()
        r.EXPERTS["expertastra"] = lambda *a, **kw: review_reply(nonce="wrong")
        first = r.execute(self.args, "v1")
        self.assertEqual(first["next_action"], "retry_transport")
        self.assertNotEqual(r.EXIT[first["verdict"]], 0)
        r.EXPERTS["expertneon"] = self.fail
        second = r.execute(self.args, "v1")
        self.assertEqual(second["verdict"], "APPROVED")
        self.assertEqual(second["not_verified"][0]["error_type"], "Truncated")
        self.assertIn("нестабилен", second["reason"])

    def test_single_transport_and_closing_limit(self):
        self.journal(expert="expertastra")
        r.execute(self.args, "v1")
        self.args.owner_closing = "decision"
        r.EXPERTS["expertastra"] = lambda *a, **kw: {}
        first = r.execute(self.args, "v2")
        self.assertEqual(first["next_action"], "retry_transport")
        self.args.owner_closing = None
        with self.assertRaises(ValueError):
            r.execute(self.args, "v2")
        self.args.owner_closing = "decision"
        r.EXPERTS["expertastra"] = fake
        self.assertEqual(r.execute(self.args, "v2")["verdict"], "APPROVED")
        self.assertEqual(r.execute(self.args, "v3")["verdict"], "ESCALATE")

    def test_uncovered_part_cannot_be_approved(self):
        self.journal(expert="expertastra")
        paths = [self.root / k for k in ("a", "b", "ab")]
        for path in paths:
            path.write_text(path.name)
        self.args.part, self.args.integration = paths[:2], paths[2]

        def incomplete(prompt, *args, **kwargs):
            if "— part2" in prompt:
                raise ValueError("broken")
            return fake(prompt, *args, **kwargs)

        r.EXPERTS["expertastra"] = incomplete
        self.assertEqual(r.execute(self.args, "v")["next_action"], "retry_transport")
        paths[0].write_text("changed")
        with self.assertRaises(ValueError):
            r.execute(self.args, "v")
        paths[0].write_text("a")
        second = r.execute(self.args, "v")
        self.assertEqual(second["verdict"], "INCOMPLETE")
        self.assertEqual(second["next_action"], "stop_owner")

    def test_shrinking_gaps_continue_until_plan_budget(self):
        self.journal("plan", "expertastra")
        sizes = iter([4, 3, 2, 1])

        def review(prompt, *args, **kwargs):
            answer = fake(prompt, *args, **kwargs)
            answer["missing"] = [
                dict(kind="material", criterion=f"R{i}", need="code", why="proof")
                for i in range(next(sizes))
            ]
            return answer

        r.EXPERTS["expertastra"] = review
        rows = [r.execute(self.args, str(i)) for i in range(4)]
        self.assertEqual(
            [row["next_action"] for row in rows], ["supply_context"] * 3 + ["stop_owner"]
        )
        self.assertEqual([x["workload"] for x in rows[-1]["convergence"]], [4, 3, 2, 1])
        self.assertIn("бюджет", rows[-1]["reason"])

    def test_churn_twice_stops_before_budget(self):
        self.journal("plan", "expertastra")
        counter = iter(range(1, 4))

        def churn(prompt, *args, **kwargs):
            i = next(counter)
            prior = (
                [dict(id=f"{i - 1}-expertastra-B1", outcome="fixed", evidence="fixed path")]
                if i > 1
                else []
            )
            return review_reply(finding(), nonce=prompt.split()[-1], resolved=prior)

        r.EXPERTS["expertastra"] = churn
        rows = [r.execute(self.args, str(i)) for i in range(3)]
        self.assertEqual(rows[-1]["next_action"], "stop_owner")
        self.assertIn("структурный выбор", rows[-1]["reason"])
        self.assertEqual([x["churn"] for x in rows[-1]["convergence"]], [False, True, True])
        self.assertEqual(rows[-1]["convergence"][-1]["added"][0][-1], "3-expertastra-B1")
        self.assertEqual(rows[-1]["convergence"][-1]["removed"][0][-1], "2-expertastra-B1")

    def test_repro_cap_visible_nonblocking_and_does_not_close_old_id(self):
        self.journal(expert="expertastra")

        def review(prompt, *args, **kwargs):
            return review_reply(
                finding(repro=" "),
                finding(id="B2", repro="", reach="race"),
                nonce=prompt.split()[-1],
            )

        r.EXPERTS["expertastra"] = review
        result = r.execute(self.args, "code")
        self.assertEqual(result["verdict"], "APPROVED")
        self.assertEqual(result["counts"]["S3"], 2)
        self.assertTrue(all(f["capped"] for f in result["reports"][0]["findings"]))
        self.assertIn("заявлен S1", result["missing"][0])
        self.assertIn("заявлен S2", result["missing"][1])
        self.assertEqual(result["convergence"][0]["workload"], 0)
        ans = review_reply(finding(repro="", origin="repeat"))
        self.assertEqual(r.assess(ans, r.SCHEMA, "ok", {"B1"}), "INCOMPLETE")
        with self.assertRaises(ValueError):
            r.assess(review_reply(finding()), r.SCHEMA, "ok", {"B1"})
        item = finding()
        del item["repro"]
        with self.assertRaises(ValueError):
            r.assess(review_reply(item), r.SCHEMA, "ok", set())

    def test_legacy_journal_continues_with_prior_id_and_missing(self):
        self.journal(expert="expertastra")

        def old(prompt, *args, **kwargs):
            ans = review_reply(finding(), nonce=prompt.split()[-1])
            ans["missing"] = [dict(kind="material", criterion="R1", need="entry", why="caller")]
            return ans

        r.EXPERTS["expertastra"] = old
        row = r.run_round(self.args, "old", [])
        del row["identity"]["advisory"]
        for group in (row["reports"][0]["findings"], row["open"]["full"]):
            del group[0]["repro"]
        for field in (
            "advisory_open",
            "transport_retry",
            "transport_only",
            "missing",
            "not_verified",
        ):
            del row[field]
        self.args.journal.write_text(json.dumps(row) + "\n")

        def new(prompt, *args, **kwargs):
            self.assertIn("entry", prompt)
            return review_reply(
                nonce=prompt.split()[-1],
                resolved=[dict(id="1-expertastra-B1", outcome="fixed", evidence="guard")],
            )

        r.EXPERTS["expertastra"] = new
        result = r.execute(self.args, "new")
        self.assertEqual(result["verdict"], "APPROVED")
        self.assertEqual(result["convergence"][0]["workload"], 2)
        self.assertEqual(result["open"], {})


if __name__ == "__main__":
    unittest.main()
