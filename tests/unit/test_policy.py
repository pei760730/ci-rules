import json
import random
import unittest

from tests.support import manifest_bytes, unit

import manifest
import policy
from common import RulesError, digest


def pr(base="main", draft=False, default="main"):
    return {"repository": {"default_branch": default}, "pull_request": {"draft": draft, "base": {"ref": base}}}


class Decide(unittest.TestCase):
    def test_modes(self):
        cases = [
            ("pull_request", pr("main"), "full"),
            ("pull_request", pr("next"), "select"),
            ("pull_request", pr("next", default="next"), "full"),
            ("pull_request", pr("feature/x"), "full"),
            ("push", {"ref": "refs/heads/main"}, "push"),
            ("push", {"ref": "refs/heads/next"}, "push"),
            ("push", {"ref": "refs/tags/main"}, "full"),
            ("push", {"ref": "refs/heads/other"}, "full"),
            ("schedule", {}, "full"),
            ("merge_group", {}, "full"),
            ("workflow_dispatch", {}, "full"),
        ]
        for name, event, expected in cases:
            with self.subTest(name=name, expected=expected):
                self.assertEqual(policy.decide(name, event)[0], expected)

    def test_drafts_and_unknown_draft_state_are_refused(self):
        for draft in (True, None, "false"):
            with self.assertRaises(RulesError):
                policy.decide("pull_request", pr(draft=draft))

    def test_privileged_triggers_are_refused(self):
        for name in ("pull_request_target", "workflow_run", "issue_comment"):
            with self.assertRaises(RulesError):
                policy.decide(name, {})


class Selection(unittest.TestCase):
    def setUp(self):
        units = manifest.parse(manifest_bytes(unit("s"), unit("a", "long", hints={"k": 1}), unit("b", "long")))["units"]
        changed = [{"path": "x.py", "status": "M"}, {"path": "y.py", "status": "D"}]
        self.request = policy.selection_request("t" * 40, "b" * 40, changed, units)
        self.good = {
            "schema": 1, "request_digest": digest(self.request), "decision": "select",
            "selected": ["a"], "accounted_files": ["x.py", "y.py"],
        }

    def test_request_only_lists_long_units(self):
        self.assertEqual([u["id"] for u in self.request["units"]], ["a", "b"])

    def test_valid_response(self):
        self.assertEqual(policy.check_selection(self.request, self.good), ({"a"}, "selected"))

    def test_every_doubt_means_full(self):
        bad = [
            None, [], "select", {}, {**self.good, "extra": 1}, {k: v for k, v in self.good.items() if k != "selected"},
            {**self.good, "schema": 2}, {**self.good, "schema": True}, {**self.good, "request_digest": "0" * 64},
            {**self.good, "decision": "full"}, {**self.good, "decision": None}, {**self.good, "selected": None},
            {**self.good, "selected": [1]}, {**self.good, "selected": ["a", "a"]}, {**self.good, "selected": ["zz"]},
            {**self.good, "selected": ["s"]}, {**self.good, "accounted_files": ["x.py"]},
            {**self.good, "accounted_files": ["x.py", "y.py", "z.py"]}, {**self.good, "accounted_files": "x.py"},
        ]
        for response in bad:
            with self.subTest(response=response):
                self.assertIsNone(policy.check_selection(self.request, response)[0])


class History(unittest.TestCase):
    def test_malformed_facts_are_dropped(self):
        units = {"a": {}, "b": {}}
        for fact in (None, {}, {"seconds": "1", "passed": True}, {"seconds": -1, "passed": True},
                     {"seconds": float("inf"), "passed": True}, {"seconds": True, "passed": True},
                     {"seconds": 1, "passed": 1}):
            self.assertEqual(policy.clean_history({"schema": 1, "units": {"a": fact}}, units), {})
        for data in (None, [], {"schema": 2, "units": {}}, {"schema": 1, "units": []}):
            self.assertEqual(policy.clean_history(data, units), {})
        self.assertEqual(
            policy.clean_history({"schema": 1, "units": {"gone": {"seconds": 1, "passed": False}}}, units), {}
        )

    def test_history_never_removes_a_unit(self):
        rng = random.Random(1)
        for _ in range(500):
            units = {f"u{i}": {"kind": rng.choice(["small", "long"])} for i in range(rng.randint(1, 12))}
            chosen = {n for n in units if rng.random() < 0.6}
            history = {
                n: {"seconds": rng.choice([0.0, 1.0, 500.0]), "passed": rng.random() < 0.7}
                for n in units if rng.random() < 0.7
            }
            groups = policy.schedule(units, chosen, history, rng.randint(1, 5))
            placed = [n for g in groups for n in g]
            self.assertEqual(len(placed), len(set(placed)))
            self.assertLessEqual(chosen, set(placed))
            self.assertLessEqual(set(placed) - chosen, {n for n, f in history.items() if not f["passed"]})
            self.assertTrue(all(groups))

    def test_previous_failure_runs_first(self):
        units = {n: {"kind": "small"} for n in "abc"}
        history = {"c": {"seconds": 99.0, "passed": False}, "a": {"seconds": 1.0, "passed": True}}
        self.assertEqual(policy.schedule(units, set("abc"), history, 1)[0][0], "c")


class Manifest(unittest.TestCase):
    def test_rejects(self):
        bad = [
            b"", b"[]", b"{", b'{"schema":1,"schema":1,"units":[]}', b"\xff", b"[" * 100000,
            manifest_bytes(), manifest_bytes(unit("a"), unit("a")), manifest_bytes(unit("a", "medium")),
            manifest_bytes(unit("a", ["x"])), manifest_bytes(unit("a b")), manifest_bytes(unit("$(x)")),
            manifest_bytes(unit("a\n")), manifest_bytes(unit("a", skip=True)), manifest_bytes(unit("a"), only=["a"]),
            manifest_bytes({"id": "a", "kind": "small"}), manifest_bytes({**unit("a"), "command": "true"}),
            manifest_bytes({**unit("a"), "command": []}), manifest_bytes(unit("a", report="../x")),
            manifest_bytes(unit("a", report="/x")), manifest_bytes(unit("a", report=".git/config")),
            manifest_bytes(unit("a", report="r"), unit("b", report="r")), manifest_bytes(unit("a", max_skips=True)),
            manifest_bytes(unit("a", max_skips=-1)), manifest_bytes(unit("a", timeout_minutes=0)),
            json.dumps({"schema": 2, "units": [unit("a")]}).encode(),
        ]
        for raw in bad:
            with self.subTest(raw=raw[:80]), self.assertRaises(RulesError):
                manifest.parse(raw)

    def test_reductions(self):
        base = manifest.parse(manifest_bytes(unit("a", report="r"), unit("b")))
        same = manifest.parse(manifest_bytes(unit("a", report="r2"), unit("b"), unit("c", "long")))
        self.assertEqual(manifest.reductions(base, same), [])
        for head in (
            manifest_bytes(unit("a", report="r")), manifest_bytes(unit("a", report="r"), unit("b", "long")),
            manifest_bytes(unit("a"), unit("b")), manifest_bytes(unit("a", report="r", max_skips=1), unit("b")),
        ):
            self.assertEqual(len(manifest.reductions(base, manifest.parse(head))), 1)
