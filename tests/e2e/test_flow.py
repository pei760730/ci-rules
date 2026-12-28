"""Plan, run and gate through the real command line, on synthetic repositories."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.support import GIT_ENV, RULES, Repo, manifest_bytes, unit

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


class Flow(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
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
        clean = {k: v for k, v in GIT_ENV.items() if not k.startswith(("GITHUB_", "TEST_RULES_", "GH_"))}
        done = subprocess.run(
            [sys.executable, "-I", str(self.shared.path / "rules/cli.py"), *map(str, args)], cwd=self.root,
            capture_output=True, text=True, env={
                **clean, "GITHUB_OUTPUT": str(outputs), "GITHUB_STEP_SUMMARY": os.devnull, **env,
            },
        )
        values = dict(line.split("=", 1) for line in outputs.read_text().splitlines())
        return done, values

    def on_event(self, command, name, event, **env):
        path = self.root / "event.json"
        path.write_text(json.dumps(event))
        self.last, values = self.cli(command, self.repo.path, self.shared.path, **{
            "GITHUB_EVENT_NAME": name, "GITHUB_EVENT_PATH": str(path), "GITHUB_REPOSITORY": "o/r",
            "GITHUB_SHA": self.repo.git("rev-parse", "HEAD"),
            "GITHUB_WORKFLOW_REF": "o/r/.github/workflows/ci.yml@refs/x", **env,
        })
        return self.last, values

    def plan(self, name, event, **env):
        """The grouped layout. Like the workflow, it hands over neither a token nor an API address."""
        done, values = self.on_event("plan", name, event, **{"TEST_RULES_MAX_GROUPS": "2", **env})
        return json.loads(values["plan"]) if done.returncode == 0 else None

    def single(self, name, event):
        """The single-job layout. Returns (exit code, outputs, first line)."""
        done, values = self.on_event("single", name, event)
        return done.returncode, values, (done.stdout.splitlines() or [""])[0]

    def finish(self, plan, event="pull_request", tests=None):
        """Run every group and the gate like the workflow does; return the gate exit code."""
        results = self.root / "results"
        shutil.rmtree(results, ignore_errors=True)
        codes = [
            self.cli("run", self.repo.path, results, TEST_RULES_PLAN=json.dumps(plan), TEST_RULES_GROUP=str(i))[0]
            for i in range(len(plan["groups"]))
        ]
        outcome = tests or ("skipped" if not codes else "failure" if any(c.returncode for c in codes) else "success")
        done, _ = self.cli(
            "gate", results, TEST_RULES_PLAN=json.dumps(plan), TEST_RULES_PLAN_RESULT="success",
            TEST_RULES_TESTS_RESULT=outcome, GITHUB_EVENT_NAME=event,
        )
        return done.returncode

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
        self.assertEqual(self.finish(plan), 0)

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
        self.assertEqual(self.finish(plan), 0)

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

    def test_narrower_pattern_is_refused_and_names_the_lost_files(self):
        def body(*patterns):
            suite = {"id": "suite", "kind": "long", "files": list(patterns), "command": ["test", "-f", "{file}"]}
            return manifest_bytes(*UNITS, suite)  # the inventory does not know about suite/

        self.repo.git("checkout", "-q", "main")
        before = self.repo.commit({MANIFEST: body("suite/*"), "suite/a": "", "suite/b": ""})
        for files in ({MANIFEST: body("suite/a")}, {MANIFEST: body("suite/a"), "suite/b": None}):
            self.assertIsNone(self.plan("pull_request", self.repo.pull_request(files)))
            self.assertIn("listed by fewer units: ['suite/b']", self.last.stderr)
            self.assertEqual(self.single("pull_request", self.repo.pull_request(files))[0], 1)
        plan = self.plan("pull_request", self.repo.pull_request({MANIFEST: body("suite/a", "suite/b"), "suite/c": ""}))
        self.assertIsNone(plan)
        self.assertIn("['suite/c']", self.last.stderr)
        plan = self.plan("pull_request", self.repo.pull_request({MANIFEST: body("suite/**"), "suite/c": ""}))
        self.assertEqual((plan["mode"], plan["total"], len(self.units(plan))), ("full", 7, 7))
        self.repo.git("checkout", "-q", "main")
        self.repo.commit({MANIFEST: body("suite/a")})
        self.assertIsNone(self.plan("push", {"ref": "refs/heads/main", "before": before}))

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
        self.assertEqual(self.finish(plan), 0)
        self.assertIsNone(self.plan("pull_request", self.repo.pull_request({"elsewhere/new.test": ""})))
        self.assertIn("not run by any unit", self.last.stderr)

    def test_untracked_files_do_not_influence_the_plan(self):
        event = self.repo.pull_request({"src/a.py": "2"})
        before = self.plan("pull_request", event)
        (self.repo.path / "tests/generated").write_text("")
        self.assertEqual(self.plan("pull_request", event), before)

    def test_groups_are_fixed_by_content(self):
        event = self.repo.pull_request({"src/a.py": "2"})
        two, three = (self.plan("pull_request", event, TEST_RULES_MAX_GROUPS=n) for n in "23")
        self.assertEqual(three, self.plan("pull_request", event, TEST_RULES_MAX_GROUPS="3"))
        self.assertEqual((len(two["groups"]), len(three["groups"])), (2, 3))
        self.assertNotEqual(two["key"], three["key"])  # result files of two layouts never mix

    def test_three_units_in_three_groups_need_every_result(self):
        three = [UNITS[0], UNITS[1], UNITS[2]]
        self.repo.git("checkout", "-q", "main")
        self.repo.git("checkout", "-q", "--orphan", "fresh")
        self.repo.commit({MANIFEST: manifest_bytes(*three)})
        self.repo.git("branch", "-f", "main", "fresh")
        for event_name, event in (
            ("pull_request", self.repo.pull_request({"src/a.py": "2"})), ("push", {"ref": "refs/heads/main"}),
        ):
            plan = self.plan(event_name, event, TEST_RULES_MAX_GROUPS="3")
            self.assertEqual(sorted(map(len, plan["groups"])), [1, 1, 1])
            self.assertEqual(self.finish(plan, event_name), 0)
        (self.root / "results/group-2.json").unlink()
        done, _ = self.cli("gate", self.root / "results", TEST_RULES_PLAN=json.dumps(plan),
                           TEST_RULES_PLAN_RESULT="success", TEST_RULES_TESTS_RESULT="success")
        self.assertEqual(done.returncode, 1)

    def test_tests_can_be_added(self):
        event = self.repo.pull_request({MANIFEST: manifest_bytes(*UNITS, unit("new"))}, "next")
        plan = self.plan("pull_request", event)
        self.assertEqual(self.units(plan), ["la", "lb", "new", "s1", "s2"])

    # --- after the merge

    def test_merged_content_is_always_retested_in_full(self):
        self.finish(self.plan("pull_request", self.repo.pull_request({"src/a.py": "2"})))
        tree = self.repo.git("rev-parse", "HEAD^{tree}")
        for branch in ("main", "next"):
            self.repo.git("clean", "-fdq")  # reports written by the previous run
            self.repo.git("checkout", "-q", branch)
            before = self.repo.git("rev-parse", "HEAD")
            self.repo.commit({"src/a.py": "2"}, "squash")
            self.assertEqual(self.repo.git("rev-parse", "HEAD^{tree}"), tree)
            event = {"ref": f"refs/heads/{branch}", "before": before}
            plan = self.plan("push", event)
            self.expect_full(plan, "push")
            self.assertEqual(self.finish(plan, "push"), 0)
            self.assertEqual(self.finish(plan, "push", tests="skipped"), 1)
            code, _, line = self.single("push", event)
            self.assertEqual((code, line), (0, "mode=full reason=single_job units=4/4 groups=1"))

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

    def test_single_job_fails_with_any_failing_or_unclaimed_test(self):
        units = [unit("bad", command=["false"]), *UNITS]
        self.assertEqual(self.single("pull_request", self.repo.pull_request({MANIFEST: manifest_bytes(*units)}))[0], 1)
        self.assertEqual(self.last.stdout.count(": passed"), 4)
        event = self.repo.pull_request({MANIFEST: manifest_bytes(*UNITS, inventory=["tests/*", "src/*"])})
        self.assertEqual(self.single("pull_request", event)[0], 1)
        self.assertIn("not run by any unit", self.last.stderr)

    # --- results

    def test_failure_blocks(self):
        units = [*UNITS, unit("bad", command=["false"])]
        plan = self.plan("pull_request", self.repo.pull_request({MANIFEST: manifest_bytes(*units)}))
        self.assertEqual(self.finish(plan), 1)

    def test_unit_without_report_passes(self):
        plan = self.plan("pull_request", self.repo.pull_request({MANIFEST: manifest_bytes(*UNITS, unit("plain"))}))
        self.assertEqual(self.finish(plan), 0)

    def test_failed_setup_blocks(self):
        event = self.repo.pull_request({MANIFEST: manifest_bytes(*UNITS, setup=[["false"]])})
        self.assertEqual(self.finish(self.plan("pull_request", event)), 1)

    def test_content_change_between_plan_and_run_is_refused(self):
        plan = self.plan("pull_request", self.repo.pull_request({"src/a.py": "2"}))
        self.repo.commit({"src/a.py": "3"})
        self.assertEqual(self.finish(plan), 1)

    def test_invalid_inputs_are_refused(self):
        event = self.repo.pull_request({"src/a.py": "2"})
        for env in ({"TEST_RULES_MAX_GROUPS": "0"}, {"TEST_RULES_MAX_GROUPS": "1"}, {"TEST_RULES_MAX_GROUPS": "21"}, {"TEST_RULES_MAX_GROUPS": "x"},
                    {"TEST_RULES_PYTHON_VERSION": "3.12; id"}, {"TEST_RULES_NODE_VERSION": "lts/*"}):
            self.assertIsNone(self.plan("pull_request", event, **env))
