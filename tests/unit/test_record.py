"""Records and same-content checks, on synthetic plans, results and repositories only."""
import contextlib
import copy
import io
import json
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from tests.support import ROOT, RULES, Repo, manifest_bytes

import plan as planning
import record
import runner
from common import RulesError, canonical, digest, tree_id

SETTINGS = {"workflow_path": ".github/workflows/ci.yml", "python_version": "3.12", "node_version": ""}
ENVIRONMENT = {"image": "synthetic-24.04", "image_version": "20260101.1"}
TREE, RULES_TREE, BASE = "a" * 40, "b" * 40, "c" * 40
COMMIT, HEAD_COMMIT = "e" * 40, "f" * 40  # The commit an event names, and the head of the same pull request.


def binding(settings=SETTINGS, rules_tree=RULES_TREE):
    return digest({**settings, "rules_tree": rules_tree, "schema": 1})


def make_plan(**changes):
    return {
        "schema": 1, "mode": "full", "reason": "pr_to_main", "event": "pull_request", "tree": TREE, "key": "k",
        "digest": binding(), "total": 3, "inventory": digest(["a", "b", "c#0123456789ab"]),
        "groups": [["a", "c#0123456789ab"], ["b"]], **changes,
    }


def make_results(plan, **statuses):
    return [
        {"schema": 1, "digest": plan["digest"], "tree": plan["tree"], "group": index, "units": [
            {"id": name, "status": statuses.get(name, "passed"), "seconds": 1.5, "tests": 2, "skipped": 0}
            for name in names
        ]}
        for index, names in enumerate(plan["groups"])
    ]


def make_record(plan=None, base_tree=BASE, environment=ENVIRONMENT, event_sha=COMMIT, checkout_sha=COMMIT, **statuses):
    plan = plan or make_plan()
    results = make_results(plan, **statuses)
    return record.build(plan, results, RULES_TREE, SETTINGS, environment, base_tree, event_sha, checkout_sha)


def make_subject(plan=None, rules_tree=RULES_TREE, settings=SETTINGS, environment=ENVIRONMENT, base_tree=BASE):
    plan = {**(plan or make_plan()), "digest": binding(settings, rules_tree)}
    return record.subject(plan, rules_tree, settings, environment, base_tree)


class Build(unittest.TestCase):
    def test_keeps_the_fields_of_the_plan_and_its_results(self):
        plan = make_plan()
        made = make_record(plan)
        self.assertEqual(set(made), record.KEYS)
        for key in ("tree", "inventory", "total", "digest", "event", "mode", "reason"):
            self.assertEqual(made[key], plan[key])
        self.assertEqual((made["rules_tree"], made["settings"], made["base_tree"]), (RULES_TREE, SETTINGS, BASE))
        self.assertEqual((made["event_sha"], made["checkout_sha"]), (COMMIT, COMMIT))
        self.assertEqual([unit["id"] for unit in made["units"]], ["a", "b", "c#0123456789ab"])
        self.assertEqual(made["units"][0], {"id": "a", "status": "passed", "seconds": 1.5, "tests": 2, "skipped": 0})

    def test_holds_nothing_but_ids_statuses_and_numbers(self):
        text = canonical(make_record())
        self.assertNotRegex(text, r"command|files|report|hints|setup|stdout|stderr|token")

    def test_a_failed_run_is_recorded_but_vouches_for_nothing(self):
        made = make_record(b="failed")
        self.assertEqual(made["units"][1]["status"], "failed")
        self.assertEqual(record.same_content(made, make_subject()), (False, "record_not_passed"))

    def test_results_must_cover_the_plan(self):
        plan = make_plan()
        good = make_results(plan)
        broken = []
        for change in ({"digest": binding(rules_tree="d" * 40)}, {"tree": "d" * 40}, {"group": 0}, {"group": True},
                       {"schema": 2}, {"units": []}, {"units": good[1]["units"] * 2}):
            broken.append([good[0], {**good[1], **change}])
        broken += [good[:1], good + good[:1], [good[1], good[0]], [good[0], None], None]
        extra = copy.deepcopy(good)
        extra[1]["units"][0]["output"] = "x"
        odd = copy.deepcopy(good)
        odd[1]["units"][0]["seconds"] = float("nan")
        for results in [*broken, extra, odd]:
            with self.subTest(results=results), self.assertRaises(RulesError):
                record.build(plan, results, RULES_TREE, SETTINGS, ENVIRONMENT, BASE, COMMIT, COMMIT)

    def test_plan_rules_and_settings_must_agree(self):
        plan = make_plan()
        for args in ((plan, "d" * 40, SETTINGS, ENVIRONMENT, BASE),
                     (plan, RULES_TREE, {**SETTINGS, "python_version": "3.13"}, ENVIRONMENT, BASE),
                     (plan, RULES_TREE, {"workflow_path": "x"}, ENVIRONMENT, BASE),
                     (plan, RULES_TREE, SETTINGS, {"image": ""}, BASE),
                     (plan, RULES_TREE, SETTINGS, ENVIRONMENT, "main"),
                     ({**plan, "tree": "HEAD"}, RULES_TREE, SETTINGS, ENVIRONMENT, BASE),
                     ({**plan, "total": True}, RULES_TREE, SETTINGS, ENVIRONMENT, BASE),
                     ({}, RULES_TREE, SETTINGS, ENVIRONMENT, BASE),
                     (plan, RULES_TREE, None, ENVIRONMENT, BASE)):
            with self.subTest(args=args), self.assertRaises(RulesError):
                record.subject(*args)


