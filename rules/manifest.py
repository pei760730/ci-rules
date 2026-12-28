"""The caller's declaration of its complete test inventory."""
import re
from pathlib import PurePosixPath

from common import SCHEMA, RulesError, git, parse_json

# Fixed on purpose: a configurable path would let a pull request move the file and escape `reductions`.
PATH = ".github/test-rules.json"
ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,99}")
PATH_RE = re.compile(r"[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*")
MAX_UNITS = 500
UNIT_KEYS = {"id", "kind", "command", "report", "max_skips", "timeout_minutes", "hints"}
DEFAULT_TIMEOUT = {"small": 10, "long": 30}


def _require(condition, message):
    if not condition:
        raise RulesError(f"manifest: {message}")


def check_path(value, label="path"):
    _require(
        isinstance(value, str) and len(value) <= 300 and PATH_RE.fullmatch(value)
        and not {".", "..", ".git"} & set(PurePosixPath(value).parts),
        f"{label} must be a plain relative path",
    )
    return value


def _argv(value, label):
    _require(
        isinstance(value, list) and value
        and all(isinstance(part, str) and "\0" not in part for part in value) and value[0],
        f"{label} must be a non-empty list of strings",
    )
    return value


def _integer(value, low, high, label):
    _require(type(value) is int and low <= value <= high, f"{label} must be an integer {low}..{high}")
    return value


def parse(raw):
    try:
        data = parse_json(raw)
    except ValueError as error:
        raise RulesError(f"manifest: invalid JSON ({error})") from error
    _require(isinstance(data, dict), "top level must be an object")
    _require(set(data) <= {"schema", "setup", "units"}, "unknown top-level key")
    _require(type(data.get("schema")) is int and data["schema"] == SCHEMA, "unsupported schema")
    setup = data.get("setup", [])
    _require(isinstance(setup, list), "setup must be a list of commands")
    for command in setup:
        _argv(command, "setup command")
    raw_units = data.get("units")
    _require(isinstance(raw_units, list) and 0 < len(raw_units) <= MAX_UNITS, f"units must hold 1..{MAX_UNITS} entries")

    units, reports = {}, set()
    for raw_unit in raw_units:
        _require(isinstance(raw_unit, dict) and set(raw_unit) <= UNIT_KEYS, "unknown unit key")
        name = raw_unit.get("id")
        _require(isinstance(name, str) and ID_RE.fullmatch(name), "invalid unit id")
        _require(name not in units, f"duplicate unit {name}")
        kind = raw_unit.get("kind")
        _require(isinstance(kind, str) and kind in DEFAULT_TIMEOUT, f"{name}: kind must be small or long")
        report = raw_unit.get("report")
        if report is not None:
            check_path(report, f"{name}: report")
            _require(report not in reports, f"{name}: report path is shared with another unit")
            reports.add(report)
        hints = raw_unit.get("hints", {})
        _require(isinstance(hints, dict), f"{name}: hints must be an object")
        units[name] = {
            "id": name,
            "kind": kind,
            "command": _argv(raw_unit.get("command"), f"{name}: command"),
            "report": report,
            "max_skips": _integer(raw_unit.get("max_skips", 0), 0, 100000, f"{name}: max_skips"),
            "timeout_minutes": _integer(
                raw_unit.get("timeout_minutes", DEFAULT_TIMEOUT[kind]), 1, 360, f"{name}: timeout_minutes"
            ),
            "hints": hints,
        }
    return {"setup": setup, "units": units}


def read(repo, revision, path=PATH):
    """Return the committed manifest bytes, or None when the revision does not have the file."""
    if not git(repo, "ls-tree", "-z", revision, "--", path):
        return None
    return git(repo, "cat-file", "blob", f"{revision}:{path}")


def reductions(base, head):
    """Every way `head` checks less than `base`. An empty list means nothing was reduced."""
    found = []
    for name, old in base["units"].items():
        new = head["units"].get(name)
        if new is None:
            found.append(f"{name}: removed")
            continue
        if old["kind"] == "small" and new["kind"] == "long":
            found.append(f"{name}: changed from always-run to selectable")
        if old["report"] and not new["report"]:
            found.append(f"{name}: report removed")
        if new["max_skips"] > old["max_skips"]:
            found.append(f"{name}: more skips allowed")
    return found
