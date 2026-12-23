"""Stream paired phone attachments to a private folder for one chat message."""

import asyncio
import json
import os
import re
import secrets
from contextlib import ExitStack
from pathlib import Path

from aiohttp import BodyPartReader

from bridge import MAX_PHOTOS, MAX_UPLOAD, Problem
from computer_files import DIR_FLAGS, directory, visible

MAX_FILES_BYTES = 64 * 1024 * 1024
MAX_PAYLOAD = MAX_UPLOAD * 4 // 3 + 256 * 1024
MAX_BODY = MAX_FILES_BYTES + MAX_PAYLOAD + 64 * 1024


async def part(reader, name):
    field = await reader.next()
    if (not isinstance(field, BodyPartReader) or field.name != name
            or "Content-Transfer-Encoding" in field.headers or "Content-Encoding" in field.headers):
        raise Problem("附件格式有误，请重新选择")
    return field


def filenames(data):
    specs = data.pop("attachments", None)
    images = data.get("images", [])
    if (not isinstance(specs, list) or not specs or not isinstance(images, list)
            or len(specs) + len(images) > MAX_PHOTOS):
        raise Problem("图片和文件每次合计最多 6 个")
    names = {}
    total = 0
    for spec in specs:
        if not isinstance(spec, dict):
            raise Problem("附件信息无效")
        name, size = spec.get("name"), spec.get("size")
        if isinstance(name, str):
            name = name.strip(" ")
        if (not visible(name) or name.startswith(".") or not name.strip()
                or len(os.fsencode(name)) > 240):
            raise Problem("文件名过长或不适合上传，请检查后重试")
        if type(size) is not int or size < 0:
            raise Problem("附件大小无效")
        total += size
        if total > MAX_FILES_BYTES:
            raise Problem("文件合计不能超过 64 MiB，请分批发送")
        # Keep the generated Markdown link literal and unambiguous.
        name = re.sub(r'[<>%`#&:]', "_", name)
        path = Path(name)
        index = 1
        while name in names:
            index += 1
            name = f"{path.stem} ({index}){path.suffix}"
        names[name] = size
    return names


class Upload(ExitStack):
    """Only keep files once the turn is accepted or its outcome is uncertain."""

    def __init__(self):
        super().__init__()
        self.keep = False
        self.paths = []

    def _discard(self, fn, name, parent):
        if not self.keep:
            fn(name, dir_fd=parent)

    def _folder(self):
        base = Path.home()
        parent = self.enter_context(directory(base))
        for name in ("Codex", "Mobile", "Attachments"):
            try:
                os.mkdir(name, 0o700, dir_fd=parent)
            except FileExistsError:
                pass
            parent = os.open(name, DIR_FLAGS, dir_fd=parent)
            self.callback(os.close, parent)
            base /= name
        batch = secrets.token_hex(10)
        os.mkdir(batch, 0o700, dir_fd=parent)
        self.callback(self._discard, os.rmdir, batch, parent)
        fd = os.open(batch, DIR_FLAGS, dir_fd=parent)
        self.callback(os.close, fd)
        return base / batch, fd

    async def read(self, req, bridge):
        reader = await req.multipart()
        meta = await part(reader, "message")
        raw = bytearray()
        while block := await meta.read_chunk(65536):
            raw.extend(block)
            if len(raw) > MAX_PAYLOAD:
                raise Problem("文字或图片过大")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise Problem("参数错误")
        tid = data.get("id")
        if not isinstance(tid, str) or tid not in bridge.sessions:
            raise Problem("请先加入这个会话")
        specs = filenames(data)
        folder, parent = self._folder()
        for name, remaining in specs.items():
            field = await part(reader, "file")
            fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                         0o600, dir_fd=parent)
            self.callback(self._discard, os.unlink, name, parent)
            with os.fdopen(fd, "wb") as out:
                while block := await field.read_chunk(256 * 1024):
                    remaining -= len(block)
                    if remaining < 0:
                        raise Problem("文件大小与选择时不一致，请重新选择")
                    await asyncio.to_thread(out.write, block)
            if remaining:
                raise Problem("文件上传不完整，请重新选择")
            self.paths.append(folder / name)
        if await reader.next() is not None:
            raise Problem("附件数量与选择时不一致")
        return data

    def message(self):
        lines = ["手机附件（电脑本地文件）"]
        for path in self.paths:
            label = re.sub(r'([\[\]*_$~])', r'\\\1', path.name)
            lines.append(f"- [{label}](<{path}>)")
        return "\n".join(lines)
