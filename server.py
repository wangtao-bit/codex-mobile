#!/usr/bin/env python3
"""HTTPS front end. Only this process sees the App Server's stdio."""

import argparse
import asyncio
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import shutil
import signal
import socket
import ssl
import subprocess
import tempfile
import time
from pathlib import Path

import sys
# Optional per-user dependencies used by the additional-computer installer.
_packages = Path.home() / ".local/lib/codex-mobile/packages"
if _packages.is_dir():
    sys.path.insert(0, str(_packages))

from aiohttp import web

from bridge import Bridge, Problem, WriterBusy
from computer_files import ComputerFiles
from mobile_uploads import Upload, MAX_BODY, MAX_PAYLOAD

ROOT = Path(__file__).resolve().parent
BINARY = "/usr/lib/chatgpt/resources/codex"
COOKIE = "__Host-codexMobile"
TTL = 12 * 3600
TAILNET = ipaddress.IPv4Network("100.64.0.0/10")
TS_DEVICE = "tailscale0"
PUBLIC_ASSET = web.RequestKey("public_asset", bool)


def wire_json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def revision(value):
    return hashlib.blake2s(wire_json(value).encode(), digest_size=12).hexdigest()


def history_view(page, data, *, expand=False):
    """Use the same boundaries as appendTurn. Re-read and validate on expansion."""
    turns = []
    for turn in page["turns"]:

        def visible(item):
            return item["kind"] in (
                "userMessage",
                "imageGeneration",
                "exitedReviewMode",
            ) or (item["kind"] == "agentMessage" and item.get("phase") != "commentary")

        items = turn["items"]
        if (
            turn.get("status") != "completed"
            or turn.get("error")
            or turn.get("uncertain")
            or not any(
                item["kind"] == "agentMessage"
                and visible(item)
                and (item.get("text") or "").strip()
                for item in items
            )
        ):
            turns.append(turn)
            continue
        if expand and turn["id"] != data.get("turn"):
            continue
        output = []
        i = 0
        while i < len(items):
            if visible(items[i]):
                output.append(items[i])
                i += 1
                continue
            start = i
            while i < len(items) and not visible(items[i]):
                i += 1
            steps = items[start:i]
            if expand:
                if start == data.get("start") and revision(steps) == data.get("tag"):
                    return {"items": steps}
                continue
            output.append(
                {
                    "kind": "turnProcess",
                    "count": len(steps),
                    "deferred": {
                        "turn": turn["id"],
                        "start": start,
                        "tag": revision(steps),
                        "cursor": data.get("cursor"),
                    },
                }
            )
        turns.append({**turn, "items": output})
    if expand:
        raise Problem("这段历史已变化，请重新打开会话后再展开")
    return {**page, "turns": turns}


def compact_reply(op, data, result):
    """Compare with the requesting page's snapshot, without a shared client cache."""
    if op == "process":
        return history_view(result, data, expand=True)
    if op == "history" and data.get("deferProcess") is True:
        result = history_view(result, data)
    if data.get("compact") is not True:
        return result
    if op == "history":
        tag = revision(result)
        if tag == data.get("revision"):
            return {"revision": tag, "unchanged": True}
        return {**result, "revision": tag}
    if op != "state":
        return result
    known = data.get("known")
    if not isinstance(known, list):
        known = []
    tags = [revision(item) for item in result["live"]]
    diff_tag = revision(result["diff"])
    return {
        **result,
        "revisions": tags,
        "live": [
            None if i < len(known) and known[i] == tags[i] else item
            for i, item in enumerate(result["live"])
        ],
        "diffRevision": diff_tag,
        "diff": None if data.get("diffRevision") == diff_tag else result["diff"],
    }


