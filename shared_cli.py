#!/usr/bin/python3 -B
"""Desktop/mobile stdio adapter to one local App Server. No TCP listener."""
import asyncio
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sys
import uuid

# Optional per-user dependencies used by the additional-computer installer.
_packages = Path.home() / ".local/lib/codex-mobile/packages"
if _packages.is_dir():
    sys.path.insert(0, str(_packages))

REAL = '/usr/lib/chatgpt/resources/codex'
LIMIT = 64 * 1024 * 1024
BUSY = '这条会话正在回复，请等本轮结束后再发送。可以先使用其他会话。'


class Link:
    def __init__(self, ws, folder):
        self.ws, self.folder = ws, folder
        self.pending = {}
        self.held = {}
        self.early = {}
        self.mobile = False
        self.checks = {}
        self.output = asyncio.Lock()

    async def emit(self, text):
        async with self.output:
            await asyncio.to_thread(sys.stdout.buffer.write, (text + '\n').encode())
            await asyncio.to_thread(sys.stdout.buffer.flush)

    async def reject(self, request, reason):
        if 'id' in request:
            await self.emit(json.dumps({'id': request['id'], 'error': {
                'code': -32000, 'message': reason}}, ensure_ascii=False))

    def release(self, tid):
        self.early.pop(tid, None)
        entry = self.held.pop(tid, None)
        if entry:
            entry[0].close()

    async def idle(self, tid):
        # Also covers a reconnect while the previous client is no longer alive.
        key = 'mobile-check-' + uuid.uuid4().hex
        future = self.checks[key] = asyncio.get_running_loop().create_future()
        try:
            await self.ws.send_json({'id': key, 'method': 'thread/read',
                                     'params': {'threadId': tid, 'includeTurns': False}})
            response = await asyncio.wait_for(future, 10)
            thread = (response.get('result') or {}).get('thread') or {}
            return thread.get('id') == tid and thread['status']['type'] == 'idle'
        except (asyncio.TimeoutError, KeyError):
            return False
        finally:
            self.checks.pop(key, None)

    async def forward(self, line):
        msg = json.loads(line)
        method = msg.get('method')
        if method == 'initialize':
            self.mobile = msg['params']['clientInfo']['name'] == 'codex_mobile_local'
        if method == 'turn/steer':
            # Only the connection which started this exact turn may respond.
            params = msg.get('params') or {}
            tid, turn = params.get('threadId'), params.get('expectedTurnId')
            if (not isinstance(tid, str) or not isinstance(turn, str) or not turn
                    or tid not in self.held or self.held[tid][1] != turn):
                return await self.reject(msg, BUSY)
        if method in ('turn/start', 'thread/settings/update'):
            tid = (msg.get('params') or {}).get('threadId')
            if not isinstance(tid, str) or not tid or 'id' not in msg:
                return await self.reject(msg, '会话信息无效，请刷新后再试')
            if tid in self.held:
                return await self.reject(msg, BUSY)
            path = self.folder / (hashlib.sha256(tid.encode()).hexdigest() + '.lock')
            handle = path.open('ab')
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                handle.close()
                return await self.reject(msg, BUSY)
            self.held[tid] = (handle, None)
            if not await self.idle(tid):
                self.release(tid)
                return await self.reject(msg, BUSY)
            self.pending[msg['id']] = (tid, method)
        await self.ws.send_str(line)

    async def receive(self):
        import aiohttp
        async for frame in self.ws:
            if frame.type != aiohttp.WSMsgType.TEXT:
                break
            msg = json.loads(frame.data)
            if 'method' not in msg and 'id' in msg:
                key = msg['id']
                if isinstance(key, str) and key.startswith('mobile-check-'):
                    future = self.checks.get(key)
                    if future and not future.done():
                        future.set_result(msg)
                    continue
                if key in self.pending:
                    tid, method = self.pending.pop(key)
                    turn = (msg.get('result') or {}).get('turn') or {}
                    if (method == 'turn/start' and turn.get('status') == 'inProgress'
                            and tid in self.held and self.early.pop(tid, None) != turn.get('id')):
                        self.held[tid] = (self.held[tid][0], turn['id'])
                    else:
                        self.release(tid)
            elif self.mobile and msg.get('method') == 'turn/started':
                params = msg['params']
                tid = params['threadId']
                if (tid, 'turn/start') not in self.pending.values() and (
                        tid not in self.held or self.held[tid][1] != params['turn']['id']):
                    params['externalTurn'] = True
                    await self.emit(json.dumps(msg, ensure_ascii=False))
                    continue
            elif msg.get('method') == 'turn/completed':
                params = msg['params']
                tid = params['threadId']
                if tid in self.held and self.held[tid][1] == params['turn']['id']:
                    self.release(tid)
                elif (tid, 'turn/start') in self.pending.values():
                    self.early[tid] = params['turn']['id']
            await self.emit(frame.data)

    async def send(self):
        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader(limit=LIMIT)
        await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
        async for line in reader:
            await self.forward(line.decode())

    async def run(self):
        tasks = [asyncio.create_task(f()) for f in (self.send, self.receive)]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for tid in list(self.held):
                self.release(tid)


async def main():
    import aiohttp
    folder = Path(os.environ.get('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}')) / 'codex-shared'
    sock = folder / 'app.sock'
    for _ in range(80):
        if sock.is_socket():
            break
        await asyncio.sleep(.1)
    info = folder.lstat()
    if folder.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise RuntimeError('共享服务目录权限异常')
    async with aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=str(sock))) as client:
        async with client.ws_connect('http://localhost/rpc', max_msg_size=LIMIT) as ws:
            await Link(ws, folder).run()


def use_shared_server(args):
    """Share the interactive server only. Desktop auth and policy use private stdio."""
    while len(args) >= 2 and args[0] in ('-c', '--config'):
        args = args[2:]
    if not args or args[0] != 'app-server' or (len(args) > 1 and not args[1].startswith('-')):
        return False
    return not any(
        arg.startswith('--startup-') or
        arg.split('=', 1)[0] in ('-h', '--help', '--version', '--print-startup-config', '--listen')
        for arg in args[1:]
    )


if __name__ == '__main__':
    if not use_shared_server(sys.argv[1:]):
        os.execv(REAL, [REAL, *sys.argv[1:]])
    asyncio.run(main())
