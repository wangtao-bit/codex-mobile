"""Dual-client turn exclusion, notification order and mobile controls."""
import asyncio
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import WSMsgType
from bridge import Bridge, Problem, Session
from shared_cli import Link, use_shared_server
from mobile_service import desktop_status


class DesktopChecks(unittest.TestCase):
    def test_desktop_startup_stays_with_packaged_cli(self):
        start = ['-c', 'features.code_mode_host=true', 'app-server']
        self.assertTrue(use_shared_server(start + ['--analytics-default-enabled', '-c', 'features.statsig_gates=true']))
        self.assertTrue(use_shared_server(['app-server', '--stdio']))
        for flags in (['--startup-oauth', '--startup-client-info', '{}'],
                      ['--print-startup-config'], ['--startup-sign-out'],
                      ['--listen=stdio://'], ['daemon', 'version']):
            self.assertFalse(use_shared_server(start + flags))
        self.assertFalse(use_shared_server(['exec-server']))

    def test_detect_independent_desktop_even_with_launcher_installed(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(Path, 'home', return_value=Path(folder)):
            proc = Path(folder) / 'proc'
            adapter = Path(__file__).resolve().parents[1] / 'shared_cli.py'
            with self.assertRaisesRegex(Problem, '启动器未配置'):
                desktop_status(proc)
            launcher = Path(folder) / '.local/share/applications/chatgpt.desktop'
            launcher.parent.mkdir(parents=True)
            launcher.write_text(f'Exec=/usr/bin/env "CODEX_CLI_PATH={adapter}" /usr/bin/chatgpt %U\n')
            (proc / '1').mkdir(parents=True)
            (proc / '1/exe').symlink_to('/usr/lib/chatgpt/ChatGPT')
            worker = proc / '2'
            worker.mkdir()
            (worker / 'comm').write_text('codex\n')
            (worker / 'status').write_text('PPid:\t1\n')
            (worker / 'cmdline').write_bytes(b'codex\0app-server\0--startup-oauth\0')
            self.assertIn('暂未检测', desktop_status(proc))
            (worker / 'cmdline').write_bytes(b'codex\0app-server\0')
            with self.assertRaisesRegex(Problem, '独立运行'):
                desktop_status(proc)
            (worker / 'comm').write_text('shared_cli.py\n')
            (worker / 'cmdline').write_bytes(b'python3\0' + bytes(adapter) + b'\0app-server\0')
            self.assertIn('正在使用共享', desktop_status(proc))


class Socket:
    def __init__(self):
        self.frames = []
        self.send_str = AsyncMock()

    async def __aiter__(self):
        while self.frames:
            yield SimpleNamespace(type=WSMsgType.TEXT, data=json.dumps(self.frames.pop(0)))


def start(tid='a', method='turn/start', key=1):
    return json.dumps(dict(id=key, method=method, params=dict(threadId=tid)))


def result(key=1):
    return dict(id=key, result=dict(turn=dict(id='turn', status='inProgress')))


def end(turn='turn'):
    return dict(method='turn/completed', params=dict(threadId='a', turn=dict(id=turn)))


class SharedChecks(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.a, self.b = (Link(Socket(), Path(folder.name)) for _ in range(2))
        for link in (self.a, self.b):
            link.idle = AsyncMock(return_value=True)
            link.emit = AsyncMock()
            self.addCleanup(self.unlock, link)

    def unlock(self, link):
        for tid in list(link.held):
            link.release(tid)

    async def test_competing_clients_and_parallel_threads(self):
        a, b = self.a, self.b
        await asyncio.gather(a.forward(start()), b.forward(start()))
        self.assertEqual(a.ws.send_str.await_count + b.ws.send_str.await_count, 1)
        winner, other = (a,b) if a.held else (b,a)
        self.assertIn('正在回复', other.emit.await_args.args[0])
        await other.forward(start('b', key=2))
        await other.forward(start(method='thread/settings/update', key=3))
        self.assertEqual(other.ws.send_str.await_count, 1)
        winner.ws.frames.extend([result(), end('old')])
        await winner.receive()
        self.assertIn('a', winner.held)
        winner.ws.frames.append(end())
        await winner.receive()
        await other.forward(start())
        self.assertEqual(set(other.held), {'a','b'})

    async def test_early_completion_error_and_profile_unlock(self):
        a = self.a
        for method, messages in [
            ('turn/start', [end(), result()]),
            ('turn/start', [dict(id=1, error={'code': -1})]),
            ('thread/settings/update', [dict(id=1, result={})]),
        ]:
            await a.forward(start(method=method))
            a.ws.frames.extend(messages)
            await a.receive()
            self.assertFalse(a.held or a.pending or a.early)

    async def test_reconnect_or_steer_denied(self):
        a = self.a
        a.idle.return_value = False
        await a.forward(start())
        await a.forward(start(method='turn/steer'))
        self.assertFalse(a.held)
        self.assertEqual(a.emit.await_count, 2)
        a.ws.send_str.assert_not_awaited()

    async def test_desktop_busy_and_end(self):
        b = Bridge('./shared_cli.py')
        b.known['a'] = {'cwd': '/demo'}
        chat = b.sessions['a'] = Session()
        b.rpc, b.write = AsyncMock(), Mock()
        b.event('turn/started', dict(threadId='a', turn=dict(id='t')))
        self.assertTrue(b.state('a')['desktopTurn'])
        for op in ('stop', 'send', 'force', 'release'):
            with self.assertRaises(Problem):
                await b.action(op, dict(id='a', text='test', turn='t'))
        b.ask(dict(method='item/commandExecution/requestApproval', id=1,
                   params=dict(threadId='a', turnId='t', command='test')))
        b.write.assert_not_called()
        b.rpc.assert_not_awaited()
        b.event('turn/completed',dict(threadId='a',turn=dict(id='t')))
        self.assertFalse(chat.desktop_turn or chat.active)
        self.assertEqual(b.overview()[0]['finished'], 't')
        b.event('thread/settings/updated', dict(threadId='a',threadSettings={}))
        self.assertEqual(chat.access, 'unknown')
        with self.assertRaisesRegex(Problem,'权限未确认'):
            await b.action('send',dict(id='a',text='test'))
