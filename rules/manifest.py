"""The caller's declaration of its complete test inventory, expanded against git-tracked files."""
import hashlib
import re
from collections import Counter
from pathlib import PurePosixPath

from common import SCHEMA, RulesError, git, parse_json

# Fixed on purpose: a configurable path would let a pull request move the file and escape `reductions`.
PATH = ".github/test-rules.json"
ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,99}")
PATH_RE = re.compile(r"[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*")
PATTERN_RE = re.compile(r"[^\\\[\]{}!\x00-\x1f\x7f]{1,200}")
MAX_DECLARED = 500
MAX_UNITS = 2000
UNIT_KEYS = {"id", "kind", "files", "covers", "command", "report", "max_skips", "timeout_minutes", "hints"}
DEFAULT_TIMEOUT = {"small": 10, "long": 30}


def _require(condition, message):
    if not condition:
        raise RulesError(f"manifest: {message}")


def _report_path(value, label):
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


def _patterns(value, label):
    _require(isinstance(value, list) and value, f"{label} must be a non-empty list of patterns")
    for pattern in value:
        _require(isinstance(pattern, str) and PATTERN_RE.fullmatch(pattern), f"{label}: unsupported pattern")
        segments = pattern.split("/")
        _require(
            not {"", ".", ".."} & set(segments)
            and all("**" not in segment or segment == "**" for segment in segments)
            and "**/**" not in pattern,
            f"{label}: unsupported pattern {pattern}",
        )
    return value


def compile_pattern(pattern):
    """`*` and `?` stay inside one path segment; `**` spans any number of segments."""
    segments, out = pattern.split("/"), ""
    for index, segment in enumerate(segments):
        last = index == len(segments) - 1
        if segment == "**":
            out += ".+" if last else "(?:[^/]+/)*"
        else:
            out += "".join({"*": "[^/]*", "?": "[^/]"}.get(char, re.escape(char)) for char in segment)
            out += "" if last else "/"
    return re.compile(out, re.DOTALL)


def match(patterns, tracked):
    compiled = [compile_pattern(pattern) for pattern in patterns]
    return {path for path in tracked if any(regex.fullmatch(path) for regex in compiled)}


def _parse_unit(raw):
    _require(isinstance(raw, dict) and set(raw) <= UNIT_KEYS, "unknown unit key")
    name = raw.get("id")
    _require(isinstance(name, str) and ID_RE.fullmatch(name), "invalid unit id")
    kind = raw.get("kind")
    _require(isinstance(kind, str) and kind in DEFAULT_TIMEOUT, f"{name}: kind must be small or long")
    command = _argv(raw.get("command"), f"{name}: command")
    placeholders = [part for part in command if part in {"{file}", "{files}"}]
    _require(not {"files", "covers"} <= set(raw), f"{name}: use files or covers, not both")
    if "files" in raw:
        _patterns(raw["files"], f"{name}: files")
        _require(len(placeholders) == 1, f"{name}: command needs exactly one {{file}} or {{files}} argument")
    else:
        _require(not placeholders, f"{name}: placeholder without files")
    if "covers" in raw:
        _patterns(raw["covers"], f"{name}: covers")
    report = raw.get("report")
    uses_report = any("{report}" in part for part in command)
    if report is None:
        _require(not uses_report, f"{name}: placeholder without report")
    else:
        _report_path(report, f"{name}: report")
        _require(uses_report or placeholders != ["{file}"], f"{name}: one report per file needs {{report}}")
    hints = raw.get("hints", {})
    _require(isinstance(hints, dict), f"{name}: hints must be an object")
    return {
        "id": name, "kind": kind, "command": command, "report": report, "hints": hints,
        "files": raw.get("files"), "covers": raw.get("covers"),
        "max_skips": _integer(raw.get("max_skips", 0), 0, 100000, f"{name}: max_skips"),
        "timeout_minutes": _integer(
            raw.get("timeout_minutes", DEFAULT_TIMEOUT[kind]), 1, 360, f"{name}: timeout_minutes"
        ),
    }


def parse(raw):
    """Validate the declaration itself; nothing is looked up yet."""
    try:
        data = parse_json(raw)
    except ValueError as error:
        raise RulesError(f"manifest: invalid JSON ({error})") from error
    _require(isinstance(data, dict), "top level must be an object")
    _require(set(data) <= {"schema", "setup", "inventory", "units"}, "unknown top-level key")
    _require(type(data.get("schema")) is int and data["schema"] == SCHEMA, "unsupported schema")
    setup = data.get("setup", [])
    _require(isinstance(setup, list), "setup must be a list of commands")
    for command in setup:
        _argv(command, "setup command")
    inventory = _patterns(data.get("inventory"), "inventory")
    raw_units = data.get("units")
    _require(
        isinstance(raw_units, list) and 0 < len(raw_units) <= MAX_DECLARED, f"units must hold 1..{MAX_DECLARED} entries"
    )
    units = {}
    for raw_unit in raw_units:
        unit = _parse_unit(raw_unit)
        _require(unit["id"] not in units, f"duplicate unit {unit['id']}")
        units[unit["id"]] = unit
    return {"setup": setup, "inventory": inventory, "units": units}


