"""Exercise the real request handlers with a temporary home and in-memory HTTP writer."""

import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from aiohttp.test_utils import make_mocked_request

from bridge import Bridge
from computer_files import TEXT_LIMIT
from server import COOKIE, Pairing, make_app


class FileTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        async def inline(fn, *args):
            return fn(*args)

        worker = patch('computer_files.asyncio.to_thread', inline)
        worker.start()
        self.addCleanup(worker.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        patcher = patch.object(Path, 'home', return_value=home)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.folder = home / '文档'
        self.folder.mkdir()
        self.project = home / '开发'
        self.project.mkdir()
        self.bridge = Bridge('unused')
        self.bridge.projects = [{'name': '测试', 'roots': [{'path': str(d)} for d in
                                 [self.project, home, Path('/'), home / '.private']]}]
        self.pair = Pairing()
        self.pair.pair(self.pair.code)
        self.headers = {'Host': 'localhost', 'Origin': 'https://localhost',
                        'Content-Type': 'application/json', 'Cookie': COOKIE + '=' + self.pair.session}
        self.app = make_app(self.bridge, self.pair, 'localhost')
        self.app.freeze()
        result = await self.post('files', {})
        self.roots = {d['name']: d['root'] for d in result['items']}
        self.assertTrue({'文档', '开发', '主目录', '文件系统'} <= self.roots.keys())
        self.assertNotIn('.private', self.roots)
        self.assertEqual(result['home'], str(home))
        self.root = self.roots['文档']

    async def post(self, op, data, status=200, **headers):
        req = make_mocked_request('POST', '/api/' + op, headers=self.headers | headers, app=self.app)
        req._read_bytes = json.dumps(data).encode()
        resp = await self.app._handle(req)
        self.assertEqual(resp.status, status)
        return json.loads(resp.body) if resp.body else None

    async def get(self, url, status=200, **headers):
        req = make_mocked_request('GET', url, headers=self.headers | headers, app=self.app)
        resp = await self.app._handle(req)
        self.assertEqual(resp.status, status)
        self.assertEqual(resp.headers['Cache-Control'], 'no-store')
        body = b''.join(c.args[0] for c in req.writer.write.call_args_list)
        return resp, body

    def at(self, *parts):
        return {'root': self.root, 'parts': list(parts)}

    async def test_home_and_filesystem(self):
        home = self.folder.parent
        for name in ('论文 1.md', '未登记项目/代码.py', '未登记项目/.gitignore'):
            path = home / name
            path.parent.mkdir(exist_ok=True)
            path.write_text('内容')
            for title, base in [('主目录', home), ('文件系统', Path('/'))]:
                data = {'root': self.roots[title], 'parts': list(path.relative_to(base).parts)}
                self.assertEqual((await self.post('file', data))['text'], '内容')
        if os.getuid() != 0 and Path('/etc/issue').is_file():
            data = {'root': self.roots['文件系统'], 'parts': ['etc', 'issue']}
            self.assertIn('text', await self.post('file', data))

    async def test_protected_paths_from_filesystem(self):
        for name in ['proc', 'dev', 'sys', 'run', 'etc/shadow', 'home/wt/.ssh',
                     'tmp/../proc', 'tmp/.env', 'tmp/auth.json', 'tmp/device.sha256',
                     str(Path(__file__).resolve().parents[1] / 'work').lstrip('/')]:
            data = {'root': self.roots['文件系统'], 'parts': name.split('/')}
            for op in ('files', 'file'):
                await self.post(op, data, 409)

    async def test_pdf_pages_and_download(self):
        path = self.folder / '设计.pdf'
        path.write_bytes(b'%PDF-test')
        data = self.at(path.name)
        with patch('computer_files.document', return_value='old'):
            self.assertEqual((await self.post('file', data))['kind'], 'document')
            with patch('computer_files.pdf_pages', return_value=0):
                self.assertEqual((await self.post('file', dict(data, pageView=True)))['text'], 'old')
        with patch('computer_files.pdf_pages', return_value=30):
            result = await self.post('file', dict(data, pageView=True))
        self.assertEqual((result['kind'], result['pages']), ('pdf', 30))
        url = '/files/preview/' + result['token'] + '?page='
        await self.get(url + '1', 401, Cookie='')
        await self.get(url + '1', 403, **{'Sec-Fetch-Site': 'cross-site'})
        for page in ('', '0', '31', '-1', '1.2', 'a', '0001', '10000000'):
            await self.get(url + page, 404)
        with patch('computer_files.pdf_image', return_value=b'jpeg') as render:
            for page in ('1', '30'):
                resp, _ = await self.get(url + page)
                self.assertEqual(resp.content_type, 'image/jpeg')
                self.assertEqual(resp.body, b'jpeg')
                self.assertEqual(render.call_args.args[1], page)
        with patch('computer_files.pdf_image', side_effect=OSError):
            await self.get(url + '1', 422)
        _, body = await self.get('/files/download/' + result['token'])
        self.assertEqual(body, path.read_bytes())
        path.write_bytes(b'changed')
        await self.get(url + '1', 409)
        self.pair.revoke()
        await self.get(url + '1', 401)

    async def test_auth_and_scope(self):
        await self.post('files', {}, 401, Cookie='')
        await self.post('file', {}, 403, Origin='https://other.invalid')
        await self.post('files', {'root': '/etc'}, 409)
        (self.folder / 'link').symlink_to(self.project)
        (self.project / 'file').write_text('private')
        (self.folder / 'alias').hardlink_to(self.project / 'file')
        os.mkfifo(self.folder / 'pipe')
        for name in ['.env', 'private.pem', 'key.p12', 'credentials.json']:
            (self.folder / name).write_text('private')
        for name in ['link', '..', '../开发', '/etc', '.env', 'private.pem', 'key.p12', 'pipe', 'alias']:
            with self.subTest(name=name):
                await self.post('file', self.at(name), 409)
        await self.post('files', self.at('link'), 409)
        await self.post('file', self.at('link', 'file'), 409)
        self.assertEqual((await self.post('files', self.at()))['items'], [])

    async def test_search_and_paging(self):
        for n in range(102):
            (self.folder / f'a{n:03}.py').touch()
        (self.folder / '代码').mkdir()
        first = await self.post('files', self.at())
        self.assertTrue(first['more'])
        self.assertEqual(first['items'][0]['name'], '代码')
        last = await self.post('files', dict(self.at(), offset=100))
        self.assertEqual(len(last['items']), 3)
        found = await self.post('files', dict(self.at(), query='A101'))
        self.assertEqual(found['items'][0]['name'], 'a101.py')

    async def test_code_and_binary(self):
        name = '图 # 1.html'
        data = b'<script>0</script>' + b'a' * (TEXT_LIMIT * 3)
        (self.folder / name).write_bytes(data)
        preview = await self.post('file', self.at(name))
        self.assertTrue(preview['truncated'])
        self.assertEqual(len(preview['text']), TEXT_LIMIT)
        token = preview['token']
        await self.get('/files/preview/' + token, 404)
        resp, downloaded = await self.get('/files/download/' + token)
        self.assertIn('%23', resp.headers['Content-Disposition'])
        self.assertEqual(resp.content_type, 'application/octet-stream')
        self.assertEqual(downloaded, data)
        for name, value in [('empty', b''), ('file.zip', b'\0abc')]:
            (self.folder / name).write_bytes(value)
            result = await self.post('file', self.at(name))
            _, downloaded = await self.get('/files/download/' + result['token'])
            self.assertEqual(downloaded, value)

    async def test_video_download_and_revocation(self):
        (self.folder / '录像.mp4').write_bytes(b'0123456789')
        result = await self.post('file', self.at('录像.mp4'))
        self.assertEqual(result['kind'], 'video')
        url = '/files/preview/' + result['token']
        await self.get(url, 401, Cookie='')
        await self.get(url, 403, **{'Sec-Fetch-Site': 'cross-site'})
        resp, body = await self.get(url, 206, Range='bytes=2-5')
        self.assertEqual(resp.headers['Content-Range'], 'bytes 2-5/10')
        self.assertEqual(resp.content_type, 'video/mp4')
        self.assertEqual(body, b'2345')
        for span in ['bytes=-3', 'bytes=7-']:
            self.assertEqual((await self.get(url, 206, Range=span))[1], b'789')
        for span in ['bytes=-0', 'bytes=10-', 'bytes=3-1', 'bad']:
            await self.get(url, 416, Range=span)
        self.pair.revoke()
        await self.get(url, 401)
        await self.get('/files/download/' + result['token'], 401)

    async def test_changed_file_or_link(self):
        target = self.folder / 'file.py'
        target.write_text('one')
        url = '/files/download/' + (await self.post('file', self.at(target.name)))['token']
        target.write_text('changed')
        await self.get(url, 409)
        target.unlink()
        target.symlink_to(self.project / 'other')
        await self.get(url, 404)

    async def test_word(self):
        with zipfile.ZipFile(self.folder / '通知.docx', 'w') as z:
            z.writestr('word/document.xml', '<w:p xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:r><w:t>文档内容</w:t></w:r></w:p>')
        result = await self.post('file', self.at('通知.docx'))
        self.assertEqual(result['text'], '文档内容')
