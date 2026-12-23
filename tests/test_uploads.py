"""File messages over the authenticated HTTP boundary, without real chat submissions."""
import base64
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

from bridge import Bridge, Problem, RpcRejected, Session
from server import COOKIE, Pairing, make_app


class FileSendChecks(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        home = patch.object(Path, "home", return_value=self.home)
        home.start()
        self.addCleanup(home.stop)
        self.root = self.home / "Codex/Mobile/Attachments"
        self.b = Bridge("unused")
        self.b.known["chat"] = {"cwd": str(self.home)}
        self.b.sessions["chat"] = Session()
        self.b.rpc = AsyncMock(return_value={"turn": {"id": "t", "status": "inProgress"}})
        self.pair = Pairing()
        cookie = self.pair.pair(self.pair.code).cookies[COOKIE].value
        self.headers = {"Host": "localhost", "Origin": "https://localhost", "Cookie": COOKIE+"="+cookie}
        self.client = TestClient(TestServer(make_app(self.b, self.pair, "localhost")))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def post(self, names=("文档.txt",), bodies=(b"abc",), headers=None, **extra):
        specs = [{"name": name, "size": len(body)} for name,body in zip(names,bodies)]
        data = {"id":"chat", "attachments": specs, **extra}
        form = FormData()
        form.add_field("message", json.dumps(data, ensure_ascii=False))
        for body in bodies:
            form.add_field("file", io.BytesIO(body), filename="ignored")
        return await self.client.post("/api/send", data=form, headers=headers or self.headers)

    async def test_mixed_files(self):
        image = "data:image/png;base64," + base64.b64encode(
            Path("web/icon-192.png").read_bytes()).decode()
        binary = bytes(range(256)) * 8192
        response = await self.post(("图纸 A.step","图纸 A.step","空.txt"), (binary,b"second",b""),
                                   images=[image], text="检查尺寸")
        self.assertEqual(response.status, 200, await response.text())
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.b.rpc.assert_awaited_once()
        method, params = self.b.rpc.await_args.args
        self.assertEqual((method,params["threadId"]), ("turn/start","chat"))
        photo, msg = params["input"]
        self.assertEqual(photo["url"],image)
        self.assertIn("检查尺寸",msg["text"])
        folder, = self.root.iterdir()
        self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
        for name, content in [("图纸 A.step",binary), ("图纸 A (2).step",b"second"), ("空.txt",b"")]:
            p = folder / name
            self.assertEqual(p.stat().st_mode & 0o777, 0o600)
            self.assertEqual(p.read_bytes(),content)
            self.assertIn(str(p),msg["text"])

    async def test_file_only(self):
        self.assertEqual((await self.post()).status,200)
        self.assertIn("文档.txt",self.b.rpc.await_args.args[1]["input"][0]["text"])

    async def test_bad_metadata_and_incomplete_stream(self):
        for name in ["../x", "/etc/a", ".env", " ..", "a\\b", "a\nx", "auth.json", "测"*90]:
            self.assertEqual((await self.post([name])).status,409,name)
        for n in [2, 4, -1, True, 64*1024**2+1]:
            r = await self.post(attachments=[{"name":"test", "size":n}])
            self.assertEqual(r.status,409)
        self.assertEqual((await self.post(bodies=[b"abc",b"extra"])).status,409)
        self.assertEqual((await self.post(images=["x"]*6)).status,409)
        self.assertEqual((await self.post(id="other")).status,409)
        self.b.rpc.assert_not_awaited()
        self.assertFalse(list(self.root.glob("*")))

    async def test_auth_before_and_after_transfer(self):
        self.assertEqual((await self.post(headers={**self.headers,"Origin":"https://other"})).status,403)
        self.assertEqual((await self.post(headers={**self.headers,"Cookie":""})).status,401)
        self.assertFalse(self.root.exists())
        with patch.object(self.pair, "authorized", side_effect=[True,False]):
            self.assertEqual((await self.post()).status,401)
        self.assertFalse(list(self.root.glob("*")))
        self.b.rpc.assert_not_awaited()

    async def test_no_symlink_and_no_json_path(self):
        self.root.parent.mkdir(parents=True)
        self.root.symlink_to(self.home)
        self.assertEqual((await self.post()).status,409)
        r = await self.client.post("/api/send",json={"id":"chat","attachments":["/etc/a"],"text":"x"},
                                   headers=self.headers)
        self.assertEqual(r.status,409)
        self.b.rpc.assert_not_awaited()

    async def test_cleanup_on_busy_and_rejection_but_keep_on_lost_response(self):
        self.b.sessions["chat"].active = "running"
        self.assertEqual((await self.post()).status,409)
        self.b.rpc.assert_not_awaited()
        self.b.sessions["chat"].active = None
        self.b.rpc.side_effect = RpcRejected("rejected")
        self.assertEqual((await self.post()).status,409)
        self.assertFalse(list(self.root.glob("*")))
        self.b.rpc.side_effect = Problem("response lost")
        self.assertEqual((await self.post()).status,409)
        self.assertEqual(len(list(self.root.glob("*/*.txt"))),1)
