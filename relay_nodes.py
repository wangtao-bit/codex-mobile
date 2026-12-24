"""Provision extra routes on the existing Ubuntu relay. Invoked by manage-computers.sh."""
import fcntl
import json
import os
from pathlib import Path
import pwd
import shutil
import socket
import subprocess
import sys
import tempfile

from machines import CLOUD, PRIMARY_SOCKET, authorized, hostname, identify, port, routes

HOME = Path("/var/lib/codex-node")
DB = HOME / "machines.json"
KEYS = HOME / ".ssh/authorized_keys"
SSH = Path("/etc/ssh/sshd_config")
CFG = Path("/etc/codex-mobile-routing.cfg")
OVERRIDE = Path("/etc/systemd/system/codex-relay.service.d/50-computers.conf")
UNIT = """[Service]
ExecStart=
ExecStart=/usr/sbin/haproxy -db -f /etc/codex-mobile-routing.cfg
"""
LEGACY_RULES = """
# Codex Mobile additional computers
Match User codex-node
    AuthenticationMethods publickey
    MaxSessions 0
    PermitTTY no
    X11Forwarding no
    AllowAgentForwarding no
    AllowTcpForwarding remote
    AllowStreamLocalForwarding no
    GatewayPorts no
    PermitTunnel no
    ClientAliveInterval 10
    ClientAliveCountMax 3
"""
RULES = LEGACY_RULES + """    # Individual authorized keys restrict the exact loopback port.
    PermitListen 127.0.0.1:*
"""


def run(*args, **kw):
    return subprocess.run(args, check=True, **kw)


def output(*args):
    return subprocess.check_output(args, text=True).strip()


def replace(path, data, mode=0o600, group=0):
    if data is None:
        path.unlink(missing_ok=True)
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(data)
        os.fchown(f.fileno(), 0, group)
        os.fchmod(f.fileno(), mode)
    os.replace(f.name, path)


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def node_config(original):
    if RULES in original:
        return original
    if original.endswith(LEGACY_RULES):
        return original.removesuffix(LEGACY_RULES) + RULES
    require("Match User codex-node" not in original, "已有不同的电脑转发规则，未覆盖")
    return original + RULES


def verify_node_config():
    effective = output("/usr/sbin/sshd", "-T", "-C", "user=codex-node,host=localhost,addr=127.0.0.1")
    for setting in ("maxsessions 0", "allowtcpforwarding remote", "gatewayports no",
                    "allowstreamlocalforwarding no", "authenticationmethods publickey",
                    "permitlisten 127.0.0.1:*"):
        require(setting in effective.splitlines(), "转发限制未生效 " + setting)


def install():
    if not Path("/usr/sbin/haproxy").is_file():
        # Only the socket-activated codex-relay unit should run this binary.
        require(not Path("/etc/haproxy").exists(), "发现已有 HAProxy 配置，请先核对")
        run("systemctl", "mask", "--runtime", "haproxy.service")
        try:
            run("apt-get", "-y", "--no-install-recommends", "install", "haproxy",
                env=dict(os.environ, DEBIAN_FRONTEND="noninteractive"))
        finally:
            run("systemctl", "unmask", "--runtime", "haproxy.service")
    try:
        account = pwd.getpwnam("codex-node")
    except KeyError:
        require(not HOME.exists(), "已有同名目录，未覆盖")
        run("useradd", "-r", "-U", "-d", str(HOME), "-s", "/usr/sbin/nologin", "codex-node")
        account = pwd.getpwnam("codex-node")
    require(account.pw_dir == str(HOME) and account.pw_shell == "/usr/sbin/nologin",
            "同名账户已有其他用途，未覆盖")
    for directory in (HOME, KEYS.parent):
        require(not directory.is_symlink(), "请检查中转目录")
        run("install", "-d", "-m", "0750", "-o", "root", "-g", "codex-node", str(directory))
    original = SSH.read_text()
    updated = node_config(original)
    if updated != original:
        with tempfile.NamedTemporaryFile(prefix="sshd_config.before-nodes.", dir=SSH.parent, delete=False) as f:
            shutil.copyfile(SSH, f.name)
        try:
            SSH.write_text(updated)
            run("/usr/sbin/sshd", "-t")
            verify_node_config()
            run("systemctl", "reload", "ssh")
        except BaseException:
            SSH.write_text(original)
            raise
    else:
        verify_node_config()
    return account.pw_gid


