"""What a pull request would run and why, answered from a local clone before anything is pushed.

    python3 rules/preview.py REPO BASE_BRANCH [--revision REV] [--groups N] [--unit ID] [--json]

Offline only: no workflow uses this. It builds the merge commit a pull request is tested on in a
scratch repository and hands it to the real planner, so the answer cannot drift from what the
workflow decides. Nothing in REPO is run, checked out or changed; only committed content counts.
The base is the local copy of the target branch: fetch first when it may be stale.
"""
import argparse
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import manifest  # noqa: E402
import plan  # noqa: E402
from common import RulesError, canonical, commit_id, git  # noqa: E402

# One plain sentence for every reason the planner can give. tests/unit/test_preview.py keeps it complete.
REASONS = {
    "pr_to_main": "Pull requests into main always run everything.",
    "pr_to_next": "A pull request into next may run only the long units its change affects.",
    "unknown_base": "The target branch is neither main nor next, so everything runs.",
    "push": "Merged content is always tested in full, whatever ran before.",
    "other_event": "Any other event runs everything.",
    "single_job": "max-groups is 1, so one job runs everything. Selection needs 2 or more groups.",
    "selected": "Every changed file was accounted for: always-run units and the affected long units run.",
    "everything_selected": "The change affects every unit, which is a full run.",
    "empty_selection": "Nothing would have run, and an empty run proves nothing, so everything runs.",
    "nothing_to_select": "No unit is marked long, so there is nothing to leave out.",
    "manifest_changed": "The test manifest differs from the base, so everything runs.",
    "ci_changed": "Files under .github/ changed, so everything runs.",
    "changes_unknown": "The change cannot be listed exactly (none, too many or unusual files), so everything runs.",
    "selector_unavailable": "This version of the rules ships no selector, so everything runs.",
    "selector_failed": "The selector crashed, timed out or answered too much, so everything runs.",
    "selector_chose_full": "The selector itself asked for everything.",
    "selection_malformed": "The selector's answer was not in the agreed format, so everything runs.",
    "selection_schema": "The selector answered in another schema version, so everything runs.",
    "selection_mismatch": "The selector answered a different request, so everything runs.",
    "selection_unaccounted_files": "The selector could not vouch for every changed file, so everything runs.",
    "selection_unknown_unit": "The selector named a unit that does not exist, so everything runs.",
}
IDENTITY = ("-c", "user.name=preview", "-c", "user.email=preview@example.invalid")


def _try(repo, *args):
    done = subprocess.run(
        ["git", "-C", str(repo), *args], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False
    )
    return done.returncode, done.stdout.decode("utf-8", "replace").strip()


def _base(repo, branch, revision):
    """The commit the pull request would be merged into: REV if given, else origin/BRANCH, else BRANCH."""
    for candidate in [revision] if revision else [f"refs/remotes/origin/{branch}", f"refs/heads/{branch}"]:
        try:
            return commit_id(repo, candidate)
        except RulesError:
            continue
    raise RulesError(f"no commit found for {revision or branch}")


def _default_branch(repo):
    code, name = _try(repo, "symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD")
    return name.split("/", 1)[1] if code == 0 and "/" in name else "main"


def _merged(repo, scratch, base, head):
    """Put the merge of base and head, as a detached HEAD, into an empty repository that borrows REPO's objects.

    Returns the merge commit, or None when the two conflict.
    """
    git(scratch, "init", "-q", "--bare")
    objects = git(repo, "rev-parse", "--path-format=absolute", "--git-path", "objects").decode().strip()
    (Path(scratch) / "objects/info/alternates").write_text(objects + "\n", encoding="utf-8")
    code, out = _try(scratch, "merge-tree", "--write-tree", base, head)
    if code == 1:
        return None
    if code:
        raise RulesError("cannot merge base and head: git 2.38 or newer and their common history are needed")
    commit = git(scratch, *IDENTITY, "commit-tree", out.split()[0], "-p", base, "-p", head, "-m", "preview")
    commit = commit.decode().strip()
    git(scratch, "update-ref", "--no-deref", "HEAD", commit)
    return commit


