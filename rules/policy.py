"""Pure decisions: which mode applies, whether a selection is usable, how work is grouped."""
from common import SCHEMA, RulesError, digest

FULL_BRANCH = "main"
SELECT_BRANCH = "next"
PRIVILEGED_EVENTS = {"pull_request_target", "workflow_run", "issue_comment", "issues", "discussion", "discussion_comment"}
MAX_CHANGED_FILES = 3000
ASSUMED_SECONDS = {"small": 10, "long": 120}


def decide(event_name, event):
    """Return (intent, reason); intent is full or select.

    `select` is only a permission to try something cheaper. Whatever goes wrong
    afterwards falls back to full.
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
    if event_name == "push":
        return "full", "push"  # Merged content is always retested; no earlier result is accepted instead.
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


def schedule(units, chosen, max_groups):
    """Return groups holding exactly `chosen`, fixed by the committed content alone.

    The heaviest unit goes to the emptiest group, ties by id. No more units than
    `max_groups` therefore means one group per unit.
    """
    def seconds(name):
        return ASSUMED_SECONDS[units[name]["kind"]]

    groups = [[] for _ in range(min(max_groups, len(chosen)))]
    loads = [0] * len(groups)
    for name in sorted(chosen, key=lambda n: (-seconds(n), n)):
        target = loads.index(min(loads))
        groups[target].append(name)
        loads[target] += seconds(name)
    placed = [name for group in groups for name in group]
    if len(placed) != len(set(placed)) or set(placed) != set(chosen) or not all(groups):
        raise RulesError("internal: schedule lost or duplicated a unit")
    return [sorted(group, key=lambda n: (seconds(n), n)) for group in groups]
