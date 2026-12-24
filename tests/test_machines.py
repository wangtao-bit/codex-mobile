"""Independent origins, pairing and route selection, using disposable devices."""
import base64
import os
import tempfile
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch
from aiohttp.test_utils import TestClient, TestServer
from bridge import Bridge, Problem
from machines import authorized, hostname, identify, node_number, port, routes
from mobile_service import relay_host
from relay_nodes import LEGACY_RULES, RULES, node_config, verify_node_config
from server import COOKIE, Pairing, make_app


def key():
    return base64.b64encode(b"\0\0\0\x0bssh-ed25519\0\0\0\x20" + os.urandom(32)).decode()


class RelayForwarding(unittest.TestCase):
    def test_override_only_for_node(self):
        initial = "GatewayPorts no\nPermitListen none\n"
        expected = initial + RULES
        self.assertEqual(node_config(initial), expected)
        self.assertEqual(node_config(initial + LEGACY_RULES), expected)
        self.assertEqual(node_config(expected), expected)
        self.assertIn("PermitListen 127.0.0.1:*", RULES)
        with self.assertRaises(SystemExit):
            node_config(initial + "Match User codex-node\n    PermitListen none\n")

    def test_reject_inherited_deny_or_unrestricted_forwarding(self):
        options = ("maxsessions 0\nallowtcpforwarding remote\ngatewayports no\n"
                   "allowstreamlocalforwarding no\nauthenticationmethods publickey\n")
        with patch("relay_nodes.output", return_value=options + "permitlisten 127.0.0.1:*"):
            verify_node_config()
        for value in ("none", "any"):
            with patch("relay_nodes.output", return_value=options + "permitlisten " + value):
                with self.assertRaises(SystemExit):
                    verify_node_config()


class Computers(unittest.IsolatedAsyncioTestCase):
    def test_routes(self):
        k = key()
        n = identify(k)
        host = hostname(n)
        self.assertEqual(node_number(host), n)
        self.assertTrue(20000 <= port(n) <= 29999)
        self.assertIn(f'permitlisten="127.0.0.1:{port(n)}"', authorized([k]))
        self.assertIn(f'req.ssl_sni -i {host}', routes([k]))
        self.assertIn('default_backend original', routes([k]))
        with self.assertRaises(ValueError):
            routes([k, k])
        for bad in [k + '\n', k + 'x', 'a'*68, '', '123; id']:
            with self.assertRaises(ValueError):
                identify(bad)
        for bad in [host + '.example.com', 'localhost', host + ':443', host.upper()]:
            self.assertIsNone(node_number(bad))

    def test_node_config(self):
        with tempfile.TemporaryDirectory() as d, patch.object(Path, 'home', return_value=Path(d)):
            path = Path(d) / '.config/codex-mobile/relay.env'
            path.parent.mkdir(parents=True)
            host = hostname('123456789012')
            config = f'RELAY_HOST={host}\nNODE_PORT=29012'
            path.write_text(config)
            self.assertEqual(relay_host(), host)
            for bad in [config+'\nA=1',config[:-1]+'0',config.replace('sslip','malicious')]:
                path.write_text(bad)
                with self.assertRaises(Problem):
                    relay_host()

    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.nodes = []
        for n in ['000000000001','000000000002']:
            b = Bridge('unused')
            b.action = AsyncMock(return_value={'name': n})
            pair = Pairing(Path(tmp.name) / n / 'auth')
            pair.issue_code()
            host = hostname(n)
            client = TestClient(TestServer(make_app(b, pair, host, True, relay=True)))
            await client.start_server()
            self.addAsyncCleanup(client.close)
            h = {'Host': host,'Origin': 'https://'+host}
            r = await client.post('/api/pair', headers=h, json={'code':pair.code})
            token = r.cookies[COOKIE]
            self.assertFalse(token['domain'])
            self.assertTrue(token['httponly'] and token['secure'])
            h['Cookie'] = COOKIE+'='+token.value
            info = await client.post('/api/info', headers=h, json={})
            self.assertEqual(info.status,200)
            self.nodes.append((client,h,b))

    async def test_pairs_are_independent(self):
        (a, ha, ba), (b, hb, bb) = self.nodes
        for path in ['/api/send','/api/approve','/api/history','/api/logout','/api/file']:
            payload = {'id':'same-thread'}
            for change, expected in [('Cookie',401), ('Origin',403), ('Host',403)]:
                r = await b.post(path, headers=hb|{change:ha[change]}, json=payload)
                self.assertEqual(r.status,expected)
        for path in ['/files/download/'+'a'*40, '/picture/'+'a'*40]:
            r = await b.get(path, headers=hb|{'Cookie':ha['Cookie']})
            self.assertEqual(r.status,401)
        bb.action.assert_not_awaited()
        r = await b.post('/api/send', headers=hb, json={'id':'same-thread','text':'B'})
        self.assertEqual(r.status,200)
        bb.action.assert_awaited_once_with('send',{'id':'same-thread','text':'B'})
        ba.action.assert_not_awaited()
        self.assertEqual((await a.post('/api/logout', headers=ha,json={})).status,200)
        self.assertEqual((await a.post('/api/list',headers=ha,json={})).status,401)
        self.assertEqual((await b.post('/api/list',headers=hb,json={})).status,200)
