"""The record of one finished run, and whether it already answers for the same work asked again.

Offline only: no workflow, entry point or other rule reads or writes a record, so every run is
still planned and tested exactly as before. Where records are kept and who may read them is
decided when this is wired in. Whenever anything is missing, unreadable or different, the
answer here is to run everything.

A record holds no file name, command or output: unit ids, statuses, counts and seconds, next to
the fields a plan and its result files already carry. It states what happened once. It cannot
promise the same for tests that depend on the clock, the network or unpinned downloads.

The commit an event names and the commit the tests ran on are kept apart. A pull request event
names the merge of its head into the base; a run that checked out the head instead tested other
content, and that merge changes whenever the base moves while the head stays. So a record vouches
only for the tree that was checked out, and only when that checkout is the commit of its event.
"""
import re

from common import SCHEMA, SHA_RE, RulesError, digest, parse_json

MAX_BYTES = 4 * 1024 * 1024
MAX_UNITS = 2000
HASH_RE = re.compile(r"[0-9a-f]{64}")
# The settings a plan's digest binds, next to the rules themselves.
SETTINGS = ("workflow_path", "python_version", "node_version")
SUBJECT = ("schema", "tree", "inventory", "total", "digest", "rules_tree", "settings", "environment", "base_tree")
# What the event named and what was really checked out: stated separately, compared, never assumed equal.
COMMITS = ("event_sha", "checkout_sha")
KEYS = {*SUBJECT, *COMMITS, "event", "mode", "reason", "units"}
UNIT_KEYS = {"id", "status", "seconds", "tests", "skipped"}


def _text(value, limit=200):
    return isinstance(value, str) and 0 < len(value) <= limit and value.isprintable()


def _matches(regex, value):
    return isinstance(value, str) and regex.fullmatch(value) is not None


def _valid_subject(value):
    """Every field present and well-formed. An unknown base or environment is valid, but never vouches."""
    try:
        settings, environment = value["settings"], value["environment"]
        return (
            type(value["schema"]) is int and value["schema"] == SCHEMA
            and _matches(SHA_RE, value["tree"]) and _matches(SHA_RE, value["rules_tree"])
            and (value["base_tree"] is None or _matches(SHA_RE, value["base_tree"]))
            and _matches(HASH_RE, value["inventory"])
            and type(value["total"]) is int and 1 <= value["total"] <= MAX_UNITS
            and isinstance(settings, dict) and set(settings) == set(SETTINGS)
            and all(isinstance(setting, str) for setting in settings.values())
            and isinstance(environment, dict) and len(environment) <= 50
            and all(_text(name) and _text(fact) for name, fact in environment.items())
            # The same binding a plan computes, so rules and settings cannot be edited apart from it.
            and value["digest"] == digest({**settings, "rules_tree": value["rules_tree"], "schema": SCHEMA})
        )
    except (KeyError, TypeError):
        return False


def _valid_unit(unit):
    return (
        isinstance(unit, dict) and set(unit) == UNIT_KEYS and _text(unit["id"]) and _text(unit["status"], 40)
        and type(unit["seconds"]) in (int, float) and 0 <= unit["seconds"] < 10_000_000
        and all(unit[key] is None or (type(unit[key]) is int and unit[key] >= 0) for key in ("tests", "skipped"))
    )


def _valid(record):
    if not isinstance(record, dict) or set(record) != KEYS or not _valid_subject(record):
        return False
    units = record["units"]
    if not all(_text(record[key], 40) for key in ("event", "mode", "reason")):
        return False
    if not all(record[key] is None or _matches(SHA_RE, record[key]) for key in COMMITS):
        return False
    if not isinstance(units, list) or len(units) > MAX_UNITS or not all(_valid_unit(unit) for unit in units):
        return False
    names = [unit["id"] for unit in units]
    return names == sorted(set(names))  # One row per unit, in one fixed order.


