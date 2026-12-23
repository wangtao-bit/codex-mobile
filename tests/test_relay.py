"""The tests only use synthetic turns, temporary authorizations and local HTTP."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer

from bridge import Bridge, Problem
from mobile_service import command, relay_host
from server import COOKIE, Pairing, compact_reply, make_app, wire_json


class RelayCheck(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Path(tmp.name) / "private/device"
        self.pair = Pairing(self.store)
        self.b = Bridge("unused")
        self.b.known["chat"] = {"cwd": "/tmp"}
        self.legacy = "example.home.ts.net:8743"
        self.host = "139.155.147.154"
        self.new = await self.client(self.host, relay=True)
        self.old = await self.client(
            self.legacy, migrate_to="https://" + self.host + "/"
        )
        self.pair.new_code()
        self.token = self.pair.pair(self.pair.code).cookies[COOKIE].value

    async def client(self, host, **options):
        app = make_app(self.b, self.pair, host, True, trusted_proxy=True, **options)
        c = TestClient(TestServer(app))
        await c.start_server()
        self.addAsyncCleanup(c.close)
        return c

    def headers(self, client, token=""):
        name = self.host if client is self.new else self.legacy
        return {
            "Host": "localhost",
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": name,
            "Origin": "https://" + name,
            "Cookie": COOKIE + "=" + token,
        }

    async def post(self, client, op, token="", **params):
        return await client.post(
            "/api/" + op, json=params, headers=self.headers(client, token)
        )

    async def test_proxy_and_auth(self):
        for op in [
            "info",
            "usage",
            "send",
            "list",
            "history",
            "process",
            "file",
            "files",
            "migrate",
            "overview",
        ]:
            self.assertEqual((await self.post(self.new, op)).status, 401)
        for path in ["/files/preview/test", "/files/download/test", "/picture/test"]:
            r = await self.new.get(path, headers=self.headers(self.new))
            self.assertEqual(r.status, 401)
        for bad in [
            {"Origin": "https://" + self.legacy},
            {"Host": self.host},
            {"X-Forwarded-Proto": "http"},
            {"X-Forwarded-Host": self.legacy},
        ]:
            r = await self.new.post(
                "/api/info", json={}, headers=self.headers(self.new) | bad
            )
            self.assertEqual(r.status, 403)
        self.assertEqual((await self.post(self.new, "info", self.token)).status, 401)
        self.assertEqual(
            (await self.post(self.new, "pair", code="0" * 1050)).status, 413
        )

    async def test_public_assets_only(self):
        headers = self.headers(self.new)
        for path in ["/style.css", "/app.js", "/horizon.png"]:
            r = await self.new.get(path, headers=headers)
            self.assertEqual(r.headers["Cache-Control"], "private, no-cache")
            check = {"If-None-Match": r.headers["ETag"]}
            self.assertEqual(
                (await self.new.get(path, headers=headers | check)).status, 304
            )
            r = await self.new.get(path + "?update=1", headers=headers | check)
            self.assertEqual(r.status, 200)
            self.assertEqual(r.headers["Cache-Control"], "no-store")
        for path in ["/", "/sw.js", "/app.webmanifest", "/android-release.json"]:
            self.assertEqual(
                (await self.new.get(path, headers=headers)).headers["Cache-Control"],
                "no-store",
            )

    async def test_transfer(self):
        self.assertEqual((await self.post(self.old, "migrate")).status, 401)
        reply = await self.post(self.old, "migrate", self.token)
        code = (await reply.json())["code"]
        self.assertEqual((await self.post(self.old, "pair", code=code)).status, 410)
        self.assertEqual((await self.post(self.new, "pair", code="bad")).status, 409)
        r = await self.post(self.new, "pair", code=code)
        self.assertEqual(r.status, 200)
        cookie = r.cookies[COOKIE]
        self.assertTrue(cookie["httponly"] and cookie["secure"])
        self.assertEqual(cookie["samesite"], "Strict")
        self.assertEqual((await self.post(self.new, "pair", code=code)).status, 409)
        self.assertEqual((await self.post(self.old, "info", self.token)).status, 200)
        self.assertFalse(Pairing(self.store).relay_bound)
        self.assertEqual((await self.post(self.new, "list", cookie.value)).status, 401)
        r = await self.post(self.new, "info", cookie.value)
        self.assertEqual((await r.json())["mode"], "自有服务器")
        self.assertTrue(Pairing(self.store).relay_bound)
        self.assertEqual((await self.post(self.old, "info", self.token)).status, 410)
        self.assertEqual((await self.post(self.new, "info", self.token)).status, 401)
        self.assertEqual((await self.post(self.new, "info", cookie.value)).status, 200)
        self.assertEqual(
            (await self.post(self.new, "logout", cookie.value)).status, 200
        )
        self.assertFalse(Pairing(self.store).bound)

    async def test_expiry_and_retry(self):
        for expired in [True, False]:
            command(self.pair, "migrate")
            code = self.pair.code
            if expired:
                self.pair.deadline -= 301
            else:
                for _ in range(8):
                    await self.post(self.new, "pair", code="bad")
            self.assertEqual((await self.post(self.new, "pair", code=code)).status, 409)
            self.assertEqual(
                (await self.post(self.old, "info", self.token)).status, 200
            )
        command(self.pair, "migrate")
        r = await self.post(self.new, "pair", code=self.pair.code)
        self.pair.deadline -= 301
        self.assertEqual(
            (await self.post(self.new, "info", r.cookies[COOKIE].value)).status, 401
        )
        self.assertEqual((await self.post(self.old, "info", self.token)).status, 200)

    async def test_first_binding_and_process(self):
        command(self.pair, "revoke")
        command(self.pair, "pair")
        r = await self.post(self.new, "pair", code=self.pair.code)
        token = r.cookies[COOKIE].value
        self.assertEqual((await self.post(self.new, "info", token)).status, 200)
        self.b.history = AsyncMock(return_value=page())
        r = await self.post(
            self.new, "history", token, id="chat", cursor="before", deferProcess=True
        )
        pointer = (await r.json())["turns"][0]["items"][1]["deferred"]
        r = await self.post(self.new, "process", token, id="chat", **pointer)
        self.assertEqual((await r.json())["items"], page()["turns"][0]["items"][1:3])
        self.b.history.assert_awaited_with("chat", "before")
        r = await self.post(self.new, "process", token, id="unknown", **pointer)
        self.assertEqual(r.status, 409)


def page():
    return {
        "turns": [
            {
                "id": "t",
                "status": "completed",
                "items": [
                    {"kind": "userMessage", "text": "开始"},
                    {"kind": "commandExecution", "text": "日志" * 5000},
                    {"kind": "agentMessage", "phase": "commentary", "text": "说明"},
                    {"kind": "imageGeneration", "images": ["test"]},
                    {"kind": "userMessage", "text": "追问"},
                    {"kind": "imageView", "images": ["test"]},
                    {"kind": "exitedReviewMode"},
                    {"kind": "agentMessage", "text": "完成"},
                ],
            }
        ],
        "cursor": "next",
    }


class HistoryCheck(unittest.TestCase):
    def test_compatibility_and_replay(self):
        full = page()
        self.assertEqual(compact_reply("history", {}, full), full)
        data = {"deferProcess": True, "compact": True, "cursor": "before"}
        summary = compact_reply("history", data, full)
        self.assertLess(len(wire_json(summary)), len(wire_json(full)) / 10)
        self.assertTrue(
            compact_reply("history", dict(data, revision=summary["revision"]), full)[
                "unchanged"
            ]
        )
        restored = []
        for item in summary["turns"][0]["items"]:
            if item["kind"] == "turnProcess":
                restored.extend(
                    compact_reply("process", item["deferred"], full)["items"]
                )
            else:
                restored.append(item)
        self.assertEqual(restored, full["turns"][0]["items"])
        full["turns"][0]["items"][1]["text"] = "changed"
        with self.assertRaises(Problem):
            compact_reply("process", summary["turns"][0]["items"][1]["deferred"], full)

    def test_unfinished_and_exceptions(self):
        for change in [
            {"status": "inProgress"},
            {"status": "interrupted"},
            {"uncertain": True},
            {"error": "error"},
            {"items": page()["turns"][0]["items"][:-1]},
        ]:
            full = page()
            full["turns"][0].update(change)
            self.assertEqual(
                compact_reply("history", {"deferProcess": True}, full), full
            )

    def test_offline_configuration(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("mobile_service.Path.home", return_value=Path(tmp)),
        ):
            path = Path(tmp) / ".config/codex-mobile/relay.env"
            path.parent.mkdir(parents=True)
            for bad in ["localhost", "127.0.0.1", "1.2.3.4\\nBAD=true", "192.168.0.1"]:
                path.write_text("RELAY_HOST=" + bad)
                with self.assertRaises(Problem):
                    relay_host()
            path.write_text("RELAY_HOST=139.155.147.154\n")
            self.assertEqual(relay_host(), "139.155.147.154")
