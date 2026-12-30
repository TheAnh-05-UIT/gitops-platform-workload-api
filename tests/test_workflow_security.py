import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml


RELEASE = Path(".github/workflows/release-service.yml")


class WorkflowSecurityTests(unittest.TestCase):
    def setUp(self):
        self.workflow = yaml.load(RELEASE.read_bytes(), Loader=yaml.BaseLoader)
        self.callers = {path.name: yaml.load(path.read_bytes(), Loader=yaml.BaseLoader)
                        for path in sorted(RELEASE.parent.iterdir()) if path != RELEASE}
        self.jobs = self.workflow["jobs"]

    def test_publication_uses_only_the_dedicated_credential_on_the_protected_path(self):
        writers = [name for name, job in self.jobs.items()
                   if job.get("permissions", {}).get("packages") == "write"]
        self.assertEqual(writers, [])
        self.assertNotIn("packages", self.workflow["permissions"])
        publish = self.jobs["publish"]
        self.assertIn("github.event_name == 'push'", publish["if"])
        self.assertIn("github.ref == 'refs/heads/main'", publish["if"])
        self.assertIn("github.ref_protected", publish["if"])
        self.assertIn("github.repository_owner == 'TheAnh-05-UIT'", publish["if"])
        self.assertEqual(set(self.workflow["on"]), {"workflow_call"})
        self.assertEqual(publish["environment"], "workload-publication")
        self.assertEqual(next(step["env"]["GHCR_TOKEN"] for step in publish["steps"]
                              if step.get("name") == "Publish image to GHCR"),
                         "${{ secrets.GHCR_PUBLISH_TOKEN }}")
        for name, job in self.jobs.items():
            if name != "publish":
                self.assertNotIn("GHCR_TOKEN", str(job))
                self.assertNotIn("GHCR_PUBLISH_TOKEN", str(job))
                self.assertNotIn("docker login", str(job))
        self.assertFalse(any("docker build" in step.get("run", "") for step in publish["steps"]))

    def test_repository_holds_no_credential_for_the_config_repository(self):
        text = "\n".join(path.read_text(encoding="utf-8") for path in RELEASE.parent.iterdir())
        self.assertEqual(set(re.findall(r"secrets\.(\w+)", text)), {"GHCR_PUBLISH_TOKEN"})
        self.assertNotRegex(text, r"(?i)gitops-platform-config|create-github-app-token|private[-_]key")
        self.assertEqual(self.workflow["permissions"], {"contents": "read"})
        for name, job in self.jobs.items():
            self.assertIn(job.get("permissions", {"contents": "read"}), ({"contents": "read"},), name)

    def test_each_service_needs_only_a_short_caller(self):
        self.assertEqual(set(self.callers), {"ci.yml", "orders-api.yml"})
        names = set()
        for filename, caller in self.callers.items():
            with self.subTest(workflow=filename):
                self.assertEqual(set(caller["on"]), {"push", "pull_request"})
                self.assertEqual(caller["on"]["push"]["branches"], ["main"])
                self.assertIn(f".github/workflows/{filename}", caller["on"]["push"]["paths"])
                self.assertIn(RELEASE.as_posix(), caller["on"]["push"]["paths"])
                self.assertEqual(caller["permissions"], {"contents": "read"})
                self.assertEqual(set(caller["jobs"]), {"test", "release"})
                release = caller["jobs"]["release"]
                # The guard requires this job name and refuses a run without the tests.
                self.assertEqual(set(release), {"name", "needs", "uses", "with", "secrets"})
                self.assertEqual(release["name"], release["with"]["service"])
                self.assertEqual((release["needs"], release["uses"]), ("test", f"./{RELEASE.as_posix()}"))
                self.assertTrue(Path(release["with"]["smoke-script"]).is_file())
                self.assertTrue((Path(release["with"]["context"]) / "Dockerfile").is_file())
                self.assertNotIn("continue-on-error", caller["jobs"]["test"])
                names.add(release["with"]["image-repository"])
        self.assertEqual(len(names), len(self.callers))

    def test_required_checks_have_unique_names_and_always_report(self):
        """GitHub cannot tell equal names apart, never reports a filtered workflow, and counts a skipped job as passed."""
        checks = []
        for filename, caller in self.callers.items():
            self.assertFalse({"paths", "paths-ignore"} & set(caller["on"]["pull_request"]), filename)
            self.assertNotIn("if", caller["jobs"]["test"])
            checks.append(caller["jobs"]["test"]["name"])
            checks += [f'{caller["jobs"]["release"].get("name", "release")} / {job["name"]}' for job in self.jobs.values()]
        self.assertEqual(len(checks), len(set(checks)), checks)
        self.assertNotIn("if", self.jobs["scan"])

    def publishes(self, **changes):
        """Evaluate the publish condition, which must stay a plain conjunction."""
        facts = {
            "github.event_name": "push", "github.ref": "refs/heads/main", "github.ref_protected": "true",
            "github.repository_owner": "TheAnh-05-UIT", "needs.build.result": "success",
            "needs.scan.result": "success", "needs.scan.outputs.trivy_outcome": "success",
        } | changes
        for term in re.split(r"\s*&&\s*", self.jobs["publish"]["if"].strip()):
            match = re.fullmatch(r"([\w.]+)(?: == '([^']*)')?", term)
            self.assertIsNotNone(match, f"Unsupported publish condition: {term}")
            if facts[match[1]] != (match[2] if match[2] is not None else "true"):
                return False
        return True

    def test_publish_condition_refuses_every_untrusted_context(self):
        self.assertTrue(self.publishes())
        for change in (
            {"github.event_name": "pull_request"}, {"github.event_name": "workflow_dispatch"},
            {"github.ref": "refs/heads/topic"}, {"github.ref": "refs/tags/v1"}, {"github.ref_protected": "false"},
            {"github.repository_owner": "someone"}, {"needs.build.result": "failure"},
            {"needs.scan.result": "failure"}, {"needs.scan.result": "skipped"}, {"needs.scan.result": "cancelled"},
            {"needs.scan.outputs.trivy_outcome": "failure"}, {"needs.scan.outputs.trivy_outcome": "skipped"},
            {"needs.scan.outputs.trivy_outcome": ""},
        ):
            with self.subTest(change=change):
                self.assertFalse(self.publishes(**{key: value for key, value in change.items()}))

    @unittest.skipIf(sys.platform == "win32", "Runs the workflow step with bash")
    def test_publish_step_stops_without_the_protected_environment(self):
        """Without the environment its secret is empty, so nothing may reach Docker."""
        self.assertEqual(self.jobs["publish"]["environment"], "workload-publication")
        step = next(item for item in self.jobs["publish"]["steps"] if item.get("id") == "publication")
        with tempfile.TemporaryDirectory() as directory:
            for name in ("docker", "python3"):
                stub = Path(directory) / name
                stub.write_text(f'#!/bin/sh\necho {name} >> "{directory}/called"\n', encoding="utf-8")
                stub.chmod(0o755)
            for token, user in (("", "publisher"), ("token", "")):
                result = subprocess.run(["bash", "-eo", "pipefail", "-c", step["run"]], capture_output=True, env={
                    "PATH": f"{directory}:/usr/bin:/bin", "GHCR_TOKEN": token, "GHCR_PUBLISHER": user})
                self.assertNotEqual(result.returncode, 0)
            self.assertFalse((Path(directory) / "called").exists())

    def test_failed_or_skipped_scan_cannot_reach_publish(self):
        scan = self.jobs["scan"]
        publish = self.jobs["publish"]
        self.assertIn("github.event_name == 'pull_request'", self.jobs["build"]["if"])
        self.assertEqual(self.jobs["build"]["permissions"], {"contents": "read"})
        self.assertEqual(scan["needs"], "build")
        self.assertEqual(scan["permissions"], {"contents": "read"})
        self.assertEqual(set(publish["needs"]), {"build", "scan"})
        self.assertEqual(set(re.split(r"\s*&&\s*", publish["if"])), {
            "github.event_name == 'push'",
            "github.ref == 'refs/heads/main'",
            "github.ref_protected",
            "github.repository_owner == 'TheAnh-05-UIT'",
            "needs.build.result == 'success'",
            "needs.scan.result == 'success'",
            "needs.scan.outputs.trivy_outcome == 'success'",
        })
        self.assertEqual(scan["outputs"]["trivy_outcome"], "${{ steps.trivy.outcome }}")
        step = next(step for step in scan["steps"] if step.get("id") == "trivy")
        self.assertNotIn("if", step)
        self.assertNotIn("continue-on-error", step)
        self.assertNotIn("continue-on-error", scan)
        self.assertTrue(re.fullmatch(r"aquasecurity/trivy-action@[0-9a-f]{40}", step["uses"]))
        self.assertEqual(step["with"]["version"], "${{ env.TRIVY_VERSION }}")
        self.assertEqual(self.workflow["env"]["TRIVY_VERSION"], "v0.76.2")
        self.assertEqual(step["with"]["exit-code"], "1")
        self.assertEqual(step["with"]["severity"], "HIGH,CRITICAL")
        self.assertEqual(step["with"]["scanners"], "vuln")

    def test_secret_scan_and_sbom_use_the_verified_archive(self):
        scan = self.jobs["scan"]
        steps = {step.get("name"): step for step in scan["steps"]}
        archive = '"$RUNNER_TEMP/tested-image/workload-image.tar"'
        self.assertIn(archive, steps["Scan image secrets"]["run"])
        self.assertIn("--scanners secret --exit-code 1", steps["Scan image secrets"]["run"])
        self.assertNotIn("--severity", steps["Scan image secrets"]["run"])
        self.assertIn(archive, steps["Generate SBOM from tested image"]["run"])
        self.assertIn("--format cyclonedx", steps["Generate SBOM from tested image"]["run"])
        upload = steps["Upload image SBOM"]["with"]
        self.assertEqual(upload["path"], "${{ runner.temp }}/workload-sbom.cdx.json")
        self.assertEqual(upload["if-no-files-found"], "error")
        for name in ("Scan image secrets", "Generate SBOM from tested image", "Upload image SBOM"):
            self.assertNotIn("if", steps[name])
            self.assertNotIn("continue-on-error", steps[name])

    def test_scan_and_publish_consume_the_same_artifact_and_check_its_hash(self):
        for name in ("scan", "publish"):
            job = self.jobs[name]
            download = next(s for s in job["steps"] if s.get("uses", "").startswith("actions/download-artifact@"))
            self.assertEqual(download["with"]["artifact-ids"], "${{ needs.build.outputs.artifact_id }}")
            verify = next(s for s in job["steps"] if s.get("name") == "Verify image archive")
            self.assertEqual(verify["env"]["EXPECTED_ARCHIVE_SHA"], "${{ needs.build.outputs.archive_sha }}")
            self.assertIn("sha256sum --check --strict", verify["run"])

    def test_publication_binds_the_scanned_linux_image_config(self):
        build = {step.get("name"): step for step in self.jobs["build"]["steps"]}
        publish = {step.get("name"): step for step in self.jobs["publish"]["steps"]}
        self.assertIn("--platform linux/amd64 --provenance=false", build["Build image"]["run"])
        self.assertIn("archive-config-digest", build["Save tested image"]["run"])
        self.assertIn("archive-config-digest", publish["Load the scanned image"]["run"])
        self.assertIn('[[ "$actual" == "$EXPECTED_IMAGE_ID" ]]', publish["Load the scanned image"]["run"])
        self.assertIn("docker push --platform linux/amd64", publish["Publish image to GHCR"]["run"])
        self.assertIn('--archive "$RUNNER_TEMP/tested-image/workload-image.tar"',
                      publish["Publish image to GHCR"]["run"])

    def test_incomplete_publication_reports_without_retrying_push_or_upload(self):
        publish = self.jobs["publish"]
        steps = {step.get("name"): step for step in publish["steps"]}
        push = steps["Publish image to GHCR"]
        upload = steps["Upload verified publication receipt"]
        report = steps["Report incomplete publication"]
        self.assertEqual(publish["permissions"], {"contents": "read"})
        self.assertEqual(push["id"], "publication")
        command = push["run"]
        self.assertEqual(command.count("docker push "), 1)
        self.assertLess(command.index("check-tag"), command.index("push_started=true"))
        self.assertLess(command.index("push_started=true"), command.index("docker push "))
        self.assertLess(command.index("docker push "), command.index("publication_receipt.py record"))
        self.assertEqual(upload["with"]["name"], "publication-receipt-${{ github.run_attempt }}")
        self.assertEqual(upload["with"]["if-no-files-found"], "error")
        self.assertNotIn("overwrite", upload["with"])
        self.assertNotIn("continue-on-error", upload)
        self.assertEqual(report["if"], "${{ failure() && steps.publication.outputs.push_started == 'true' }}")
        self.assertNotIn("env", report)
        self.assertIn("Do not promote it yet", report["run"])

    def test_pr_job_installs_app_dependencies_before_running_tests(self):
        commands = [step["run"] for step in self.callers["ci.yml"]["jobs"]["test"]["steps"] if "run" in step]
        suite = next(i for i, command in enumerate(commands) if "-m unittest discover" in command)
        self.assertTrue(any("-m pip install" in command and "-r requirements.txt" in command
                            for command in commands[:suite]))
