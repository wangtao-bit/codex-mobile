"""Offline release tests, always using a disposable website directory."""

import json
from pathlib import Path
import shutil
import tempfile
import unittest

from publish_web import ROOT, MANIFEST, build, digests, publish, version_key


class ReleaseChecks(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "source"
        self.live = self.root / "web"
        shutil.copytree(ROOT / "web", self.source)
        self.live.mkdir()
        build(self.source, self.live, "3.1.9", "测试初始版")

    def test_publish(self):
        backup = publish(self.root, self.source, "3.1.10", "改进图片预览")
        release = json.loads((self.live / MANIFEST).read_text())["codex"]
        self.assertEqual(release["sha256"], digests(self.live))
        self.assertEqual(release["notes"], "改进图片预览")
        self.assertEqual(release["version"], "3.1.10")
        self.assertIn('content="3.1.10"', (self.live / "index.html").read_text())
        self.assertIn("codex-shell-3.1.10", (self.live / "sw.js").read_text())
        self.assertIn('content="3.1.9"', (backup / "index.html").read_text())

    def test_reject_old_and_malformed(self):
        for version in ["3.1.9", "3.1.8", "3.01.10", "3.2", "3.2.1-alpha", "3.1.10000"]:
            with self.subTest(version=version), self.assertRaises(ValueError):
                publish(self.root, self.source, version, "测试")
        self.assertLess(version_key("3.1.9"), version_key("3.1.10"))

    def test_incomplete_publish_leaves_server_intact(self):
        original = digests(self.live)
        (self.source / "style.css").unlink()
        with self.assertRaises(ValueError):
            publish(self.root, self.source, "3.1.10", "不完整")
        self.assertEqual(digests(self.live), original)

    def test_release_matches_served_files(self):
        web = ROOT / "web"
        release = json.loads((web / MANIFEST).read_text())["codex"]
        self.assertEqual(release["sha256"], digests(web))
        self.assertIn(
            f'content="{release["version"]}"', (web / "index.html").read_text()
        )
        self.assertIn(f"codex-shell-{release['version']}", (web / "sw.js").read_text())


if __name__ == "__main__":
    unittest.main()
