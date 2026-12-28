"""Shared primitives. Everything read through here is treated as data, never executed."""
import hashlib
import json
import re
import subprocess

SCHEMA = 1
SHA_RE = re.compile(r"[0-9a-f]{40}")
VERSION_RE = re.compile(r"(?:[0-9]{1,4}(?:\.[0-9]{1,4}){0,2})?")


class RulesError(Exception):
    """A violated rule. The run must go red; it is never downgraded to a warning."""


def _no_duplicates(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _no_constant(_):
    raise ValueError("non-finite number")


def parse_json(raw):
    """Strict JSON: no duplicate keys, no NaN/Infinity, no absurd nesting. Raises ValueError."""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    try:
        return json.loads(raw, object_pairs_hook=_no_duplicates, parse_constant=_no_constant)
    except RecursionError as error:
        raise ValueError("nesting too deep") from error


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def git(repo, *args):
    """Run git and return stdout bytes. Raises RulesError on failure."""
    done = subprocess.run(
        ["git", "-C", str(repo), *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False
    )
    if done.returncode:
        raise RulesError(f"git {args[0]} failed")
    return done.stdout


def commit_id(repo, revision):
    return git(repo, "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}").decode().strip()


def tree_id(repo, revision="HEAD"):
    return git(repo, "rev-parse", "--verify", "--end-of-options", f"{revision}^{{tree}}").decode().strip()
