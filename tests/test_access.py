"""Session-scoped access settings. No live accounts or commands."""

import asyncio
import unittest
from unittest.mock import AsyncMock, call, patch

from bridge import Bridge, Problem, RpcRejected, Session


class AccessChecks(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.b = Bridge('unused')
        for tid in ('a', 'b'):
            self.b.sessions[tid] = Session()
            self.b.known[tid] = {'id': tid, 'cwd': '/demo'}
        self.b.rpc = AsyncMock(side_effect=self.reply)
        self.override = {}

    def reply(self, method, args):
        if method == 'thread/unsubscribe':
            return {}
        if method == 'turn/start':
            return {'turn': {'id': '1', 'status': 'inProgress'}}
        self.assertEqual(method, 'thread/settings/update')
        profile = args['permissions']
        sandbox = {
            ':read-only': 'readOnly',
            ':workspace': 'workspaceWrite',
            ':danger-full-access': 'dangerFullAccess',
        }[profile]
        effective = {
            'cwd': '/demo',
            'sandboxPolicy': {'type': sandbox, 'networkAccess': False},
            'activePermissionProfile': {'id': profile},
            'approvalPolicy': args['approvalPolicy'],
            'approvalsReviewer': args['approvalsReviewer'],
        }
        event = {'threadId': args['threadId'], 'threadSettings': effective | self.override}
        if sandbox == 'workspaceWrite':
            asyncio.get_running_loop().call_soon(self.b.event, 'thread/settings/updated', event)
        else:
            self.b.event('thread/settings/updated', event)
        return {}

    async def select(self, mode, **extra):
        return await self.b.action(
            'access', {'id': 'a', 'mode': mode, 'previous': self.b.state('a')['access']} | extra
        )

    async def test_effective_profiles_and_isolation(self):
        for mode, profile, policy, reviewer in [
            ('read', ':read-only', 'never', 'user'),
            ('auto', ':workspace', 'on-request', 'auto_review'),
            ('full', ':danger-full-access', 'never', 'user'),
            ('default', ':workspace', 'on-request', 'user'),
        ]:
            state = await self.select(mode, confirmed=True, sandbox='other', cwd='/')
            self.assertEqual(state['access'], mode)
            self.assertEqual(self.b.state('b')['access'], 'default')
            self.b.rpc.assert_awaited_with(
                'thread/settings/update',
                {
                    'threadId': 'a',
                    'permissions': profile,
                    'approvalPolicy': policy,
                    'approvalsReviewer': reviewer,
                },
            )

    async def test_confirmation_and_validation(self):
        for mode in ('auto', 'full', None, [], 'custom', ':danger-full-access'):
            with self.assertRaises(Problem):
                await self.select(mode, confirmed=1)
        with self.assertRaises(Problem):
            await self.select('read', previous='full')
        del self.b.sessions['a']
        with self.assertRaises(Problem):
            await self.select('full', confirmed=True)
        self.b.rpc.assert_not_awaited()

    async def test_no_switch_while_running_or_pending(self):
        chat = self.b.sessions['a']
        chat.active = 'turn'
        with self.assertRaises(Problem):
            await self.select('full', confirmed=True)
        chat.active = None
        chat.approvals['x'] = (1, {})
        with self.assertRaises(Problem):
            await self.select('read')
        self.b.rpc.assert_not_awaited()

    async def test_stale_client_cannot_send(self):
        await self.select('full', confirmed=True)
        for extra in ({}, {'access': 'default'}, {'access': 'auto'}):
            with self.assertRaises(Problem):
                await self.b.action('send', {'id': 'a', 'text': 'hello'} | extra)
        self.b.rpc.assert_awaited_once()
        await self.b.action('send', {'id': 'a', 'text': 'hello', 'access': 'full'})
        self.assertEqual(self.b.state('a')['active'], '1')

    async def test_unverified_changes_block_sends_until_reconfirmed(self):
        for change in (
            {'cwd': '/'},
            {'approvalPolicy': 'on-request'},
            {'sandboxPolicy': {'type': 'readOnly', 'networkAccess': True}},
            {'activePermissionProfile': None},
            {'approvalsReviewer': 'auto_review'},
        ):
            self.override = change
            with self.assertRaises(Problem):
                await self.select('read')
            self.assertEqual(self.b.state('a')['access'], 'unknown')
            with self.assertRaises(Problem):
                await self.b.action('send', {'id': 'a', 'access': 'unknown', 'text': 'hello'})
        self.override = {}
        await self.select('default')
        self.assertEqual(self.b.state('a')['access'], 'default')

    async def test_release_resets_elevated_access(self):
        await self.select('auto', confirmed=True)
        await self.b.action('release', {'id': 'a'})
        reset, release = self.b.rpc.await_args_list[-2:]
        self.assertEqual(reset.args[1]['approvalsReviewer'], 'user')
        self.assertEqual(reset.args[1]['permissions'], ':workspace')
        self.assertEqual(release.args[0], 'thread/unsubscribe')
        self.assertIsNone(self.b.state('a')['access'])

    async def test_rejection_differs_from_lost_response(self):
        await self.select('read')
        self.b.rpc.side_effect = RpcRejected('not allowed')
        with self.assertRaises(Problem):
            await self.select('auto', confirmed=True)
        self.assertEqual(self.b.state('a')['access'], 'read')
        self.b.rpc.side_effect = Problem('response lost')
        with self.assertRaises(Problem):
            await self.select('full', confirmed=True)
        self.assertEqual(self.b.state('a')['access'], 'unknown')


@patch('bridge.ACCESS_NOTICE_WAIT', 0.001)
class AccessReadbackChecks(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.b = Bridge('./shared_cli.py')
        self.b.known['a'] = {'id': 'a', 'cwd': '/demo'}
        self.chat = self.b.sessions['a'] = Session(access='unknown')
        self.thread = {'id': 'a', 'cwd': '/demo', 'status': {'type': 'idle'}}
        self.live = {
            'thread': self.thread,
            'cwd': '/demo',
            'sandbox': {'type': 'dangerFullAccess'},
            'activePermissionProfile': {'id': ':danger-full-access'},
            'approvalPolicy': 'never',
            'approvalsReviewer': 'user',
        }
        self.b.rpc = AsyncMock(side_effect=self.reply)

    def reply(self, method, args):
        if method == 'thread/settings/update':
            return {}  # no notification when the desktop already uses the selected profile
        if method == 'thread/read':
            return {'thread': self.thread}
        if method == 'thread/resume':
            return self.live
        self.assertEqual(method, 'turn/start')
        return {'turn': {'id': '1', 'status': 'inProgress'}}

    async def confirm(self):
        return await self.b.action(
            'access', {'id': 'a', 'mode': 'full', 'previous': self.chat.access, 'confirmed': True}
        )

    async def assert_blocked(self):
        with self.assertRaises(Problem):
            await self.confirm()
        self.assertEqual(self.chat.access, 'unknown')
        self.assertIsNone(self.chat.access_update)
        self.assertFalse(self.chat.access_reports)
        with self.assertRaisesRegex(Problem, '权限未确认'):
            await self.b.action('send', {'id': 'a', 'text': 'hello', 'access': 'full'})

    async def test_same_as_desktop_requires_confirmation_then_allows_send(self):
        with self.assertRaises(Problem):
            await self.b.action('access', {'id': 'a', 'mode': 'full', 'previous': 'unknown'})
        self.b.rpc.assert_not_awaited()
        self.assertEqual((await self.confirm())['access'], 'full')
        self.assertEqual(
            self.b.rpc.await_args_list[1:],
            [
                call('thread/read', {'threadId': 'a', 'includeTurns': False}),
                call('thread/resume', {'threadId': 'a', 'excludeTurns': True}),
            ],
        )
        state = await self.b.action('send', {'id': 'a', 'text': 'hello', 'access': 'full'})
        self.assertEqual(state['active'], '1')
        self.assertEqual(self.b.rpc.await_args.args[1]['permissions'], ':danger-full-access')

    async def test_do_not_resume_inactive_busy_or_unrelated_thread(self):
        for change in (
            {'id': 'b'},
            {'cwd': '/other'},
            {'status': {'type': 'active'}},
            {'status': {'type': 'notLoaded'}},
            {'status': None},
        ):
            self.b.rpc.reset_mock()
            self.b.rpc.side_effect = [{}, {'thread': self.thread | change}]
            await self.assert_blocked()
            self.assertEqual(self.b.rpc.await_count, 2)

    async def test_readback_must_match_thread_and_all_settings(self):
        for change in (
            {'thread': self.thread | {'id': 'b'}},
            {'thread': None},
            {'thread': self.thread | {'status': {'type': 'active'}}},
            {'thread': self.thread | {'cwd': '/other'}},
            {'cwd': '/other'},
            {'sandbox': {'type': 'readOnly'}},
            {'sandbox': None},
            {'activePermissionProfile': None},
            {'approvalPolicy': 'on-request'},
            {'approvalsReviewer': 'auto_review'},
        ):
            self.b.rpc.side_effect = [{}, {'thread': self.thread}, self.live | change]
            await self.assert_blocked()

    async def test_rejected_or_timed_out_readback_never_restores_old_access(self):
        for error in (RpcRejected('unavailable'), Problem('disconnected'), asyncio.TimeoutError()):
            self.chat.access = 'default'
            self.b.rpc.side_effect = [{}, {'thread': self.thread}, error]
            await self.assert_blocked()

    async def test_conflicting_notification_during_readback(self):
        def race(method, args):
            if method == 'thread/resume':
                self.b.event('thread/settings/updated', {'threadId': 'a', 'threadSettings': {}})
            return self.reply(method, args)

        self.b.rpc.side_effect = race
        await self.assert_blocked()
        self.b.rpc.side_effect = self.reply
        self.assertEqual((await self.confirm())['access'], 'full')
        self.b.event('thread/settings/updated', {'threadId': 'a', 'threadSettings': {}})
        self.assertEqual(self.chat.access, 'unknown')

    async def test_desktop_start_during_readback(self):
        def race(method, args):
            if method == 'thread/resume':
                self.b.event('turn/started', {'threadId': 'a', 'turn': {'id': 'desktop'}})
            return self.reply(method, args)

        self.b.rpc.side_effect = race
        await self.assert_blocked()
        self.assertTrue(self.chat.desktop_turn)
