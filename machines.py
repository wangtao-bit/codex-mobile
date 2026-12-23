"""Public device identifiers and configuration for the dedicated TLS relay."""
import base64
import hashlib
import re
import sys

CLOUD = "139.155.147.154"
SUFFIX = ".139-155-147-154.sslip.io"
PRIMARY_SOCKET = "/var/lib/codex-relay/forward/https.sock"


def identify(key):
    """The registration string contains an SSH public key, never a bearer token."""
    if not re.fullmatch(r"[A-Za-z0-9+/]{68}", key):
        raise ValueError("请复制新电脑显示的完整公钥")
    raw = base64.b64decode(key, validate=True)
    if not raw.startswith(b"\0\0\0\x0bssh-ed25519\0\0\0\x20") or len(raw) != 51:
        raise ValueError("只接受 Ed25519 公钥")
    return f"{int.from_bytes(hashlib.sha256(raw).digest(), 'big') % 10**12:012d}"


def hostname(number):
    if not re.fullmatch("[0-9]{12}", number):
        raise ValueError("电脑编号应为 12 位数字")
    return "cm-" + number + SUFFIX


def port(number):
    hostname(number)
    return 20000 + int(number[-4:])


def node_number(host):
    number = host[3:15]
    if re.fullmatch("[0-9]{12}", number) and host == hostname(number):
        return number
    return None


def authorized(keys):
    lines, assigned = [], set()
    for key in keys:
        number = identify(key)
        bind = port(number)
        if bind in assigned:
            raise ValueError("转发端口重复，请在未注册的新电脑上重新生成公钥")
        assigned.add(bind)
        lines.append(f'restrict,port-forwarding,permitlisten="127.0.0.1:{bind}" ssh-ed25519 {key} cm-{number}\n')
    return "".join(lines)


def routes(keys, listen="fd@3", primary=PRIMARY_SOCKET):
    # HAProxy peeks only at the ClientHello. The selected computer terminates TLS.
    authorized(keys)
    config = f"""global
    maxconn 256
defaults
    mode tcp
    timeout connect 5s
    timeout client 6m
    timeout server 6m
frontend phones
    bind {listen}
    tcp-request inspect-delay 5s
    tcp-request content accept if {{ req.ssl_hello_type 1 }}
"""
    backends = []
    for key in keys:
        number = identify(key)
        config += f"    use_backend cm{number} if {{ req.ssl_sni -i {hostname(number)} }}\n"
        backends.append(f"backend cm{number}\n    server computer 127.0.0.1:{port(number)}\n")
    # Original clients use the bare IP and normally omit SNI.
    config += f"    default_backend original\nbackend original\n    server computer {primary}\n"
    return config + "".join(backends)


if __name__ == "__main__":
    number = identify(sys.argv[1])
    print(number, hostname(number), port(number))