def preview(repo, branch, revision=None, groups=1, selector=plan.SELECTOR):
    """Return what a ready pull request from REPO's HEAD into `branch` would do, as plain data.

    `groups` is the max-groups input of the calling workflow; the answer is only as right as that number.
    """
    if type(groups) is not int or not 1 <= groups <= 20:
        raise RulesError("groups must be 1..20")
    head, base = commit_id(repo, "HEAD"), _base(repo, branch, revision)
    dirty = _try(repo, "--no-optional-locks", "-c", "core.fsmonitor=false", "status", "--porcelain")[1]
    result = {
        "ok": False, "head": head, "base": base, "branch": branch, "max_groups": groups, "uncommitted": bool(dirty),
    }
    with tempfile.TemporaryDirectory() as scratch:
        merge = _merged(repo, scratch, base, head)
        if merge is None:
            return {**result, "error": "base and head conflict: no pull request run starts until that is resolved"}
        event = {
            "repository": {"default_branch": _default_branch(repo)},
            "pull_request": {"draft": False, "base": {"ref": branch}, "head": {"sha": head}},
        }
        env = {"sha": merge, "workflow_path": "preview", "python_version": "", "node_version": "", "max_groups": groups}
        try:
            # The scratch repository stands in for the rules checkout: that only feeds the binding of
            # result files to a rules version, which is no part of this answer.
            planned = plan.build(scratch, scratch, "pull_request", event, env, selector)
            declared = manifest.parse(manifest.read(scratch, "HEAD"))
            units = manifest.expand(declared, manifest.tracked_files(scratch))
        except RulesError as error:
            # The same message the planning job would end with, before any test starts.
            return {**result, "error": str(error)}
        changed = plan.changed_files(scratch, base)
    running = {name for group in planned["groups"] for name in group}
    return {
        **result, "ok": True, "tree": planned["tree"], "mode": planned["mode"], "reason": planned["reason"],
        "explanation": REASONS.get(planned["reason"], "No explanation is recorded for this reason."),
        "changed_files": None if changed is None else len(changed),
        "jobs": 1 if groups == 1 else len(planned["groups"]) + 2,
        "groups": planned["groups"], "setup": declared["setup"],
        "units": [
            {"id": name, "kind": unit["kind"], "runs": name in running, "files": unit["files"],
             "command": unit["command"]}
            for name, unit in units.items()
        ],
    }


def _unit_lines(unit, full):
    files = unit["files"]
    about = files[0] if len(files) == 1 else f"{len(files)} files" if files else "finds its own files"
    command = shlex.join(unit["command"])
    if not full and len(command) > 160:
        command = command[:160] + f" ... (--unit {shlex.quote(unit['id'])} shows all of it)"
    return [f"  {unit['id']}  [{unit['kind']}, {about}]", f"      {command}"]


def render(data, only=()):
    """Plain text for a person or an agent. `only` narrows the listing to the named units, in full."""
    lines = [
        f"Pull request of {data['head'][:12]} into {data['branch']} (base {data['base'][:12]}), "
        "once ready for review."
    ]
    if data["uncommitted"]:
        lines.append("Uncommitted or untracked changes are NOT included: only commits are tested.")
    if not data["ok"]:
        return "\n".join([*lines, f"Fails before any test starts: {data['error']}"])
    units, total = data["units"], len(data["units"])
    count = sum(unit["runs"] for unit in units)
    scope = "everything" if data["mode"] == "full" else "a selection"
    lines += [
        f"Runs {scope}: {count} of {total} units in {data['jobs']} job(s), with max-groups {data['max_groups']}. "
        "A draft runs nothing.",
        f"Why: {data['reason']}. {data['explanation']}",
    ]
    if only:
        missing = sorted(set(only) - {unit["id"] for unit in units})
        if missing:
            lines.append(f"No such unit: {', '.join(missing)}")
        units = [unit for unit in units if unit["id"] in only]
    if data["setup"] and units:
        lines += ["", "Setup, from the repository root:", *(f"  {shlex.join(command)}" for command in data["setup"])]
    for title, wanted in (("Runs:", True), ("Not run this time:", False)):
        chosen = [unit for unit in units if unit["runs"] is wanted]
        if chosen:
            lines += ["", title, *(line for unit in chosen for line in _unit_lines(unit, bool(only)))]
    return "\n".join(lines)


def main(argv):
    parser = argparse.ArgumentParser(prog="preview.py", description="What a pull request would run, and why.")
    parser.add_argument("repo", help="a local clone; its HEAD is the pull request head")
    parser.add_argument("branch", help="the branch the pull request targets, for example main")
    parser.add_argument("--revision", help="commit to merge into (default: origin/BRANCH, then BRANCH)")
    parser.add_argument("--groups", type=int, default=1, help="max-groups of the calling workflow (default: 1)")
    parser.add_argument("--unit", action="append", default=[], help="show only this unit, with its whole command")
    parser.add_argument("--json", action="store_true", help="print the data instead of text")
    args = parser.parse_args(argv)
    try:
        data = preview(args.repo, args.branch, args.revision, args.groups)
    except RulesError as error:
        print(f"preview: {error}", file=sys.stderr)
        return 2
    print(canonical(data) if args.json else render(data, args.unit))
    return 0 if data["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