def tailscale_status():
    try:
        raw = subprocess.check_output(
            ["tailscale", "status", "--json"], timeout=8, stderr=subprocess.DEVNULL
        )
    except FileNotFoundError:
        raise Problem("未安装 Tailscale，请先运行 bash setup-remote.sh。") from None
    except (subprocess.SubprocessError, OSError):
        raise Problem(
            "无法查询 Tailscale，请检查 tailscaled 服务并运行 tailscale status。"
        ) from None
    try:
        status = json.loads(raw)
        if status.get("BackendState") != "Running":
            raise Problem(
                "Tailscale 尚未连接，请运行 sudo tailscale up 并完成登录或设备审批。"
            )
        if (status.get("Self") or {}).get("Online") is not True:
            raise Problem("Tailscale 不在线，请检查电脑网络，稍后重试。")
        ips = status["TailscaleIPs"]
        if not isinstance(ips, list) or not all(isinstance(s, str) for s in ips):
            raise ValueError
        addrs = [ipaddress.ip_address(s) for s in ips]
        for addr in addrs:
            if addr in TAILNET:
                return str(addr), status
    except (ValueError, TypeError, KeyError, AttributeError):
        raise Problem("无法识别 Tailscale 状态，请检查 tailscale status。") from None
    raise Problem("未分配 Tailscale 私网 IPv4 地址，请检查 tailscale ip -4。")


def tailscale_ip():
    return tailscale_status()[0]


def app_endpoint():
    addr, status = tailscale_status()
    name = str(status["Self"].get("DNSName") or "").rstrip(".").lower()
    if not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+\.ts\.net", name) or name not in (
        status.get("CertDomains") or []
    ):
        raise Problem(
            "请在 https://login.tailscale.com/admin/dns 开启 MagicDNS 和 HTTPS Certificates，然后重新运行 bash start.sh。签发证书会公开设备域名，但不会公开服务。"
        )
    return addr, name


def trusted_context(name):
    # The cert helper alone may need sudo. Never run Codex itself as root.
    cmd = ["tailscale", "cert", "--cert-file=-", "--key-file=-", name]
    print(
        "正在获取私网 HTTPS 证书。仅申请证书可能需要 sudo；设备域名将出现在公开证书日志。",
        flush=True,
    )
    try:
        result = subprocess.run(cmd, check=False, capture_output=True, timeout=100)
        if result.returncode and any(
            hint in result.stderr.lower()
            for hint in (
                b"access denied",
                b"permission denied",
                b"sudo",
                b"not authorized",
                b"403",
                b"not allowed",
            )
        ):
            result = subprocess.run(
                ["sudo", "--", *cmd], check=False, stdout=subprocess.PIPE, timeout=150
            )
        if result.returncode:
            raise Problem(
                "证书获取失败，请检查 Tailscale 的 HTTPS 设置、网络及证书权限。"
            )
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        with tempfile.NamedTemporaryFile() as pem:
            pem.write(result.stdout)
            pem.flush()
            ctx.load_cert_chain(pem.name)
        return ctx
    except (OSError, subprocess.SubprocessError) as exc:
        raise Problem(f"私网证书未就绪，未启动服务：{exc}") from None


def remote_socket(addr, port):
    # Bind both the device and the address: a 100.x IP alone does not restrict ingress.
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(
            socket.SOL_SOCKET, socket.SO_BINDTODEVICE, TS_DEVICE.encode() + b"\0"
        )
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((addr, port))
        sock.setblocking(False)
        return sock
    except (OSError, AttributeError) as exc:
        sock.close()
        raise Problem(
            f"无法绑定 {TS_DEVICE} 的 {addr}:{port}，请检查网卡和端口：{exc}"
        ) from None


def lan_ip():
    routes = json.loads(
        subprocess.check_output(["ip", "-j", "-4", "route", "show", "default"])
    )
    for r in sorted(routes, key=lambda r: r.get("metric", 0)):
        addresses = json.loads(
            subprocess.check_output(["ip", "-j", "-4", "addr", "show", "dev", r["dev"]])
        )
        for entry in addresses[0]["addr_info"]:
            if entry.get("scope") == "global" and private(entry["local"]):
                return entry["local"]
    raise SystemExit("找不到内网地址，请用 --bind 指定当前电脑的内网 IPv4 地址。")


def private(addr):
    ip = ipaddress.IPv4Address(addr)
    return any(
        ip in ipaddress.ip_network(n)
        for n in [
            "127.0.0.1/32",
            "10.0.0.0/8",
            "172.16.0.0/12",
            "192.168.0.0/16",
            "100.64.0.0/10",
        ]
    )


