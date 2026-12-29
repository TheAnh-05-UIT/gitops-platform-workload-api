import unittest
from pathlib import Path

DOCKERFILE = (Path(__file__).resolve().parents[1] / "Dockerfile").read_text(encoding="utf-8")


class DockerfileTests(unittest.TestCase):
    def test_base_image_is_pinned_and_container_is_not_root(self):
        self.assertRegex(DOCKERFILE, r"(?m)^FROM \S+@sha256:[0-9a-f]{64}\s*$")
        self.assertRegex(DOCKERFILE, r"(?m)^USER 10001:10001\s*$")

    def test_alpine_packages_are_upgraded_and_never_pinned_exactly(self):
        """Alpine removes a package when a newer one appears, so an exact pin breaks later builds."""
        self.assertRegex(DOCKERFILE, r"(?m)^RUN apk upgrade --no-cache\s*$")
        self.assertNotRegex(DOCKERFILE, r"apk add [^\n]*[a-z0-9]=[0-9]")


if __name__ == "__main__":
    unittest.main()
