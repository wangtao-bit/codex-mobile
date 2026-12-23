"""Independent mobile conversations, project assignment and metadata checks."""

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from bridge import Bridge, Problem, RpcRejected, Session


class MultiChecks(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        env = patch.dict(os.environ, HOME=tmp.name, CODEX_HOME=tmp.name + '/cfg')
        env.start()
        self.addCleanup(env.stop)
        self.root = self.home / 'project'
        self.root.mkdir()
        self.b = b = Bridge('unused')
        b.projects = [{'id': 'p', 'name': 'Demo', 'roots': [{'path': str(self.root)}]}]
        b.load_projects = AsyncMock()
        b.write = Mock()
        b.rpc = AsyncMock(side_effect=self.reply)
        self.serial = 0

    def reply(self, method, params):
        tid = params.get('threadId')
        if method == 'config/read':
            return {'config': {}}
        if method in ('thread/start', 'thread/resume'):
            self.serial += 1
            return {
                'thread': {'id': tid or str(self.serial), 'cwd': params['cwd'],
                           'updatedAt': 1, 'projectId': params.get('projectId')},
                'cwd': params['cwd'], 'sandbox': {'type': 'workspaceWrite', 'networkAccess': False},
                'activePermissionProfile': {'id': ':workspace'}, 'approvalsReviewer': 'user',
                'approvalPolicy': 'on-request',
            }
        if method == 'turn/start':
            return {'turn': {'id': 'turn-' + tid, 'status': 'inProgress'}}
        if method == 'thread/metadata/update':
            return {'thread': {'id': tid, 'projectId': params['projectId'] or None}}
        if method in ('thread/list', 'thread/turns/list'):
            return {'data': []}
        if method in ('thread/name/set', 'thread/unsubscribe', 'turn/interrupt'):
            return {}
        self.fail(method)

    async def test_list_follows_current_provider_after_switch(self):
        b = self.b
        b.rpc.side_effect = [
            {'config': {'model_provider': 'previous'}}, {'data': []},
            {'config': {'model_provider': 'openai'}}, {'data': [], 'nextCursor': 'more'},
            {'config': {'model_provider': 'openai'}}, {'data': []},
        ]
        for cursor, provider in [(None, 'previous'), (None, 'openai'), ('more', 'openai')]:
            await b.action('list', {'cursor': cursor, 'modelProviders': []})
            method, params = b.rpc.await_args.args
            self.assertEqual(method, 'thread/list')
            self.assertEqual(params['modelProviders'], [provider])
            self.assertEqual(params['cursor'], cursor)

    async def test_list_keeps_server_default_without_provider(self):
        for reply in [RpcRejected('unsupported'), {'config': {'model_provider': ''}}]:
            self.b.rpc.side_effect = [reply, {'data': []}]
            await self.b.action('list', {})
            method, params = self.b.rpc.await_args.args
            self.assertEqual(method, 'thread/list')
            self.assertNotIn('modelProviders', params)

    async def test_parallel_turns(self):
        b = self.b
        for tid in ('a', 'b'):
            b.known[tid] = {'id': tid, 'cwd': str(self.root)}
            b.sessions[tid] = Session(models={tid: {'images': True, 'efforts': []}})
        await asyncio.gather(*(b.action('send', {'id': t, 'model': t, 'text': t})
                               for t in ('a', 'b')))
        for tid in ('a', 'b'):
            p = dict(threadId=tid, turnId='turn-' + tid, itemId='same', delta=tid)
            b.event('item/agentMessage/delta', p)
            b.event('turn/diff/updated', dict(p, diff=tid))
            b.ask({'id': tid, 'method': 'item/commandExecution/requestApproval',
                   'params': dict(p, command='echo ' + tid)})
        for tid in ('a', 'b'):
            s = b.state(tid)
            self.assertEqual(s['settings']['model'], tid)
            self.assertEqual(s['live'][0]['text'], tid)
            self.assertEqual(s['diff'], tid)
            self.assertEqual(s['approvals'][0]['detail'], 'echo ' + tid)
        key = b.state('a')['approvals'][0]['id']
        with self.assertRaises(Problem):
            await b.action('approve', dict(id='b', key=key, decision='accept'))
        b.write.assert_not_called()
        await b.action('approve', dict(id='a', key=key, decision='decline'))
        with self.assertRaises(Problem):
            await b.action('stop', dict(id='a', turn='turn-b'))
        await b.action('stop', dict(id='a', turn='turn-a'))
        b.rpc.assert_awaited_with('turn/interrupt', dict(threadId='a', turnId='turn-a'))
        b.event('turn/completed', dict(threadId='a', turn={'id': 'turn-a'}))
        await b.action('release', {'id': 'a'})
        self.assertIsNone(b.state('a')['owned'])
        self.assertEqual(b.state('b')['active'], 'turn-b')
        self.assertEqual(len(b.state('b')['approvals']), 1)
        self.assertEqual(len(b.overview()), 1)

    async def test_create_take_and_list_unmaterialized(self):
        b = self.b
        one = await b.action('create', {'projectId': 'p'})
        await b.action('send', {'id': one['id'], 'text': 'one'})
        two = await b.action('new', {'id': one['id']})
        self.assertEqual(one['cwd'], two['cwd'])
        b.known['third'] = {'id': 'third', 'cwd': str(self.root)}
        await b.action('take', {'id': 'third', 'confirmed': True})
        with self.assertRaises(Problem):
            await b.action('take', {'id': 'third', 'confirmed': True})
        page = await b.action('list', {})
        self.assertEqual(len(page['rows']), 3)
        self.assertEqual(len(page['sessions']), 3)
        self.assertEqual(page['active'], 'turn-1')
        self.assertEqual(page['projects'][0]['roots'], [str(self.root)])

    async def test_projectless_and_move(self):
        b = self.b
        a, c = [await b.action('create', {'projectId': ''}) for _ in range(2)]
        self.assertNotEqual(a['cwd'], c['cwd'])
        cwd = a['cwd']
        self.assertTrue(Path(cwd).is_relative_to(self.home / 'Codex/Mobile'))
        b.projects[0]['roots'].append({'path': str(self.home / 'Codex')})
        b.classify([a])
        self.assertIsNone(a['projectId'])
        for pid in ('p', ''):
            await b.action('move', {'id': a['id'], 'projectId': pid})
            b.classify([a])
            self.assertEqual(a['projectId'], pid or None)
            self.assertEqual(a['cwd'], cwd)
        self.assertTrue(b.marker(a['id']).exists())
        self.assertTrue(b.marker(c['id']).exists())

    async def test_reject_unknown_project_and_root(self):
        b = self.b
        for args in ({}, {'projectId': 'bad'}, {'projectId': 'p', 'root': '/tmp'}):
            with self.assertRaises(Problem):
                await b.action('create', args)
        b.rpc.assert_not_awaited()

    async def test_rename_and_validation(self):
        b = self.b
        t = await b.action('create', {'projectId': 'p'})
        for name in ('', '  ', 'x\ny', 'x' * 121, None):
            with self.assertRaises(Problem):
                await b.action('rename', dict(id=t['id'], name=name))
        await b.action('rename', dict(id=t['id'], name='  新标题 👨‍💻  '))
        self.assertEqual(t['name'], '新标题 👨‍💻')
        with self.assertRaises(Problem):
            await b.action('move', dict(id=t['id'], projectId='unknown'))
        self.assertEqual(t['projectId'], 'p')

    async def test_duplicate_returned_id_does_not_unsubscribe(self):
        b = self.b
        t = await b.action('create', {'projectId': 'p'})
        chat = b.sessions[t['id']]
        self.serial = 0
        with self.assertRaises(Problem):
            await b.action('create', {'projectId': 'p'})
        self.assertIs(b.sessions[t['id']], chat)
        self.assertEqual(b.rpc.await_count, 2)
