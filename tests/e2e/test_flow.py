"""Plan, run and gate through the real command line, on synthetic repositories and a local fake API."""
import datetime
import http.server
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path

from tests.support import GIT_ENV, RULES, Repo, manifest_bytes, unit

import github_api

MANIFEST = ".github/test-rules.json"
REPORT = "import sys;open(sys.argv[1],'w').write('<testsuite><testcase name=\"t\"/></testsuite>')"

# A stand-in that only exercises the contract; the real selector is delivered separately.
SELECTOR = """
import hashlib, json, sys
raw = sys.stdin.read()
request = json.loads(raw)
paths = [c["path"] for c in request["changed_files"]]
known = [p for p in paths if p.startswith("src/")]
selected = [u["id"] for u in request["units"] if any(p.startswith(u["hints"].get("path", "-")) for p in paths)]
print(json.dumps({"schema": 1, "request_digest": hashlib.sha256(raw.encode()).hexdigest(), "decision": "select",
                  "selected": selected, "accounted_files": known}))
"""


def reported(name, kind="small", **extra):
    return {"id": name, "kind": kind, "command": [sys.executable, "-c", REPORT, f"{name}.xml"],
            "report": f"{name}.xml", **extra}


UNITS = [reported("s1", covers=["tests/*"]), reported("s2"), reported("la", "long", hints={"path": "src/a"}),
         reported("lb", "long", hints={"path": "src/b"})]


