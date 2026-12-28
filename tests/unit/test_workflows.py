"""Static guarantees about the published workflow. Text checks keep this dependency-free."""
import re
import unittest

from tests.support import ROOT

import github_api
import manifest

WORKFLOWS = sorted((ROOT / ".github/workflows").glob("*.yml")) + [ROOT / "examples/ci.yml"]
SHARED = (ROOT / ".github/workflows/test-rules.yml").read_text()


class Workflows(unittest.TestCase):
    def test_read_only_and_no_secrets_or_privileged_triggers(self):
        for path in WORKFLOWS:
            text = path.read_text()
            with self.subTest(path=path.name):
                self.assertRegex(text, r"(?m)^permissions: \{\}$")
                for value in re.findall(r"(?m)^ +(?:actions|contents|[a-z-]+): (read|write|write-all|read-all)\b", text):
                    self.assertEqual(value, "read")
                self.assertNotRegex(text, r"secrets\b|pull_request_target|workflow_run:|issue_comment|id-token")
                self.assertNotRegex(text, r"permissions: (?:read|write)-all")

    def test_actions_are_pinned_and_do_not_keep_credentials(self):
        for path in WORKFLOWS:
            text = path.read_text()
            for target in re.findall(r"uses: (\S+)", text):
                if not target.startswith("./") and path.parent.name != "examples":
                    self.assertRegex(target, r"^actions/[a-z-]+@[0-9a-f]{40}$")
            self.assertEqual(text.count("actions/checkout@"), text.count("persist-credentials: false"))

    def test_no_expression_reaches_a_shell(self):
        for path in WORKFLOWS:
            for line in re.findall(r"(?m)^\s*(?:- )?run: (.*)$", path.read_text()):
                self.assertNotIn("${{", line)
                self.assertNotIn(line, ("|", ">", "|-", ">-"))

    def test_token_only_reaches_the_plan_job(self):
        plan, rest = SHARED.split("\n  tests:\n")
        self.assertEqual(plan.count("github.token"), 1)
        self.assertNotIn("github.token", rest)
        self.assertNotIn("actions: read", rest)

    def test_drafts_are_skipped_and_gate_always_reports(self):
        self.assertIn("if: github.event.pull_request.draft != true", SHARED)
        self.assertIn("if: always() && github.event.pull_request.draft != true", SHARED)
        self.assertIn("name: gate-${{ github.base_ref || github.ref_name }}", SHARED)

    def test_only_pull_requests_cancel(self):
        self.assertIn("cancel-in-progress: ${{ github.event_name == 'pull_request' }}", SHARED)
        self.assertIn("github.event.pull_request.number || github.run_id", SHARED)

    def test_no_input_can_filter_tests(self):
        inputs = SHARED.split("    inputs:\n")[1].split("\npermissions:")[0]
        self.assertEqual(
            re.findall(r"(?m)^      ([a-z-]+):$", inputs),
            ["max-groups", "timeout-minutes", "python-version", "node-version"],
        )

    def test_evidence_name_matches_the_reader(self):
        expected = github_api.evidence_step_name(
            "${{ needs.plan.outputs.tree }}", "${{ needs.plan.outputs.digest }}"
        )
        self.assertIn(f"- name: {expected}\n        if: steps.gate.outputs.complete == 'true'", SHARED)

    def test_callers_listen_for_ready_for_review(self):
        for path in WORKFLOWS:
            if path.name == "ci.yml":
                self.assertIn("ready_for_review", path.read_text())

    def test_example_and_own_manifest_are_valid(self):
        manifest.parse((ROOT / "examples/test-rules.json").read_bytes())
        manifest.parse((ROOT / manifest.PATH).read_bytes())
