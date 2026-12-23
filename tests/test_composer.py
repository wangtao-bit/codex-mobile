"""Test uploads and turn settings without a socket or live Codex account."""

import base64
import json
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, Mock, patch

from aiohttp.test_utils import make_mocked_request

from bridge import Session, Bridge, Problem, message_input
from server import COOKIE, Pairing, make_app


ROOT = Path(__file__).resolve().parents[1]
PHOTO = "data:image/png;base64," + base64.b64encode(
    (ROOT / "web/icon-192.png").read_bytes()
).decode()


class ComposerChecks(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        b = self.b = Bridge("unused")
        b.known["a"] = {"cwd": str(ROOT)}
        b.sessions["a"] = Session()
        b.sessions["a"].provider = "demo"
        b.sessions["a"].settings = {"model": "small", "effort": "low"}
        self.started = {"turn": {"id": "t", "status": "inProgress"}}
        b.rpc = AsyncMock(return_value=self.started)

    async def catalog(self):
        b = self.b
        item = {
            "model": "large",
            "displayName": "Large",
            "defaultReasoningEffort": "high",
            "supportedReasoningEfforts": [
                {"reasoningEffort": level} for level in ("high", "max")
            ],
            "inputModalities": ["text", "image"],
        }
        b.rpc.side_effect = [
            {"data": [item, {"hidden": True}], "nextCursor": "more"},
            {"data": [item | {"model": "small", "inputModalities": ["text"]}]},
        ]
        result = await b.action("models", {"id": "a"})
        self.assertEqual([m["model"] for m in result["models"]], ["large", "small"])
        self.assertEqual(b.rpc.await_args.args[1]["modelProvider"], "demo")
        self.assertEqual(b.rpc.await_args.args[1]["cursor"], "more")
        b.rpc.reset_mock(side_effect=True)

    async def test_image_turn_and_block_steer(self):
        await self.catalog()
        b = self.b
        settings = {"model": "large", "effort": "max"}
        a = {"id": "a", "images": [PHOTO, PHOTO]}
        state = await b.action("send", a | settings | {"text": " 看看 "})
        parts = [{"type": "image", "url": PHOTO}] * 2
        text = {"type": "text", "text": "看看", "text_elements": []}
        b.rpc.assert_awaited_once_with(
            "turn/start", {"threadId": "a", "input": parts + [text], **settings}
        )
        self.assertEqual(state["settings"], settings)
        with self.assertRaises(Problem):
            await b.action("send", a | settings | {"turn": "t"})
        with self.assertRaisesRegex(Problem, "本轮尚未结束"):
            await b.action("send", a | {"turn": "t"})
        b.rpc.assert_awaited_once()

    async def test_validate_options(self):
        await self.catalog()
        b = self.b
        for extra in [
            {"model": "large", "effort": "low"},
            {"model": "hidden"},
            {"images": [PHOTO]},
            {"model": "small", "images": [PHOTO]},
        ]:
            with self.assertRaises(Problem):
                await b.action("send", {"id": "a", "text": "hi", **extra})
        b.rpc.assert_not_awaited()
        b.rpc.side_effect = Problem("failed")
        with self.assertRaises(Problem):
            await b.action("send", {"id": "a", "text": "hi", "model": "large"})
        self.assertEqual(b.rpc.await_args.args[1]["effort"], "high")
        self.assertEqual(b.sessions["a"].settings, {"model": "small", "effort": "low"})

    async def test_inherit_without_selection(self):
        await self.b.action("send", {"id": "a", "text": "hi"})
        self.assertEqual(set(self.b.rpc.await_args.args[1]), {"threadId", "input"})

    def test_bad_images(self):
        for images in [
            None, [], [PHOTO] * 7, ["file:///photo.png"], ["https://example.org/"],
            [{"type": "localImage", "path": "photo.png"}],
            [PHOTO.replace("image/png", "image/jpeg")], ["data:image/png;base64,?"],
        ]:
            with self.assertRaises(Problem):
                message_input({"images": images, "text": " "})
        with patch("bridge.MAX_UPLOAD", (ROOT / "web/icon-192.png").stat().st_size):
            self.assertEqual(len(message_input({"images": [PHOTO]})), 1)
            with self.assertRaises(Problem):
                message_input({"images": [PHOTO, PHOTO]})

    async def test_large_body_authenticated_send_only(self):
        pair = Pairing()
        pair.pair(pair.code)
        app = make_app(self.b, pair, "localhost")
        app.freeze()
        image = "data:image/png;base64," + base64.b64encode(
            (ROOT / "preview.png").read_bytes()
        ).decode()
        body = json.dumps({"id": "a", "images": [image]}).encode()
        self.assertGreater(len(body), 100000)
        for op, authorized, expected in [
            ("send", False, 401), ("info", True, 413), ("send", True, 200)
        ]:
            headers = {
                "Host": "localhost", "Origin": "https://localhost",
                "Content-Type": "application/json",
            }
            if authorized:
                headers["Cookie"] = COOKIE + "=" + pair.session
            payload = Mock(readany=AsyncMock(side_effect=[body, b""]))
            req = make_mocked_request(
                "POST", "/api/" + op, headers=headers, app=app,
                payload=payload, client_max_size=100000,
            )
            response = await app._handle(req)
            self.assertEqual(response.status, expected, response.text)
            if not authorized:
                payload.readany.assert_not_awaited()
        self.b.rpc.assert_awaited_once_with(
            "turn/start", {"threadId": "a", "input": [{"type": "image", "url": image}]}
        )
