"""Run one group of units exactly as committed and record what really happened."""
import os
import secrets
import signal
import subprocess
import sys
import time
import xml.etree.ElementTree as ElementTree
from pathlib import Path

import manifest
from common import SCHEMA, RulesError, tree_id

MAX_REPORT_BYTES = 50 * 1024 * 1024
# Withheld from tests: runner command files, credentials, and variables able to filter a test run.
DROPPED = {
    "GITHUB_ENV", "GITHUB_OUTPUT", "GITHUB_PATH", "GITHUB_STATE", "GITHUB_STEP_SUMMARY",
    "GITHUB_TOKEN", "GH_TOKEN", "PYTEST_ADDOPTS",
}
DROPPED_PREFIXES = ("ACTIONS_", "TEST_RULES_")


def child_env(source):
    return {k: v for k, v in source.items() if k not in DROPPED and not k.startswith(DROPPED_PREFIXES)}


def execute(command, cwd, timeout, env):
    """Return passed, failed, timeout or not_started."""
    try:
        process = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL, start_new_session=True)
    except (OSError, ValueError):
        return "not_started"
    try:
        status = "passed" if process.wait(timeout) == 0 else "failed"
    except subprocess.TimeoutExpired:
        status = "timeout"
    finally:
        # Also reaps background children, so one unit cannot disturb the next.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        process.wait()
    return status


def read_report(path, root):
    """Return (tests, skipped, failed) from a JUnit XML file; raise ValueError when unusable."""
    if not path.resolve().is_relative_to(root.resolve()) or not path.is_file():
        raise ValueError("missing")
    if path.stat().st_size > MAX_REPORT_BYTES:
        raise ValueError("too large")
    raw = path.read_bytes()
    if b"<!DOCTYPE" in raw or b"<!ENTITY" in raw:
        raise ValueError("DTD not allowed")
    try:
        document = ElementTree.fromstring(raw)
    except ElementTree.ParseError as error:
        raise ValueError("invalid XML") from error
    tests = skipped = failed = 0
    for element in document.iter():
        tag = element.tag.rsplit("}", 1)[-1]
        if tag == "testcase":
            tests += 1
            outcomes = {child.tag.rsplit("}", 1)[-1] for child in element}
            skipped += "skipped" in outcomes
            failed += bool(outcomes & {"failure", "error"})
        elif tag in {"testsuite", "testsuites"}:
            # Suite-level errors (for example collection failures) may have no testcase.
            failed += any(child.tag.rsplit("}", 1)[-1] in {"failure", "error"} for child in element)
    return tests, skipped, failed


def run_unit(unit, root, env):
    report = root / unit["report"] if unit["report"] else None
    result = {"id": unit["id"], "status": "failed", "seconds": 0.0, "tests": None, "skipped": None}
    if report is not None and (report.is_symlink() or report.exists()):
        if not report.is_symlink() and not report.is_file():
            return {**result, "status": "bad_report"}
        report.unlink()  # A leftover report must never vouch for this run.
    started = time.monotonic()
    result["status"] = execute(unit["command"], root, unit["timeout_minutes"] * 60, env)
    result["seconds"] = round(time.monotonic() - started, 3)
    if report is None or result["status"] != "passed":
        return result
    try:
        result["tests"], result["skipped"], failed = read_report(report, root)
    except (ValueError, OSError):
        return {**result, "status": "bad_report"}
    if failed:
        result["status"] = "failed"
    elif result["tests"] == result["skipped"]:
        result["status"] = "no_tests"
    elif result["skipped"] > unit["max_skips"]:
        result["status"] = "too_many_skips"
    return result


def run_group(repo, plan, index):
    """Run every unit of the group, continuing past failures so the picture is complete."""
    if tree_id(repo) != plan["tree"]:
        raise RulesError("checked-out content is not the planned content")
    current = manifest.parse(manifest.read(repo, "HEAD") or b"")
    units = manifest.expand(current, manifest.tracked_files(repo))
    names = plan["groups"][index]
    env = child_env(os.environ)
    root = Path(repo).resolve()
    ready = True
    for command in current["setup"]:
        guard = _mute("setup")
        ready = execute(command, root, 30 * 60, env) == "passed"
        _unmute(guard, "setup", "passed" if ready else "failed")
        if not ready:
            break
    results = []
    for name in names:
        if not ready:
            results.append({"id": name, "status": "setup_failed", "seconds": 0.0, "tests": None, "skipped": None})
            continue
        unit = units[name]
        label = f"{name} {ascii(unit['files'][0])}" if len(unit["files"]) == 1 else name
        guard = _mute(label)
        result = run_unit(unit, root, env)
        _unmute(guard, label, result["status"])
        results.append(result)
    return {"schema": SCHEMA, "digest": plan["digest"], "tree": plan["tree"], "group": index, "units": results}


def _mute(label):
    """Stop the runner from interpreting test output as workflow commands."""
    guard = secrets.token_hex(16)
    print(f"::group::{label}\n::stop-commands::{guard}", flush=True)
    return guard


def _unmute(guard, label, status):
    sys.stderr.flush()
    print(f"\n::{guard}::\n::endgroup::\n{label}: {status}", flush=True)