class SameContent(unittest.TestCase):
    def check(self, made, current, expected):
        self.assertEqual(record.same_content(made, current), (expected == "same_content", expected))

    def test_same_work_that_fully_passed(self):
        self.check(make_record(), make_subject(), "same_content")
        # The event may differ: a pull request's record answers for the push of the same content.
        self.check(make_record(make_plan(event="pull_request")), make_subject(make_plan(event="push")), "same_content")

    def test_each_difference_runs_everything(self):
        other = "d" * 40
        cases = [
            (make_subject(make_plan(tree=other)), "tree_differs"),
            (make_subject(make_plan(inventory=digest(["a", "b"]))), "tests_differ"),
            (make_subject(make_plan(total=4)), "tests_differ"),
            (make_subject(rules_tree=other), "rules_differ"),
            (make_subject(settings={**SETTINGS, "python_version": "3.13"}), "settings_differ"),
            (make_subject(settings={**SETTINGS, "workflow_path": ".github/workflows/other.yml"}), "settings_differ"),
            (make_subject(environment={**ENVIRONMENT, "image_version": "20260108.1"}), "environment_differs"),
            (make_subject(environment={"image": "synthetic-24.04"}), "environment_differs"),
            (make_subject(base_tree=other), "base_differs"),
        ]
        for current, expected in cases:
            with self.subTest(expected=expected):
                self.check(make_record(), current, expected)

    def test_anything_missing_runs_everything(self):
        made, current = make_record(), make_subject()
        self.check(None, current, "record_missing")
        self.check(made, make_subject(base_tree=None), "base_unknown")
        self.check(make_record(base_tree=None), current, "base_unknown")
        self.check(made, make_subject(environment={}), "environment_unknown")
        self.check(make_record(environment={}), current, "environment_unknown")
        self.check(make_record(base_tree=None, environment={}), make_subject(base_tree=None, environment={}),
                   "environment_unknown")
        for key in record.KEYS:
            with self.subTest(record_without=key):
                self.check({k: v for k, v in made.items() if k != key}, current, "record_malformed")
        for key in record.SUBJECT:
            with self.subTest(current_without=key):
                self.check(made, {k: v for k, v in current.items() if k != key}, "current_incomplete")
        for value in (None, [], "", {}, {**current, "extra": 1}, {**current, "tree": None}):
            with self.subTest(current=value):
                self.check(made, value, "current_incomplete")

    def test_a_record_that_is_not_a_complete_full_pass(self):
        current = make_subject()
        selected = make_plan(mode="selected", groups=[["a"]])
        self.check(make_record(selected), current, "record_not_full")
        # Calling a partial run full does not help: its units no longer add up to the inventory.
        self.check(make_record(make_plan(groups=[["a"], ["b"]])), current, "record_incomplete")
        made = make_record()
        self.check({**made, "units": made["units"][:2]}, current, "record_incomplete")
        self.check({**made, "total": 2, "units": made["units"][:2]}, current, "record_incomplete")
        for status in ("failed", "timeout", "skipped", "no_tests", "too_many_skips", "setup_failed", "Passed"):
            with self.subTest(status=status):
                self.check(make_record(b=status), current, "record_not_passed")

    def test_only_the_checkout_of_the_event_itself_vouches(self):
        current = make_subject()
        # The event named the merge of a pull request, the tests ran on its head: the tree is not that merge.
        tested_head = make_record(event_sha=COMMIT, checkout_sha=HEAD_COMMIT)
        self.assertEqual((tested_head["event_sha"], tested_head["checkout_sha"]), (COMMIT, HEAD_COMMIT))
        self.check(tested_head, current, "checkout_not_event")
        # The other way round is no better, and neither side is ever taken from the other.
        self.check(make_record(event_sha=HEAD_COMMIT, checkout_sha=COMMIT), current, "checkout_not_event")
        for unknown in ({"event_sha": None}, {"checkout_sha": None}, {"event_sha": None, "checkout_sha": None}):
            with self.subTest(unknown=unknown):
                self.check(make_record(**unknown), current, "checkout_unknown")
        # A commit id is no evidence of content: the same commits with other content are still another tree.
        self.check(make_record(), make_subject(make_plan(tree="d" * 40)), "tree_differs")
        # And a run that failed is refused for that, whatever it checked out.
        self.check(make_record(checkout_sha=HEAD_COMMIT, b="failed"), current, "record_not_passed")

    def test_commits_must_be_stated_or_plainly_unknown(self):
        plan = make_plan()
        for value in ("main", "E" * 40, "e" * 39, "", 1, True, [COMMIT]):
            for arguments in ((value, COMMIT), (COMMIT, value)):
                with self.subTest(arguments=arguments), self.assertRaises(RulesError):
                    record.build(plan, make_results(plan), RULES_TREE, SETTINGS, ENVIRONMENT, BASE, *arguments)

    def test_a_record_cannot_be_edited_into_another_run(self):
        made, current = make_record(), make_subject()
        other = "d" * 40
        # Rules and settings are bound by the digest, exactly as in a plan.
        self.check({**made, "rules_tree": other}, make_subject(rules_tree=other), "record_malformed")
        self.check({**made, "settings": {**SETTINGS, "node_version": "22"}}, current, "record_malformed")
        self.check({**made, "digest": binding(rules_tree=other)}, current, "record_malformed")

    def test_malformed_records(self):
        made, current = make_record(), make_subject()
        row = made["units"][0]
        changes = [
            {"extra": 1}, {"total": True}, {"total": 0}, {"total": "3"}, {"tree": "main"}, {"tree": None},
            {"base_tree": "main"}, {"inventory": "x"}, {"mode": ""}, {"event": None}, {"reason": 1},
            {"event_sha": "main"}, {"checkout_sha": 1}, {"checkout_sha": "E" * 40}, {"event_sha": [COMMIT]},
            {"settings": []}, {"settings": {**SETTINGS, "extra": "1"}}, {"environment": []},
            {"environment": {"image": 1}}, {"environment": {"": "x"}}, {"units": None}, {"units": {}},
            {"units": [row, row, *made["units"][1:]]}, {"units": made["units"][::-1]},
            {"units": [{**row, "id": 1}, *made["units"][1:]]}, {"units": [{**row, "extra": 1}, *made["units"][1:]]},
            {"units": [{**row, "seconds": -1}, *made["units"][1:]]},
            {"units": [{**row, "seconds": True}, *made["units"][1:]]},
            {"units": [{**row, "tests": -1}, *made["units"][1:]]},
            {"units": [{**row, "skipped": "0"}, *made["units"][1:]]},
            {"units": [{k: v for k, v in row.items() if k != "status"}, *made["units"][1:]]},
        ]
        for change in changes:
            with self.subTest(change=change):
                self.check({**made, **change}, current, "record_malformed")
        for value in ([], "", 1, {}, [made]):
            with self.subTest(value=value):
                self.check(value, current, "record_malformed")
        self.check({**made, "schema": 2}, current, "record_schema")
        self.check({**made, "schema": True}, current, "record_schema")

    def test_reports_are_optional_like_in_the_gate(self):
        made = make_record()
        made["units"][0].update(tests=None, skipped=None)
        self.check(made, make_subject(), "same_content")

    def test_load_is_strict_and_bounded(self):
        made = make_record()
        self.check(record.load(canonical(made)), make_subject(), "same_content")
        self.check(record.load(canonical(made).encode()), make_subject(), "same_content")
        text = canonical(made)
        for raw in ("", "{", text[:-1], text.replace('"schema":1', '"schema":1,"schema":1', 1), b"\xff", None, made,
                    '{"x": NaN}', " " * (record.MAX_BYTES + 1), "[" * 100_000):
            with self.subTest(raw=str(raw)[:20]):
                self.assertIsNone(record.load(raw))