def certificate(addr):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    with tempfile.TemporaryDirectory() as d:
        key, crt = Path(d) / "server.key", Path(d) / "server.crt"
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "ec",
                "-pkeyopt",
                "ec_paramgen_curve:P-256",
                "-nodes",
                "-keyout",
                key,
                "-out",
                crt,
                "-days",
                "2",
                "-subj",
                "/CN=Codex Mobile",
                "-addext",
                "subjectAltName=IP:" + addr,
                "-addext",
                "basicConstraints=critical,CA:FALSE",
                "-addext",
                "extendedKeyUsage=serverAuth",
            ],
            check=True,
            stderr=subprocess.DEVNULL,
        )
        ctx.load_cert_chain(crt, key)
        digest = (
            hashlib.sha256(ssl.PEM_cert_to_DER_cert(crt.read_text()))
            .hexdigest()
            .upper()
        )
        return ctx, digest


# Browsers limit persistent cookie lifetimes. Refresh on use without changing
# the server-side trust record or extending a revoked pairing.
COOKIE_LIFETIME = 400 * 86400


class Pairing:
    def __init__(self, store=None):
        self.relay_bound = False
        self.pending = None
        self.on_switch = None
        self.store = store
        self.session = None
        self.digest = None
        self.left = 0
        self.deadline = 0
        self.code = None
        if store is None:
            self.new_code()
        else:
            store.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if store.parent.is_symlink() or store.is_symlink():
                raise Problem("授权目录或文件不能是符号链接")
            store.parent.chmod(0o700)
            if store.exists():
                self.digest = store.read_text().strip()
                self.relay_bound = self.digest.startswith("relay:")
                self.digest = self.digest.removeprefix("relay:")
                if not re.fullmatch("[a-f0-9]{64}", self.digest):
                    raise Problem("设备授权记录损坏，请先检查本机授权文件")

    @property
    def bound(self):
        return self.digest is not None or self.session is not None

    def revoke(self):
        if self.store is not None:
            self.store.unlink(missing_ok=True)
        self.pending = None
        self.session = self.digest = self.code = None
        self.deadline = self.left = 0

    def new_code(self):
        self.revoke()
        self.issue_code()

    def issue_code(self):
        # Issuing a transfer must never sign out the current phone.
        self.pending = None
        self.code = f"{secrets.randbelow(10**10):010d}"
        self.deadline = time.monotonic() + 300
        self.left = 8

    def authorized(self, req):
        token = req.cookies.get(COOKIE, "")
        if not token:
            return False
        if self.store is not None:
            return self.digest is not None and hmac.compare_digest(
                hashlib.sha256(token.encode()).hexdigest(), self.digest
            )
        return bool(
            self.session
            and time.monotonic() < self.deadline
            and hmac.compare_digest(token.encode(), self.session.encode())
        )

    def set_cookie(self, resp, token):
        resp.set_cookie(
            COOKIE,
            token,
            secure=True,
            httponly=True,
            samesite="Strict",
            path="/",
            max_age=COOKIE_LIFETIME if self.store is not None else TTL,
        )

    def persist(self, digest):
        with tempfile.NamedTemporaryFile(dir=self.store.parent, delete=False) as tmp:
            tmp.write(digest.encode())
            tmp.flush()
            os.fsync(tmp.fileno())
        try:
            os.replace(tmp.name, self.store)
        finally:
            Path(tmp.name).unlink(missing_ok=True)

    def confirm_relay(self, req):
        # Only commit once the new origin returns its fresh HttpOnly cookie.
        if self.pending is None or time.monotonic() >= self.deadline:
            return
        digest = hashlib.sha256(req.cookies.get(COOKIE, "").encode()).hexdigest()
        if hmac.compare_digest(digest, self.pending):
            self.persist("relay:" + digest)
            self.digest, self.pending, self.relay_bound = digest, None, True
            if self.on_switch:
                self.on_switch()
                self.on_switch = None

    def pair(self, code, *, relay=False):
        if (
            (self.bound and not relay)
            or self.left <= 0
            or time.monotonic() >= self.deadline
        ):
            action = "运行 bash start.sh pair" if self.store is not None else "按回车"
            if relay and self.bound:
                raise Problem(
                    "迁移码不可用，请在原手机连接详情或电脑终端 bash start.sh migrate 重新获取"
                )
            raise Problem(f"配对码不可用，请在电脑终端{action}获取新码")
        self.left -= 1
        if not isinstance(code, str) or not hmac.compare_digest(
            code.encode(), self.code.encode()
        ):
            raise Problem("配对码错误，请核对电脑终端")
        token = secrets.token_urlsafe(32)
        if self.store is not None:
            digest = hashlib.sha256(token.encode()).hexdigest()
            if relay:
                self.pending = digest
            else:
                self.persist(digest)
                self.digest = digest
        else:
            self.session = token
            self.deadline = time.monotonic() + TTL
        self.code = None
        self.left = 0
        resp = web.json_response({"ok": True})
        self.set_cookie(resp, token)
        return resp


