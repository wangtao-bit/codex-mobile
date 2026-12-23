"""Wake tests use synthetic network devices. No wake packets leave the tests."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer
from server import wake_info
from wake_relay import magic_packet, make_relay

MAC = '02:12:34:56:78:90'
HOST = 'home.example.ts.net:8744'


class WakeTests(unittest.IsolatedAsyncioTestCase):
    def test_packets(self):
        self.assertEqual(magic_packet(MAC), b'\xff' * 6 + bytes.fromhex('021234567890') * 16)
        for bad in ['', 'ff:ff:ff:ff:ff:ff', '01:02:03:04:05:06', '00:00:00:00:00:00']:
            with self.assertRaises(ValueError):
                magic_packet(bad)

    def test_os_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / 'node'
            for name in ('eth0', 'wifi', 'off'):
                dev = root / name
                (dev / 'device/power').mkdir(parents=True)
                (dev / 'device/power/wakeup').write_text('disabled' if name == 'off' else 'enabled')
                (dev / 'type').write_text('1')
                (dev / 'address').write_text(MAC)
                (dev / 'carrier').write_text('1')
            (root / 'wifi/wireless').mkdir()
            def read():
                return wake_info('pc.example.ts.net:8743', root, cfg)
            self.assertEqual(read(), {'devices': [{'name': 'eth0', 'mac': MAC, 'connected': True}]})
            for invalid in ['pc', 'outside.invalid', 'home/other', 'router:80', '-bad']:
                cfg.write_text(invalid)
                self.assertNotIn('url', read())
            cfg.write_text('home\n')
            self.assertEqual(read()['url'], 'https://' + HOST + '/')
            self.assertNotIn('url', wake_info('localhost', root, cfg))

    async def test_private_fixed_target(self):
        headers = {'Host': 'localhost', 'X-Forwarded-Host': HOST, 'X-Forwarded-Proto': 'https',
                   'Tailscale-User-Login': 'owner', 'Origin': 'https://' + HOST}
        async with TestClient(TestServer(make_relay(HOST, 'owner', MAC))) as client:
            with patch('wake_relay.send_magic') as send:
                self.assertEqual((await client.get('/')).status, 403)
                page = await client.get('/', headers=headers)
                self.assertEqual(page.status, 200)
                self.assertIn('发送唤醒请求', await page.text())
                for key in headers:
                    bad = headers | {key: 'wrong'}
                    self.assertEqual((await client.post('/wake', headers=bad)).status, 403)
                send.assert_not_called()
                result = await client.post('/wake', headers=headers, data={'mac': 'ignored'})
                self.assertIn('唤醒包已发出', await result.text())
                self.assertEqual((await client.post('/wake', headers=headers)).status, 429)
                send.assert_called_once_with(magic_packet(MAC))

    async def test_network_error(self):
        headers = {'Host': 'localhost', 'X-Forwarded-Host': HOST, 'X-Forwarded-Proto': 'https',
                   'Tailscale-User-Login': 'owner', 'Origin': 'https://' + HOST}
        async with TestClient(TestServer(make_relay(HOST, 'owner', MAC))) as client:
            with patch('wake_relay.send_magic', side_effect=OSError):
                self.assertEqual((await client.post('/wake', headers=headers)).status, 503)
