"""Publish a trusted web bundle on Ubuntu, without restarting the bridge."""

import argparse
import ctypes
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile

ROOT = Path(__file__).resolve().parent
MANIFEST = "app.webmanifest"
FILES = (
    "index.html",
    "app.js",
    "rich.js",
    "style.css",
    "sw.js",
    "markdown-it.min.js",
    "purify.min.js",
    "cjk.min.js",
    "katex.min.js",
    "horizon.png",
    "icon-192.png",
    "icon-512.png",
)


def version_key(value):
    if not re.fullmatch(r"(?:0|[1-9][0-9]{0,3})(?:\.(?:0|[1-9][0-9]{0,3})){2}", value):
        raise ValueError("版本号应为三段数字，如 3.1.1")
    return tuple(map(int, value.split(".")))


def digests(folder):
    return {
        ("/" if name == "index.html" else "/" + name): hashlib.sha256(
            (folder / name).read_bytes()
        ).hexdigest()
        for name in FILES
    }


def build(source, dest, version, notes):
    version_key(version)
    if not notes.strip() or len(notes.encode("utf-16-le")) > 1000:
        raise ValueError("请提供简短的更新说明（最多 500 个 UTF-16 单元）")
    for name in (*FILES, MANIFEST):
        path = source / name
        if path.is_symlink() or not path.is_file() or not path.stat().st_size:
            raise ValueError(f"缺少有效的网页文件：{name}")
        shutil.copyfile(path, dest / name)
    for name, pattern, replacement in [
        (
            "index.html",
            r'<meta name="codex-version" content="[0-9.]+"',
            f'<meta name="codex-version" content="{version}"',
        ),
        ("sw.js", r'"codex-shell-[0-9.]+"', f'"codex-shell-{version}"'),
    ]:
        path = dest / name
        text, count = re.subn(pattern, replacement, path.read_text())
        if count != 1:
            raise ValueError(f"{name} 中的版本标识缺失或重复")
        path.write_text(text)
    manifest = json.loads((dest / MANIFEST).read_text())
    manifest["codex"] = {
        "version": version,
        "notes": notes.strip(),
        "sha256": digests(dest),
    }
    (dest / MANIFEST).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    )


def publish(root, source, version, notes):
    live, work = root / "web", root / "work"
    work.mkdir(exist_ok=True)
    if live.is_symlink() or not live.is_dir():
        raise ValueError("web 必须是本机目录")
    with (work / "publish.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        current = (
            json.loads((live / MANIFEST).read_text())
            .get("codex", {})
            .get("version", "3.0.0")
        )
        if version_key(version) <= version_key(current):
            raise ValueError(f"新版本必须高于 {current}")
        # RENAME_EXCHANGE keeps both directories intact, including any local edits.
        stage = Path(tempfile.mkdtemp(dir=work, prefix=f"web-before-{version}-"))
        try:
            build(source, stage, version, notes)
            exchange = ctypes.CDLL(None, use_errno=True).renameat2
            if exchange(-100, os.fsencode(stage), -100, os.fsencode(live), 2):
                err = ctypes.get_errno()
                raise OSError(err, os.strerror(err))
        except Exception:
            shutil.rmtree(stage)
            raise
        return stage


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="已测试的新 web 目录")
    parser.add_argument("version", help="新的网页版本号，例如 3.1.1")
    parser.add_argument("notes", help="在手机上显示的更新说明")
    args = parser.parse_args()
    try:
        previous = publish(ROOT, args.source, args.version, args.notes)
    except (ValueError, OSError, AttributeError) as exc:
        parser.error(str(exc))
    print(f"已发布网页 {args.version}。上一版保留在 {previous}")
