"""Installer safety checks with a disposable HOME and no network access."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


class CaddyInstallTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name) / "mobile codex"
        self.root.mkdir()
        shutil.copy(Path(__file__).resolve().parents[1] / 'install-caddy.sh', self.root)
        self.binary = self.root.parent / '.local/lib/codex-mobile/caddy'
        fake = self.root / 'curl'
        fake.write_text("""#!/bin/sh
touch requested
while [ "$1" != -o ]; do shift; done
echo 'invalid archive' > "$2"
""")
        fake.chmod(0o700)

    def install(self):
        return subprocess.run(
            ['bash', 'install-caddy.sh'], cwd=self.root, capture_output=True,
            env=dict(os.environ, HOME=str(self.root.parent), PATH=f'{self.root}:/usr/bin:/bin'),
            text=True, timeout=10,
        )

    def test_existing_install_skips_download(self):
        self.binary.parent.mkdir(parents=True)
        self.binary.write_text('installed')
        self.binary.chmod(0o700)
        self.assertEqual(self.install().returncode, 0)
        self.assertFalse((self.root / 'requested').exists())
        self.assertEqual(self.binary.read_text(), 'installed')

    def test_reject_bad_download_and_clean_up(self):
        result = self.install()
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue((self.root / 'requested').exists())
        self.assertIn('校验失败', result.stderr)
        self.assertEqual(list(self.binary.parent.iterdir()), [])

    def test_reject_bad_bundle_without_fetching(self):
        (self.root / 'tools').mkdir()
        (self.root / 'tools/caddy').write_bytes(b'invalid')
        result = self.install()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.root / 'requested').exists())
        self.assertEqual(list(self.binary.parent.iterdir()), [])
