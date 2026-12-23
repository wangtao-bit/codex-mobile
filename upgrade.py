"""One-time local migration. Never stop an unknown service or discard edits."""

import hashlib
import os
from pathlib import Path
import select
import signal
import subprocess
import sys

from bridge import Problem

OLD = Path.home() / "codex/2026-12-12/new-chat/outputs/codex-mobile"
EXPECTED = "0d0a1493b8abe47539565ec22606dcbe573f7ea56e0c0f3d1d683867f45fae6b"


def fingerprint(folder):
    check = hashlib.sha256()
    for path in sorted(folder.rglob("*")):
        if path.is_symlink():
            return None
        if path.is_dir():
            continue
        if not path.is_file():
            return None
        check.update(os.fsencode(path.relative_to(folder)) + b"\0")
        check.update(hashlib.sha256(path.read_bytes()).digest())
    return check.hexdigest()


def confirm_switch():
    if not OLD.exists():
        return False
    if (
        OLD.resolve() != OLD
        or OLD == Path(__file__).resolve().parent
        or fingerprint(OLD) != EXPECTED
    ):
        raise Problem(
            "旧目录内容已改变，未自动停止或清理。请保留改动，手动停止旧版后用 bash start.sh。"
        )
    if not sys.stdin.isatty():
        raise Problem("请在 Ubuntu 交互终端运行升级。")
    print(
        "新版证书和会话接口已就绪。切换会停止旧版、撤销配对，并在新版监听成功后将以下目录移到回收站：",
        OLD,
        flush=True,
    )
    if (
        input("请先等手机任务结束并交还会话；确认后输入 yes，其他输入取消：")
        .strip()
        .lower()
        != "yes"
    ):
        raise Problem("已取消升级，未更改旧版。")
    # Only act on the previously verified, still-running v2 instance.
    pid = 1430387
    proc = Path("/proc") / str(pid)
    try:
        fd = os.pidfd_open(pid)
    except ProcessLookupError:
        return True
    try:
        if (
            proc.stat().st_uid != os.getuid()
            or (proc / "cwd").resolve() != OLD
            or (proc / "cmdline").read_bytes().split(b"\0")
            != [b"python3", b"-B", b"server.py", b"--app", b""]
        ):
            return True  # A reused PID is never signaled. The port bind checks for a running server.
        signal.pidfd_send_signal(fd, signal.SIGTERM)
        poll = select.poll()
        poll.register(fd, select.POLLIN)
        if not poll.poll(15000):
            raise Problem("旧服务尚未退出，已保留旧目录。请稍后重试。")
    except (FileNotFoundError, ProcessLookupError):
        pass
    finally:
        os.close(fd)
    return True


def retire():
    try:
        if OLD.resolve() != OLD or fingerprint(OLD) != EXPECTED:
            raise ValueError("目录内容发生变化")
        subprocess.run(["gio", "trash", "--", str(OLD)], timeout=10, check=True)
        print("旧版已移到回收站。")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"新版已启动，旧目录未自动清理：{exc}")