def verify_original():
    # Keep TLS and the original certificate on the primary computer.
    run("curl", "-fsS", "--noproxy", "*", "--max-time", "10",
        "--connect-to", f"{CLOUD}:443:127.0.0.1:443", f"https://{CLOUD}/app.webmanifest",
        stdout=subprocess.DEVNULL)


def check_routes(keys, binary="/usr/sbin/haproxy"):
    # HAProxy validates inherited descriptors even with -c. Supply a temporary
    # listening socket instead of relying on systemd's production fd 3.
    with socket.socket() as sock, tempfile.NamedTemporaryFile("w") as check:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        check.write(routes(keys, listen=f"fd@{sock.fileno()}"))
        check.flush()
        run(binary, "-c", "-f", check.name, pass_fds=(sock.fileno(),))


def update(op, arg):
    keys = json.loads(DB.read_text()) if DB.is_file() else []
    if op == "list":
        for k in keys:
            print(identify(k), hostname(identify(k)))
        if not keys:
            print("尚未添加其他电脑")
        return
    require(not KEYS.exists() or KEYS.read_text() == authorized(keys), "转发公钥与登记表不一致，未覆盖")
    require(not OVERRIDE.exists() or OVERRIDE.read_text() == UNIT, "已有不同的服务配置")
    require(not CFG.exists() or CFG.read_text() == routes(keys), "已有不同的路由配置")
    require(PRIMARY_SOCKET in output("systemctl", "cat", "codex-relay.service"),
            "请先部署原电脑的中转入口")
    if op == "add":
        number = identify(arg)
        if arg in keys:
            install()
            print("已经登记", number)
            return
        require(not output("ss", "-H", "-ltn", f"sport = :{port(number)}"), "该端口已占用，请换一组新密钥")
        keys.append(arg)
    elif op == "remove":
        number = arg
        hostname(number)
        new = [k for k in keys if identify(k) != number]
        require(len(new) < len(keys), "没有找到这台电脑")
        keys = new
    else:
        raise SystemExit("未知操作")
    content = authorized(keys)
    config = routes(keys)
    primary_up = subprocess.run(["curl", "-fs", "--max-time", "4", "--noproxy", "*",
        "--connect-to", f"{CLOUD}:443:127.0.0.1:443", f"https://{CLOUD}/app.webmanifest"],
        stdout=subprocess.DEVNULL).returncode == 0
    group = install()
    OVERRIDE.parent.mkdir(exist_ok=True)
    group_relay = pwd.getpwnam("codex-relay").pw_gid
    paths = [(CFG, 0o640, group_relay), (OVERRIDE, 0o644, 0), (DB, 0o600, 0), (KEYS, 0o640, group)]
    previous = [(p, p.read_bytes() if p.exists() else None, m, g) for p, m, g in paths]
    check_routes(keys)
    try:
        replace(CFG, config.encode(), 0o640, group_relay)
        replace(OVERRIDE, UNIT.encode() if keys else None, 0o644)
        run("systemctl", "daemon-reload")
        run("systemctl", "restart", "codex-relay.service")
        run("systemctl", "is-active", "--quiet", "codex-relay.service")
        if primary_up:
            verify_original()
        replace(DB, json.dumps(keys).encode())
        replace(KEYS, content.encode(), 0o640, group)
    except BaseException:
        for entry in previous:
            replace(*entry)
        run("systemctl", "daemon-reload")
        run("systemctl", "restart", "codex-relay.service")
        raise
    print("已登记" if op == "add" else "已移除", number)


if __name__ == "__main__":
    require(os.geteuid() == 0, "请从原电脑运行 manage-computers.sh")
    os.umask(0o077)
    with open("/run/codex-node-registration.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        update(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "")
