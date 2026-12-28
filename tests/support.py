"""Synthetic repositories and API answers. Nothing here comes from a real project."""
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RULES = ROOT / "rules"
sys.path.insert(0, str(RULES))

GIT_ENV = {
    **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
}


def unit(name, kind="small", **extra):
    return {"id": name, "kind": kind, "command": ["true"], **extra}


def manifest_bytes(*units, **extra):
    return json.dumps({"schema": 1, "inventory": ["tests/*"], "units": list(units), **extra}).encode()


class Repo:
    def __init__(self, path):
        self.path = Path(path)
        self.path.mkdir(parents=True, exist_ok=True)
        self.git("init", "-q", "-b", "main")

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.path), *args], env=GIT_ENV, check=True, capture_output=True, text=True
        ).stdout.strip()

    def commit(self, files, message="c"):
        """Write files (None deletes) and commit; return the commit id."""
        for name, content in files.items():
            target = self.path / name
            if content is None:
                target.unlink()
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content if isinstance(content, bytes) else content.encode())
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")

    def pull_request(self, files, base="main", number=7):
        """Commit on a branch, check out the merge commit GitHub would test, return the event."""
        base_sha = self.git("rev-parse", base)
        self.git("checkout", "-q", "-B", f"pr-{number}", base)
        head = self.commit(files)
        self.git("checkout", "-q", "--detach", base_sha)
        self.git("merge", "-q", "--no-ff", "-m", "merge", head)
        return {
            "repository": {"default_branch": "main"},
            "pull_request": {"number": number, "draft": False, "base": {"ref": base}, "head": {"sha": head}},
        }