def tracked_files(repo, revision="HEAD"):
    """Every file git tracks, sorted. Untracked or generated files never influence what runs."""
    names = git(repo, "ls-tree", "-r", "-z", "--full-tree", "--name-only", revision).split(b"\0")[:-1]
    return sorted(name.decode("utf-8", "surrogateescape") for name in names)


def _short(path):
    return hashlib.sha256(path.encode("utf-8", "surrogateescape")).hexdigest()[:12]


def _argument(path):
    return f"./{path}" if path.startswith("-") else path  # A file name must not become an option.


def _with_report(command, report):
    return [part.replace("{report}", report) if report else part for part in command]


def _instance(unit, name, files, report):
    command = []
    for part in unit["command"]:
        command += [_argument(path) for path in files] if part in {"{file}", "{files}"} else _with_report([part], report)
    return {**unit, "id": name, "command": command, "report": report, "files": files}


def expand(declared, tracked):
    """Turn the declaration into the exact units to run. Same content, same result.

    A pattern that matches nothing, or a test file no unit claims, is an error:
    running "everything" would then silently miss tests.
    """
    units, claimed = {}, set()
    for unit in declared["units"].values():
        name, report = unit["id"], unit["report"]
        for pattern in (unit["files"] or []) + (unit["covers"] or []):
            _require(match([pattern], tracked), f"{name}: pattern {pattern} matches no tracked file")
        if unit["files"]:
            files = sorted(match(unit["files"], tracked))
            claimed |= set(files)
            if "{file}" in unit["command"]:
                for path in files:
                    own = report and re.sub(r"(\.[^./]*)?$", lambda m: f"-{_short(path)}{m[0]}", report, count=1)
                    single = _instance(unit, f"{name}#{_short(path)}", [path], own)
                    _require(single["id"] not in units, "duplicate expanded unit")
                    units[single["id"]] = single
                continue
        else:
            files = []
            claimed |= match(unit["covers"], tracked) if unit["covers"] else set()
        units[name] = _instance(unit, name, files, report)
    _require(len(units) <= MAX_UNITS, f"more than {MAX_UNITS} units; use {{files}} instead of {{file}}")
    reports = [unit["report"] for unit in units.values() if unit["report"]]
    _require(len(reports) == len(set(reports)), "two units share a report path")
    for pattern in declared["inventory"]:
        _require(match([pattern], tracked), f"inventory pattern {pattern} matches no tracked file")
    missing = sorted(match(declared["inventory"], tracked) - claimed)
    _require(not missing, f"{len(missing)} test file(s) not run by any unit: {ascii(missing[:20])}")
    return units


def read(repo, revision, path=PATH):
    """Return the committed manifest bytes, or None when the revision does not have the file."""
    if not git(repo, "ls-tree", "-z", revision, "--", path):
        return None
    return git(repo, "cat-file", "blob", f"{revision}:{path}")


def _claims(declared, listed, counts):
    """How many of the units accepted by `counts` list each file."""
    return Counter(
        path for unit in declared["units"].values() if counts(unit)
        for path in match((unit["files"] or []) + (unit["covers"] or []), listed)
    )


def reductions(base, head, listed):
    """Every way `head` checks less than `base` would on the same files. Empty means nothing was reduced.

    `listed` holds the files of both sides, so dropping a file together with its pattern shows as well.
    """
    found = []
    for name, old in base["units"].items():
        new = head["units"].get(name)
        if new is None:
            found.append(f"{name}: removed")
            continue
        if old["kind"] == "small" and new["kind"] == "long":
            found.append(f"{name}: changed from always-run to selectable")
        if old["files"] and not new["files"]:
            found.append(f"{name}: file expansion removed")
        if old["report"] and not new["report"]:
            found.append(f"{name}: report removed")
        if new["max_skips"] > old["max_skips"]:
            found.append(f"{name}: more skips allowed")
    lost = {"inventory no longer recognises": match(base["inventory"], listed) - match(head["inventory"], listed)}
    # Counting per file, not just membership: one of two units dropping a file is a reduction too.
    for text, counts in (
        ("listed by fewer units", lambda unit: True),
        ("listed by fewer always-run units", lambda unit: unit["kind"] == "small"),
        ("passed to fewer commands", lambda unit: unit["files"]),
    ):
        lost[text] = _claims(base, listed, counts) - _claims(head, listed, counts)
    for text, files in lost.items():
        if files:
            more = f" and {len(files) - 5} more" if len(files) > 5 else ""
            found.append(f"{text}: {ascii(sorted(files)[:5])}{more}")
    return found
