"""Build the plan: what runs, in which groups, and why. Never executes caller code."""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import github_api
import manifest
import policy
from common import SCHEMA, SHA_RE, RulesError, canonical, commit_id, digest, git, parse_json, tree_id

MAX_PLAN_BYTES = 100_000  # The plan travels through one environment variable (Linux limit: 128 KiB).
MAX_SELECTION_BYTES = 1024 * 1024
SELECTOR = Path(__file__).resolve().parent / "selector.py"


def pull_request_base(repo, event):
    """The merge commit's own first parent: exactly what the tested content differs from."""
    parents = git(repo, "rev-parse", "HEAD^@").decode().split()
    if len(parents) != 2 or parents[1] != event["pull_request"]["head"]["sha"]:
        raise RulesError("checked-out commit is not the merge commit of this pull request")
    return parents[0]


def push_base(repo, event):
    before = event.get("before")
    if not isinstance(before, str) or not SHA_RE.fullmatch(before):
        return None
    try:
        return commit_id(repo, before)
    except RulesError:
        return None


def changed_files(repo, base):
    """Return [{path, status}] or None when the change cannot be described exactly."""
    fields = git(repo, "diff", "--no-ext-diff", "--no-renames", "--name-status", "-z", base, "HEAD").split(b"\0")[:-1]
    changed = []
    try:
        for status, path in zip(fields[::2], fields[1::2], strict=True):
            changed.append({"path": path.decode("utf-8"), "status": status.decode("ascii")})
    except ValueError:
        return None
    if not 0 < len(changed) <= policy.MAX_CHANGED_FILES or any(c["status"] not in {"A", "M", "D"} for c in changed):
        return None
    return changed


def run_selector(request, selector=SELECTOR):
    """Run the selector shipped with these rules. Returns (response or None, reason)."""
    if not selector.is_file():
        return None, "selector_unavailable"
    try:
        with tempfile.TemporaryDirectory() as empty:
            # No token and no caller checkout: the request is all a selector may know.
            done = subprocess.run(
                [sys.executable, "-I", str(selector)], input=canonical(request).encode(), stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, cwd=empty, env={"PATH": os.environ.get("PATH", "")}, timeout=60, check=False,
            )
    except (OSError, subprocess.TimeoutExpired):
        return None, "selector_failed"
    if done.returncode or len(done.stdout) > MAX_SELECTION_BYTES:
        return None, "selector_failed"
    try:
        return parse_json(done.stdout), "ok"
    except ValueError:
        return None, "selection_malformed"


def select(repo, base, same_manifest, tree, units, selector):
    """Return (selected long ids or None, reason). Every doubt returns None."""
    if not any(unit["kind"] == "long" for unit in units.values()):
        return None, "nothing_to_select"
    if not same_manifest:
        return None, "manifest_changed"
    changed = changed_files(repo, base)
    if changed is None:
        return None, "changes_unknown"
    if any(c["path"].startswith(".github/") for c in changed):
        return None, "ci_changed"
    request = policy.selection_request(tree, tree_id(repo, base), changed, units)
    response, reason = run_selector(request, selector)
    if response is None:
        return None, reason
    return policy.check_selection(request, response)


def build(repo, rules_repo, event_name, event, env, api, selector=SELECTOR):
    """Without `api` (single job) the plan is always full and consults no earlier run."""
    intent, reason = policy.decide(event_name, event)
    if api is None:
        intent, reason = "full", "single_job"
    if commit_id(repo, "HEAD") != env["sha"]:
        raise RulesError("checked-out commit is not the commit of this event")
    tree = tree_id(repo)
    raw = manifest.read(repo, "HEAD")
    if raw is None:
        raise RulesError(f"{manifest.PATH} is missing")
    current = manifest.parse(raw)
    tracked = manifest.tracked_files(repo)
    units = manifest.expand(current, tracked)

    # Coverage may only grow relative to the base.
    base = None
    if event_name == "pull_request":
        base = pull_request_base(repo, event)
    elif event_name == "push":
        base = push_base(repo, event)
    base_raw = manifest.read(repo, base) if base else None
    if base_raw is not None and base_raw != raw:
        try:
            previous = manifest.parse(base_raw)
        except RulesError:
            previous = None  # An unreadable base cannot be compared; the run is full either way.
        reduced = manifest.reductions(previous, current, tracked) if previous else []
        if reduced:
            raise RulesError("existing tests must not be reduced: " + "; ".join(reduced[:20]))

    identity = {key: env[key] for key in ("workflow_path", "python_version", "node_version")}
    key = digest({**identity, "max_groups": env["max_groups"]})[:12]
    proof = digest({**identity, "rules_tree": tree_id(rules_repo), "schema": SCHEMA})

    mode, chosen, reuse = "full", set(units), None
    if intent == "push":
        try:
            reuse = github_api.find_evidence(api, env["repository_id"], env["workflow_path"], tree, proof)
            reason = "same_content_fully_tested" if reuse else "no_evidence"
        except github_api.ApiError:
            reason = "evidence_unavailable"
        if reuse:
            mode, chosen = "reuse", set()
    elif intent == "select":
        selected, reason = select(repo, base, base_raw == raw, tree, units, selector)
        if selected is not None:
            mode = "selected"
            chosen = {name for name, unit in units.items() if unit["kind"] == "small"} | selected

    groups = []
    if mode != "reuse":
        history = {}
        try:
            documents = github_api.load_history(api, env["repository_id"], f"test-rules-history-{key}") if api else []
            for document in reversed(documents):
                history.update(policy.clean_history(document, units))
        except github_api.ApiError:
            history = {}
        groups = policy.schedule(units, chosen, history, env["max_groups"])
        if not groups:
            # Nothing small and nothing selected: an empty run proves nothing, so run everything.
            mode, reason = "full", "empty_selection"
            groups = policy.schedule(units, set(units), history, env["max_groups"])
        elif mode == "selected" and sum(map(len, groups)) == len(units):
            mode, reason = "full", "everything_selected"

    plan = {
        "schema": SCHEMA, "mode": mode, "reason": reason, "event": event_name, "tree": tree, "key": key,
        "digest": proof,
        "total": len(units), "inventory": digest(sorted(units)), "groups": groups, "reuse_run": reuse,
    }
    if len(canonical(plan)) > MAX_PLAN_BYTES:
        raise RulesError("plan is too large; use fewer or shorter unit ids")
    return plan