def wake_info(host, net=Path("/sys/class/net"), config=None):
    """Report OS wake flags only. Firmware and actual wake require a live test."""
    devices = []
    for path in sorted(net.glob("*/device/power/wakeup")):
        nic = path.parents[2]
        try:
            if (nic / "wireless").exists() or (nic / "type").read_text().strip() != "1":
                continue
            if path.read_text().strip() == "enabled":
                devices.append(
                    {
                        "name": nic.name,
                        "mac": (nic / "address").read_text().strip(),
                        "connected": (nic / "carrier").read_text().strip() == "1",
                    }
                )
        except OSError:
            continue
    result = {"devices": devices}
    try:
        label = (
            (config or Path.home() / ".config/codex-mobile/wake-node")
            .read_text()
            .strip()
        )
    except (OSError, UnicodeError):
        return result
    match = re.fullmatch(r"([a-z0-9-]+)\.([a-z0-9-]+\.ts\.net):8743", host)
    if (
        match
        and label != match[1]
        and re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
    ):
        result["url"] = f"https://{label}.{match[2]}:8744/"
    return result


def make_app(
    b, pair, host, remote=False, *, trusted_proxy=False, relay=False, migrate_to=None
):
    files = ComputerFiles(b)
    uploading = asyncio.Lock()
    security_headers = {
        "Cache-Control": "no-store",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'self'; img-src 'self' blob:; frame-ancestors 'none'; object-src 'none'; base-uri 'none'; form-action 'none'",
        "X-Frame-Options": "DENY",
    }

    async def transfer(req):
        return await files.transfer(req, pair, security_headers)

    @web.middleware
    async def guard(req, handler):
        if migrate_to and (pair.relay_bound or not pair.bound):
            return web.Response(status=410)
        # Never trust forwarding headers on direct TCP connections.
        if trusted_proxy:
            if (
                req.headers.get("Host") != "localhost"
                or req.headers.getall("X-Forwarded-Host", []) != [host]
                or req.headers.getall("X-Forwarded-Proto", []) != ["https"]
            ):
                return web.Response(status=403)
        elif req.headers.get("Host") != host:
            return web.Response(status=403)
        if (
            relay
            and not pair.relay_bound
            and req.path.startswith(("/picture/", "/files/"))
        ):
            return web.Response(status=401)
        try:
            resp = await handler(req)
        except WriterBusy as exc:
            resp = web.json_response(
                {"error": str(exc), "code": "writer_busy"}, status=409
            )
        except Problem as exc:
            resp = web.json_response({"error": str(exc)}, status=409)
        except web.HTTPRequestEntityTooLarge:
            resp = web.json_response(
                {"error": "请求过大，请减少图片或文字"}, status=413
            )
        except (ValueError, TypeError, KeyError):
            resp = web.json_response({"error": "请求格式不正确"}, status=400)
        if not resp.prepared:
            resp.headers.update(security_headers)
            if req.get(PUBLIC_ASSET):
                # Revalidate only public, version-independent shell URLs. No RPC,
                # pairing response, user file or picture is eligible for caching.
                resp.headers["Cache-Control"] = "private, no-cache"
                resp.headers["Vary"] = "Accept-Encoding"
            if (
                resp.status == 200
                and isinstance(resp, web.Response)
                and resp.content_type
                in (
                    "application/json",
                    "text/html",
                    "text/css",
                    "application/javascript",
                )
                and (resp.content_length or 0) >= 1024
            ):
                resp.enable_compression()
                resp.headers["Vary"] = "Accept-Encoding"
        return resp

    async def api(req):
        op = req.match_info["op"]
        multipart = op == "send" and req.content_type == "multipart/form-data"
        if (
            req.headers.getall("Origin", []) != ["https://" + host]
            or (not multipart and req.content_type != "application/json")
        ):
            return web.Response(status=403)
        if op == "pair":
            if migrate_to:
                return web.Response(status=410)
            req = req.clone(client_max_size=1024)
        else:
            if op == "info" and relay and pair.pending:
                req = req.clone(client_max_size=1024)
            elif (relay and not pair.relay_bound) or not pair.authorized(req):
                return web.json_response({"error": "请先配对"}, status=401)
            if multipart:
                if (req.content_length or 0) > MAX_BODY:
                    raise Problem("附件太大，请分批发送")
                if uploading.locked():
                    raise Problem("上一次文件上传还未完成，请稍后再试")
                async with uploading:
                    with Upload() as upload:
                        try:
                            data = await asyncio.wait_for(
                                upload.read(req.clone(client_max_size=MAX_BODY), b), 300
                            )
                        except asyncio.TimeoutError:
                            raise Problem("文件上传超时，请检查网络后重试") from None
                        except (ValueError, AssertionError, OSError, EOFError):
                            raise Problem("文件上传失败，请检查文件和电脑可用空间") from None
                        if (relay and not pair.relay_bound) or not pair.authorized(req):
                            return web.json_response({"error": "请先配对"}, status=401)
                        result = await b.action("send", data, upload=upload)
                        return web.json_response(result, dumps=wire_json)
            if op == "send":
                req = req.clone(client_max_size=MAX_PAYLOAD)
        data = await req.json()
        if not isinstance(data, dict):
            raise Problem("参数错误")
        if op == "pair":
            return pair.pair(data.get("code"), relay=relay)
        # Recheck after reading a potentially slow upload.
        if op == "info" and relay:
            pair.confirm_relay(req)
        if (relay and not pair.relay_bound) or not pair.authorized(req):
            return web.json_response({"error": "请先配对"}, status=401)
        if op == "migrate" and migrate_to:
            pair.issue_code()
            return web.json_response({"code": pair.code})
        if op == "logout":
            pair.revoke()
            resp = web.json_response({"ok": True})
            resp.del_cookie(
                COOKIE, path="/", secure=True, httponly=True, samesite="Strict"
            )
            return resp
        if op in ("files", "file"):
            resp = web.json_response(await files.action(op, data))
        elif op == "info":
            resp = web.json_response(
                {
                    "name": socket.gethostname(),
                    "computerFiles": True,
                    "fileUploads": True,
                    "compactSync": True,
                    "shared": b.shared,
                    "wake": await asyncio.to_thread(wake_info, host),
                    "mode": "自有服务器"
                    if relay
                    else ("Tailscale 私网" if remote else "直接连接"),
                    "migrateTo": migrate_to,
                    "ttl": None
                    if pair.store is not None
                    else int(pair.deadline - time.monotonic()),
                    "persistent": pair.store is not None,
                }
            )
        else:
            result = await b.action("history" if op == "process" else op, data)
            if op in ("history", "process"):
                result = await asyncio.to_thread(compact_reply, op, data, result)
            else:
                result = compact_reply(op, data, result)
            resp = web.json_response(result, dumps=wire_json)
        if (
            pair.store is not None
            and op in ("info", "list", "state")
            and pair.authorized(req)
        ):
            pair.set_cookie(resp, req.cookies[COOKIE])
        return resp

    async def picture(req):
        if not pair.authorized(req):
            return web.Response(status=401)
        if req.headers.get("Sec-Fetch-Site", "same-origin") not in (
            "same-origin",
            "none",
        ):
            return web.Response(status=403)
        image = await asyncio.to_thread(b.pictures.get, req.match_info["token"])
        if not image:
            return web.Response(status=404)
        return web.Response(
            body=image[0],
            content_type=image[1],
            headers={"Cross-Origin-Resource-Policy": "same-origin"},
        )

    async def android_release(req):
        # The system browser does not share WebView cookies. Only the signed
        # installer and its public metadata are available here, like the shell.
        try:
            release = json.loads((ROOT / "android/release.json").read_text())
            version, digest = release["version"], release["sha256"]
            path = ROOT / "Codex-Mobile.apk"
            if path.is_symlink() or not path.is_file():
                return web.Response(status=404)
            apk = path.read_bytes()
        except (OSError, ValueError, KeyError, TypeError):
            return web.Response(status=503)
        if (
            not isinstance(version, str)
            or not re.fullmatch(r"[0-9]{1,4}(?:\.[0-9]{1,4}){2}", version)
            or not apk
            or hashlib.sha256(apk).hexdigest() != digest
        ):
            return web.Response(status=503)
        if req.path == "/android-release.json":
            return web.json_response({"version": version, "sha256": digest})
        if req.query.get("sha256", digest) != digest:
            return web.Response(
                status=409, text="安装包已更新，请返回 App 重新检查更新。"
            )
        return web.Response(
            body=apk,
            content_type="application/vnd.android.package-archive",
            headers={
                "Content-Disposition": f'attachment; filename="Codex-Mobile-{version}.apk"'
            },
        )

    async def asset(req):
        name = req.path[1:] or "index.html"
        kind = {
            "index.html": "text/html",
            "markdown-it.min.js": "application/javascript",
            "purify.min.js": "application/javascript",
            "cjk.min.js": "application/javascript",
            "katex.min.js": "application/javascript",
            "rich.js": "application/javascript",
            "app.js": "application/javascript",
            "style.css": "text/css",
            "app.webmanifest": "application/manifest+json",
            "sw.js": "application/javascript",
            "icon-192.png": "image/png",
            "icon-512.png": "image/png",
            "horizon.png": "image/png",
        }[name]
        body = (ROOT / "web" / name).read_bytes()
        headers = {}
        if (
            not req.query
            and kind in ("text/css", "application/javascript", "image/png")
            and name != "sw.js"
        ):
            tag = 'W/"' + hashlib.sha256(body).hexdigest() + '"'
            req[PUBLIC_ASSET] = True
            headers["ETag"] = tag
            if req.headers.get("If-None-Match") == tag:
                return web.Response(status=304, headers=headers)
        return web.Response(
            body=body,
            headers=headers,
            content_type=kind,
            charset="utf-8" if kind != "image/png" else None,
        )

    app = web.Application(middlewares=[guard], client_max_size=100000)
    for path in [
        "/",
        "/style.css",
        "/markdown-it.min.js",
        "/purify.min.js",
        "/cjk.min.js",
        "/katex.min.js",
        "/rich.js",
        "/app.js",
        "/app.webmanifest",
        "/sw.js",
        "/icon-192.png",
        "/icon-512.png",
        "/horizon.png",
    ]:
        app.router.add_get(path, asset)
    app.router.add_get("/android-release.json", android_release)
    app.router.add_get("/Codex-Mobile.apk", android_release)
    app.router.add_get("/picture/{token}", picture)
    app.router.add_get("/files/{mode:preview|download}/{token}", transfer)
    app.router.add_post("/api/{op}", api)
    return app


