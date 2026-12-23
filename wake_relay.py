"""Run on a separate, always-on Linux machine behind private Tailscale Serve."""

import argparse
import asyncio
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import time

from aiohttp import web


PAGE = '''<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>唤醒电脑 · Codex Mobile</title>
<style>body{margin:0;background:#f1f5fa;color:#16253c;font:16px system-ui;display:grid;min-height:95svh;place-items:center}
main{background:white;margin:20px;padding:26px;border-radius:24px;max-width:23rem;box-shadow:0 12px 40px #1c446410}
small{color:#215bc7;font-weight:700}h1{font-size:25px}p{line-height:1.65;color:#526178}button{background:#1854cf;border:0;border-radius:14px;padding:15px;width:100%;color:white;font:600 17px system-ui}</style>
<main><small>Codex Mobile · 私网唤醒</small><h1>唤醒电脑</h1><p role="status">{message}</p>
<form method="post" action="/wake"><button>发送唤醒请求</button></form>
<p>把本页添加到手机主屏幕。电脑挂起后，仍可从这里唤醒。</p></main></html>'''


def magic_packet(mac):
    if not re.fullmatch(r'(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}', mac):
        raise ValueError('需要有线网卡的 MAC 地址')
    target = bytes.fromhex(mac.replace(':', ''))
    if not any(target) or target[0] & 1:
        raise ValueError('需要单播 MAC 地址')
    return b'\xff' * 6 + target * 16


def send_magic(packet):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.settimeout(1)
        sock.sendto(packet, ('255.255.255.255', 9))


def make_relay(host, login, mac):
    packet = magic_packet(mac)
    last_sent = -float('inf')
    app = web.Application(client_max_size=1024)

    async def handle(req):
        nonlocal last_sent
        # Only Serve can reach this private Unix socket. Reject duplicate fields.
        for field, expected in [('Host', 'localhost'), ('X-Forwarded-Host', host),
                                ('X-Forwarded-Proto', 'https'), ('Tailscale-User-Login', login)]:
            if not expected or req.headers.getall(field, []) != [expected]:
                raise web.HTTPForbidden()
        message = '请确认电脑已接通电源和网线。点击下方按钮，向指定电脑发送局域网唤醒包。'
        status = 200
        if req.method == 'POST':
            if req.headers.getall('Origin', []) != ['https://' + host]:
                raise web.HTTPForbidden()
            if time.monotonic() - last_sent < 10:
                status, message = 429, '请先等 10 秒，再查看电脑是否已上线。'
            else:
                last_sent = time.monotonic()
                try:
                    await asyncio.to_thread(send_magic, packet)
                    message = '唤醒包已发出。请稍等片刻，回到 Codex Mobile 确认电脑是否已上线。'
                except OSError:
                    status, message = 503, '未能发送，请检查唤醒设备的局域网连接。'
        return web.Response(text=PAGE.replace('{message}', message), content_type='text/html',
                            status=status, headers={'Cache-Control': 'no-store',
                            'Content-Security-Policy': "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"})

    app.router.add_get('/', handle)
    app.router.add_post('/wake', handle)
    return app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mac', help='目标电脑有线网卡的 MAC 地址')
    args = parser.parse_args()
    os.umask(0o077)
    folder = Path('/run/user') / str(os.getuid()) / 'codex-wake'
    folder.mkdir(mode=0o700, exist_ok=True)
    if folder.is_symlink() or folder.stat().st_uid != os.getuid():
        raise SystemExit('请检查运行目录')
    folder.chmod(0o700)
    status = json.loads(subprocess.check_output(['tailscale', 'status', '--json'], timeout=8))
    node = status['Self']
    name = node['DNSName'].rstrip('.')
    login = status['User'][str(node['UserID'])]['LoginName']
    if not login or node.get('Tags') or name not in (status.get('CertDomains') or []):
        raise SystemExit('请使用本人账号的无标签设备，并开启 Tailscale HTTPS')
    web.run_app(make_relay(name + ':8744', login, args.mac),
                path=str(folder / 'wake.sock'), access_log=None)


if __name__ == '__main__':
    main()
