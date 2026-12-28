import io
import json
import unittest
import urllib.error
import zipfile

from tests import support  # noqa: F401

import github_api

class FakeApi:
    def __init__(self, answers, blobs=None):
        self.answers, self.blobs = answers, blobs or {}

    def json(self, path, **_):
        answer = self.answers.get(path)
        if answer is None:
            raise github_api.ApiError("HTTP 404")
        return answer

    def artifact(self, number):
        blob = self.blobs[number]
        if isinstance(blob, Exception):
            raise blob
        return blob


def archive(name="history.json", content=b'{"schema":1,"units":{}}', extra=False):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as handle:
        handle.writestr(name, content)
        if extra:
            handle.writestr("more", "x")
    return buffer.getvalue()


class HistoryArtifacts(unittest.TestCase):
    def load(self, blob, **changes):
        artifact = {
            "id": 3, "name": "h", "expired": False, "size_in_bytes": 10, "created_at": "2030-01-01T00:00:00Z",
            "workflow_run": {"repository_id": 1, "head_repository_id": 1}, **changes,
        }
        return github_api.load_history(FakeApi({"/actions/artifacts": {"artifacts": [artifact]}}, {3: blob}), 1, "h")

    def test_reads_own_history(self):
        self.assertEqual(self.load(archive()), [{"schema": 1, "units": {}}])

    def test_ignores_foreign_or_damaged(self):
        corrupt = bytearray(archive(content=b"x" * 500))
        corrupt[45] ^= 0xFF
        for blob in (
            b"not a zip", bytes(corrupt), archive(name="../history.json"), archive(extra=True), archive(content=b"{"),
            archive(content=b" " * (github_api.MAX_HISTORY_BYTES + 1)), github_api.ApiError("x"),
        ):
            self.assertEqual(self.load(blob), [])
        for changes in (
            {"expired": True}, {"name": "other"}, {"size_in_bytes": 10**9},
            {"workflow_run": {"repository_id": 1, "head_repository_id": 2}},
        ):
            self.assertEqual(self.load(archive(), **changes), [])


class Transport(unittest.TestCase):
    def test_token_is_not_sent_to_blob_storage(self):
        seen = []

        class Opener:
            def open(self, request, timeout):
                seen.append((request.full_url, dict(request.headers)))
                if len(seen) == 1:
                    raise urllib.error.HTTPError(
                        request.full_url, 302, "", {"Location": "https://blob.example.invalid/x"}, io.BytesIO()
                    )
                return io.BytesIO(b"zip")

        api = github_api.Api("https://api.example.invalid", "o/r", "secret-token", Opener())
        self.assertEqual(api.artifact(9), b"zip")
        self.assertIn("Authorization", seen[0][1])
        self.assertNotIn("secret-token", json.dumps(seen[1]))

    def test_failures_become_api_errors(self):
        class Opener:
            def __init__(self, result):
                self.result = result

            def open(self, request, timeout):
                if isinstance(self.result, Exception):
                    raise self.result
                return io.BytesIO(self.result)

        for result in (
            urllib.error.HTTPError("u", 403, "", {}, io.BytesIO()), urllib.error.URLError("x"), TimeoutError(),
            b"{", b"[]", b"x" * (github_api.MAX_BYTES + 1),
        ):
            with self.assertRaises(github_api.ApiError):
                github_api.Api("https://api.example.invalid", "o/r", "t", Opener(result)).json("/x")
