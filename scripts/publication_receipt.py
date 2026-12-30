"""Verify the GHCR manifest and record the successful push identity."""

import argparse
import base64
import hashlib
import json
import os
import re
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

OWNER = "theanh-05-uit"
MEDIA_TYPES = (
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
)
IMAGE_MANIFESTS = (MEDIA_TYPES[0], MEDIA_TYPES[2])


class PublicationError(ValueError):
    pass


class RegistryUnavailable(PublicationError):
    pass


def source(environ):
    """Return the repository, workflow, commit and image repository of a trusted publication."""
    repo = environ.get("GITHUB_REPOSITORY", "").lower()
    sha = environ.get("GITHUB_SHA", "")
    image = environ.get("IMAGE_REPOSITORY", "")
    # In a reusable workflow this is still the workflow that called it.
    workflow = re.fullmatch(
        re.escape(repo) + r"/(\.github/workflows/[a-z0-9-]+\.yml)@refs/heads/main",
        environ.get("GITHUB_WORKFLOW_REF", "").replace(environ.get("GITHUB_REPOSITORY", ""), repo, 1),
    )
    if (
        not re.fullmatch(rf"{OWNER}/[a-z0-9._-]+", repo)
        or not re.fullmatch(rf"ghcr\.io/{OWNER}/[a-z0-9._/-]+", image)
        or not re.fullmatch(r"[0-9a-f]{40}", sha)
        or environ.get("GITHUB_REF") != "refs/heads/main"
        or environ.get("GITHUB_REF_PROTECTED") != "true"
        or environ.get("GITHUB_EVENT_NAME") != "push"
        or workflow is None
        or environ.get("GITHUB_WORKFLOW_SHA") != sha
    ):
        raise PublicationError("Receipt requires the protected main publication workflow")
    for name in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"):
        if not re.fullmatch(r"[1-9][0-9]*", environ.get(name, "")):
            raise PublicationError("Missing trusted workflow run identity")
    return repo, workflow[1], sha, image


def archive_config_digest(archive, image):
    """Identify the single Linux image config without using a local image-store ID."""
    def read_member(saved, name):
        members = [member for member in saved.getmembers() if member.name == name]
        if len(members) != 1 or not members[0].isfile() or members[0].size > 4 * 1024 * 1024:
            raise PublicationError("Invalid Docker image archive metadata")
        with saved.extractfile(members[0]) as stream:
            return stream.read()

    with tarfile.open(archive, "r:") as saved:
        manifest = json.loads(read_member(saved, "manifest.json"))
        if (not isinstance(manifest, list) or len(manifest) != 1
                or manifest[0].get("RepoTags") != [image]):
            raise PublicationError("Expected one saved image with the tested source tag")
        raw = read_member(saved, manifest[0]["Config"])
        config = json.loads(raw)
        if config.get("os") != "linux" or config.get("architecture") != "amd64":
            raise PublicationError("Expected a Linux amd64 image config")
        return "sha256:" + hashlib.sha256(raw).hexdigest()


def push_digest(output, sha):
    pattern = rf"^{re.escape(sha)}: digest: (sha256:[0-9a-f]{{64}}) size: [0-9]+\s*$"
    digests = re.findall(pattern, output, re.MULTILINE)
    if len(digests) != 1:
        raise PublicationError("Expected exactly one digest in successful Docker push output")
    return digests[0]