async def managed(args):
    # HTTPS terminates locally. Only the designated proxy can reach each socket.
    from mobile_service import (
        control_server,
        previous_host,
        relay_host,
        runtime,
        state_file,
    )

    folder = runtime()
    folder.mkdir(exist_ok=True, mode=0o700)
    if folder.is_symlink() or folder.stat().st_uid != os.getuid():
        raise Problem("后台服务目录不安全")
    folder.chmod(0o700)
    name = relay_host()
    pair = Pairing(state_file())
    b = Bridge(args.codex)
    runners = []

    async def listen(filename, host, **kwargs):
        app = make_app(b, pair, host, True, trusted_proxy=True, **kwargs)
        runner = web.AppRunner(app, access_log=None, auto_decompress=False)
        runners.append(runner)
        await runner.setup()
        site = web.UnixSite(runner, str(folder / filename))
        await site.start()
        return site

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        loop.add_signal_handler(sig, stop.set)
    try:
        await b.open()
        await b.listing()
        await listen("relay.sock", name, relay=True)
        old = previous_host() if pair.bound and not pair.relay_bound else None
        if old:
            site = await listen(
                "web.sock", old + ":8743", migrate_to="https://" + name + "/"
            )
            pair.on_switch = lambda: loop.create_task(site.stop())
        async with await control_server(pair, folder):
            print("手机后台已就绪，自有服务器 HTTPS 入口已接入。", flush=True)
            stopped = asyncio.create_task(stop.wait())
            await asyncio.wait([stopped, b.reader], return_when=asyncio.FIRST_COMPLETED)
            stopped.cancel()
            if not stop.is_set():
                raise Problem("App Server 退出，等待系统重启服务")
    finally:
        for runner in runners:
            await runner.cleanup()
        await b.close()


