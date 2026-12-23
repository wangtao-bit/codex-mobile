"""Desktop writer conflicts, explicit branch creation and ownership checks."""

import json
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from aiohttp.test_utils import make_mocked_request

from bridge import Session, Bridge, Problem, WriterBusy
from server import COOKIE, Pairing, make_app


class HandoffChecks(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        b = self.b = Bridge("unused")
        self.cwd = str(Path(__file__).resolve().parents[1])
        b.known["src"] = {"cwd": self.cwd}
        self.args = {"id": "src", "confirmed": True, "lastTurnId": "last"}
        self.turn = {"id": "last", "status": "completed", "uncertain": False}
        b.history = AsyncMock(return_value={"turns": [self.turn]})
        self.reply = {
            "thread": {"id": "branch", "forkedFromId": "src", "cwd": self.cwd, "updatedAt": 1},
            "cwd": self.cwd,
            "model": "test-model",
            "reasoningEffort": "high",
            "sandbox": {"type": "workspaceWrite", "networkAccess": False},
            "activePermissionProfile": {"id": ":workspace"}, "approvalsReviewer": "user",
            "approvalPolicy": "on-request",
        }
        b.rpc = AsyncMock(return_value=self.reply)

    async def test_writer_response_and_retry(self):
        b = self.b
        pair = Pairing()
        pair.pair(pair.code)
        app = make_app(b, pair, "localhost")
        app.freeze()
        b.rpc.side_effect = Problem("thread src already has an active writer")
        req = make_mocked_request(
            "POST", "/api/take", app=app,
            headers={"Host": "localhost", "Origin": "https://localhost",
                     "Content-Type": "application/json", "Cookie": COOKIE + "=" + pair.session},
            payload=Mock(readany=AsyncMock(side_effect=[json.dumps(self.args).encode(), b""])),
        )
        response = await app._handle(req)
        self.assertEqual(response.status, 409)
        self.assertEqual(json.loads(response.text)["code"], "writer_busy")
        self.assertFalse(b.sessions)
        b.rpc.assert_awaited_once()
        self.assertEqual(b.rpc.await_args.args[0], "thread/resume")
        b.rpc.side_effect = None
        self.reply["thread"].update(id="src", forkedFromId=None)
        self.assertEqual((await b.action("take", self.args))["id"], "src")
        self.assertEqual(list(b.sessions), ["src"])

    async def test_no_fallback_for_other_errors(self):
        self.b.rpc.side_effect = Problem("响应超时")
        with self.assertRaisesRegex(Problem, "响应超时") as ctx:
            await self.b.action("take", self.args)
        self.assertNotIsInstance(ctx.exception, WriterBusy)
        self.b.rpc.assert_awaited_once()
        self.assertFalse(self.b.sessions)

    async def test_explicit_fork(self):
        b = self.b
        thread = await b.action("fork", dict(self.args, cwd="/", path="/tmp", sandbox="other"))
        b.history.assert_awaited_once_with("src", limit=1)
        b.rpc.assert_awaited_once_with("thread/fork", {
            "threadId": "src", "lastTurnId": "last", "excludeTurns": True,
            "deferGoalContinuation": True, "cwd": self.cwd,
            "approvalPolicy": "on-request", "approvalsReviewer": "user", "permissions": ":workspace",
        })
        self.assertEqual(thread["forkedFromId"], "src")
        self.assertEqual(list(b.sessions), ["branch"])
        self.assertEqual(b.sessions["branch"].settings, {"model": "test-model", "effort": "high"})
        self.assertEqual(b.known["src"], {"cwd": self.cwd})
        self.assertIs(b.known["branch"], thread)

    async def test_fork_guards(self):
        b = self.b
        for change in ({"confirmed": False}, {"id": "other"}, {"lastTurnId": "stale"}, {"lastTurnId": None}):
            with self.assertRaises(Problem):
                await b.action("fork", dict(self.args, **change))
        b.sessions["src"] = Session()
        with self.assertRaises(Problem):
            await b.action("fork", self.args)
        b.sessions.clear()
        for turns in ([], [dict(self.turn, uncertain=True)], [dict(self.turn, status="failed")],
                      [dict(self.turn, status="inProgress")]):
            b.history.return_value = {"turns": turns}
            with self.assertRaises(Problem):
                await b.action("fork", self.args)
        b.rpc.assert_not_awaited()

    async def test_invalid_fork_response(self):
        b = self.b
        for change in ({"thread": dict(self.reply["thread"], forkedFromId="other")},
                       {"cwd": "/"}, {"approvalPolicy": "never"}, {"sandbox": {"type": "other"}}):
            b.rpc.return_value = dict(self.reply, **change)
            with self.assertRaises(Problem):
                await b.action("fork", self.args)
            b.rpc.assert_awaited_with("thread/unsubscribe", {"threadId": "branch"})
            self.assertFalse(b.sessions)
        self.reply["thread"]["id"] = "src"
        b.rpc.return_value = self.reply
        with self.assertRaises(Problem):
            await b.action("fork", self.args)
        self.assertFalse(b.sessions)
