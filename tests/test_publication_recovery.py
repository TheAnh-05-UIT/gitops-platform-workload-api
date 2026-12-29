from contextlib import redirect_stdout, redirect_stderr
import hashlib
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
import urllib.error
from unittest.mock import Mock, patch

from scripts import publication_receipt


SOURCE = "a" * 40
CANDIDATE = f"service-candidate:{SOURCE}"
MEDIA_TYPE = publication_receipt.MEDIA_TYPES[0]
CONFIG = b'{"os":"linux","architecture":"amd64"}'
IMAGE_ID = "sha256:" + hashlib.sha256(CONFIG).hexdigest()


def manifest(image_id=IMAGE_ID, media_type=MEDIA_TYPE, **fields):
    body = json.dumps({"mediaType": media_type, "config": {"digest": image_id}} | fields).encode()
    digest = "sha256:" + hashlib.sha256(body).hexdigest()
    result = io.BytesIO(body)
    result.headers = {"Content-Type": media_type, "Docker-Content-Digest": digest}
    return digest, result


def token():
    result = io.BytesIO(b'{"token":"fixture-pull-only"}')
    result.headers = {}
    return result


def unavailable(code):
    return urllib.error.HTTPError("https://ghcr.io/", code, "fixture", {}, io.BytesIO())


class ReceiptRecoveryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.archive = self.root / "workload-image.tar"
        with tarfile.open(self.archive, "w") as saved:
            for name, data in (
                ("manifest.json", json.dumps([{"Config": "config.json", "RepoTags": [CANDIDATE]}]).encode()),
                ("config.json", CONFIG),
            ):
                entry = tarfile.TarInfo(name)
                entry.size = len(data)
                saved.addfile(entry, io.BytesIO(data))
        self.archive_sha = hashlib.sha256(self.archive.read_bytes()).hexdigest()
        self.digest, _ = manifest()
        self.push_log = self.root / "push.log"
        self.push_log.write_text(f"{SOURCE}: digest: {self.digest} size: 123\n", encoding="utf-8")
        self.receipt = self.root / "publication-receipt.json"
        repo = "theanh-05-uit/gitops-platform-workload-api"
        self.environ = {
            "IMAGE_REPOSITORY": f"ghcr.io/{repo}", "GITHUB_REPOSITORY": repo, "GITHUB_SHA": SOURCE, "GITHUB_RUN_ID": "42",
            "GITHUB_RUN_ATTEMPT": "1", "GITHUB_REF": "refs/heads/main", "GITHUB_EVENT_NAME": "push",
            "GITHUB_REF_PROTECTED": "true", "GITHUB_WORKFLOW_SHA": SOURCE,
            "GITHUB_WORKFLOW_REF": f"{repo}/.github/workflows/ci.yml@refs/heads/main",
            "GHCR_PUBLISHER": "fixture-publisher", "GHCR_TOKEN": "fixture-publisher-token",
        }

    def invoke(self, args, responses):
        opener = Mock(side_effect=responses)
        out, err = io.StringIO(), io.StringIO()
        with (
            patch.dict("os.environ", self.environ, clear=True),
            patch("sys.argv", ["publication_receipt", *args]),
            patch("urllib.request.build_opener", return_value=Mock(open=opener)),
            patch("time.sleep") as sleep,
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            try:
                code = publication_receipt.main()
            except SystemExit as exit_error:
                code = exit_error.code
        return code, out.getvalue() + err.getvalue(), opener, sleep

    def record(self, responses, *, image_id=IMAGE_ID):
        return self.invoke([
            "record", "--push-log", str(self.push_log), "--output", str(self.receipt),
            "--archive", str(self.archive),
            "--archive-sha", self.archive_sha, "--image-id", image_id, "--scanner-version", "v0.76.2",
        ], responses)

    def test_push_succeeded_and_temporary_lookup_failure_recovers_same_attempt(self):
        code, output, opener, sleep = self.record([
            token(), unavailable(503), token(), manifest()[1], manifest()[1],
        ])
        self.assertEqual(code, 0, output)
        result = json.loads(self.receipt.read_bytes())
        self.assertEqual((result["sha"], result["digest"], result["run_id"], result["run_attempt"]),
                         (SOURCE, self.digest, 42, 1))
        self.assertEqual(result["archive_sha256"], self.archive_sha)
        self.assertEqual(result["image_id"], IMAGE_ID)
        sleep.assert_called_once_with(1)
        self.assertTrue(all(call.args[0].get_method() == "GET" for call in opener.call_args_list))
        self.assertTrue(opener.call_args_list[-2].args[0].full_url.endswith(f"/manifests/{SOURCE}"))
        self.assertTrue(opener.call_args_list[-1].args[0].full_url.endswith(f"/manifests/{self.digest}"))

    def test_normal_record_and_delayed_manifest_propagation(self):
        code, output, opener, sleep = self.record([
            token(), manifest()[1], unavailable(404), token(), manifest()[1], manifest()[1],
        ])
        self.assertEqual(code, 0, output)
        self.assertEqual(json.loads(self.receipt.read_bytes())["digest"], self.digest)
        self.assertEqual(opener.call_count, 6)
        sleep.assert_called_once_with(1)

    def test_registry_timeout_or_rate_limit_exhausts_without_receipt(self):
        code, output, opener, sleep = self.record([
            unavailable(429), TimeoutError(), unavailable(503),
        ])
        self.assertEqual(code, 1, output)
        self.assertIn("verification exhausted after 3 attempts", output)
        self.assertIn("Reconcile the original run", output)
        self.assertFalse(self.receipt.exists())
        self.assertEqual(opener.call_count, 3)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 2])

    def test_missing_or_tampered_archive_fails_before_registry(self):
        original = self.archive.read_bytes()
        self.archive.unlink()
        code, output, opener, sleep = self.record([])
        self.assertEqual(code, 1, output)
        self.assertIn("Original tested image archive is unavailable", output)
        opener.assert_not_called()
        sleep.assert_not_called()
        self.archive.write_bytes(original + b"tampered after scan")
        code, output, opener, sleep = self.record([])
        self.assertEqual(code, 1, output)
        self.assertIn("Original tested image archive checksum mismatch", output)
        self.assertFalse(self.receipt.exists())
        opener.assert_not_called()
        sleep.assert_not_called()

    def test_archive_config_id_mismatch_fails_before_registry(self):
        code, output, opener, sleep = self.record([], image_id="sha256:" + "b" * 64)
        self.assertEqual(code, 1, output)
        self.assertIn("Original tested image config ID mismatch", output)
        self.assertFalse(self.receipt.exists())
        opener.assert_not_called()
        sleep.assert_not_called()

    def test_conflicting_registry_identity_does_not_retry_or_create_receipt(self):
        for responses, reason in (
            ([token(), manifest(annotations={"release": "other"})[1]], "tag does not match the pushed digest"),
            ([token(), manifest()[1], manifest(annotations={"release": "other"})[1]],
             "tag and digest manifests do not agree"),
            ([token(), manifest("sha256:" + "b" * 64)[1]], "does not match the scanned image ID"),
            ([token(), manifest(media_type=publication_receipt.MEDIA_TYPES[1])[1]], "single published image manifest"),
            ([token(), unavailable(401)], "GHCR request failed (HTTP 401)"),
        ):
            with self.subTest(reason=reason):
                code, output, opener, sleep = self.record(responses)
                self.assertEqual(code, 1, output)
                self.assertIn(reason, output)
                self.assertFalse(self.receipt.exists())
                self.assertEqual(opener.call_count, len(responses))
                sleep.assert_not_called()

    def check_tag(self, responses, image_id=IMAGE_ID):
        return self.invoke(["check-tag", "--image-id", image_id], responses)

    def test_free_tag_can_be_published(self):
        code, output, _, _ = self.check_tag([token(), unavailable(404)])
        self.assertEqual((code, output), (0, "absent\n"))

    def test_rerun_accepts_the_same_image_and_writes_its_receipt_without_a_push(self):
        self.environ["GITHUB_RUN_ATTEMPT"] = "2"
        code, output, opener, _ = self.check_tag([token(), manifest()[1], token(), manifest()[1]])
        self.assertEqual((code, output), (0, self.digest + "\n"))
        self.assertTrue(all(call.args[0].get_method() == "GET" for call in opener.call_args_list))
        code, output, _, _ = self.invoke([
            "record", "--existing-digest", self.digest, "--output", str(self.receipt), "--archive", str(self.archive),
            "--archive-sha", self.archive_sha, "--image-id", IMAGE_ID, "--scanner-version", "v0.76.2",
        ], [token(), manifest()[1], manifest()[1]])
        self.assertEqual(code, 0, output)
        result = json.loads(self.receipt.read_bytes())
        self.assertEqual((result["digest"], result["run_attempt"]), (self.digest, 2))

    def test_occupied_tag_with_another_image_is_refused(self):
        other = "sha256:" + "b" * 64
        code, output, opener, sleep = self.check_tag([token(), manifest(other)[1], token(), manifest(other)[1]])
        self.assertEqual(code, 1, output)
        self.assertIn("already holds a different image", output)
        self.assertFalse(self.receipt.exists())
        self.assertTrue(all(call.args[0].get_method() == "GET" for call in opener.call_args_list))
        sleep.assert_not_called()

    def test_unreadable_registry_is_not_mistaken_for_a_free_tag(self):
        for response in (unavailable(401), unavailable(503)):
            code, output, _, _ = self.check_tag([token(), response])
            self.assertEqual(code, 1, output)
            self.assertNotIn("absent", output)

    def test_mismatched_or_unconfirmed_push_log_fails_before_registry(self):
        for log in ("", f"{'f' * 40}: digest: {self.digest} size: 123\n"):
            self.push_log.write_text(log, encoding="utf-8")
            code, output, opener, _ = self.record([])
            self.assertEqual(code, 1, output)
            self.assertIn("exactly one digest in successful Docker push output", output)
            self.assertFalse(self.receipt.exists())
            opener.assert_not_called()

    def test_unauthorized_workflow_context_is_refused_before_registry(self):
        original = self.environ
        for overrides, reason in (
            ({"GITHUB_RUN_ATTEMPT": "0"}, "Missing trusted workflow run identity"),
            ({"GITHUB_EVENT_NAME": "workflow_dispatch"}, "requires the protected main publication workflow"),
            ({"IMAGE_REPOSITORY": "ghcr.io/someone-else/image"}, "requires the protected main publication workflow"),
            ({"GITHUB_REPOSITORY": "someone/fork"}, "requires the protected main publication workflow"),
            ({"GITHUB_WORKFLOW_SHA": "f" * 40}, "requires the protected main publication workflow"),
            ({"GITHUB_REF_PROTECTED": "false"}, "requires the protected main publication workflow"),
            ({"GITHUB_RUN_ID": "0"}, "Missing trusted workflow run identity"),
            ({"GHCR_TOKEN": ""}, "Missing GHCR publisher authentication"),
        ):
            with self.subTest(overrides=overrides):
                self.environ = original | overrides
                code, output, opener, sleep = self.record([])
                self.assertEqual(code, 1, output)
                self.assertIn(reason, output)
                self.assertFalse(self.receipt.exists())
                opener.assert_not_called()
                sleep.assert_not_called()

    def test_repeat_preserves_original_receipt(self):
        code, output, _, sleep = self.record([token(), manifest()[1], manifest()[1]])
        self.assertEqual(code, 0, output)
        sleep.assert_not_called()
        original = self.receipt.read_bytes()
        code, output, _, sleep = self.record([token(), manifest()[1], manifest()[1]])
        self.assertEqual(code, 1, output)
        self.assertIn("Receipt already exists", output)
        self.assertEqual(self.receipt.read_bytes(), original)
        sleep.assert_not_called()

    def test_competing_writer_cannot_have_its_receipt_overwritten(self):
        published = iter([token(), manifest()[1], manifest()[1]])

        def respond(request, **kwargs):
            if request.full_url.endswith(f"/manifests/{self.digest}"):
                self.receipt.write_text("other writer\n", encoding="utf-8")
            return next(published)

        code, output, _, _ = self.record(respond)
        self.assertEqual(code, 1, output)
        self.assertIn("Receipt already exists", output)
        self.assertEqual(self.receipt.read_text(encoding="utf-8"), "other writer\n")

    def test_receipt_write_failure_does_not_report_success(self):
        self.receipt = self.root / "missing-directory" / "publication-receipt.json"
        code, output, opener, sleep = self.record([token(), manifest()[1], manifest()[1]])
        self.assertEqual(code, 1, output)
        self.assertIn("invalid or inaccessible evidence", output)
        self.assertFalse(self.receipt.exists())
        self.assertEqual(opener.call_count, 3)
        sleep.assert_not_called()