class Offline(unittest.TestCase):
    def test_nothing_published_reads_or_writes_a_record(self):
        published = [*sorted((ROOT / ".github/workflows").glob("*.yml")), ROOT / "examples/ci.yml",
                     *(path for path in sorted(RULES.glob("*.py")) if path.name != "record.py")]
        self.assertGreater(len(published), 8)
        for path in published:
            with self.subTest(path=path.name):
                self.assertNotRegex(path.read_text(), r"\bimport record\b|\bfrom record\b|record\.py")

    def test_it_runs_nothing_and_reaches_nothing(self):
        source = (RULES / "record.py").read_text()
        self.assertEqual(sorted(set(re.findall(r"(?m)^(?:import|from) (\S+)", source))), ["common", "re"])
        for pattern in (r"\bopen\(", r"subprocess", r"\bos\.", r"\benviron\b", r"urllib", r"socket", r"\bgit\("):
            self.assertIsNone(re.search(pattern, source), pattern)


class WithRealPlans(unittest.TestCase):
    """The binding and base used here are the ones a real plan produces, on a synthetic repository."""

    REPORT = "import sys;open(sys.argv[1],'w').write('<testsuite><testcase name=\"t\"/></testsuite>')"

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.shared = Repo(root / "shared")
        shutil.copytree(RULES, self.shared.path / "rules", ignore=shutil.ignore_patterns("__pycache__"))
        self.shared.commit({})
        units = [
            {"id": name, "kind": "small", "command": [sys.executable, "-c", self.REPORT, f"{name}.xml"],
             "report": f"{name}.xml", **extra}
            for name, extra in (("one", {"covers": ["tests/*"]}), ("two", {}))
        ]
        self.repo = Repo(root / "caller")
        self.start = self.repo.commit({".github/test-rules.json": manifest_bytes(*units), "src/a": "1", "tests/t": "x"})

    def subject(self, event_name, event, base):
        env = {**SETTINGS, "sha": self.repo.git("rev-parse", "HEAD"), "max_groups": 2}
        plan = planning.build(self.repo.path, self.shared.path, event_name, event, env)
        base_tree = tree_id(self.repo.path, base) if base else None
        return plan, record.subject(plan, tree_id(self.shared.path), SETTINGS, ENVIRONMENT, base_tree)

    def run_groups(self, plan):
        """Results exactly as the real runner writes them, after the same JSON round trip."""
        with contextlib.redirect_stdout(io.StringIO()):  # Keep its workflow commands out of this job's log.
            results = [runner.run_group(self.repo.path, plan, index) for index in range(len(plan["groups"]))]
        return json.loads(canonical(results))

    def pull_request_run(self, files):
        event = self.repo.pull_request(files)
        plan, _ = self.subject("pull_request", event, "HEAD^1")
        results = self.run_groups(plan)
        self.repo.git("clean", "-fdqx")  # The reports the units wrote are not part of any later commit.
        tested = self.repo.git("rev-parse", "HEAD")  # Read from the checkout; the planner checked it is the event's.
        made = record.build(plan, results, tree_id(self.shared.path), SETTINGS, ENVIRONMENT,
                            tree_id(self.repo.path, "HEAD^1"), tested, tested)
        return event["pull_request"]["head"]["sha"], record.load(canonical(made))

    def pushed(self, before):
        return self.subject("push", {"before": before}, before)[1]

    def test_merge_of_exactly_what_was_tested(self):
        _, made = self.pull_request_run({"src/a": "2"})
        self.assertEqual(made["mode"], "full")
        # A merge commit: main now points at the commit the pull request run checked out.
        self.repo.git("checkout", "-q", "-B", "main")
        self.assertEqual(record.same_content(made, self.pushed(self.start)), (True, "same_content"))

    def test_squash_has_another_commit_but_the_same_content(self):
        _, made = self.pull_request_run({"src/a": "2"})
        self.repo.git("checkout", "-q", "main")
        squashed = self.repo.commit({"src/a": "2"}, "squash")
        self.assertNotEqual(squashed, self.start)
        self.assertEqual(record.same_content(made, self.pushed(self.start)), (True, "same_content"))

    def test_main_moved_before_the_merge(self):
        head, made = self.pull_request_run({"src/a": "2"})
        self.repo.git("checkout", "-q", "main")
        moved = self.repo.commit({"src/b": "new"}, "someone else")
        self.repo.git("merge", "-q", "--no-ff", "-m", "merge", head)
        self.assertEqual(record.same_content(made, self.pushed(moved)), (False, "tree_differs"))

    def test_same_content_reached_from_another_base(self):
        _, made = self.pull_request_run({"src/a": "2"})
        self.repo.git("checkout", "-q", "main")
        detour = self.repo.commit({"src/a": "3"}, "detour")
        self.repo.commit({"src/a": "2"}, "back")
        self.assertEqual(record.same_content(made, self.pushed(detour)), (False, "base_differs"))

    def test_changed_rules_or_unknown_base(self):
        _, made = self.pull_request_run({"src/a": "2"})
        self.repo.git("checkout", "-q", "-B", "main")
        self.assertEqual(record.same_content(made, self.pushed(None)), (False, "base_unknown"))
        self.shared.commit({"rules/note.txt": "any change to the rules"})
        self.assertEqual(record.same_content(made, self.pushed(self.start)), (False, "rules_differ"))

    def test_failing_content_never_vouches(self):
        event = self.repo.pull_request({"src/a": "2"})
        plan, current = self.subject("pull_request", event, "HEAD^1")
        results = self.run_groups(plan)
        results[0]["units"][0]["status"] = "failed"
        tested = self.repo.git("rev-parse", "HEAD")
        made = record.build(plan, results, tree_id(self.shared.path), SETTINGS, ENVIRONMENT, current["base_tree"],
                            tested, tested)
        self.assertEqual(record.same_content(made, current), (False, "record_not_passed"))

    def test_base_moved_head_unchanged_and_only_the_head_was_tested(self):
        event = self.repo.pull_request({"src/a": "2"})
        head, first_merge = event["pull_request"]["head"]["sha"], self.repo.git("rev-parse", "HEAD")
        base_tree = tree_id(self.repo.path, "HEAD^1")
        _, first = self.subject("pull_request", event, "HEAD^1")

        # A run checks out the head of the pull request instead of the merge its event names.
        self.repo.git("checkout", "-q", "--detach", head)
        settings = {**SETTINGS, "max_groups": 2}
        with self.assertRaises(RulesError):  # The planner already refuses to plan that as this pull request.
            planning.build(self.repo.path, self.shared.path, "pull_request", event, {**settings, "sha": first_merge})
        plan = planning.build(self.repo.path, self.shared.path, "workflow_dispatch", {}, {**settings, "sha": head})
        results = self.run_groups(plan)
        self.repo.git("clean", "-fdqx")
        rules = tree_id(self.shared.path)
        self.assertEqual({unit["status"] for group in results for unit in group["units"]}, {"passed"})
        for_the_merge = record.build(plan, results, rules, SETTINGS, ENVIRONMENT, base_tree, first_merge, head)
        for_the_head = record.build(plan, results, rules, SETTINGS, ENVIRONMENT, base_tree, head, head)

        # Recorded under the pull request's event, it proves nothing: not even while head and merge look alike.
        self.assertEqual(first["tree"], plan["tree"])
        self.assertEqual(record.same_content(for_the_merge, first), (False, "checkout_not_event"))
        # Recorded as what it was, a run of the head, it answers for that content and nothing else.
        self.assertEqual(record.same_content(for_the_head, first), (True, "same_content"))

        # The base moves on; the head does not. The same pull request is now tested on another merge.
        self.repo.git("checkout", "-q", "main")
        self.repo.commit({"src/b": "new"}, "someone else")
        self.repo.git("checkout", "-q", "--detach", "main")
        self.repo.git("merge", "-q", "--no-ff", "-m", "merge", head)
        again = {**event, "pull_request": {**event["pull_request"]}}
        _, second = self.subject("pull_request", again, "HEAD^1")
        self.assertEqual(again["pull_request"]["head"]["sha"], head)
        self.assertEqual(len({plan["tree"], first["tree"], second["tree"]}), 2)
        self.assertNotEqual(second["tree"], plan["tree"])
        # Passing on the head is no evidence that this other merge passed, however the run was recorded.
        self.assertEqual(record.same_content(for_the_merge, second), (False, "checkout_not_event"))
        self.assertEqual(record.same_content(for_the_head, second), (False, "tree_differs"))


if __name__ == "__main__":
    unittest.main()
