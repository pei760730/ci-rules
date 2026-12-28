import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

from tests.support import manifest_bytes, unit

import gate
import manifest
import runner
from common import digest

PASS = '<testsuite><testcase name="a"/></testsuite>'


class Runner(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def run_unit(self, code, report=None, **extra):
        spec = unit("u", **extra)
        spec["command"] = [sys.executable, "-c", code]
        if report is not None:
            spec["report"] = "r.xml"
            spec["command"][-1] += f"\nopen('r.xml','w').write({report!r})"
        parsed = manifest.parse(manifest_bytes(spec))["units"]["u"]
        return runner.run_unit(parsed, self.root, runner.child_env(os.environ))

    def test_exit_codes(self):
        self.assertEqual(self.run_unit("pass")["status"], "passed")
        self.assertEqual(self.run_unit("raise SystemExit(3)")["status"], "failed")

    def test_reports(self):
        cases = [
            (PASS, {}, "passed"),
            ("<testsuite/>", {}, "no_tests"),
            ("<testsuite><testcase><skipped/></testcase></testsuite>", {"max_skips": 5}, "no_tests"),
            ("<testsuite><testcase/><testcase><skipped/></testcase></testsuite>", {}, "too_many_skips"),
            ("<testsuite><testcase/><testcase><skipped/></testcase></testsuite>", {"max_skips": 1}, "passed"),
            ("<testsuite><testcase/><testcase><failure/></testcase></testsuite>", {}, "failed"),
            ("<testsuites><testsuite><error/><testcase/></testsuite></testsuites>", {}, "failed"),
            ("<testsuite>", {}, "bad_report"),
            ("<!DOCTYPE x><testsuite><testcase/></testsuite>", {}, "bad_report"),
        ]
        for report, extra, expected in cases:
            with self.subTest(report=report):
                self.assertEqual(self.run_unit("pass", report, **extra)["status"], expected)

    def test_stale_report_does_not_count(self):
        (self.root / "r.xml").write_text(PASS)
        spec = manifest.parse(manifest_bytes(unit("u", report="r.xml")))["units"]["u"]
        self.assertEqual(runner.run_unit(spec, self.root, dict(os.environ))["status"], "bad_report")

    def test_timeout_kills_the_whole_group(self):
        marker = self.root / "late"
        code = (
            "import subprocess,sys,time\n"
            f"subprocess.Popen([sys.executable,'-c',\"import time;time.sleep(2);open({str(marker)!r},'w')\"])\n"
            "time.sleep(60)"
        )
        self.assertEqual(
            runner.execute([sys.executable, "-c", code], self.root, 1, dict(os.environ)), "timeout"
        )
        time.sleep(2.5)
        self.assertFalse(marker.exists())

    def test_missing_program(self):
        self.assertEqual(runner.execute(["/nonexistent"], self.root, 5, {}), "not_started")

    def test_filters_and_credentials_are_withheld(self):
        env = {"PATH": "x", "PYTEST_ADDOPTS": "-k one", "GITHUB_ENV": "f", "GH_TOKEN": "t", "ACTIONS_X": "y",
               "TEST_RULES_PLAN": "p"}
        self.assertEqual(runner.child_env(env), {"PATH": "x"})


class Gate(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.plan = {
            "schema": 1, "mode": "full", "event": "pull_request", "tree": "t", "digest": "d", "reuse_run": None,
            "total": 2, "inventory": digest(["a", "b"]), "key": "k", "groups": [["a"], ["b"]],
        }

    def write(self, index, name, status="passed", tests=1, skipped=0, **changes):
        row = {"id": name, "status": status, "seconds": 1.0, "tests": tests, "skipped": skipped}
        data = {"schema": 1, "digest": "d", "tree": "t", "group": index, "units": [row], **changes}
        (self.root / f"group-{index}.json").write_text(json.dumps(data))

    def verdict(self, plan=None, plan_result="success", tests="success"):
        value = gate.evaluate(json.dumps(plan or self.plan), plan_result, tests, self.root)
        return value["ok"], value["complete"]

    def test_full_pass(self):
        self.write(0, "a")
        self.write(1, "b")
        self.assertEqual(self.verdict(), (True, True))

    def test_skip_is_never_a_pass(self):
        self.write(0, "a")
        self.write(1, "b")
        for tests in ("skipped", "cancelled", "failure", ""):
            self.assertEqual(self.verdict(tests=tests), (False, False))
        for plan_result in ("skipped", "cancelled", "failure", ""):
            self.assertEqual(self.verdict(plan_result=plan_result), (False, False))

    def test_missing_wrong_or_failed_results(self):
        self.write(0, "a")
        self.assertEqual(self.verdict(), (False, False))
        for args in ({"name": "a"}, {"name": "b", "status": "failed"}, {"name": "b", "status": "skipped"},
                     {"name": "b", "digest": "old"}, {"name": "b", "tree": "old"}, {"name": "b", "group": 0},
                     {"name": "b", "units": []}):
            with self.subTest(args=args):
                self.write(1, **args)
                self.assertEqual(self.verdict(), (False, False))

    def test_allowed_skips_or_no_report_pass_without_evidence(self):
        self.write(0, "a")
        self.write(1, "b", skipped=1)
        self.assertEqual(self.verdict(), (True, False))
        self.write(1, "b", tests=None, skipped=None)
        self.assertEqual(self.verdict(), (True, False))

    def test_full_mode_cannot_be_filtered(self):
        self.write(0, "a")
        self.assertEqual(self.verdict({**self.plan, "groups": [["a"]]}), (False, False))
        self.assertEqual(self.verdict({**self.plan, "mode": "selected", "groups": [["a"]]}), (True, False))
        self.assertEqual(self.verdict({**self.plan, "mode": "selected", "groups": []}), (False, False))

    def test_full_mode_cannot_swap_a_unit(self):
        self.write(0, "a")
        self.write(1, "z")
        self.assertEqual(self.verdict({**self.plan, "groups": [["a"], ["z"]]}), (False, False))

    def test_reuse(self):
        plan = {**self.plan, "mode": "reuse", "groups": [], "reuse_run": 5, "event": "push"}
        self.assertEqual(self.verdict(plan, tests="skipped"), (True, False))
        self.assertEqual(self.verdict(plan, tests="failure"), (False, False))
        for change in ({"reuse_run": None}, {"event": "pull_request"}, {"groups": [["a"]]}):
            self.assertEqual(self.verdict({**plan, **change}, tests="skipped"), (False, False))

    def test_unusable_plans(self):
        for text in ("", "{}", "[]", "null", json.dumps({**self.plan, "mode": "none"}),
                     json.dumps({**self.plan, "total": 0, "groups": []}), json.dumps({**self.plan, "total": 1}),
                     json.dumps({**self.plan, "groups": [["a", "a"], ["b"]]})):
            self.assertFalse(gate.evaluate(text, "success", "success", self.root)["ok"])
