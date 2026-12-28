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
            ("push", {"ref": "refs/heads/main"}, "full"),
            ("push", {"ref": "refs/heads/next"}, "full"),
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


class Schedule(unittest.TestCase):
    def test_groups_hold_exactly_what_was_chosen(self):
        rng = random.Random(1)
        for _ in range(500):
            units = {f"u{i}": {"kind": rng.choice(["small", "long"])} for i in range(rng.randint(1, 12))}
            chosen = {n for n in units if rng.random() < 0.8}
            limit = rng.randint(1, 5)
            groups = policy.schedule(units, chosen, limit)
            placed = [n for g in groups for n in g]
            self.assertEqual(sorted(placed), sorted(chosen))
            self.assertEqual(len(groups), min(limit, len(chosen)))
            self.assertTrue(all(groups))
            shuffled = dict(sorted(units.items(), key=lambda _: rng.random()))
            self.assertEqual(policy.schedule(shuffled, chosen, limit), groups)

    def test_three_units_keep_three_groups(self):
        for kinds in (["small"] * 3, ["long"] * 3, ["small", "long", "small"]):
            units = {name: {"kind": kind} for name, kind in zip("cab", kinds, strict=True)}
            self.assertEqual(sorted(policy.schedule(units, set(units), 3)), [["a"], ["b"], ["c"]])


class Manifest(unittest.TestCase):
    def test_rejects(self):
        bad = [
            b"", b"[]", b"{", b'{"schema":1,"schema":1,"units":[]}', b"\xff", b"[" * 100000,
            manifest_bytes(), manifest_bytes(unit("a"), unit("a")), manifest_bytes(unit("a", "medium")),
            manifest_bytes(unit("a", ["x"])), manifest_bytes(unit("a b")), manifest_bytes(unit("$(x)")),
            manifest_bytes(unit("a\n")), manifest_bytes(unit("a", skip=True)), manifest_bytes(unit("a"), only=["a"]),
            manifest_bytes({"id": "a", "kind": "small"}), manifest_bytes({**unit("a"), "command": "true"}),
            manifest_bytes({**unit("a"), "command": []}), manifest_bytes(unit("a"), inventory=[]), manifest_bytes(unit("a", report="../x")),
            manifest_bytes(unit("a", report="/x")), manifest_bytes(unit("a", report=".git/config")),
            manifest_bytes(unit("a", max_skips=True)),
            manifest_bytes(unit("a", max_skips=-1)), manifest_bytes(unit("a", timeout_minutes=0)),
            json.dumps({"schema": 2, "inventory": ["t"], "units": [unit("a")]}).encode(),
            json.dumps({"schema": 1, "units": [unit("a")]}).encode(),
            manifest_bytes(unit("a", files=["t"])), manifest_bytes(unit("a", command=["x", "{files}"])),
            manifest_bytes(unit("a", files=["t"], command=["x", "{file}", "{files}"])),
            manifest_bytes(unit("a", files=["t"], covers=["t"], command=["x", "{file}"])),
            manifest_bytes(unit("a", files=["t"], command=["x", "{file}"], report="r")),
            manifest_bytes(unit("a", command=["x", "--out={report}"])),
            *(manifest_bytes(unit("a", covers=[p])) for p in (
                "", "/t", "../t", "a//b", "a/./b", "a**", "**/**/t", "[ab]", "{a,b}", "!t", "a\\b", "a\n", 1)),
        ]
        for raw in bad:
            with self.subTest(raw=raw[:80]), self.assertRaises(RulesError):
                manifest.parse(raw)

    def test_reductions(self):
        tracked = ["tests/a", "tests/b", "x/c"]
        base = manifest.parse(manifest_bytes(unit("a", report="r"), unit("b")))
        same = manifest.parse(manifest_bytes(unit("a", report="r2"), unit("b"), unit("c", "long")))
        self.assertEqual(manifest.reductions(base, same, tracked), [])
        for head in (
            manifest_bytes(unit("a", report="r")), manifest_bytes(unit("a", report="r"), unit("b", "long")),
            manifest_bytes(unit("a"), unit("b")), manifest_bytes(unit("a", report="r", max_skips=1), unit("b")),
        ):
            self.assertEqual(len(manifest.reductions(base, manifest.parse(head), tracked)), 1)

    def test_pattern_reductions(self):
        tracked = ["tests/a", "tests/b", "x/c"]

        def declared(inventory, covers, **extra):
            return manifest.parse(manifest_bytes(unit("a", covers=covers, **extra), inventory=inventory))

        base = declared(["tests/*"], ["tests/*"])
        self.assertEqual(manifest.reductions(base, declared(["**/*"], ["tests/a", "tests/b"]), tracked), [])
        self.assertEqual(len(manifest.reductions(base, declared(["tests/a"], ["tests/*"]), tracked)), 1)
        self.assertTrue(manifest.reductions(base, declared(["tests/*"], ["tests/a"]), tracked))
        expanded = manifest.parse(manifest_bytes(unit("a", files=["tests/*"], command=["x", "{file}"])))
        self.assertTrue(manifest.reductions(expanded, base, tracked))

    def test_every_file_lost_by_a_narrower_pattern_is_named(self):
        listed = ["t/a.test.js", "t/b.js", "t/c.js"]

        def declared(*units):
            return manifest.parse(manifest_bytes(*(
                unit(name, kind, **{key: patterns}, command=["x", "{files}"] if key == "files" else ["x"])
                for name, kind, key, patterns in units
            ), inventory=["t/*.test.js"]))

        everything, without_a = ["t/*"], ["t/b.js", "t/c.js"]
        for kind in ("small", "long"):
            for key in ("files", "covers"):
                whole = ("u", kind, key, everything)
                narrow = ("u", kind, key, without_a)
                for base, head in (
                    ([whole], [narrow]),  # nobody lists it any more
                    ([whole, ("v", kind, key, everything)], [narrow, ("v", kind, key, everything)]),  # one of two
                ):
                    with self.subTest(kind=kind, key=key, units=len(base)):
                        found = manifest.reductions(declared(*base), declared(*head), listed)
                        self.assertTrue(found)
                        self.assertTrue(all("t/a.test.js" in line and "t/b.js" not in line for line in found))
                # Splitting a unit keeps every file listed, so it stays possible.
                split = declared(narrow, ("v", kind, key, ["t/a.test.js"]))
                self.assertEqual(manifest.reductions(declared(whole), split, listed), [])
        weaker = declared(("u", "long", "files", without_a), ("v", "long", "covers", ["t/a.test.js"]))
        found = manifest.reductions(declared(("u", "long", "files", everything)), weaker, listed)
        self.assertEqual(found, ["passed to fewer commands: ['t/a.test.js']"])
        selectable = declared(("u", "small", "covers", without_a), ("v", "long", "covers", ["t/a.test.js"]))
        found = manifest.reductions(declared(("u", "small", "covers", everything)), selectable, listed)
        self.assertEqual(found, ["listed by fewer always-run units: ['t/a.test.js']"])


