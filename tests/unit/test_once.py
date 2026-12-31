import copy
import unittest

from tests.support import ROOT  # noqa: F401 - puts rules/ on the path

import once
from common import RulesError

TREE, SHA, PATH = "a" * 40, "b" * 40, ".github/workflows/ci.yml"
ENV = {
    "GITHUB_REPOSITORY": "o/r", "GITHUB_WORKFLOW_REF": f"o/r/{PATH}@refs/heads/main", "GITHUB_SHA": SHA,
    "GITHUB_RUN_ID": "9", "GITHUB_RUN_ATTEMPT": "1", "CI_RULES_TOKEN": "t",
}
PUSH = {"repository": {"id": 1, "default_branch": "main"}, "before": "c" * 40}
NAME = once.record_name(TREE, PATH)
RUN = {
    "id": 5, "status": "completed", "conclusion": "success", "event": "pull_request", "path": PATH,
    "repository": {"id": 1}, "head_repository": {"id": 1},
}


def pull(base="main", draft=False):
    return {**PUSH, "pull_request": {"draft": draft, "base": {"ref": base}}}


class Api:
    """Canned answers; a missing one behaves like a refused request."""

    def __init__(self, run=RUN, name=NAME, expired=False, tree=TREE):
        self.calls = []
        self.answers = {
            f"git/commits/{SHA}": {"tree": {"sha": tree}},
            f"actions/artifacts?per_page=5&name={NAME}": {
                "artifacts": [{"name": name, "expired": expired, "workflow_run": {"id": 5}}]},
            "actions/runs/5": run,
        }

    def __call__(self, path):
        self.calls.append(path)
        if path not in self.answers:
            raise OSError("refused")
        return copy.deepcopy(self.answers[path])


class Once(unittest.TestCase):
    def decide(self, api=None, event_name="push", event=PUSH, **env):
        return once.decide(event_name, event, {**ENV, **env}, api or Api())

    def test_same_content_that_passed_is_not_tested_again(self):
        for event_name, event in (("push", PUSH), ("pull_request", pull())):
            result = self.decide(event_name=event_name, event=event)
            self.assertEqual((result["run"], result["record"]), ("false", ""))
            self.assertIn("same_content_passed_in_run_5", result["reason"])

    def test_anything_but_a_clean_pass_of_this_workflow_is_no_proof(self):
        changes = [
            {"status": "in_progress"}, {"conclusion": "failure"}, {"conclusion": "skipped"}, {"conclusion": None},
            {"event": "pull_request_target"}, {"event": "workflow_dispatch"}, {"event": "schedule"},
            {"path": ".github/workflows/other.yml"}, {"head_repository": {"id": 2}}, {"head_repository": None},
            {"repository": {"id": 2}}, {"id": 9},
        ]
        for change in changes:
            with self.subTest(change=change):
                result = self.decide(Api(run={**RUN, **change}))
                self.assertEqual((result["run"], result["record"]), ("true", NAME))
        for key in RUN:
            with self.subTest(missing=key):
                partial = {k: v for k, v in RUN.items() if k != key}
                self.assertEqual(self.decide(Api(run=partial))["run"], "true")

    def test_unusable_artifacts_are_ignored(self):
        self.assertEqual(self.decide(Api(expired=True))["run"], "true")
        self.assertEqual(self.decide(Api(name="something-else"))["run"], "true")

    def test_refused_or_odd_answers_mean_run(self):
        for missing in list(Api().answers):
            for answer in ("refused", None, [], {}, {"artifacts": [None]}, "text"):
                api = Api()
                api.answers.pop(missing)
                if answer != "refused":
                    api.answers[missing] = answer
                with self.subTest(path=missing, answer=answer):
                    self.assertEqual(self.decide(api)["run"], "true")
        self.assertEqual(self.decide(Api(tree="not-a-tree"))["record"], "")

    def test_missing_repository_id_is_no_proof(self):
        run = {**RUN, "repository": {"id": None}, "head_repository": {"id": None}}
        self.assertEqual(self.decide(Api(run=run), event={"repository": {"id": None}})["run"], "true")

    def test_no_token_means_no_request_and_a_full_run(self):
        api = Api()
        self.assertEqual(self.decide(api, CI_RULES_TOKEN="")["run"], "true")
        self.assertEqual(api.calls, [])

    def test_a_requested_rerun_really_runs(self):
        for attempt in ("2", ""):
            self.assertEqual(self.decide(GITHUB_RUN_ATTEMPT=attempt)["run"], "true")

    def test_manual_and_scheduled_runs_always_run_and_leave_nothing(self):
        for name in ("workflow_dispatch", "schedule"):
            api = Api()
            result = self.decide(api, event_name=name)
            self.assertEqual((result["run"], result["record"], api.calls), ("true", "", []))

    def test_a_possibly_partial_run_neither_reuses_nor_records(self):
        api = Api()
        result = self.decide(api, event_name="pull_request", event=pull("next"))
        self.assertEqual((result["run"], result["intent"], result["record"], api.calls), ("true", "select", "", []))

    def test_policy_violations_stay_red(self):
        for name, event in (("pull_request", pull(draft=True)), ("pull_request_target", PUSH)):
            with self.assertRaises(RulesError):
                self.decide(event_name=name, event=event)

    def test_name_depends_on_content_and_workflow(self):
        self.assertNotEqual(NAME, once.record_name("d" * 40, PATH))
        self.assertNotEqual(NAME, once.record_name(TREE, ".github/workflows/other.yml"))

    def test_token_is_only_sent_over_https(self):
        with self.assertRaises(ValueError):
            once.api("x", {**ENV, "GITHUB_API_URL": "http://example.invalid"})
