"""Decide whether this exact content still has to be tested. Every doubt means: test it.

A finished full run leaves an empty artifact named after the git tree it tested. A later run of the
same workflow on the same tree may stop early, but only if GitHub itself reports that the earlier run
of this repository ended in success.
"""
import json
import os
import sys
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import policy  # noqa: E402
from common import SCHEMA, SHA_RE, RulesError, digest, parse_json  # noqa: E402

REUSABLE_EVENTS = {"push", "pull_request"}
MAX_CANDIDATES = 5
WITHOUT_SECRETS = "dependabot[bot]"  # Its runs get no Actions secrets, so tests needing them may skip themselves.
MAX_ANSWER_BYTES = 4 * 1024 * 1024


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_):
        return None  # The token goes to the API host and nowhere else.


def api(path, env=os.environ):
    """GET one API document. Raises on anything unexpected."""
    base = env["GITHUB_API_URL"]
    if not base.startswith("https://"):
        raise ValueError("unexpected API address")
    request = urllib.request.Request(f"{base}/repos/{env['GITHUB_REPOSITORY']}/{path}", headers={
        "Accept": "application/vnd.github+json", "Authorization": f"Bearer {env['CI_RULES_TOKEN']}",
        "User-Agent": "ci-rules",
    })
    with urllib.request.build_opener(_NoRedirect).open(request, timeout=10) as response:
        raw = response.read(MAX_ANSWER_BYTES + 1)
    if len(raw) > MAX_ANSWER_BYTES:
        raise ValueError("answer too large")
    return json.loads(raw)


def workflow_path(env):
    reference, prefix = env["GITHUB_WORKFLOW_REF"].split("@", 1)[0], env["GITHUB_REPOSITORY"] + "/"
    if not reference.startswith(prefix):
        raise ValueError("unexpected workflow reference")
    return reference[len(prefix):]


def record_name(tree, path):
    return f"ci-rules-passed-{tree}-{digest({'schema': SCHEMA, 'workflow': path})[:12]}"


def is_proof(run, path, repository_id, current_run):
    """True only for another completed, successful run of this workflow from this very repository."""
    return (
        run["status"] == "completed" and run["conclusion"] == "success"
        and run["event"] in REUSABLE_EVENTS and run["path"].split("@", 1)[0] == path
        and run["actor"]["login"] != WITHOUT_SECRETS and type(repository_id) is int
        and run["repository"]["id"] == repository_id and run["head_repository"]["id"] == repository_id
        and str(run["id"]) != current_run
    )


def look_up(event, env, fetch):
    """Return (already tested, record name or "", reason)."""
    path = workflow_path(env)
    tree = fetch(f"git/commits/{env['GITHUB_SHA']}")["tree"]["sha"]
    if not SHA_RE.fullmatch(tree):
        raise ValueError("unexpected tree")
    name = record_name(tree, path)
    if env.get("GITHUB_RUN_ATTEMPT") != "1":
        return False, name, "rerun_requested"
    try:
        found = fetch(f"actions/artifacts?per_page={MAX_CANDIDATES}&name={urllib.parse.quote(name)}")["artifacts"]
        for artifact in found[:MAX_CANDIDATES]:
            if artifact["name"] != name or artifact["expired"] is not False:
                continue
            run = fetch(f"actions/runs/{int(artifact['workflow_run']['id'])}")
            if is_proof(run, path, event["repository"]["id"], env["GITHUB_RUN_ID"]):
                return True, "", f"same_content_passed_in_run_{int(run['id'])}"
    except Exception as error:  # noqa: BLE001 - no evidence is a normal answer, never a failure
        return False, name, f"no_evidence_{type(error).__name__}"
    return False, name, "content_not_tested_yet"


def decide(event_name, event, env, fetch):
    """Return {run, intent, record, reason}. Only a violated rule raises."""
    intent, reason = policy.decide(event_name, event)
    result = {"run": "true", "intent": intent, "record": "", "reason": reason}
    # A run that may be partial, or that somebody started on purpose, neither uses nor leaves a record.
    if intent != "full" or event_name not in REUSABLE_EVENTS or not env.get("CI_RULES_TOKEN"):
        return result
    try:
        tested, record, why = look_up(event, env, fetch)
    except Exception as error:  # noqa: BLE001 - see above
        tested, record, why = False, "", f"no_evidence_{type(error).__name__}"
    return {"run": "false" if tested else "true", "intent": intent, "record": record, "reason": f"{reason},{why}"}


def main():
    env = os.environ
    try:
        event = parse_json(Path(env["GITHUB_EVENT_PATH"]).read_bytes())
        result = decide(env["GITHUB_EVENT_NAME"], event, env, api)
    except RulesError as error:
        print(f"ci-rules: {error}", file=sys.stderr)
        return 1
    line = f"ci-rules run={result['run']} intent={result['intent']} reason={result['reason']}"
    print(line, flush=True)
    with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as handle:
        handle.write("".join(f"{key}={result[key]}\n" for key in ("run", "intent", "record")))
    with open(env["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as handle:
        handle.write(f"`{line}`\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
