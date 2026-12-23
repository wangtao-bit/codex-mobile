"""Read-only access to ordinary files for a paired phone."""

import asyncio
import hashlib
import heapq
import os
import re
import secrets
import stat
import subprocess
import time
import zipfile
import zlib
from collections import OrderedDict
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote
from xml.etree import ElementTree

from aiohttp import web

from bridge import Problem

FOLDERS = ('桌面', 'Desktop', '文档', 'Documents', '下载', 'Downloads', '视频',
           'Videos', '图片', 'Pictures', '音乐', 'Music', 'Codex/Mobile')
MEDIA = {
    'jpg': 'image/jpeg', 'jpeg': 'image/jpeg', 'png': 'image/png',
    'gif': 'image/gif', 'webp': 'image/webp', 'avif': 'image/avif',
    'mp4': 'video/mp4', 'm4v': 'video/mp4', 'webm': 'video/webm',
    'mov': 'video/quicktime', 'mp3': 'audio/mpeg', 'ogg': 'audio/ogg',
    'wav': 'audio/wav', 'm4a': 'audio/mp4', 'flac': 'audio/flac',
}
PRIVATE = {'signing', 'id_rsa', 'id_ed25519', 'id_ecdsa', 'id_dsa', 'credentials',
           'credentials.json', 'auth.json', 'pairing.txt', 'secrets.json',
           'shadow', 'gshadow', 'device.sha256', 'cookies', 'cookies.sqlite',
           'login data', 'keyrings', 'system-connections', 'private-keys-v1.d'}
SOURCE_DOTS = {'.gitignore', '.gitattributes', '.editorconfig', '.github', '.vscode',
               '.clang-format', '.clang-tidy', '.dockerignore', '.prettierrc'}
EXCLUDED = (Path('/proc'), Path('/sys'), Path('/dev'), Path('/run'),
            Path(__file__).resolve().parent / 'work')
SHORTCUTS = {Path('/media'): '外接设备', Path('/mnt'): '挂载目录', Path('/tmp'): '临时文件'}
KEY_TYPES = ('.key', '.pem', '.p12', '.pfx', '.jks', '.keystore', '.kdbx', '.gpg')
PAGE = 100
TEXT_LIMIT = 256 * 1024
PDF_LIMIT = 64 * 1024 * 1024
DIR_FLAGS = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY


def visible(name):
    return (isinstance(name, str) and 0 < len(name) <= 255 and name.isprintable()
            and (not name.startswith('.') or name in SOURCE_DOTS)
            and '/' not in name and '\\' not in name
            and name.casefold() not in PRIVATE and not name.casefold().endswith(KEY_TYPES))


def allowed(path):
    return (path.anchor == '/' and all(visible(n) for n in path.parts[1:])
            and not any(path.is_relative_to(base) for base in EXCLUDED))


def roots(bridge):
    home = Path.home()
    locations = [(home, str(home)), (Path('/'), '/ · 只读')]
    locations.extend((home / n, '常用目录') for n in FOLDERS)
    locations.extend((path, str(path)) for path in SHORTCUTS)
    for p in bridge.projects:
        locations.extend((Path(r), '项目 · ' + p['name']) for r in bridge.roots(p))
    result = {}
    for path, group in locations:
        if allowed(path):
            key = hashlib.sha256(os.fsencode(path)).hexdigest()[:24]
            result.setdefault(key, (path, group))
    return result


