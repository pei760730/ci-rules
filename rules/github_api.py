"""Read-only lookups in the calling repository: prior full runs and scheduling history."""
import datetime
import io
import json
import re
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib

from common import parse_json

MAX_BYTES = 8 * 1024 * 1024
MAX_HISTORY_BYTES = 1024 * 1024
MAX_RUNS = 30
MAX_AGE_DAYS = 7
GATE_RE = re.compile(r"(?:.* / )?gate-(?:main|next)")


class ApiError(Exception):
    """The API gave no usable answer. Callers treat this as missing data."""


# Everything a damaged or hostile archive can raise. History is optional, so it is skipped.
UNREADABLE = (
    ApiError, ValueError, zipfile.BadZipFile, zlib.error, NotImplementedError, RuntimeError, EOFError, OSError,
)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Api:
    def __init__(self, base, repository, token, opener=None):
        self.root = f"{base}/repos/{repository}"
        self.token = token
        self.opener = opener or urllib.request.build_opener(_NoRedirect)

    def _open(self, url, headers):
        request = urllib.request.Request(url, headers={"User-Agent": "test-rules", **headers})
        try:
            with self.opener.open(request, timeout=20) as response:
                body = response.read(MAX_BYTES + 1)
        except urllib.error.HTTPError as error:
            location = error.headers.get("Location") if error.code in (302, 307) else None
            error.close()
            if location:
                return None, location
            raise ApiError(f"HTTP {error.code}") from error
        except (OSError, ValueError) as error:
            raise ApiError(type(error).__name__) from error
        if len(body) > MAX_BYTES:
            raise ApiError("response too large")
        return body, None

    def _get(self, path, params=None):
        query = "?" + urllib.parse.urlencode(params) if params else ""
        return self._open(self.root + path + query, {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self.token}",
            "X-GitHub-Api-Version": "2022-11-28",
        })

    def json(self, path, **params):
        body, redirect = self._get(path, params)
        if redirect:
            raise ApiError("unexpected redirect")
        try:
            data = json.loads(body)
        except ValueError as error:
            raise ApiError("invalid JSON") from error
        if not isinstance(data, dict):
            raise ApiError("unexpected shape")
        return data

    def artifact(self, artifact_id):
        """Return artifact zip bytes. The token never follows the redirect to blob storage."""
        body, location = self._get(f"/actions/artifacts/{int(artifact_id)}/zip")
        if location is None:
            return body
        if not location.startswith("https://"):
            raise ApiError("insecure redirect")
        body, again = self._open(location, {})
        if again:
            raise ApiError("too many redirects")
        return body


def evidence_step_name(tree, digest):
    # Must stay identical to the step name in .github/workflows/test-rules.yml.
    return f"full-evidence tree={tree} digest={digest}"


def _is_own_run(run, repository_id):
    return run["repository"]["id"] == repository_id and run["head_repository"]["id"] == repository_id


def find_evidence(api, repository_id, workflow_path, tree, digest, now=None):
    """Return the id of a finished PR run that fully tested exactly this content, else None.

    The proof is a step name and conclusion recorded by the platform for a gate
    job, not a file: test code cannot write it, and forks are ignored.
    """
    now = now or datetime.datetime.now(datetime.timezone.utc)
    oldest = now - datetime.timedelta(days=MAX_AGE_DAYS)
    wanted = evidence_step_name(tree, digest)
    workflow_file = urllib.parse.quote(workflow_path.rsplit("/", 1)[-1], safe="")
    try:
        listing = api.json(
            f"/actions/workflows/{workflow_file}/runs", event="pull_request", status="success", per_page=MAX_RUNS,
            created=">=" + oldest.strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        for run in listing["workflow_runs"][:MAX_RUNS]:
            # Re-check every filter instead of trusting that the query was honoured.
            created = datetime.datetime.fromisoformat(run["created_at"].replace("Z", "+00:00"))
            if not (
                run["event"] == "pull_request" and run["status"] == "completed" and run["conclusion"] == "success"
                and run["path"].split("@", 1)[0] == workflow_path and _is_own_run(run, repository_id)
                and oldest <= created <= now
            ):
                continue
            jobs = api.json(f"/actions/runs/{int(run['id'])}/jobs", filter="latest", per_page=100)
            if jobs["total_count"] != len(jobs["jobs"]):
                continue
            for job in jobs["jobs"]:
                if job["conclusion"] == "success" and GATE_RE.fullmatch(job["name"]) and any(
                    step["name"] == wanted and step["conclusion"] == "success" for step in job["steps"]
                ):
                    return int(run["id"])
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise ApiError("unexpected shape") from error
    return None


def _read_history_zip(raw):
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        entries = archive.infolist()
        if len(entries) != 1 or entries[0].filename != "history.json" or entries[0].file_size > MAX_HISTORY_BYTES:
            raise ValueError("unexpected archive")
        with archive.open(entries[0]) as handle:
            content = handle.read(MAX_HISTORY_BYTES + 1)
    if len(content) > MAX_HISTORY_BYTES:
        raise ValueError("history too large")
    return parse_json(content)


def load_history(api, repository_id, name, count=5):
    """Return recent history documents, newest first. Read in memory; nothing is unpacked to disk."""
    documents = []
    try:
        listing = api.json("/actions/artifacts", name=name, per_page=20)
        artifacts = sorted(listing["artifacts"], key=lambda a: a["created_at"], reverse=True)
        for artifact in artifacts:
            run = artifact["workflow_run"]
            if (
                artifact["name"] == name and artifact["expired"] is False
                and artifact["size_in_bytes"] <= MAX_HISTORY_BYTES
                and run["repository_id"] == repository_id and run["head_repository_id"] == repository_id
            ):
                try:
                    documents.append(_read_history_zip(api.artifact(artifact["id"])))
                except UNREADABLE:
                    continue
                if len(documents) == count:
                    break
    except (KeyError, TypeError, AttributeError) as error:
        raise ApiError("unexpected shape") from error
    return documents