async def main(args):
    import sys

    if getattr(args, "managed", False):
        return await managed(args)
    app_mode = getattr(args, "app", False)
    remote = app_mode or getattr(args, "tailscale", False)
    if not 1 <= args.port <= 65535:
        raise Problem("端口必须在 1 到 65535 之间。")
    if app_mode:
        addr, name = app_endpoint()
    else:
        addr = tailscale_ip() if remote else (lan_ip() if args.lan else args.bind)
        name = addr
    if not private(addr):
        raise SystemExit("只允许本机或私有网络地址。")
    host = name if args.port == 443 else f"{name}:{args.port}"
    url = "https://" + host + "/"
    if app_mode:
        ctx = trusted_context(name)
    else:
        ctx, fp = certificate(addr)
    pair = Pairing()
    b = Bridge(args.codex)
    runner = web.AppRunner(make_app(b, pair, host, remote), access_log=None)
    done = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        loop.add_signal_handler(sig, done.set)

    def show():
        print(
            f"\n一次性配对码： {pair.code[:5]} {pair.code[5:]}   （5 分钟有效）",
            flush=True,
        )
        print("回车：撤销旧授权并换码    Ctrl+C：关闭服务\n", flush=True)

    def rotate():
        if sys.stdin.readline():
            pair.new_code()
            show()
        else:
            loop.remove_reader(sys.stdin)

    migrating = getattr(args, "upgrade", False)
    if migrating and (not app_mode or args.port != 8743):
        raise Problem("升级只支持 App 默认固定地址和端口。")
    sock = None
    try:
        await b.open()
        await b.listing()
        await runner.setup()
        cleanup = False
        if migrating:
            from upgrade import confirm_switch, retire

            cleanup = confirm_switch()
        if remote:
            sock = remote_socket(addr, args.port)
            await web.SockSite(runner, sock, ssl_context=ctx).start()
            if cleanup:
                retire()
            print("Tailscale 私网 · Wi-Fi 与移动网络共用此地址，无需切换设置。")
            print("出门前请配对，授权 12 小时。保持电脑联网、不休眠、终端运行。")
        else:
            await web.TCPSite(runner, addr, args.port, ssl_context=ctx).start()
        print(
            f"\nCodex Mobile  ·  {socket.gethostname()}\n手机连接地址：{url}",
            flush=True,
        )
        if shutil.which("qrcode-terminal"):
            await asyncio.to_thread(
                subprocess.run,
                ["qrcode-terminal"],
                input=url + "\n",
                text=True,
                check=False,
            )
        if app_mode:
            print(
                "安卓 App 首次粘贴上面的地址；iPhone 用 Safari 扫码添加到主屏幕，再打开 App 配对。"
            )
        else:
            print("自签证书 SHA-256（核对后再配对）：\n" + fp[:32] + "\n" + fp[32:])
        show()
        if sys.stdin.isatty():
            loop.add_reader(sys.stdin, rotate)
        await done.wait()
    finally:
        await runner.cleanup()
        if sock is not None:
            sock.close()
        await b.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Codex Mobile · 手机控制端")
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--bind", default="127.0.0.1", help="本机的私网 IPv4 地址，默认仅回环"
    )
    group.add_argument(
        "--app", action="store_true", help="App 固定 HTTPS 地址，同网和异地通用"
    )
    group.add_argument(
        "--managed", action="store_true", help="配合 systemd 和自有服务器"
    )
    group.add_argument("--lan", action="store_true", help="使用默认路由的内网地址")
    group.add_argument(
        "--tailscale", action="store_true", help="仅通过 Tailscale 私网异地连接"
    )
    parser.add_argument(
        "--upgrade", action="store_true", help="从本机 2.0 迁移，确认后切换并回收旧目录"
    )
    parser.add_argument("--port", type=int, default=8743)
    parser.add_argument(
        "--codex", default=BINARY if Path(BINARY).is_file() else "codex"
    )
    try:
        asyncio.run(main(parser.parse_args()))
    except (Problem, OSError, subprocess.CalledProcessError) as exc:
        raise SystemExit("启动失败：" + str(exc))
