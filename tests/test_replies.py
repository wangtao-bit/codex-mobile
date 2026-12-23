"""Mid-turn questions are neither new tasks nor approval decisions."""

import json
import unittest
from unittest.mock import AsyncMock, Mock

from bridge import Bridge, Problem, RpcRejected, Session
from shared_cli import Link


class ReplyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.b = b = Bridge("./shared_cli.py")
        b.write = Mock()
        b.rpc = AsyncMock()
        for tid in ("a", "b"):
            b.known[tid] = {"cwd": "/demo"}
            b.sessions[tid] = Session(active="turn")
        self.ask = dict(
            id=0, method="item/tool/requestUserInput",
            params=dict(threadId="a", turnId="turn", itemId="item", isBlocking=False,
                        questions=[
                            dict(id="fmt", question="格式？", options=[dict(label="PDF")]),
                            dict(id="note", question="备注？", options=None),
                        ]),
        )
        self.reply = dict(id="a", turn="turn", answers=["PDF", "自定义"])
        self.event = dict(threadId="a", turnId="turn", item=dict(
            type="agentMessage", id="note", delivery="async", text="请选择",
            questions=[dict(title="方向？", options=["东", "西"])]))

    def prompt(self):
        self.b.ask(self.ask)
        self.reply["key"] = self.b.state("a")["prompts"][0]["id"]

    async def test_zero_id_multiselect_and_no_replay(self):
        b = self.b
        self.prompt()
        b.ask(self.ask)
        self.assertEqual(b.overview()[0]["pending"], 1)
        self.assertTrue(b.overview()[0]["needsReply"])
        self.assertFalse(b.state("a")["approvals"])
        self.assertFalse(b.state("b")["prompts"])
        self.assertNotIn("备注", str(b.overview()))
        for patch in (dict(id="b"), dict(turn="old"), dict(key=[]), dict(answers={}),
                      dict(answers=["PDF"]), dict(answers=["PDF", " "]),
                      dict(answers=["invalid", "abc"]), dict(answers=["PDF", 1])):
            with self.assertRaises(Problem):
                await b.action("answer", self.reply | patch)
        with self.assertRaises(Problem):
            await b.action("approve", self.reply | dict(decision="accept"))
        b.write.assert_not_called()
        state = await b.action("answer", self.reply)
        self.assertFalse(state["prompts"])
        self.assertEqual(state["active"], "turn")
        with self.assertRaises(Problem):
            await b.action("answer", self.reply)
        b.write.assert_called_once_with(dict(id=0, result={"answers": {
            "fmt": {"answers": ["PDF"]}, "note": {"answers": ["自定义"]}}}))
        b.rpc.assert_not_awaited()

    async def test_resolved_or_completed_cannot_answer(self):
        b = self.b
        for method, data in [
            ("serverRequest/resolved", dict(requestId=0)),
            ("turn/completed", dict(turn={"id": "turn"})),
            ("turn/started", dict(turn={"id": "another"})),
        ]:
            b.sessions["a"] = Session(active="turn")
            self.prompt()
            b.event(method, dict(threadId="a", **data))
            self.assertFalse(b.state("a")["prompts"])
            with self.assertRaises(Problem):
                await b.action("answer", self.reply)
        b.write.assert_not_called()

    async def test_desktop_and_stale_events_ignored(self):
        b = self.b
        for desktop, turn in [(True, "turn"), (False, "another")]:
            b.sessions["a"] = Session(active=turn, desktop_turn=desktop)
            b.ask(self.ask)
            b.event("item/completed", self.event)
            self.assertFalse(b.state("a")["prompts"])
        b.write.assert_not_called()
        b.rpc.assert_not_awaited()

    async def test_async_reply_only_once_with_expected_turn(self):
        b = self.b
        b.event("item/started", self.event)
        b.event("item/completed", self.event)
        self.assertIn("方向？", b.state("a")["live"][0]["text"])
        self.reply.update(key=b.state("a")["prompts"][0]["id"], answers=["向北"])
        b.rpc.side_effect = RpcRejected("未送达")
        with self.assertRaises(RpcRejected):
            await b.action("answer", self.reply)
        b.rpc.reset_mock(side_effect=True)
        await b.action("answer", self.reply)
        b.event("item/completed", self.event)
        self.assertFalse(b.state("a")["prompts"])
        b.rpc.assert_awaited_once_with("turn/steer", dict(threadId="a", expectedTurnId="turn",
            input=[dict(type="text", text="向北", text_elements=[])]))
        b.write.assert_not_called()

    async def test_turn_owner_only(self):
        link = Link(AsyncMock(), None)
        link.held["a"] = (Mock(), "turn")
        link.emit = AsyncMock()
        for tid, turn in [("a", None), ("a", "old"), ("b", "turn"), ("a", "turn")]:
            msg = json.dumps(dict(id=9, method="turn/steer",
                                  params=dict(threadId=tid, expectedTurnId=turn)))
            await link.forward(msg)
        self.assertEqual(link.emit.await_count, 3)
        link.ws.send_str.assert_awaited_once_with(msg)
