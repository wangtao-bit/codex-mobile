"""The external browser can download the release without phone credentials."""

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree

from aiohttp.test_utils import make_mocked_request

from server import ROOT, Pairing, make_app


class AndroidReleaseChecks(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.app = make_app(None, Pairing(), "localhost")
        self.app.freeze()

    async def get(self, path, host="localhost"):
        req = make_mocked_request("GET", path, headers={"Host": host}, app=self.app)
        return await self.app._handle(req)

    async def test_release_download(self):
        metadata = await self.get("/android-release.json?update=1")
        self.assertEqual(metadata.status, 200)
        release = json.loads(metadata.body)
        manifest = ElementTree.parse(ROOT / "android/AndroidManifest.xml")
        version = manifest.getroot().get("{http://schemas.android.com/apk/res/android}versionName")
        self.assertEqual(release["version"], version)
        apk = await self.get("/Codex-Mobile.apk?sha256=" + release["sha256"])
        self.assertEqual(apk.status, 200)
        self.assertEqual(apk.content_type, "application/vnd.android.package-archive")
        self.assertIn(f'Codex-Mobile-{version}.apk', apk.headers['Content-Disposition'])
        self.assertEqual(apk.headers["Cache-Control"], "no-store")
        self.assertEqual(apk.body, (ROOT / "Codex-Mobile.apk").read_bytes())
        self.assertEqual(hashlib.sha256(apk.body).hexdigest(), release["sha256"])
        self.assertFalse(apk.cookies)
        self.assertEqual((await self.get("/Codex-Mobile.apk?sha256=old")).status, 409)
        self.assertEqual((await self.get("/Codex-Mobile.apk", "other")).status, 403)

    async def test_not_published_if_incomplete(self):
        with tempfile.TemporaryDirectory() as tmp, patch("server.ROOT", Path(tmp)):
            root = Path(tmp)
            (root / "android").mkdir()
            (root / "android/release.json").write_bytes((ROOT / "android/release.json").read_bytes())
            self.assertEqual((await self.get("/Codex-Mobile.apk")).status, 404)
            (root / "Codex-Mobile.apk").write_bytes(b"unfinished")
            for url in ("/Codex-Mobile.apk", "/android-release.json"):
                self.assertEqual((await self.get(url)).status, 503)
