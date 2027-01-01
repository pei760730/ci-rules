"""The local preview, on synthetic repositories only."""
import ast
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.support import GIT_ENV, ROOT, RULES, Repo, manifest_bytes, unit

import plan as planning
import preview
from common import RulesError

MANIFEST = ".github/test-rules.json"
# A stand-in that only exercises the contract, as in the end-to-end tests.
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
UNITS = [unit("s", covers=["tests/*"]), unit("la", "long", hints={"path": "src/a"}),
         unit("lb", "long", hints={"path": "src/b"})]


def planner_reasons():
    """Every reason policy.py and plan.py can put into a plan, read from their source."""
    found = set()
    for name in ("policy.py", "plan.py"):
        for node in ast.walk(ast.parse((RULES / name).read_text(encoding="utf-8"))):
            value = None
            if isinstance(node, ast.Return):
                value = node.value
            elif isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Tuple) and any(getattr(part, "id", "") == "reason" for part in target.elts)
                for target in node.targets
            ):
                value = node.value
            if isinstance(value, ast.Tuple) and len(value.elts) == 2:
                found |= {
                    c.value for c in ast.walk(value.elts[1]) if isinstance(c, ast.Constant) and type(c.value) is str
                }
    return found - {"ok"}  # "ok" only says the selector answered; its answer is then judged and renamed.


def snapshot(folder):
    """Every file below `folder` with its content, and its modification time unless it is a stored git object.

    Git may refresh the timestamp of an object it finds already stored; that changes nothing a person can see.
    """
    return sorted(
        (str(path.relative_to(folder)), path.read_bytes(), "objects" in path.parts or path.lstat().st_mtime_ns)
        for path in Path(folder).rglob("*") if not path.is_dir()
    )


