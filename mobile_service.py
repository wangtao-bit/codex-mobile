"""Local-only controls for the user service. Never print pairing codes to journald."""

import asyncio
import ipaddress
import os
import re
import socket
import sys
from pathlib import Path

from bridge import Problem


def runtime():
    return Path(f"/run/user/{os.getuid()}/codex-mobile")


def state_file():
    return Path.home() / ".local/state/codex-mobile/device.sha256"


def desktop_status(proc=Path("/proc")):
    """Check the menu entry and actual desktop worker separately from phone pairing."""
    adapter = Path(__file__).resolve().with_name("shared_cli.py")
    launcher = Path.home() / ".local/share/applications/chatgpt.desktop"
    try:
        lines = launcher.read_text().splitlines()
    except (OSError, UnicodeError):
        lines = []
    if f'Exec=/usr/bin/env "CODEX_CLI_PATH={adapter}" /usr/bin/chatgpt %U' not in lines:
        raise Problem("桌面共享启动器未配置，请运行 bash setup-shared.sh --launcher-only")
    shared = False
    for task in proc.glob("[0-9]*"):
        try:
            if task.stat().st_uid != os.getuid():
                continue
            if (task / "comm").read_text().strip() not in ("codex", "shared_cli.py"):
                continue
            parent = (task / "status").read_text().split("PPid:", 1)[1].split()[0]
            if (proc / parent / "exe").readlink() != Path("/usr/lib/chatgpt/ChatGPT"):
                continue
            args = (task / "cmdline").read_bytes().split(b"\0")
            if b"app-server" not in args or any(a.startswith(b"--startup-") for a in args):
                continue
            if os.fsencode(adapter) not in args:
                raise Problem("桌面正在独立运行，等任务结束后退出 ChatGPT，再从应用菜单打开")
            shared = True
        except (OSError, IndexError, UnicodeError):
            continue  # A process may exit during inspection.
    return "桌面正在使用共享启动器" if shared else "共享启动器已配置，暂未检测到桌面会话进程"


def relay_host():
    path = Path.home() / ".config/codex-mobile/relay.env"
    if not path.is_file():
        raise Problem("请先运行 bash setup-remote.sh")
    from machines import node_number, port

    value = path.read_text().strip()
    node = re.fullmatch(r"RELAY_HOST=([a-z0-9.-]+)\nNODE_PORT=([0-9]{5})", value)
    if node:
        number = node_number(node[1])
        if number and node[2] == str(port(number)):
            return node[1]
        raise Problem("电脑编号与隧道端口不匹配")
    match = re.fullmatch(r"RELAY_HOST=([0-9.]+)", value)
    try:
        if match and ipaddress.IPv4Address(match[1]).is_global:
            return match[1]
    except ValueError:
        pass
    raise Problem("relay.env 需要一个有效的公网 IPv4 地址")


def previous_host():
    try:
        name = (Path.home() / ".config/codex-mobile/previous-host").read_text().strip()
    except (OSError, UnicodeError):
        return None
    if re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+\.ts\.net", name):
        return name


def route_state(config, host, target):
    port = host.rsplit(":", 1)[1]

    def on_port(key):
        return key.endswith(":" + port)

    for foreground in (config.get("Foreground") or {}).values():
        if route_state(foreground, host, target) != "missing":
            return "conflict"
    if any(
        on_port(key) and enabled
        for key, enabled in (config.get("AllowFunnel") or {}).items()
    ):
        return "conflict"
    web = {
        key: value for key, value in (config.get("Web") or {}).items() if on_port(key)
    }
    listener = (config.get("TCP") or {}).get(port)
    if listener is None and not web:
        return "missing"
    if listener == {"HTTPS": True} and web == {
        host: {"Handlers": {"/": {"Proxy": target}}}
    }:
        return "ready"
    return "conflict"


def command(pair, op):
    if op == "revoke":
        pair.revoke()
        return "已撤销手机授权，旧配对码同时失效。"
    if op == "migrate" and pair.bound:
        pair.issue_code()
        return f"一次性迁移码：{pair.code[:5]} {pair.code[5:]}（5 分钟有效，新入口确认后旧授权才失效）"
    if op == "status" and pair.bound:
        return (
            "自有服务器" if pair.relay_bound else "旧入口 · 等待迁移"
        ) + " · 已绑定手机 · 长期有效"
    if op == "status":
        return "尚未绑定手机"
    if op in ("pair", "migrate"):
        if pair.bound:
            return "已绑定手机，无需重新配对。如需切换入口或换机，请运行 bash start.sh migrate。"
        pair.new_code()
        return (
            f"一次性配对码：{pair.code[:5]} {pair.code[5:]}（5 分钟有效，仅使用一次）"
        )
    return "未知操作"


async def control_server(pair, folder):
    async def handle(reader, writer):
        try:
            op = (await asyncio.wait_for(reader.readline(), 4)).decode("ascii").strip()
            reply = command(pair, op)
            writer.write((reply + "\n").encode())
            await writer.drain()
        except (ValueError, OSError, asyncio.TimeoutError):
            pass
        finally:
            writer.close()

    return await asyncio.start_unix_server(
        handle, path=folder / "control.sock", limit=64
    )


def local_command(op):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(4)
        s.connect(str(runtime() / "control.sock"))
        s.sendall((op + "\n").encode())
        reply = s.makefile("r", encoding="utf-8").readline().strip()
        if not reply:
            raise Problem("操作未确认，请检查服务状态。")
        print(reply)


if __name__ == "__main__":
    try:
        if sys.argv[1] == "desktop-status":
            print(desktop_status())
        else:
            local_command(sys.argv[1])
    except (OSError, Problem) as exc:
        sys.exit(f"后台服务尚未就绪：{exc}")
