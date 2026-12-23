"""Network sync tests with synthetic turns and a disposable HTTP service."""

import asyncio
import unittest
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestClient, TestServer

from bridge import Bridge, Problem, Session, weekly_quota
from server import COOKIE, Pairing, make_app, wire_json


class NetworkChecks(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.b = Bridge('unused')
        self.b.known['a'] = {'cwd': '/tmp/project'}
        self.chat = self.b.sessions['a'] = Session(active='turn')
        self.chat.live = {
            'one': {'kind': 'commandExecution', 'text': '编译输出\n' * 16000},
            'two': {'kind': 'agentMessage', 'text': '正在处理'},
        }
        self.chat.diff = '+ diff\n' * 10000
        pair = Pairing()
        token = pair.pair(pair.code).cookies[COOKIE].value
        self.headers = {'Host': 'localhost', 'Origin': 'https://localhost',
                        'Cookie': COOKIE + '=' + token, 'Accept-Encoding': 'identity'}
        self.client = TestClient(TestServer(make_app(self.b, pair, 'localhost')))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def fetch(self, op, **data):
        r = await self.client.post('/api/' + op, json={'id': 'a', **data}, headers=self.headers)
        self.assertEqual(r.status, 200)
        self.assertEqual(r.headers['Cache-Control'], 'no-store')
        return await r.json()

    async def test_weekly_quota_is_private_and_minimal(self):
        week = dict(windowDurationMins=10080, usedPercent=12, resetsAt=1798087680)
        short = dict(windowDurationMins=300, usedPercent=91)
        self.b.rpc = AsyncMock(return_value={
            'accountId': 'private', 'rateLimits': {'primary': short},
            'rateLimitsByLimitId': {
                'codex': {'primary': short, 'secondary': week, 'credits': {'balance': 'private'}},
                'other': {'primary': dict(week, usedPercent=3)},
            },
        })
        headers = {k:v for k,v in self.headers.items() if k != 'Cookie'}
        r = await self.client.post('/api/usage', json={}, headers=headers)
        self.assertEqual(r.status, 401)
        self.b.rpc.assert_not_awaited()
        async with self.b.lock:
            data = await asyncio.wait_for(self.fetch('usage', accountId='other'), 2)
        self.assertEqual(data, {'weekly': {'remainingPercent': 88, 'resetsAt': 1798087680}})
        self.b.rpc.assert_awaited_once_with('account/rateLimits/read', {})

    def test_weekly_window_is_not_always_secondary(self):
        week = dict(windowDurationMins=10080, usedPercent=0)
        for used, left in [(0, 100), (100, 0), (2.5, 97.5)]:
            limits = {'primary': dict(week, usedPercent=used)}
            self.assertEqual(weekly_quota({'rateLimits': limits}),
                             {'remainingPercent': left, 'resetsAt': None})
        for limits in [None, {'limitId': 'other', 'primary': week},
                       {'primary': dict(week, windowDurationMins=300)},
                       *({'secondary': dict(week, usedPercent=p)} for p in
                         [None, -1, 101, '0', False, float('nan')])]:
            self.assertIsNone(weekly_quota({'rateLimits': limits}))

    async def test_quota_lookup_failure_and_concurrent_refresh(self):
        started, release = asyncio.Event(), asyncio.Event()
        async def lookup(*args):
            started.set()
            await release.wait()
            raise Problem('internal error must stay local')
        self.b.rpc = AsyncMock(side_effect=lookup)
        a = asyncio.create_task(self.b.action('usage', {}))
        await asyncio.wait_for(started.wait(), 1)
        b = asyncio.create_task(self.b.action('usage', {}))
        await self.fetch('overview')
        release.set()
        self.assertEqual(await asyncio.gather(a, b), [{'weekly': None}] * 2)
        self.assertEqual(self.b.rpc.await_count, 1)
        self.b.rpc.side_effect = asyncio.TimeoutError()
        self.assertEqual(await self.fetch('usage'), {'weekly': None})

    async def test_incremental_and_legacy(self):
        first = await self.fetch('state', compact=True)
        hints = dict(compact=True, known=first['revisions'], diffRevision=first['diffRevision'])
        same = await self.fetch('state', **hints)
        self.assertEqual(same['live'], [None, None])
        self.assertIsNone(same['diff'])
        self.assertLess(len(wire_json(same)), len(wire_json(first)) / 100)
        self.chat.live['two']['text'] = '已完成'
        self.chat.approvals['item'] = (3, {'id': 'approval'})
        self.chat.diff += 'change'
        delta = await self.fetch('state', **hints)
        self.assertEqual(delta['live'], [None, self.chat.live['two']])
        self.assertEqual(delta['diff'], self.chat.diff)
        self.assertEqual(delta['approvals'], [{'id': 'approval'}])
        legacy = await self.fetch('state')
        self.assertEqual(legacy['live'], list(self.chat.live.values()))
        self.assertNotIn('revisions', legacy)
        self.b.event('turn/completed', {'threadId':'a', 'turn':{'id':'turn'}})
        done = await self.fetch('state', **hints)
        self.assertEqual(done['finished'], 'turn')
        self.assertEqual(done['live'], [])

    async def test_history_revision(self):
        page = {'turns': [{'id': 'x', 'items': [{'text': '一'}]}], 'cursor': None}
        self.b.history = AsyncMock(return_value=page)
        first = await self.fetch('history', compact=True)
        self.assertEqual(first['turns'], page['turns'])
        hints = dict(compact=True, revision=first['revision'])
        same = await self.fetch('history', **hints)
        self.assertTrue(same['unchanged'])
        self.assertNotIn('turns', same)
        page['turns'][0]['items'][0]['text'] = '二'
        self.assertEqual((await self.fetch('history', **hints))['turns'], page['turns'])
        self.assertEqual(await self.fetch('history'), page)

    async def test_compression_and_nonblocking_reads(self):
        async with self.b.lock:
            for op in ('state', 'overview'):
                await asyncio.wait_for(self.fetch(op), 2)
        headers = self.headers | {'Accept-Encoding': 'gzip'}
        r = await self.client.post('/api/state', json={'id': 'a'}, headers=headers)
        self.assertEqual(r.headers['Content-Encoding'], 'gzip')
        self.assertEqual((await r.json())['diff'], self.chat.diff)
        js = await self.client.get('/app.js', headers=headers)
        self.assertEqual(js.headers['Content-Encoding'], 'gzip')
        self.assertIn('function poll()', await js.text())
        old = await self.client.get('/app.js', headers=self.headers)
        self.assertNotIn('Content-Encoding', old.headers)
        self.assertEqual(await old.read(), await js.read())