class Case(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.repo = Repo(self.root / "caller")
        self.repo.commit({MANIFEST: manifest_bytes(*UNITS), "src/a.py": "1", "src/b.py": "1", "tests/t": "x"})
        self.repo.git("branch", "next")
        self.selector = self.root / "selector.py"
        self.selector.write_text(SELECTOR, encoding="utf-8")

    def work(self, files, base="main"):
        """Commit on a work branch and stay there, like someone about to open a pull request."""
        self.repo.git("checkout", "-q", "-B", "work", base)
        return self.repo.commit(files)

    def planner(self, branch, groups, selector=planning.SELECTOR):
        """What the real planner says about the merge commit of the work branch into `branch`."""
        head = self.repo.git("rev-parse", "work")
        self.repo.git("checkout", "-q", "--detach", branch)
        self.repo.git("merge", "-q", "--no-ff", "-m", "merge", head)
        event = {"repository": {"default_branch": "main"},
                 "pull_request": {"draft": False, "base": {"ref": branch}, "head": {"sha": head}}}
        env = {"sha": self.repo.git("rev-parse", "HEAD"), "workflow_path": ".github/workflows/ci.yml",
               "python_version": "3.12", "node_version": "", "max_groups": groups}
        return planning.build(self.repo.path, ROOT, "pull_request", event, env, selector)


class SameAnswerAsThePlanner(Case):
    def agree(self, branch, files, groups, reason, mode="full", selector=planning.SELECTOR):
        self.work(files, branch)
        seen = preview.preview(self.repo.path, branch, groups=groups, selector=selector)
        real = self.planner(branch, groups, selector)
        self.assertTrue(seen["ok"])
        self.assertEqual((real["reason"], real["mode"]), (reason, mode))
        for key in ("tree", "mode", "reason", "groups"):
            self.assertEqual(seen[key], real[key], key)
        self.assertEqual(len(seen["units"]), real["total"])
        planned = {name for group in real["groups"] for name in group}
        self.assertEqual({u["id"] for u in seen["units"] if u["runs"]}, planned)
        return seen

    def test_into_main_is_full(self):
        seen = self.agree("main", {"src/a.py": "2"}, 3, "pr_to_main")
        self.assertEqual((seen["jobs"], seen["changed_files"]), (5, 1))

    def test_one_group_is_a_single_job(self):
        self.assertEqual(self.agree("main", {"src/a.py": "2"}, 1, "single_job")["jobs"], 1)

    def test_other_branch_is_full(self):
        self.repo.git("branch", "release")
        self.agree("release", {"src/a.py": "2"}, 2, "unknown_base")

    def test_into_next_without_a_selector_is_full(self):
        self.agree("next", {"src/a.py": "2"}, 3, "selector_unavailable")

    def test_into_next_with_a_selector_runs_the_affected_units(self):
        seen = self.agree("next", {"src/a.py": "2"}, 3, "selected", "selected", self.selector)
        self.assertEqual({u["id"]: u["runs"] for u in seen["units"]}, {"s": True, "la": True, "lb": False})
        self.assertEqual(seen["jobs"], 4)

    def test_a_file_nobody_vouches_for_is_full(self):
        self.agree("next", {"docs/x": "2"}, 3, "selection_unaccounted_files", selector=self.selector)

    def test_a_change_under_dot_github_is_full(self):
        self.agree("next", {".github/x": "2"}, 3, "ci_changed", selector=self.selector)

    def test_a_changed_manifest_is_full(self):
        added = manifest_bytes(*UNITS, unit("lc", "long"))
        self.agree("next", {MANIFEST: added}, 3, "manifest_changed", selector=self.selector)

    def test_everything_affected_is_full(self):
        self.agree("next", {"src/a.py": "2", "src/b.py": "2"}, 3, "everything_selected", selector=self.selector)

    def test_the_tested_content_is_the_merge_not_the_branch(self):
        self.work({"src/a.py": "2"})
        self.repo.git("checkout", "-q", "main")
        self.repo.commit({"src/b.py": "moved on"})
        self.repo.git("checkout", "-q", "work")
        seen = preview.preview(self.repo.path, "main", groups=2)
        self.assertNotEqual(seen["tree"], self.repo.git("rev-parse", "work^{tree}"))
        self.assertEqual(seen["tree"], self.planner("main", 2)["tree"])


class BeforeAnyTestStarts(Case):
    def refused(self, files, expected, branch="main"):
        """The preview stops with the planner's own message."""
        self.work(files, branch)
        seen = preview.preview(self.repo.path, branch, groups=2)
        self.assertFalse(seen["ok"])
        self.assertIn(expected, seen["error"])
        with self.assertRaises(RulesError) as real:
            self.planner(branch, 2)
        self.assertEqual(seen["error"], str(real.exception))
        self.assertIn("Fails before any test starts: " + seen["error"], preview.render(seen))

    def test_missing_manifest(self):
        self.refused({MANIFEST: None}, "is missing")

    def test_malformed_manifest(self):
        self.refused({MANIFEST: "{"}, "invalid JSON")

    def test_a_test_file_no_unit_runs(self):
        narrow = manifest_bytes(unit("s", covers=["tests/t"]), *UNITS[1:])
        self.refused({MANIFEST: narrow, "tests/new": "x"}, "not run by any unit")

    def test_reduced_tests(self):
        self.refused({MANIFEST: manifest_bytes(*UNITS[:2])}, "must not be reduced")

    def test_conflict(self):
        self.work({"src/a.py": "mine"})
        self.repo.git("checkout", "-q", "main")
        self.repo.commit({"src/a.py": "theirs"})
        self.repo.git("checkout", "-q", "work")
        seen = preview.preview(self.repo.path, "main", groups=2)
        self.assertEqual((seen["ok"], "tree" in seen), (False, False))
        self.assertIn("conflict", seen["error"])


class LeavesTheRepositoryAlone(Case):
    def test_nothing_is_written_or_run(self):
        ran = self.root / "ran"
        mark = [sys.executable, "-c", f"open({str(ran)!r}, 'w')"]
        risky = manifest_bytes(*({**u, "command": mark} for u in UNITS), setup=[mark])
        self.work({MANIFEST: risky, "src/a.py": "2"})
        (self.repo.path / "src/a.py").write_text("edited, not committed")
        (self.repo.path / "untracked").write_text("x")
        before = snapshot(self.root)
        for branch, groups in (("main", 1), ("main", 3), ("next", 3)):
            seen = preview.preview(self.repo.path, branch, groups=groups, selector=self.selector)
            self.assertTrue(seen["ok"])
            self.assertIn(mark, [u["command"] for u in seen["units"]])
            self.assertEqual(seen["setup"], [mark])
        self.assertEqual(snapshot(self.root), before)
        self.assertFalse(ran.exists())

    def test_only_commits_count(self):
        self.work({"src/a.py": "2"})
        clean = preview.preview(self.repo.path, "main")
        self.assertFalse(clean["uncommitted"])
        self.assertNotIn("NOT included", preview.render(clean))
        for name in ("src/a.py", "tests/untracked"):
            (self.repo.path / name).write_text("not committed")
            dirty = preview.preview(self.repo.path, "main")
            self.assertTrue(dirty["uncommitted"])
            self.assertEqual(dirty["tree"], clean["tree"])
            self.assertIn("NOT included", preview.render(dirty))
            self.repo.git("checkout", "-q", "--", "src/a.py")
            (self.repo.path / "tests/untracked").unlink(missing_ok=True)


class WhichBase(Case):
    def test_the_remote_copy_wins_over_a_stale_local_branch(self):
        clone = Repo(self.root / "clone")
        clone.git("remote", "add", "origin", str(self.repo.path))
        clone.git("fetch", "-q", "origin")
        clone.git("reset", "-q", "--hard", "origin/main")
        newer = self.repo.commit({"src/b.py": "2"})
        older = clone.git("rev-parse", "main")
        self.assertEqual(preview.preview(clone.path, "main")["base"], older)
        clone.git("fetch", "-q", "origin")
        self.assertEqual(clone.git("rev-parse", "main"), older)
        self.assertEqual(preview.preview(clone.path, "main")["base"], newer)
        self.assertEqual(preview.preview(clone.path, "main", revision=older)["base"], older)

    def test_unknown_base_or_groups_is_an_error_not_a_guess(self):
        for arguments in (("absent",), ("main", "absent"), ("main", None, 0), ("main", None, 21), ("main", None, True)):
            with self.subTest(arguments), self.assertRaises(RulesError):
                preview.preview(self.repo.path, *arguments)


class Reasons(unittest.TestCase):
    def test_every_reason_of_the_planner_is_explained_and_nothing_else(self):
        found = planner_reasons()
        self.assertGreater(len(found), 15)
        self.assertEqual(set(preview.REASONS), found)

    def test_explanations_are_one_plain_sentence_each(self):
        for reason, text in preview.REASONS.items():
            with self.subTest(reason):
                self.assertTrue(text.endswith(".") and "\n" not in text and 20 < len(text) <= 110)


class Text(Case):
    def test_says_what_runs_why_and_how_to_repeat_it(self):
        self.work({"src/a.py": "2"}, "next")
        text = preview.render(preview.preview(self.repo.path, "next", groups=3, selector=self.selector))
        self.assertIn("Runs a selection: 2 of 3 units in 4 job(s), with max-groups 3. A draft runs nothing.", text)
        self.assertIn("Why: selected. " + preview.REASONS["selected"], text)
        runs, skipped = text.split("Not run this time:")
        self.assertIn("  la  [long, finds its own files]\n      true", runs)
        self.assertNotIn("lb", runs)
        self.assertIn("  lb  [long", skipped)

    def test_full_run_lists_nothing_as_left_out(self):
        self.work({"src/a.py": "2"})
        text = preview.render(preview.preview(self.repo.path, "main", groups=2))
        self.assertIn("Runs everything: 3 of 3 units", text)
        self.assertIn("Why: pr_to_main. " + preview.REASONS["pr_to_main"], text)
        self.assertNotIn("Not run this time", text)

    def test_setup_and_one_unit_in_full(self):
        long = ["tool", *(f"argument-{n:03}" for n in range(40))]
        with_setup = manifest_bytes(UNITS[0], {**UNITS[1], "command": long}, UNITS[2], setup=[["install", "it now"]])
        self.work({MANIFEST: with_setup})
        data = preview.preview(self.repo.path, "main", groups=2)
        text = preview.render(data)
        self.assertIn("Setup, from the repository root:\n  install 'it now'", text)
        self.assertIn("(--unit la shows all of it)", text)
        self.assertNotIn("argument-039", text)
        one = preview.render(data, ["la", "absent"])
        self.assertIn("argument-039", one)
        self.assertIn("No such unit: absent", one)
        self.assertNotIn("  lb  ", one)


class CommandLine(Case):
    def run_preview(self, *arguments):
        return subprocess.run(
            [sys.executable, "-I", str(RULES / "preview.py"), str(self.repo.path), *arguments], cwd=self.root,
            env={**GIT_ENV, "PATH": os.environ.get("PATH", "")}, capture_output=True, text=True, check=False,
        )

    def test_data_and_text(self):
        self.work({"src/a.py": "2"})
        done = self.run_preview("main", "--groups", "2", "--json")
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        data = json.loads(done.stdout)
        self.assertEqual((data["reason"], data["mode"], data["max_groups"]), ("pr_to_main", "full", 2))
        done = self.run_preview("main", "--unit", "la")
        self.assertEqual(done.returncode, 0)
        self.assertIn("Why: single_job.", done.stdout)
        self.assertNotIn("  s  ", done.stdout)

    def test_exit_codes_tell_refusal_from_no_answer(self):
        self.work({MANIFEST: None})
        done = self.run_preview("main")
        self.assertEqual(done.returncode, 1)
        self.assertIn("Fails before any test starts", done.stdout)
        done = self.run_preview("absent")
        self.assertEqual((done.returncode, done.stdout), (2, ""))
        self.assertIn("preview: no commit found for absent", done.stderr)


class Offline(unittest.TestCase):
    def test_no_workflow_example_or_other_rule_uses_it(self):
        others = [p for p in RULES.glob("*.py") if p.name != "preview.py"]
        others += [p for folder in (".github", "examples") for p in (ROOT / folder).rglob("*") if p.is_file()]
        self.assertGreater(len(others), 8)
        for path in others:
            self.assertNotIn("preview", path.read_text(encoding="utf-8").lower(), path)

    def test_it_runs_nothing_but_git_and_reads_no_settings(self):
        tree = ast.parse((RULES / "preview.py").read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported |= {alias.name for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                imported.add(node.module)
        self.assertEqual(
            imported, {"argparse", "shlex", "subprocess", "sys", "tempfile", "pathlib", "manifest", "plan", "common"}
        )
        calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and ast.unparse(n.func).startswith("subprocess")]
        self.assertEqual(len(calls), 1)
        self.assertEqual(ast.unparse(calls[0].args[0]), "['git', '-C', str(repo), *args]")
        self.assertNotIn("environ", ast.unparse(tree))


if __name__ == "__main__":
    unittest.main()
