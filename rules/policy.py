"""Pure decisions: which mode applies, whether a selection is usable, how work is ordered."""
import math

from common import SCHEMA, RulesError, digest

FULL_BRANCH = "main"
SELECT_BRANCH = "next"
PRIVILEGED_EVENTS = {"pull_request_target", "workflow_run", "issue_comment", "issues", "discussion", "discussion_comment"}
MAX_CHANGED_FILES = 3000
DEFAULT_SECONDS = {"small": 10.0, "long": 120.0}


def decide(event_name, event):
    """Return (intent, reason); intent is full, select or push.

    `select` and `push` are only permissions to try something cheaper. Whatever
    goes wrong afterwards falls back to full.
    """
    if event_name in PRIVILEGED_EVENTS:
        raise RulesError(f"refusing privileged trigger {event_name}")
    if event_name == "pull_request":
        pull = event["pull_request"]
        if pull.get("draft") is not False:
            raise RulesError("draft pull requests are not tested")
        base = pull["base"]["ref"]
        if base == SELECT_BRANCH and event["repository"].get("default_branch") != SELECT_BRANCH:
            return "select", "pr_to_next"
        return "full", "pr_to_main" if base == FULL_BRANCH else "unknown_base"
    if event_name == "push" and event.get("ref") in {f"refs/heads/{FULL_BRANCH}", f"refs/heads/{SELECT_BRANCH}"}:
        return "push", "branch_push"
    return "full", "other_event"


def selection_request(tree, base_tree, changed, units):
    return {
        "schema": SCHEMA,
        "tree": tree,
        "base_tree": base_tree,
        "changed_files": changed,
        "units": [{"id": u["id"], "hints": u["hints"]} for u in units.values() if u["kind"] == "long"],
    }


def check_selection(request, response):
    """Return (selected long ids or None, reason). None means run everything."""
    keys = {"schema", "request_digest", "decision", "selected", "accounted_files"}
    if not isinstance(response, dict) or set(response) != keys:
        return None, "selection_malformed"
    if type(response["schema"]) is not int or response["schema"] != SCHEMA:
        return None, "selection_schema"
    if response["request_digest"] != digest(request):
        return None, "selection_mismatch"
    if response["decision"] != "select":
        return None, "selector_chose_full"
    for key in ("selected", "accounted_files"):
        value = response[key]
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value) or len(set(value)) != len(value):
            return None, "selection_malformed"
    if set(response["accounted_files"]) != {c["path"] for c in request["changed_files"]}:
        return None, "selection_unaccounted_files"
    if not set(response["selected"]) <= {u["id"] for u in request["units"]}:
        return None, "selection_unknown_unit"
    return set(response["selected"]), "selected"


def clean_history(data, units):
    """Keep only well-formed facts about units that exist now; drop everything else."""
    if not isinstance(data, dict) or data.get("schema") != SCHEMA or not isinstance(data.get("units"), dict):
        return {}
    kept = {}
    for name, fact in data["units"].items():
        if name not in units or not isinstance(fact, dict):
            continue
        seconds, passed = fact.get("seconds"), fact.get("passed")
        if type(seconds) in (int, float) and type(passed) is bool and 0 <= seconds <= 86400 and math.isfinite(seconds):
            kept[name] = {"seconds": float(seconds), "passed": passed}
    return kept


def schedule(units, chosen, history, max_groups):
    """Return groups of ids covering at least `chosen`.

    History may order, group, or add previously failing units. It has no way to
    remove one: the result is checked to be a superset of `chosen`.
    """
    failing = {name for name, fact in history.items() if name in units and not fact["passed"]}
    final = set(chosen) | failing

    def seconds(name):
        return history[name]["seconds"] if name in history else DEFAULT_SECONDS[units[name]["kind"]]

    groups = [[] for _ in range(min(max_groups, len(final)))]
    loads = [0.0] * len(groups)
    for name in sorted(final, key=lambda n: (-seconds(n), n)):
        target = loads.index(min(loads))
        groups[target].append(name)
        loads[target] += seconds(name)
    # A long run of zero-second units may leave a group empty; an empty job proves nothing.
    groups = [sorted(g, key=lambda n: (n not in failing, seconds(n), n)) for g in groups if g]
    placed = [name for group in groups for name in group]
    if len(placed) != len(set(placed)) or set(placed) != final or not set(chosen) <= final:
        raise RulesError("internal: schedule lost or duplicated a unit")
    return groups