def subject(plan, rules_tree, settings, environment, base_tree):
    """What a run is asked to do. Two runs with equal subjects were asked to do the same work.

    `settings` are the inputs the plan's digest binds. `environment` is whatever the caller can
    state about the machine, such as its image version. `base_tree` is the tree the plan compared
    the content with, or None when there was none.
    """
    try:
        value = {
            "schema": SCHEMA, "tree": plan["tree"], "inventory": plan["inventory"], "total": plan["total"],
            "digest": plan["digest"], "rules_tree": rules_tree, "settings": dict(settings),
            "environment": dict(environment), "base_tree": base_tree,
        }
    except (KeyError, TypeError, ValueError) as error:
        raise RulesError("record: unusable plan, settings or environment") from error
    if not _valid_subject(value):
        raise RulesError("record: plan, rules and settings do not describe one run")
    return value


def build(plan, results, rules_tree, settings, environment, base_tree, event_sha, checkout_sha):
    """Return the record of a finished run from its plan and the result of every group, in order.

    `event_sha` is the commit the event named. `checkout_sha` is the commit the tests ran on, read from
    the working copy itself and never copied from the event. Either is None when it is not known.
    A failed run is recorded as well; only `same_content` decides what a record is worth.
    """
    record = subject(plan, rules_tree, settings, environment, base_tree)
    try:
        units = []
        for index, (names, data) in enumerate(zip(plan["groups"], results, strict=True)):
            if type(data["group"]) is not int or (data["schema"], data["digest"], data["tree"], data["group"]) != (
                SCHEMA, plan["digest"], plan["tree"], index
            ):
                raise ValueError("result belongs to another plan")
            if sorted(unit["id"] for unit in data["units"]) != sorted(names):
                raise ValueError("result does not list every planned unit")
            units += [dict(unit) for unit in data["units"]]
        record.update(
            event=plan["event"], mode=plan["mode"], reason=plan["reason"],
            event_sha=event_sha, checkout_sha=checkout_sha, units=sorted(units, key=lambda unit: unit["id"]),
        )
    except (ValueError, KeyError, TypeError) as error:
        raise RulesError("record: results do not cover the plan") from error
    if not _valid(record):
        raise RulesError("record: results do not cover the plan")
    return record


def load(raw):
    """Return what `raw` holds, or None when it is too large or not strict JSON."""
    if not isinstance(raw, (bytes, str)) or len(raw) > MAX_BYTES:
        return None
    try:
        return parse_json(raw)
    except ValueError:
        return None


def same_content(record, current):
    """Return (True, "same_content") only when `record` proves that exactly this work fully passed.

    `current` is the `subject` of the run being planned. False always means: run everything.
    """
    if record is None:
        return False, "record_missing"
    if not isinstance(record, dict) or set(record) != KEYS:
        return False, "record_malformed"
    if type(record["schema"]) is not int or record["schema"] != SCHEMA:
        return False, "record_schema"
    if not _valid(record):
        return False, "record_malformed"
    if not isinstance(current, dict) or set(current) != set(SUBJECT) or not _valid_subject(current):
        return False, "current_incomplete"

    # What the record itself is worth: a complete run of everything, every unit an explicit pass.
    units = record["units"]
    if record["mode"] != "full":
        return False, "record_not_full"
    if len(units) != record["total"] or digest(sorted(unit["id"] for unit in units)) != record["inventory"]:
        return False, "record_incomplete"
    if any(unit["status"] != "passed" for unit in units):
        return False, "record_not_passed"
    # Its tree is evidence only when it is the tree of the commit the event named.
    if record["event_sha"] is None or record["checkout_sha"] is None:
        return False, "checkout_unknown"
    if record["checkout_sha"] != record["event_sha"]:
        return False, "checkout_not_event"

    # Whether it is about the same work.
    if record["tree"] != current["tree"]:
        return False, "tree_differs"
    if (record["inventory"], record["total"]) != (current["inventory"], current["total"]):
        return False, "tests_differ"
    if record["rules_tree"] != current["rules_tree"]:
        return False, "rules_differ"
    if record["settings"] != current["settings"]:
        return False, "settings_differ"
    if not record["environment"] or not current["environment"]:
        return False, "environment_unknown"
    if record["environment"] != current["environment"]:
        return False, "environment_differs"
    if record["base_tree"] is None or current["base_tree"] is None:
        return False, "base_unknown"
    if record["base_tree"] != current["base_tree"]:
        return False, "base_differs"
    if any(record[key] != current[key] for key in SUBJECT):
        return False, "subject_differs"  # Only reachable once SUBJECT gains a field without a check above.
    return True, "same_content"
