import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from tests.support import GIT_ENV, ROOT, Repo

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
    "repository": {"id": 1}, "head_repository": {"id": 1}, "actor": {"login": "someone"},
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
            api = Api()
            result = self.decide(api, event_name=event_name, event=event)
            self.assertEqual(api.calls, list(api.answers))
            self.assertEqual((result["run"], result["record"]), ("false", ""))
            self.assertIn("same_content_passed_in_run_5", result["reason"])

    def test_anything_but_a_clean_pass_of_this_workflow_is_no_proof(self):
        changes = [
            {"status": "in_progress"}, {"conclusion": "failure"}, {"conclusion": "skipped"}, {"conclusion": None},
            {"event": "pull_request_target"}, {"event": "workflow_dispatch"}, {"event": "schedule"},
            {"path": ".github/workflows/other.yml"}, {"head_repository": {"id": 2}}, {"head_repository": None},
            {"repository": {"id": 2}}, {"id": 9}, {"actor": {"login": "dependabot[bot]"}},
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

    def test_a_redirect_is_never_followed(self):
        request = urllib.request.Request("https://example.invalid", headers={"Authorization": "Bearer t"})
        self.assertIsNone(once._NoRedirect().redirect_request(request, None, 302, "", {}, "https://other.invalid"))
        with mock.patch.object(urllib.request, "build_opener", side_effect=urllib.error.URLError("x")) as opener:
            with self.assertRaises(urllib.error.URLError):
                once.api("x", {**ENV, "GITHUB_API_URL": "https://example.invalid"})
        opener.assert_called_once_with(once._NoRedirect)

    def test_the_command_writes_every_output_and_survives_an_unreachable_api(self):
        with tempfile.TemporaryDirectory() as folder:
            files = {key: str(Path(folder) / key) for key in ("GITHUB_EVENT_PATH", "GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY")}
            for event, code, output in (
                (PUSH, 0, "run=true\nintent=full\nrecord=\n"), (pull(draft=True), 1, ""),
            ):
                Path(files["GITHUB_EVENT_PATH"]).write_text(json.dumps(event))
                Path(files["GITHUB_OUTPUT"]).write_text("")
                name = "pull_request" if "pull_request" in event else "push"
                env = {**ENV, **files, "GITHUB_EVENT_NAME": name, "GITHUB_API_URL": "https://127.0.0.1:1"}
                done = subprocess.run(
                    [sys.executable, "-I", str(ROOT / "check/../rules/once.py")], env=env, capture_output=True, check=False)
                self.assertEqual(done.returncode, code)
                self.assertEqual(Path(files["GITHUB_OUTPUT"]).read_text(), output)


class Done(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.repo = Repo(self.root / "work")
        self.repo.commit({"a": "1"})

    def record(self, name, workspace=None):
        output = self.root / "output"
        output.write_text("")
        subprocess.run(["bash", str(ROOT / "done/record.sh")], check=True, capture_output=True, env={
            **GIT_ENV, "PATH": os.environ["PATH"], "CI_RULES_RECORD": name, "GITHUB_OUTPUT": str(output),
            "GITHUB_WORKSPACE": str(workspace or self.repo.path), "RUNNER_TEMP": str(self.root),
        })
        return output.read_text()

    def test_record_only_for_the_content_that_was_checked_out(self):
        name = once.record_name(self.repo.git("rev-parse", "HEAD^{tree}"), PATH)
        self.assertEqual(self.record(name), f"file={self.root}/ci-rules-passed.txt\n")
        self.assertEqual(self.record(""), "")
        self.assertEqual(self.record(NAME), "")
        self.assertEqual(self.record(name, self.root / "missing"), "")
        (self.repo.path / "a").write_text("changed but not committed")
        self.assertEqual(self.record(name), "")
        self.repo.commit({"a": "2"})
        self.assertEqual(self.record(name), "")
