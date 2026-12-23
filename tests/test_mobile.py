"""Offline regression checks. No real conversations or network calls."""

import json
import socket
import subprocess
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from bridge import Session, Bridge, Problem, compact
from server import COOKIE, Pairing, app_endpoint, private, remote_socket, tailscale_ip


class LocalChecks(unittest.IsolatedAsyncioTestCase):
    @patch("server.tailscale_status")
    def test_fixed_name(self, status):
        name = "studio.demo.ts.net"
        status.return_value = (
            "100.90.1.2",
            {"Self": {"DNSName": name + "."}, "CertDomains": [name]},
        )
        self.assertEqual(app_endpoint(), ("100.90.1.2", name))
        for wrong in ("", "studio.example.com", "a.ts.net.example.com", "192.168.0.1"):
            status.return_value = (
                "100.90.1.2",
                {"Self": {"DNSName": wrong}, "CertDomains": [wrong]},
            )
            with self.assertRaises(Problem):
                app_endpoint()
        status.return_value = (
            "100.90.1.2",
            {"Self": {"DNSName": name}, "CertDomains": []},
        )
        with self.assertRaises(Problem):
            app_endpoint()

    @patch("server.subprocess.check_output")
    def test_remote_status(self, command):
        status = {
            "BackendState": "Running",
            "Self": {"Online": True},
            "TailscaleIPs": ["fd7a:115c:a1e0::1", "100.90.1.2"],
        }
        command.return_value = json.dumps(status)
        self.assertEqual(tailscale_ip(), "100.90.1.2")
        for override in [
            {"BackendState": "NeedsLogin"},
            {"BackendState": "Stopped"},
            {"Self": {"Online": False}},
            {"Self": None},
            {"TailscaleIPs": []},
            {
                "TailscaleIPs": [
                    "192.168.1.2",
                    "0.0.0.0",
                    "100.128.0.1",
                    "8.8.8.8",
                    "127.0.0.1",
                ]
            },
            {"TailscaleIPs": ["invalid"]},
        ]:
            command.return_value = json.dumps(status | override)
            with self.subTest(override=override), self.assertRaises(Problem):
                tailscale_ip()

    @patch("server.subprocess.check_output")
    def test_remote_unavailable(self, command):
        command.return_value = b"bad json"
        with self.assertRaises(Problem):
            tailscale_ip()
        for err in (
            FileNotFoundError(),
            subprocess.TimeoutExpired("tailscale", 8),
            subprocess.CalledProcessError(1, "tailscale"),
        ):
            command.side_effect = err
            with self.assertRaises(Problem):
                tailscale_ip()

    @patch("server.socket.socket")
    def test_remote_only_uses_tunnel(self, create):
        sock = remote_socket("100.90.1.2", 8743)
        sock.setsockopt.assert_any_call(
            socket.SOL_SOCKET, socket.SO_BINDTODEVICE, b"tailscale0\0"
        )
        sock.bind.assert_called_once_with(("100.90.1.2", 8743))
        sock.reset_mock()
        sock.setsockopt.side_effect = OSError("no interface")
        with self.assertRaises(Problem):
            remote_socket("100.90.1.2", 8743)
        sock.bind.assert_not_called()
        sock.close.assert_called_once()

    def test_pair_once_and_rotate(self):
        p = Pairing()
        code = p.code
        cookie = p.pair(code).cookies[COOKIE]
        self.assertTrue(cookie["httponly"] and cookie["secure"])
        req = SimpleNamespace(cookies={COOKIE: cookie.value})
        self.assertTrue(p.authorized(req))
        with self.assertRaises(Problem):
            p.pair(code)
        p.new_code()
        self.assertFalse(p.authorized(req))
        for _ in range(8):
            with self.assertRaises(Problem):
                p.pair("")
        with self.assertRaises(Problem):
            p.pair(p.code)

    def test_only_internal_addresses(self):
        self.assertFalse(private("0.0.0.0"))
        self.assertFalse(private("8.8.8.8"))
        self.assertTrue(private("192.168.1.2"))
        self.assertTrue(private("100.101.1.2"))

    def test_visible_items(self):
        self.assertIsNone(compact({"type": "reasoning", "content": ["internal"]}))
        self.assertEqual(
            compact({"type": "agentMessage", "text": "done"})["text"], "done"
        )

    async def test_handoff_guards(self):
        b = Bridge("unused")
        b.known["a"] = {"cwd": str(Path(__file__).resolve().parents[1])}
        b.rpc = AsyncMock()
        with self.assertRaises(Problem):
            await b.action("take", {"id": "a"})
        with self.assertRaises(Problem):
            await b.action("send", {"id": "a", "text": "test"})
        b.history = AsyncMock(return_value={"turns": [{"uncertain": True}]})
        with self.assertRaises(Problem):
            await b.action("take", {"id": "a", "confirmed": True})
        b.sessions["a"] = Session()
        b.sessions["a"].active = "t"
        with self.assertRaises(Problem):
            await b.action("stop", {"id": "a", "turn": "old"})
        with self.assertRaises(Problem):
            await b.action("release", {"id": "a"})
        b.rpc.assert_not_awaited()

    async def test_request_lifetime(self):
        b = Bridge("unused")
        b.sessions["a"] = Session()
        b.sessions["a"].active = "t"
        b.write = Mock()
        msg = {
            "id": 17,
            "method": "item/commandExecution/requestApproval",
            "params": {"threadId": "a", "turnId": "t", "command": "pwd"},
        }
        b.ask(msg)
        key = next(iter(b.sessions["a"].approvals))
        b.expire("a", key)
        b.write.assert_called_once_with({"id": 17, "result": {"decision": "decline"}})
        with self.assertRaises(Problem):
            b.decide(b.sessions["a"], key, "accept")
        b.ask(msg)
        key = next(iter(b.sessions["a"].approvals))
        b.decide(b.sessions["a"], key, "accept")
        b.write.assert_called_with({"id": 17, "result": {"decision": "accept"}})
        with self.assertRaises(Problem):
            b.decide(b.sessions["a"], key, "accept")

    def test_projects(self):
        from display import group

        projects = [
            {"id": k, "roots": [{"path": p}]}
            for k, p in [("a", "/demo"), ("b", "/demo/sub"), ("c", "/other")]
        ]
        rows = [
            {"id": str(i), "cwd": p}
            for i, p in enumerate(
                ["/demo/sub/a", "/demox", "/demo/subdir", "/demo", "/demo", "/demo"]
            )
        ]
        rows[-1]["projectId"] = "b"
        group(rows, projects, ({"3": "old", "5": "a"}, {"old": "c"}, {"4"}, []))
        self.assertEqual(
            [r["projectId"] for r in rows], ["b", None, "a", "c", None, "b"]
        )

    def test_full_text_and_summaries(self):
        text = "写" * 80000
        self.assertEqual(compact({"type": "agentMessage", "text": text})["text"], text)
        self.assertEqual(
            compact(
                {"type": "commandExecution", "command": "run", "aggregatedOutput": text}
            )["text"],
            "run\n" + text,
        )
        it = compact(
            {"type": "reasoning", "summary": ["one", "two"], "content": ["not public"]}
        )
        self.assertEqual(it["text"], "one\n\ntwo")
        self.assertNotIn("not public", str(it))
        b = Bridge("unused")
        b.known["a"] = {"cwd": "/demo"}
        b.sessions["a"] = Session()
        b.sessions["a"].active = "run"
        for i in range(85):
            b.event(
                "item/agentMessage/delta",
                dict(threadId="a", turnId="run", itemId=str(i), delta="abc"),
            )
        params = dict(
            threadId="a", turnId="run", itemId="r", summaryIndex=0, delta="abc"
        )
        b.event("item/reasoning/summaryTextDelta", params)
        b.event("item/reasoning/textDelta", params | {"delta": "not public"})
        b.event(
            "item/reasoning/summaryTextDelta",
            params | {"summaryIndex": 1, "delta": text},
        )
        self.assertEqual(len(b.sessions["a"].live), 86)
        self.assertEqual(b.sessions["a"].live["r"]["text"], "abc\n\n" + text)

    async def test_authenticated_pictures(self):
        from aiohttp.test_utils import TestClient, TestServer
        from server import make_app

        b = Bridge("unused")
        pair = Pairing()
        root = Path(__file__).resolve().parents[1]
        path = root / "web/horizon.png"
        image = compact(
            {
                "type": "userMessage",
                "content": [{"type": "localImage", "path": str(path)}],
            },
            b.pictures,
            str(root),
        )
        src = image["images"][0]["src"]
        self.assertRegex(src, "^/picture/[0-9a-f]{40}$")
        self.assertNotIn(str(path), src)
        async with TestClient(TestServer(make_app(b, pair, "localhost"))) as client:
            headers = {"Host": "localhost"}
            self.assertEqual((await client.get(src, headers=headers)).status, 401)
            pair.pair(pair.code)
            headers["Cookie"] = COOKIE + "=" + pair.session
            response = await client.get(src, headers=headers)
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(await response.read(), path.read_bytes())
            self.assertEqual(
                (await client.get("/picture/unknown", headers=headers)).status, 404
            )
            self.assertEqual(
                (
                    await client.get(
                        src, headers=headers | {"Sec-Fetch-Site": "cross-site"}
                    )
                ).status,
                403,
            )
            pair.new_code()
            self.assertEqual((await client.get(src, headers=headers)).status, 401)

    def test_temp_image_only_from_viewed_item(self):
        import tempfile
        from display import Pictures

        photos = Pictures()
        cwd = str(Path.home() / 'project')
        with tempfile.TemporaryDirectory(dir='/tmp') as temp:
            path = Path(temp) / '预览 001.png'
            data = (Path(__file__).resolve().parents[1] / 'web/icon-192.png').read_bytes()
            path.write_bytes(data)
            self.assertFalse(photos.add(str(path), cwd))
            self.assertFalse(photos.add(str(path), cwd, attachment=True))
            item = compact({'type': 'imageView', 'path': str(path)}, photos, cwd)
            src = item['images'][0]['src']
            self.assertRegex(src, '^/picture/[a-f0-9]{40}$')
            token = src.split('/')[-1]
            self.assertEqual(photos.get(token), (data, 'image/png'))
            alias = path.with_name('alias.png')
            alias.hardlink_to(path)
            self.assertIsNone(photos.get(token))
            path.unlink()
            self.assertIsNone(photos.get(token))
            path.symlink_to(alias)
            self.assertIsNone(photos.get(token))

    def test_change_links_keep_diff(self):
        result = compact({'type': 'fileChange', 'changes': [{'path': '代码.py', 'diff': '+ test'}]})
        self.assertEqual(result['files'], ['代码.py'])
        self.assertEqual(result['text'], '代码.py\n+ test')

    def test_reject_unsafe_image(self):
        from display import Pictures
        import tempfile

        photos = Pictures()
        root = Path(__file__).resolve().parents[1]
        for value in (
            "/etc/secret.png",
            "../secret.png",
            ".hidden/image.png",
            "https://example.com/image.png",
            "anything.svg",
            "data:image/png;base64,AAAA",
        ):
            self.assertFalse(photos.add(value, str(root)))
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            base = Path(tmp)
            (base / "link.png").symlink_to(root / "web/horizon.png")
            (base / "fake.jpg").write_text("not an image")
            for name in ("link.png", "fake.jpg"):
                ref = photos.add(name, str(base))
                self.assertIsNone(photos.get(ref.split("/")[-1]))


if __name__ == "__main__":
    unittest.main()