class FakeGitHub:
    """Answers only what a test registers; everything else is a 404."""

    def __init__(self):
        self.answers = {}
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = outer.answers.get(self.path.split("?")[0])
                self.send_response(200 if body is not None else 404)
                self.end_headers()
                self.wfile.write(body or b"{}")

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def answer(self, path, value):
        self.answers["/repos/o/r" + path] = value if isinstance(value, bytes) else json.dumps(value).encode()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class Flow(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.github = FakeGitHub()
        self.addCleanup(self.github.close)
        self.shared = Repo(self.root / "shared")
        shutil.copytree(RULES, self.shared.path / "rules", ignore=shutil.ignore_patterns("__pycache__", "selector.py"))
        self.shared.commit({})
        self.repo = Repo(self.root / "caller")
        self.repo.commit({MANIFEST: manifest_bytes(*UNITS), "src/a.py": "1", "src/b.py": "1", "tests/t": "x"})
        self.repo.git("branch", "next")

    def add_selector(self, source=SELECTOR):
        self.shared.commit({"rules/selector.py": source})

    def cli(self, *args, **env):
        outputs = self.root / "out"
        outputs.write_text("")
        clean = {k: v for k, v in GIT_ENV.items() if not k.startswith(("GITHUB_", "TEST_RULES_", "GH_"))
                 and k.lower() not in {"http_proxy", "https_proxy", "all_proxy"}}
        done = subprocess.run(
            [sys.executable, "-I", str(self.shared.path / "rules/cli.py"), *map(str, args)], cwd=self.root,
            capture_output=True, text=True, env={
                **clean, "GITHUB_OUTPUT": str(outputs), "GITHUB_STEP_SUMMARY": os.devnull, "NO_PROXY": "*", **env,
            },
        )
        values = dict(line.split("=", 1) for line in outputs.read_text().splitlines())
        return done, values

    def on_event(self, command, name, event, **env):
        path = self.root / "event.json"
        path.write_text(json.dumps(event))
        self.last, values = self.cli(command, self.repo.path, self.shared.path, **{
            "GITHUB_EVENT_NAME": name, "GITHUB_EVENT_PATH": str(path), "GITHUB_REPOSITORY": "o/r",
            "GITHUB_REPOSITORY_ID": "1", "GITHUB_SHA": self.repo.git("rev-parse", "HEAD"),
            "GITHUB_WORKFLOW_REF": "o/r/.github/workflows/ci.yml@refs/x", **env,
        })
        return self.last, values

    def plan(self, name, event, **env):
        done, values = self.on_event("plan", name, event, **{
            "GITHUB_API_URL": self.github.url, "TEST_RULES_TOKEN": "synthetic", "TEST_RULES_MAX_GROUPS": "2", **env,
        })
        return json.loads(values["plan"]) if done.returncode == 0 else None

    def single(self, name, event):
        """The single-job layout: no token, no API address. Returns (exit code, outputs, first line)."""
        done, values = self.on_event("single", name, event)
        return done.returncode, values, (done.stdout.splitlines() or [""])[0]

    def finish(self, plan, event="pull_request", tests=None):
        """Run every group and the gate like the workflow does; return (gate exit code, outputs)."""
        results, history = self.root / "results", self.root / "history"
        for folder in (results, history):
            shutil.rmtree(folder, ignore_errors=True)
        codes = [
            self.cli("run", self.repo.path, results, TEST_RULES_PLAN=json.dumps(plan), TEST_RULES_GROUP=str(i))[0]
            for i in range(len(plan["groups"]))
        ]
        outcome = tests or ("skipped" if not codes else "failure" if any(c.returncode for c in codes) else "success")
        done, values = self.cli(
            "gate", results, history, TEST_RULES_PLAN=json.dumps(plan), TEST_RULES_PLAN_RESULT="success",
            TEST_RULES_TESTS_RESULT=outcome, GITHUB_EVENT_NAME=event,
        )
        self.outputs = values
        return done.returncode, values["complete"]

    def units(self, plan):
        return sorted(name for group in plan["groups"] for name in group)

    def expect_full(self, plan, reason):
        self.assertIsNotNone(plan, self.last.stderr)
        self.assertEqual((plan["mode"], plan["reason"]), ("full", reason))
        self.assertEqual(self.units(plan), ["la", "lb", "s1", "s2"])

    # --- main and drafts

    def test_pr_to_main_is_full_even_with_a_selector(self):
        self.add_selector()
        plan = self.plan("pull_request", self.repo.pull_request({"src/a.py": "2"}))
        self.expect_full(plan, "pr_to_main")
        self.assertEqual(self.finish(plan), (0, "true"))

    def test_draft_is_never_planned(self):
        event = self.repo.pull_request({"src/a.py": "2"})
        event["pull_request"]["draft"] = True
        self.assertIsNone(self.plan("pull_request", event))

    def test_wrong_checkout_is_refused(self):
        event = self.repo.pull_request({"src/a.py": "2"})
        event["pull_request"]["head"]["sha"] = "0" * 40
        self.assertIsNone(self.plan("pull_request", event))
        self.assertIsNone(self.plan("pull_request", event, GITHUB_SHA="0" * 40))

    # --- next

    def test_next_without_selector_is_full(self):
        self.expect_full(self.plan("pull_request", self.repo.pull_request({"src/a.py": "2"}, "next")),
                         "selector_unavailable")

    def test_next_runs_all_small_and_selected_long(self):
        self.add_selector()
        plan = self.plan("pull_request", self.repo.pull_request({"src/a.py": "2"}, "next"))
        self.assertEqual((plan["mode"], self.units(plan)), ("selected", ["la", "s1", "s2"]))
        self.assertEqual(self.finish(plan), (0, "false"))

    def test_next_falls_back_to_full(self):
        self.add_selector()
        for files, reason in (
            ({"src/a.py": "2", "unknown.txt": "x"}, "selection_unaccounted_files"),
            ({"src/a.py": None, "src/b.py": "2", "moved": "1"}, "selection_unaccounted_files"),
            ({".github/other.yml": "x"}, "ci_changed"),
            ({MANIFEST: manifest_bytes(*UNITS) + b"\n"}, "manifest_changed"),
            ({}, "changes_unknown"),
            ({"src/a.py": "2", "src/b.py": "2"}, "everything_selected"),
        ):
            with self.subTest(reason=reason):
                self.expect_full(self.plan("pull_request", self.repo.pull_request(files, "next")), reason)

    def test_misbehaving_selectors_fall_back_to_full(self):
        for source, reason in (
            ("raise SystemExit(1)", "selector_failed"), ("print('{')", "selection_malformed"),
            ("print('{}')", "selection_malformed"), ("print('x' * 2000000)", "selector_failed"),
            (SELECTOR.replace("hexdigest()", "hexdigest()[::-1]"), "selection_mismatch"),
        ):
            with self.subTest(source=source[:40]):
                self.add_selector(source)
                self.expect_full(self.plan("pull_request", self.repo.pull_request({"src/a.py": "2"}, "next")), reason)

    def test_selector_sees_no_token(self):
        self.add_selector("import os,sys\nsys.exit(0 if not [k for k in os.environ if 'TOKEN' in k] else 1)")
        self.plan("pull_request", self.repo.pull_request({"src/a.py": "2"}, "next"))
        self.assertIn("selection_malformed", self.last.stdout)

    # --- inventory

    def test_existing_tests_cannot_be_reduced(self):
        for units in (UNITS[:-1], [{**UNITS[0], "kind": "long"}, *UNITS[1:]], [{**UNITS[0], "max_skips": 3}, *UNITS[1:]]):
            for base in ("main", "next"):
                event = self.repo.pull_request({MANIFEST: manifest_bytes(*units)}, base)
                self.assertIsNone(self.plan("pull_request", event))
                self.assertIn("must not be reduced", self.last.stderr)
        self.assertIsNone(self.plan("pull_request", self.repo.pull_request({MANIFEST: None})))

    def test_push_that_reduces_tests_is_refused(self):
        self.repo.git("checkout", "-q", "main")
        before = self.repo.git("rev-parse", "HEAD")
        self.repo.commit({MANIFEST: manifest_bytes(*UNITS[:-1])})
        self.assertIsNone(self.plan("push", {"ref": "refs/heads/main", "before": before}))

    def test_new_test_file_runs_or_blocks(self):
        per_file = {"id": "f", "kind": "small", "files": ["suite/*"], "command": ["test", "-f", "{file}"]}
        body = manifest_bytes(*UNITS, per_file, inventory=["tests/*", "**/*.test"])
        self.repo.git("checkout", "-q", "main")
        self.repo.commit({MANIFEST: body, "suite/one.test": "", "suite/two $(x).test": ""})
        plan = self.plan("pull_request", self.repo.pull_request({"suite/three.test": ""}))
        self.assertEqual((plan["total"], len(self.units(plan))), (7, 7))
        self.assertEqual(self.finish(plan)[0], 0)
        self.assertIsNone(self.plan("pull_request", self.repo.pull_request({"elsewhere/new.test": ""})))
        self.assertIn("not run by any unit", self.last.stderr)

    def test_untracked_files_do_not_influence_the_plan(self):
        event = self.repo.pull_request({"src/a.py": "2"})
        before = self.plan("pull_request", event)
        (self.repo.path / "tests/generated").write_text("")
        self.assertEqual(self.plan("pull_request", event), before)

    def test_evidence_is_shared_between_group_counts_but_history_is_not(self):
        event = self.repo.pull_request({"src/a.py": "2"})
        one, two = (self.plan("pull_request", event, TEST_RULES_MAX_GROUPS=n) for n in "23")
        self.assertEqual(one["digest"], two["digest"])
        self.assertNotEqual(one["key"], two["key"])

    def test_tests_can_be_added(self):
        event = self.repo.pull_request({MANIFEST: manifest_bytes(*UNITS, unit("new"))}, "next")
        plan = self.plan("pull_request", event)
        self.assertEqual(self.units(plan), ["la", "lb", "new", "s1", "s2"])

    # --- after the merge

    def merged(self):
        """Test a PR fully, then squash it onto main: a new commit with the same content."""
        plan = self.plan("pull_request", self.repo.pull_request({"src/a.py": "2"}))
        tree = self.repo.git("rev-parse", "HEAD^{tree}")
        self.repo.git("checkout", "-q", "main")
        self.repo.commit({"src/a.py": "2"}, "squash")
        self.assertEqual(self.repo.git("rev-parse", "HEAD^{tree}"), tree)
        return plan

    def publish_evidence(self, plan, digest=None, repository=1):
        now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.github.answer("/actions/workflows/ci.yml/runs", {"workflow_runs": [{
            "id": 5, "event": "pull_request", "status": "completed", "conclusion": "success", "created_at": now,
            "path": ".github/workflows/ci.yml", "repository": {"id": 1}, "head_repository": {"id": repository},
        }]})
        step = {"name": github_api.evidence_step_name(plan["tree"], digest or plan["digest"]), "conclusion": "success"}
        self.github.answer("/actions/runs/5/jobs", {"total_count": 1, "jobs": [
            {"name": "test-rules / gate-main", "conclusion": "success", "steps": [step]}
        ]})

    def push(self):
        return self.plan("push", {"ref": "refs/heads/main", "before": self.repo.git("rev-parse", "HEAD^")})

    def test_same_content_with_evidence_is_not_retested(self):
        self.publish_evidence(self.merged())
        plan = self.push()
        self.assertEqual((plan["mode"], plan["reuse_run"], plan["groups"]), ("reuse", 5, []))
        self.assertEqual(self.finish(plan, "push"), (0, "false"))
        self.assertEqual(self.finish(plan, "push", tests="cancelled")[0], 1)

    def test_retested_without_trusted_evidence(self):
        plan = self.merged()
        self.expect_full(self.push(), "evidence_unavailable")
        self.publish_evidence(plan, digest="0" * 64)
        self.expect_full(self.push(), "no_evidence")
        self.publish_evidence(plan, repository=2)
        self.expect_full(self.push(), "no_evidence")
        self.publish_evidence(plan)
        self.expect_full(self.plan("push", {"ref": "refs/heads/main"}, TEST_RULES_PYTHON_VERSION="3.12"), "no_evidence")

    def test_retested_when_content_or_rules_differ(self):
        self.publish_evidence(self.merged())
        self.shared.commit({"rules/extra.txt": "new rules version"})
        self.expect_full(self.push(), "no_evidence")
        self.shared.git("reset", "-q", "--hard", "HEAD^")
        self.assertEqual(self.push()["mode"], "reuse")
        self.repo.commit({"src/b.py": "other work landed"})
        self.expect_full(self.push(), "no_evidence")

    # --- history

    def publish_history(self, plan, units):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as handle:
            handle.writestr("history.json", json.dumps({"schema": 1, "units": units}))
        self.github.answer("/actions/artifacts", {"artifacts": [{
            "id": 3, "name": f"test-rules-history-{plan['key']}", "expired": False, "size_in_bytes": 10,
            "created_at": "2030-01-01T00:00:00Z", "workflow_run": {"repository_id": 1, "head_repository_id": 1},
        }]})
        self.github.answer("/actions/artifacts/3/zip", buffer.getvalue())

    def test_history_adds_coverage_and_never_removes_it(self):
        self.add_selector()
        event = self.repo.pull_request({"src/a.py": "2"}, "next")
        plan = self.plan("pull_request", event)
        self.publish_history(plan, {"la": {"seconds": 0, "passed": True}, "s1": {"seconds": 0, "passed": True}})
        self.assertEqual(self.units(self.plan("pull_request", event)), ["la", "s1", "s2"])
        self.publish_history(plan, {"lb": {"seconds": 9, "passed": False}, "$(evil)": {"seconds": 1, "passed": False}})
        self.expect_full(self.plan("pull_request", event), "everything_selected")

    # --- single job

    def test_single_job_runs_everything_for_every_event(self):
        for base in ("main", "next"):
            code, outputs, line = self.single("pull_request", self.repo.pull_request({"src/a.py": "2"}, base))
            self.assertEqual((code, outputs), (0, {}), self.last.stderr)
            self.assertEqual(line, "mode=full reason=single_job units=4/4 groups=1")
            self.assertEqual(self.last.stdout.count(": passed"), 4)
        self.assertFalse((self.root / "results").exists())

    def test_single_job_refuses_drafts(self):
        event = self.repo.pull_request({"src/a.py": "2"})
        event["pull_request"]["draft"] = True
        self.assertEqual(self.single("pull_request", event)[0], 1)

    def test_single_job_always_retests_after_a_merge(self):
        self.publish_evidence(self.merged())
        self.assertEqual(self.push()["mode"], "reuse")
        code, _, line = self.single("push", {"ref": "refs/heads/main"})
        self.assertEqual((code, line), (0, "mode=full reason=single_job units=4/4 groups=1"))

    def test_single_job_fails_with_any_failing_or_unclaimed_test(self):
        units = [unit("bad", command=["false"]), *UNITS]
        self.assertEqual(self.single("pull_request", self.repo.pull_request({MANIFEST: manifest_bytes(*units)}))[0], 1)
        self.assertEqual(self.last.stdout.count(": passed"), 4)
        event = self.repo.pull_request({MANIFEST: manifest_bytes(*UNITS, inventory=["tests/*", "src/*"])})
        self.assertEqual(self.single("pull_request", event)[0], 1)
        self.assertIn("not run by any unit", self.last.stderr)

    # --- results

    def test_failure_blocks_and_is_recorded(self):
        units = [*UNITS, unit("bad", command=["false"])]
        plan = self.plan("pull_request", self.repo.pull_request({MANIFEST: manifest_bytes(*units)}))
        self.assertEqual(self.finish(plan), (1, "false"))
        history = json.loads((self.root / "history/history.json").read_text())
        self.assertFalse(history["units"]["bad"]["passed"])
        self.assertEqual(len(history["units"]), 5)

    def test_unit_without_report_passes_but_gives_no_evidence(self):
        plan = self.plan("pull_request", self.repo.pull_request({MANIFEST: manifest_bytes(*UNITS, unit("plain"))}))
        self.assertEqual(self.finish(plan), (0, "false"))

    def test_failed_setup_blocks(self):
        event = self.repo.pull_request({MANIFEST: manifest_bytes(*UNITS, setup=[["false"]])})
        self.assertEqual(self.finish(self.plan("pull_request", event))[0], 1)

    def test_content_change_between_plan_and_run_is_refused(self):
        plan = self.plan("pull_request", self.repo.pull_request({"src/a.py": "2"}))
        self.repo.commit({"src/a.py": "3"})
        self.assertEqual(self.finish(plan)[0], 1)

    def test_invalid_inputs_are_refused(self):
        event = self.repo.pull_request({"src/a.py": "2"})
        for env in ({"TEST_RULES_MAX_GROUPS": "0"}, {"TEST_RULES_MAX_GROUPS": "1"}, {"TEST_RULES_MAX_GROUPS": "21"}, {"TEST_RULES_MAX_GROUPS": "x"},
                    {"TEST_RULES_PYTHON_VERSION": "3.12; id"}, {"TEST_RULES_NODE_VERSION": "lts/*"}):
            self.assertIsNone(self.plan("pull_request", event, **env))