class Expansion(unittest.TestCase):
    TRACKED = sorted(["tests/a.test.js", "tests/deep/er/b.test.js", "tests/helper.js", "src/a.js", "-x.test.js"])

    def expand(self, *units, tracked=None, inventory=("**/*.test.js",)):
        declared = manifest.parse(manifest_bytes(*units, inventory=list(inventory)))
        return manifest.expand(declared, self.TRACKED if tracked is None else tracked)

    def test_patterns(self):
        for pattern, expected in (
            ("tests/*.js", {"tests/a.test.js", "tests/helper.js"}), ("**/b.test.js", {"tests/deep/er/b.test.js"}),
            ("tests/**/*.test.js", {"tests/a.test.js", "tests/deep/er/b.test.js"}),
            ("tests/**", {"tests/a.test.js", "tests/deep/er/b.test.js", "tests/helper.js"}),
            ("src/?.js", {"src/a.js"}), ("src/a?js", {"src/a.js"}), ("a.js", set()), ("src", set()),
            ("*.js", {"-x.test.js"}), ("tests/a.test.j", set()),
        ):
            with self.subTest(pattern=pattern):
                self.assertEqual(manifest.match([pattern], self.TRACKED), expected)

    def test_one_command_for_all_files(self):
        units = self.expand(unit("u", files=["**/*.test.js"], command=["run", "{files}", "-v"]))
        self.assertEqual(
            units["u"]["command"], ["run", "./-x.test.js", "tests/a.test.js", "tests/deep/er/b.test.js", "-v"]
        )

    def test_one_unit_per_file(self):
        spec = unit("u", files=["**/*.test.js"], command=["run", "--out={report}", "{file}"], report="out/r.xml")
        units = self.expand(spec)
        self.assertEqual(len(units), 3)
        self.assertEqual(len({u["report"] for u in units.values()}), 3)
        for name, value in units.items():
            self.assertRegex(name, r"^u#[0-9a-f]{12}$")
            self.assertRegex(value["report"], r"^out/r-[0-9a-f]{12}\.xml$")
            self.assertEqual(value["command"][1], f"--out={value['report']}")
        self.assertEqual(units, self.expand(spec, tracked=self.TRACKED))

    def test_new_test_file_is_picked_up_or_refused(self):
        spec = unit("u", files=["**/*.test.js"], command=["run", "{file}"])
        self.assertEqual(len(self.expand(spec, tracked=[*self.TRACKED, "other/new.test.js"])), 4)
        narrow = unit("u", files=["*.test.js", "tests/**/*.test.js"], command=["run", "{file}"])
        self.assertEqual(len(self.expand(narrow)), 3)
        with self.assertRaisesRegex(RulesError, "other/new.test.js"):
            self.expand(narrow, tracked=[*self.TRACKED, "other/new.test.js"])

    def test_covers_claims_files_for_commands_that_discover_themselves(self):
        self.assertEqual(self.expand(unit("u", covers=["**/*.test.js"]))["u"]["command"], ["true"])
        with self.assertRaises(RulesError):
            self.expand(unit("u"))

    def test_patterns_without_a_match_are_refused(self):
        good = unit("u", covers=["**/*.test.js"])
        for units, inventory in (([good, unit("v", covers=["gone/*"])], ["**/*.test.js"]), ([good], ["gone/*"])):
            with self.assertRaises(RulesError):
                self.expand(*units, inventory=inventory)

    def test_limits_and_shared_reports(self):
        many = [f"t/{i}.test.js" for i in range(manifest.MAX_UNITS + 1)]
        with self.assertRaises(RulesError):
            self.expand(unit("u", files=["t/*"], command=["x", "{file}"]), tracked=many)
        with self.assertRaises(RulesError):
            self.expand(unit("u", covers=["**/*.test.js"], report="r"), unit("v", report="r"))
