"""Static guarantees about the published workflow. Text checks keep this dependency-free."""
import re
import unittest

from tests.support import ROOT

import github_api
import manifest

WORKFLOWS = sorted((ROOT / ".github/workflows").glob("*.yml")) + [ROOT / "examples/ci.yml"]
SHARED = (ROOT / ".github/workflows/test-rules.yml").read_text()


def split_jobs():
    parts = re.split(r"(?m)^  ([a-z]+):\n", SHARED.split("\njobs:\n")[1])
    return dict(zip(parts[1::2], parts[2::2]))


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

    def test_token_only_reaches_plan_steps(self):
        jobs = split_jobs()
        for name, count in (("plan", 1), ("tests", 0), ("gate", 0)):
            self.assertEqual(jobs[name].count("github.token"), count)
        # Jobs that can run test code may read the contents and nothing else.
        for name in ("tests", "gate"):
            self.assertIn("    permissions:\n      contents: read\n    s", jobs[name])
            self.assertNotIn("actions: read", jobs[name])
        for step in re.split(r"(?m)^      - ", SHARED):
            if "github.token" in step:
                self.assertEqual(re.findall(r"run: (.*)", step), [
                    "/usr/bin/python3 -I shared/rules/cli.py plan caller shared"
                ])

    def test_drafts_are_skipped_and_gate_always_reports(self):
        self.assertEqual(SHARED.count("github.event.pull_request.draft != true"), 2)
        self.assertIn("if: always() && github.event.pull_request.draft != true", split_jobs()["gate"])
        self.assertIn("name: gate-${{ github.base_ref || github.ref_name }}", SHARED)

    def test_only_pull_requests_cancel(self):
        self.assertIn("cancel-in-progress: ${{ github.event_name == 'pull_request' }}", SHARED)
        self.assertIn("github.event.pull_request.number || github.run_id", SHARED)

    def test_single_job_layout_has_no_other_job(self):
        jobs = split_jobs()
        self.assertEqual(list(jobs), ["plan", "tests", "gate"])
        self.assertIn("if: inputs.max-groups != 1 && ", jobs["plan"])
        # A skipped plan skips tests: `if` without a status function implies success().
        self.assertRegex(jobs["tests"], r"needs: plan\n    if: needs\.plan\.outputs\.mode != 'reuse'\n")
        self.assertIn("default: 1\n", SHARED)
        # The verdict job may only disappear after a finished plan proved identical content.
        self.assertRegex(jobs["gate"], r"if: always\(\) && [^\n|]* && needs\.plan\.outputs\.mode != 'reuse'\n")

    def test_single_job_neither_judges_files_nor_records_evidence(self):
        steps = re.split(r"(?m)^      - ", split_jobs()["gate"])[1:]
        single = [step for step in steps if "max-groups == 1" in step]
        grouped = [step for step in steps if "max-groups != 1" in step]
        self.assertEqual(len(single), 4)
        self.assertIn("run: /usr/bin/python3 -I shared/rules/cli.py single caller shared", single[-1])
        self.assertFalse([step for step in single if "artifact" in step or "cli.py gate" in step])
        self.assertTrue([step for step in grouped if "cli.py gate results history" in step])
        # History and evidence hang on outputs that only the grouped gate step can set.
        for step in steps:
            if "upload-artifact" in step or "full-evidence" in step:
                self.assertRegex(step, r"if: .*steps\.gate\.outputs\.")

    def test_only_standard_runners(self):
        for path in WORKFLOWS:
            for runner in re.findall(r"runs-on: (.*)", path.read_text()):
                self.assertIn(runner, {
                    "ubuntu-24.04", "ubuntu-slim", "${{ inputs.max-groups == 1 && 'ubuntu-24.04' || 'ubuntu-slim' }}",
                })

    def test_no_input_can_filter_tests(self):
        inputs = SHARED.split("    inputs:\n")[1].split("\npermissions:")[0]
        self.assertEqual(
            re.findall(r"(?m)^      ([a-z-]+):$", inputs),
            ["max-groups", "timeout-minutes", "python-version", "node-version"],
        )

    def test_evidence_name_matches_the_reader(self):
        expected = github_api.evidence_step_name(
            "${{ steps.gate.outputs.tree }}", "${{ steps.gate.outputs.digest }}"
        )
        self.assertIn(f"- name: {expected}\n        if: steps.gate.outputs.complete == 'true'", SHARED)

    def test_callers_listen_for_ready_for_review(self):
        for path in WORKFLOWS:
            if path.name == "ci.yml":
                self.assertIn("ready_for_review", path.read_text())

    def test_example_and_own_manifest_are_valid(self):
        manifest.parse((ROOT / "examples/test-rules.json").read_bytes())
        own = manifest.parse((ROOT / manifest.PATH).read_bytes())
        files = sorted(str(p.relative_to(ROOT)) for p in (ROOT / "tests").rglob("*.py"))
        manifest.expand(own, files)
