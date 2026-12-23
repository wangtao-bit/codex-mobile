"""Isolated persistent device tests: no real phone or system services involved."""

import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from bridge import Bridge, Problem
from mobile_service import command, route_state
from server import COOKIE, COOKIE_LIFETIME, Pairing, make_app


class ManagedChecks(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Path(folder.name) / "private/trust"
        self.pair = Pairing(self.store)

    def test_persistent_and_revocable(self):
        command(self.pair, "pair")
        cookie = self.pair.pair(self.pair.code).cookies[COOKIE]
        self.assertEqual(int(cookie["max-age"]), COOKIE_LIFETIME)
        self.assertEqual(self.store.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(cookie.value, self.store.read_text())
        req = SimpleNamespace(cookies={COOKIE: cookie.value})
        with patch("server.time.monotonic", return_value=time.monotonic() + 99999999):
            after = Pairing(self.store)
            self.assertTrue(after.authorized(req))
            self.assertIn("已绑定", command(after, "pair"))
            self.assertTrue(after.authorized(req))
            self.assertFalse(
                after.authorized(SimpleNamespace(cookies={COOKIE: "other"}))
            )
            command(after, "revoke")
            self.assertFalse(after.authorized(req))
            self.assertFalse(Pairing(self.store).authorized(req))

    def test_short_lived_code(self):
        self.assertIsNone(self.pair.code)
        command(self.pair, "pair")
        self.pair.deadline -= 301
        with self.assertRaises(Problem):
            self.pair.pair(self.pair.code)
        command(self.pair, "pair")
        code = self.pair.code
        self.pair.pair(code)
        with self.assertRaises(Problem):
            self.pair.pair(code)

    async def test_refresh_and_logout(self):
        command(self.pair, "pair")
        token = self.pair.pair(self.pair.code).cookies[COOKIE].value
        host = "device.example.ts.net:8743"
        app = make_app(Bridge("unused"), Pairing(self.store), host, True)
        headers = {
            "Host": host,
            "Origin": "https://" + host,
            "Cookie": COOKIE + "=" + token,
        }
        async with TestClient(TestServer(app)) as client:
            r = await client.post("/api/info", json={}, headers=headers)
            self.assertTrue((await r.json())["persistent"])
            self.assertEqual(r.cookies[COOKIE].value, token)
            self.assertTrue(
                r.cookies[COOKIE]["httponly"] and r.cookies[COOKIE]["secure"]
            )
            self.assertEqual(
                (await client.post("/api/logout", json={}, headers=headers)).status, 200
            )
            self.assertFalse(self.store.exists())
            self.assertEqual(
                (await client.post("/api/info", json={}, headers=headers)).status, 401
            )

    async def test_serve_headers(self):
        host = "device.example.ts.net:8743"
        headers = {
            "Host": "localhost",
            "X-Forwarded-Host": host,
            "X-Forwarded-Proto": "https",
        }
        app = make_app(Bridge("unused"), self.pair, host, True, trusted_proxy=True)
        async with TestClient(TestServer(app)) as client:
            self.assertEqual((await client.get("/", headers=headers)).status, 200)
            for bad in (
                {"Host": "localhost"},
                headers | {"Host": host},
                headers | {"X-Forwarded-Host": "other"},
                headers | {"X-Forwarded-Proto": "http"},
            ):
                self.assertEqual((await client.get("/", headers=bad)).status, 403)
            for origin, status in [
                ("https://" + host, 401),
                ("https://localhost", 403),
            ]:
                response = await client.post(
                    "/api/info", json={}, headers=headers | {"Origin": origin}
                )
                self.assertEqual(response.status, status)
        direct = make_app(Bridge("unused"), self.pair, host, True)
        async with TestClient(TestServer(direct)) as client:
            self.assertEqual((await client.get("/", headers=headers)).status, 403)

    def test_serve_config(self):
        host = "device.example.ts.net:8743"
        target = "unix:/run/user/1000/codex-mobile/web.sock"
        config = {
            "TCP": {"8743": {"HTTPS": True}},
            "Web": {host: {"Handlers": {"/": {"Proxy": target}}}},
        }
        self.assertEqual(route_state({}, host, target), "missing")
        self.assertEqual(route_state(config, host, target), "ready")
        self.assertEqual(
            route_state({"Foreground": {"tmp": config}}, host, target), "conflict"
        )
        self.assertEqual(route_state(config, host, "elsewhere"), "conflict")
        self.assertEqual(
            route_state(config | {"AllowFunnel": {host: True}}, host, target),
            "conflict",
        )
