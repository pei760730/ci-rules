"""The verdict. Only an explicit pass for every planned unit is a pass."""
from common import SCHEMA, digest, parse_json

MODES = {"full", "selected", "reuse"}


def _load(directory, index):
    path = directory / f"group-{index}.json"
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 1024 * 1024:
        raise ValueError("missing or oversized")
    return parse_json(path.read_bytes())


def evaluate(plan_text, plan_result, tests_result, directory):
    """Return {ok, complete, messages, history}.

    `complete` means full mode with zero skips proven by a report for every unit.
    Only that may later spare a retest.
    """
    failed = {"ok": False, "complete": False, "messages": [], "history": None, "tree": "", "digest": "", "key": ""}
    if plan_result != "success":
        return {**failed, "messages": [f"plan job result: {plan_result or 'unknown'}"]}
    try:
        plan = parse_json(plan_text)
        mode, groups, total = plan["mode"], plan["groups"], plan["total"]
        planned = [name for group in groups for name in group]
        if plan["schema"] != SCHEMA or mode not in MODES:
            raise ValueError("unsupported plan")
        if type(total) is not int or total < 1 or len(planned) > total or len(planned) != len(set(planned)):
            raise ValueError("inconsistent plan")
    except (ValueError, KeyError, TypeError) as error:
        return {**failed, "messages": [f"unusable plan: {type(error).__name__}"]}

    if mode == "reuse":
        ok = tests_result == "skipped" and not planned and type(plan["reuse_run"]) is int and plan["event"] == "push"
        text = f"same content was fully tested in run {plan['reuse_run']}" if ok else "inconsistent reuse plan"
        return {**failed, "ok": ok, "messages": [text]}
    if not planned or (mode == "full" and digest(sorted(planned)) != plan["inventory"]):
        return {**failed, "messages": ["plan does not cover every required unit"]}

    messages, history, complete = [], {}, mode == "full"
    if tests_result != "success":
        messages.append(f"test jobs result: {tests_result or 'unknown'}")
    for index, names in enumerate(groups):
        try:
            data = _load(directory, index)
            if (data["schema"], data["digest"], data["tree"], data["group"]) != (
                SCHEMA, plan["digest"], plan["tree"], index
            ):
                raise ValueError("result belongs to another plan")
            units = data["units"]
            if sorted(unit["id"] for unit in units) != sorted(names):
                raise ValueError("result does not list every planned unit")
            for unit in units:
                passed = unit["status"] == "passed"
                history[unit["id"]] = {"seconds": unit["seconds"], "passed": passed}
                if not passed:
                    messages.append(f"{unit['id']}: not passed")
                proven = type(unit["tests"]) is int and unit["tests"] > 0 and type(unit["skipped"]) is int
                if not proven or unit["skipped"] != 0:
                    complete = False
        except (ValueError, KeyError, TypeError, OSError) as error:
            messages.append(f"group {index}: no valid result ({type(error).__name__})")
    ok = not messages
    return {
        "ok": ok, "complete": ok and complete, "messages": messages or [f"{len(planned)} unit(s) passed"],
        "history": {"schema": SCHEMA, "units": history}, "tree": plan["tree"], "digest": plan["digest"],
        "key": plan["key"],
    }
