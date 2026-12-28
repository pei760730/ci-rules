"""Entry points used by test-rules.yml: plan, run, gate. Inputs arrive only as environment data."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import gate  # noqa: E402
import github_api  # noqa: E402
import plan  # noqa: E402
import runner  # noqa: E402
from common import VERSION_RE, RulesError, canonical, parse_json  # noqa: E402


def _append(variable, text):
    with open(os.environ[variable], "a", encoding="utf-8") as handle:
        handle.write(text)


def _outputs(**values):
    for value in values.values():
        if "\n" in value or "\r" in value:
            raise RulesError("internal: multi-line output")
    _append("GITHUB_OUTPUT", "".join(f"{key}={value}\n" for key, value in values.items()))


def _version(variable):
    value = os.environ.get(variable, "")
    if not VERSION_RE.fullmatch(value):
        raise RulesError(f"{variable} must look like 3, 3.12 or 3.12.1")
    return value


def _workflow_path(repository):
    reference = os.environ["GITHUB_WORKFLOW_REF"].split("@", 1)[0]
    prefix = f"{repository}/"
    if not reference.startswith(prefix):
        raise RulesError("unexpected workflow reference")
    return reference[len(prefix):]


def plan_command(repo, rules_repo):
    repository = os.environ["GITHUB_REPOSITORY"]
    max_groups = os.environ.get("TEST_RULES_MAX_GROUPS", "")
    if not (max_groups.isascii() and max_groups.isdigit() and 1 <= int(max_groups) <= 20):
        raise RulesError("max-groups must be 1..20")
    with open(os.environ["GITHUB_EVENT_PATH"], "rb") as handle:
        event = parse_json(handle.read())
    env = {
        "sha": os.environ["GITHUB_SHA"],
        "repository_id": int(os.environ["GITHUB_REPOSITORY_ID"]),
        "workflow_path": _workflow_path(repository),
        "python_version": _version("TEST_RULES_PYTHON_VERSION"),
        "node_version": _version("TEST_RULES_NODE_VERSION"),
        "max_groups": int(max_groups),
    }
    api = github_api.Api(os.environ["GITHUB_API_URL"], repository, os.environ["TEST_RULES_TOKEN"])
    result = plan.build(repo, rules_repo, os.environ["GITHUB_EVENT_NAME"], event, env, api)
    _outputs(
        plan=canonical(result), mode=result["mode"], tree=result["tree"], digest=result["digest"], key=result["key"],
        groups=canonical(list(range(len(result["groups"])))),
    )
    count = sum(len(group) for group in result["groups"])
    line = f"mode={result['mode']} reason={result['reason']} units={count}/{result['total']} groups={len(result['groups'])}"
    print(line)
    _append("GITHUB_STEP_SUMMARY", f"`{line}`\n")
    return 0


def run_command(repo, output):
    data = parse_json(os.environ["TEST_RULES_PLAN"])
    index = int(os.environ["TEST_RULES_GROUP"])
    result = runner.run_group(repo, data, index)
    Path(output).mkdir(parents=True, exist_ok=True)
    (Path(output) / f"group-{index}.json").write_text(canonical(result), encoding="utf-8")
    return 0 if all(unit["status"] == "passed" for unit in result["units"]) else 1


def gate_command(results, history):
    verdict = gate.evaluate(
        os.environ.get("TEST_RULES_PLAN", ""), os.environ.get("TEST_RULES_PLAN_RESULT", ""),
        os.environ.get("TEST_RULES_TESTS_RESULT", ""), Path(results),
    )
    if verdict["history"] and verdict["history"]["units"]:
        Path(history).mkdir(parents=True, exist_ok=True)
        (Path(history) / "history.json").write_text(canonical(verdict["history"]), encoding="utf-8")
    for message in verdict["messages"]:
        print(message)
    evidence = verdict["complete"] and os.environ["GITHUB_EVENT_NAME"] == "pull_request"
    _outputs(complete="true" if evidence else "false", tree=verdict["tree"], digest=verdict["digest"], key=verdict["key"])
    return 0 if verdict["ok"] else 1


COMMANDS = {"plan": plan_command, "run": run_command, "gate": gate_command}


def main(argv):
    if len(argv) != 3 or argv[0] not in COMMANDS:
        print("usage: cli.py plan REPO RULES_REPO | run REPO OUTPUT_DIR | gate RESULTS_DIR HISTORY_DIR", file=sys.stderr)
        return 2
    try:
        return COMMANDS[argv[0]](argv[1], argv[2])
    except RulesError as error:
        print(f"test-rules: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