@contextmanager
def directory(path):
    # Keep every lookup relative to a verified, open parent, including the root.
    fd = os.open('/', DIR_FLAGS)
    try:
        for name in path.parts[1:]:
            child = os.open(name, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def regular(st):
    # The kernel enforces read permissions at open time, including group/ACL access.
    return stat.S_ISREG(st.st_mode) and st.st_nlink == 1


def open_file(path):
    with directory(path.parent) as parent:
        info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        if not regular(info):
            raise OSError
        fd = os.open(path.name, os.O_NOFOLLOW | os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY,
                     dir_fd=parent)
        stream = os.fdopen(fd, 'rb')
        try:
            current = os.fstat(fd)
            if not regular(current) or not os.path.samestat(info, current):
                raise OSError
            return stream, current
        except BaseException:
            stream.close()
            raise


def entries(fd, path, query):
    with os.scandir(fd) as items:
        for item in items:
            name = item.name
            if query not in name.casefold() or not allowed(path / name):
                continue
            try:
                st = item.stat(follow_symlinks=False)
            except OSError:
                continue
            folder = stat.S_ISDIR(st.st_mode)
            if (folder or regular(st)) and os.access(name, os.R_OK | (os.X_OK if folder else 0),
                                                      dir_fd=fd, follow_symlinks=False):
                yield {'name': name, 'folder': folder, 'size': st.st_size,
                       'updated': int(st.st_mtime)}


def listing(locations, data):
    root = data.get('root')
    if root is None:
        items = []
        titles = {**SHORTCUTS, Path.home(): '主目录', Path('/'): '文件系统'}
        for key, (path, group) in locations.items():
            try:
                with directory(path):
                    title = titles.get(path, path.name)
                    items.append({'name': title, 'root': key, 'group': group,
                                  'folder': True})
            except OSError:
                continue
        return {'items': items, 'home': str(Path.home())}
    path = resolve(locations, data)
    offset, query = data.get('offset', 0), data.get('query', '')
    if (type(offset) is not int or not 0 <= offset <= 100000
            or not isinstance(query, str) or len(query) > 255):
        raise Problem('请缩小搜索范围')
    with directory(path) as fd:
        items = heapq.nsmallest(offset + PAGE + 1, entries(fd, path, query.casefold()),
                                key=lambda i: (not i['folder'], i['name'].casefold(), i['name']))
    return {'items': items[offset:offset + PAGE], 'more': len(items) > offset + PAGE}


def resolve(locations, data):
    key, parts = data.get('root'), data.get('parts', [])
    if (not isinstance(key, str) or key not in locations or not isinstance(parts, list)
            or len(parts) > 256 or not all(visible(n) for n in parts)):
        raise Problem('目录不可访问，请返回电脑文件')
    path = locations[key][0].joinpath(*parts)
    if not allowed(path):
        raise Problem('目录不可访问')
    return path


def document(stream, ext, size):
    # No Office automation, macro execution, external resources or archive extraction.
    if ext == 'docx' and size <= 16 * 1024 * 1024:
        with zipfile.ZipFile(stream) as archive:
            xml = archive.getinfo('word/document.xml')
            if xml.file_size > 2 * 1024 * 1024:
                return None
            raw = archive.read(xml).decode('utf-8')
            if '<!DOCTYPE' in raw or '\x00' in raw:
                return None
            doc = ElementTree.fromstring(raw)
            ns = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
            return '\n'.join(''.join(t.text or '' for t in p.iter(ns+'t'))
                             for p in doc.iter(ns+'p'))[:TEXT_LIMIT]
    if ext == 'pdf' and size <= PDF_LIMIT:
        cmd = ['/usr/bin/prlimit', '--as=402653184', '--cpu=3', '--',
               '/usr/bin/pdftotext', '-f', '1', '-l', '5', '-enc', 'UTF-8', '-', '-']
        with subprocess.Popen(cmd, stdin=stream, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL) as proc:
            try:
                content = proc.stdout.read(TEXT_LIMIT)
            finally:
                if proc.poll() is None:
                    proc.kill()
            return content.decode('utf-8', 'replace').strip()
    return None


def fingerprint(st):
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def pdf_tool(stream, *args):
    # Poppler reads only the already verified descriptor. Never pass a client path.
    stream.seek(0)
    return subprocess.run(['/usr/bin/prlimit', '--as=402653184', '--cpu=5', '--', *args],
                          stdin=stream, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          env={'LC_ALL': 'C'}, timeout=8, check=True).stdout


def pdf_pages(stream):
    if not os.access('/usr/bin/pdftoppm', os.X_OK):
        return 0
    try:
        info = pdf_tool(stream, '/usr/bin/pdfinfo', '-')
        match = re.search(rb'^Pages:[ \t]+([0-9]{1,7})$', info, re.M)
        return int(match[1]) if match else 0
    except (OSError, subprocess.SubprocessError):
        return 0
    finally:
        stream.seek(0)


def pdf_image(stream, page):
    image = pdf_tool(stream, '/usr/bin/pdftoppm', '-singlefile', '-f', page, '-l', page,
                     '-scale-to', '1720', '-jpeg', '-jpegopt', 'quality=89', '-')
    if not image.startswith(b'\xff\xd8'):
        raise OSError('PDF page unavailable')
    return image


def inspect_file(path, page_view=False):
    stream, st = open_file(path)
    with stream:
        ext = path.suffix.lower()[1:]
        mime = MEDIA.get(ext, '')
        result = {'size': st.st_size, 'kind': mime.partition('/')[0] or 'binary'}
        if page_view and ext == 'pdf' and st.st_size <= PDF_LIMIT:
            pages = pdf_pages(stream)
            if pages:
                return dict(result, kind='pdf', pages=pages), fingerprint(st), mime
        if ext in ('docx', 'pdf'):
            try:
                text = document(stream, ext, st.st_size)
                if text:
                    result.update(kind='document', text=text)
            except (OSError, ValueError, KeyError, RuntimeError, zipfile.BadZipFile, zlib.error,
                    ElementTree.ParseError, EOFError):
                pass  # Unsupported or encrypted documents can still be downloaded.
        elif not mime:
            raw = stream.read(TEXT_LIMIT)
            if b'\0' not in raw:
                text = raw.decode('utf-8-sig', 'replace')
                if text.count('\ufffd') <= len(text) // 100 + 1:
                    result.update(kind='text', text=text, truncated=st.st_size > len(raw))
        return result, fingerprint(st), mime


class ComputerFiles:
    def __init__(self, bridge):
        self.bridge = bridge
        self.selected = OrderedDict()
        self.slots = asyncio.Semaphore(3)

    async def action(self, op, data):
        async with self.slots:
            locations = roots(self.bridge)
            try:
                if op == 'files':
                    return await asyncio.to_thread(listing, locations, data)
                path = resolve(locations, data)
                if not data.get('parts'):
                    raise Problem('请选择文件')
                result, identity, mime = await asyncio.to_thread(
                    inspect_file, path, data.get('pageView') is True)
            except OSError:
                raise Problem('文件已移动或无权读取，请刷新目录') from None
            token = secrets.token_hex(20)
            self.selected[token] = (time.monotonic(), data, identity, mime, result.get('pages', 0))
            if len(self.selected) > 128:
                self.selected.popitem(last=False)
            return dict(result, token=token)

    async def transfer(self, req, pair, headers):
        if not pair.authorized(req):
            return web.Response(status=401)
        if req.headers.get('Sec-Fetch-Site', 'same-origin') not in ('same-origin', 'none'):
            return web.Response(status=403)
        item = self.selected.get(req.match_info['token'])
        if not item or time.monotonic() - item[0] > 12 * 3600:
            return web.Response(status=404)
        _, data, identity, mime, pages = item
        preview = req.match_info['mode'] == 'preview'
        if preview and not mime and not pages:
            return web.Response(status=404)
        try:
            path = resolve(roots(self.bridge), data)
            stream, st = await asyncio.to_thread(open_file, path)
        except (OSError, Problem):
            return web.Response(status=404)
        with stream:
            if fingerprint(st) != identity:
                return web.Response(status=409)
            if preview and pages:
                page = req.query.get('page', '')
                if not re.fullmatch('[1-9][0-9]{0,6}', page) or int(page) > pages:
                    return web.Response(status=404)
                async with self.slots:
                    if not pair.authorized(req):
                        return web.Response(status=401)
                    try:
                        image = await asyncio.to_thread(pdf_image, stream, page)
                    except (OSError, subprocess.SubprocessError):
                        return web.Response(status=422)
                    if not pair.authorized(req):
                        return web.Response(status=401)
                    if fingerprint(os.fstat(stream.fileno())) != identity:
                        return web.Response(status=409)
                    return web.Response(body=image, content_type='image/jpeg', headers=headers)
            size = st.st_size
            try:
                span = req.http_range
            except ValueError:
                span = slice(size, size)
            start, stop, _ = span.indices(size)
            partial = 'Range' in req.headers
            if partial and (start >= stop or req.headers['Range'] in ('bytes=-0', 'bytes=-')):
                return web.Response(status=416, headers={'Content-Range': f'bytes */{size}'})
            resp = web.StreamResponse(status=206 if partial else 200, headers=headers)
            resp.headers['Accept-Ranges'] = 'bytes'
            resp.headers['Cross-Origin-Resource-Policy'] = 'same-origin'
            resp.content_type = mime if preview else 'application/octet-stream'
            if not preview:
                resp.headers['Content-Disposition'] = "attachment; filename*=UTF-8''" + quote(path.name)
            if partial:
                resp.headers['Content-Range'] = f'bytes {start}-{stop-1}/{size}'
            resp.content_length = remaining = stop - start
            await resp.prepare(req)
            if req.method != 'HEAD':
                stream.seek(start)
                while remaining:
                    chunk = await asyncio.to_thread(stream.read, min(256 * 1024, remaining))
                    if not chunk or not pair.authorized(req):
                        req.transport.close()
                        return resp
                    await resp.write(chunk)
                    remaining -= len(chunk)
            await resp.write_eof()
            return resp