def make_receipt(environ, pushed, observed):
    repository, workflow, sha, image = source(environ)
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", pushed) or pushed != observed:
        raise PublicationError("Pushed digest and observed manifest do not agree")
    run_id = int(environ.get("GITHUB_RUN_ID", "0"))
    attempt = int(environ["GITHUB_RUN_ATTEMPT"])
    return {
        "version": 1, "repository": repository, "workflow": workflow,
        "sha": sha, "run_id": run_id, "run_attempt": attempt,
        "image": f"{image}:{sha}", "digest": observed,
        "published_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Registry:
    def __init__(self, repository, actor, credential, opener=None):
        if not actor or not credential:
            raise PublicationError("Missing GHCR publisher authentication")
        self.repository = repository.removeprefix("ghcr.io/")
        self.opener = opener or urllib.request.build_opener(NoRedirect()).open
        basic = base64.b64encode(f"{actor}:{credential}".encode()).decode()
        query = urllib.parse.urlencode({"service": "ghcr.io", "scope": f"repository:{self.repository}:pull"})
        data = self.read(f"/token?{query}", f"Basic {basic}")[0]
        token = json.loads(data).get("token")
        if not isinstance(token, str) or not token:
            raise PublicationError("GHCR did not return a scoped registry token")
        self.authorization = f"Bearer {token}"

    def read(self, path, authorization, *, missing=False):
        request = urllib.request.Request(
            f"https://ghcr.io{path}",
            headers={"Authorization": authorization, "Accept": ", ".join(MEDIA_TYPES)},
        )
        try:
            with self.opener(request, timeout=15) as response:
                body = response.read(4 * 1024 * 1024 + 1)
                if len(body) > 4 * 1024 * 1024:
                    raise PublicationError("Registry response exceeds publication limit")
                return body, response.headers
        except urllib.error.HTTPError as error:
            error.close()
            if missing and error.code == 404:
                return None
            if error.code in (408, 429, 500, 502, 503, 504):
                raise RegistryUnavailable(f"GHCR temporarily unavailable (HTTP {error.code})") from None
            raise PublicationError(f"GHCR request failed (HTTP {error.code})") from None
        except OSError:
            raise RegistryUnavailable("GHCR request failed or timed out") from None

    def manifest(self, reference, *, image_id=None):
        result = self.read(f"/v2/{self.repository}/manifests/{reference}", self.authorization, missing=True)
        if result is None:
            return None
        body, headers = result
        digest = "sha256:" + hashlib.sha256(body).hexdigest()
        media_type = headers.get("Content-Type", "").split(";", 1)[0]
        if headers.get("Docker-Content-Digest") != digest or media_type not in MEDIA_TYPES:
            raise PublicationError("Registry manifest digest or media type is invalid")
        if image_id is not None:
            if media_type not in IMAGE_MANIFESTS:
                raise PublicationError("Expected a single published image manifest")
            manifest = json.loads(body)
            if manifest.get("mediaType") != media_type or manifest.get("config", {}).get("digest") != image_id:
                raise PublicationError("Published image does not match the scanned image ID")
        return digest, media_type


def confirm_publication(registry_client, sha, pushed, image_id):
    for delay in (1, 2, None):
        try:
            registry = registry_client()
            tagged = registry.manifest(sha, image_id=image_id)
            if tagged is None:
                raise RegistryUnavailable("Published manifest is not visible by source tag")
            if tagged[0] != pushed:
                raise PublicationError("Registry source tag does not match the pushed digest")
            pinned = registry.manifest(pushed, image_id=image_id)
            if pinned is None:
                raise RegistryUnavailable("Published manifest is not visible by digest")
            if pinned != tagged:
                raise PublicationError("Registry tag and digest manifests do not agree")
            return tagged
        except RegistryUnavailable as error:
            if delay is None:
                raise PublicationError(
                    f"{error}; verification exhausted after 3 attempts. Reconcile the original run before promotion"
                ) from None
            print(f"{error}; retrying read-only receipt verification in {delay}s", file=sys.stderr)
            time.sleep(delay)


def existing_publication(registry_client, sha, image_id):
    """Return the digest already published for this commit, or None when the tag is free.

    The image ID covers the configuration and every layer, so an equal ID means the
    tag already holds the image that was tested and scanned in this run.
    """
    published = registry_client().manifest(sha)
    if published is None:
        return None
    try:
        return registry_client().manifest(sha, image_id=image_id)[0]
    except RegistryUnavailable:
        raise
    except PublicationError:
        raise PublicationError(
            "Source tag already holds a different image. Re-run only the failed jobs, or publish a new commit"
        ) from None


def verify_archive(archive, sha, expected_hash, expected_image):
    try:
        with archive.open("rb") as stream:
            actual_hash = hashlib.file_digest(stream, "sha256").hexdigest()
    except OSError:
        raise PublicationError("Original tested image archive is unavailable") from None
    if actual_hash != expected_hash:
        raise PublicationError("Original tested image archive checksum mismatch")
    if archive_config_digest(archive, f"service-candidate:{sha}") != expected_image:
        raise PublicationError("Original tested image config ID mismatch")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="action", required=True)
    check = subparsers.add_parser("check-tag")
    check.add_argument("--image-id", required=True)
    archive = subparsers.add_parser("archive-config-digest")
    archive.add_argument("--archive", required=True, type=Path)
    archive.add_argument("--image", required=True)
    record = subparsers.add_parser("record")
    record.add_argument("--archive", required=True, type=Path)
    published = record.add_mutually_exclusive_group(required=True)
    published.add_argument("--push-log", type=Path)
    published.add_argument("--existing-digest", help="Digest reported by check-tag for an image that is already there")
    record.add_argument("--output", required=True, type=Path)
    record.add_argument("--archive-sha", required=True)
    record.add_argument("--image-id", required=True)
    record.add_argument("--scanner-version", required=True)
    args = parser.parse_args()
    try:
        if args.action == "archive-config-digest":
            print(archive_config_digest(args.archive, args.image))
            return 0
        _, _, sha, image = source(os.environ)
        def registry_client():
            return Registry(image, os.environ.get("GHCR_PUBLISHER"), os.environ.get("GHCR_TOKEN"))

        if args.action == "check-tag":
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", args.image_id):
                raise PublicationError("Invalid scanned image handoff identity")
            print(existing_publication(registry_client, sha, args.image_id) or "absent")
            return 0
        if not (re.fullmatch(r"[0-9a-f]{64}", args.archive_sha)
                and re.fullmatch(r"sha256:[0-9a-f]{64}", args.image_id)
                and re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", args.scanner_version)):
            raise PublicationError("Invalid scanned image handoff identity")
        verify_archive(args.archive, sha, args.archive_sha, args.image_id)
        pushed = args.existing_digest or push_digest(args.push_log.read_text(encoding="utf-8"), sha)
        observed, media_type = confirm_publication(registry_client, sha, pushed, args.image_id)
        receipt = make_receipt(os.environ, pushed, observed) | {
            "media_type": media_type, "archive_sha256": args.archive_sha,
            "image_id": args.image_id, "scanner_version": args.scanner_version,
        }
        try:
            with args.output.open("x", encoding="utf-8") as output:
                output.write(json.dumps(receipt, indent=2) + "\n")
        except FileExistsError:
            raise PublicationError("Receipt already exists for this output. Retain the original receipt") from None
    except PublicationError as error:
        parser.exit(1, f"Publication receipt blocked: {error}\n")
    except (OSError, ValueError, KeyError, TypeError, AttributeError, tarfile.TarError):
        parser.exit(1, "Publication receipt blocked: invalid or inaccessible evidence\n")
    print("Verified and recorded the GHCR publication receipt")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
