#!/usr/bin/env bash
# Install the TCP-only cloud endpoint. Run through an authenticated administrator SSH session.
set -euo pipefail
umask 077
[[ $EUID == 0 && $1 == ssh-ed25519 && $2 =~ ^[A-Za-z0-9+/=]+$ ]]
# Refuse to replace an unrelated listener or another administrator's units.
for unit in socket service; do
  path=/etc/systemd/system/codex-relay.$unit
  if [[ -L $path || ( -e $path && ! -f $path ) ]] ||
      { [[ -f $path ]] && ! grep -Eq '^Description=(Codex Mobile TLS passthrough|Forward encrypted Codex Mobile traffic to the desktop tunnel)$' "$path"; }; then
    echo "发现不同用途的 $path，未覆盖。" >&2; exit 1
  fi
done
if ! systemctl is-active --quiet codex-relay.socket && [[ -n $(ss -H -ltn 'sport = :443') ]]; then
  echo 'TCP 443 已占用，未改动。' >&2; exit 1
fi
home=/var/lib/codex-relay
if ! id codex-relay >/dev/null 2>&1; then
  useradd -r -U -d "$home" -s /usr/sbin/nologin codex-relay
elif [[ $(getent passwd codex-relay | cut -d: -f6-7) != "$home:/usr/sbin/nologin" ]]; then
  echo '同名账户已有其他用途，未覆盖。' >&2; exit 1
fi
install -d -o root -g codex-relay -m 0750 "$home" "$home/.ssh"
install -d -o codex-relay -g codex-relay -m 0700 "$home/forward"
key="restrict,port-forwarding $1 $2 codex-mobile-relay"
if [[ -f $home/.ssh/authorized_keys && $(cat "$home/.ssh/authorized_keys") != "$key" ]]; then
  echo '转发账户已有不同的公钥，未覆盖。' >&2; exit 1
fi
printf '%s\n' "$key" > "$home/.ssh/authorized_keys"
chown root:codex-relay "$home/.ssh/authorized_keys"
chmod 0640 "$home/.ssh/authorized_keys"
# Match must be at the end of sshd_config on Ubuntu 22.04.
conf=/etc/ssh/sshd_config
if ! grep -qxF '# Codex Mobile relay' "$conf"; then
  prev=$(mktemp /etc/ssh/sshd_config.before-mobile.XXXXXXXX)
  cp -p "$conf" "$prev"
  cat >> "$conf" <<'EOF'

# Codex Mobile relay
Match User codex-relay
    AuthenticationMethods publickey
    MaxSessions 0
    PermitTTY no
    X11Forwarding no
    AllowAgentForwarding no
    AllowTcpForwarding remote
    PermitListen none
    AllowStreamLocalForwarding remote
    StreamLocalBindUnlink yes
    StreamLocalBindMask 0177
    PermitTunnel no
    ClientAliveInterval 10
    ClientAliveCountMax 3
EOF
  if ! /usr/sbin/sshd -t; then cp -p "$prev" "$conf"; exit 1; fi
fi
settings=$(/usr/sbin/sshd -T -C user=codex-relay,host=localhost,addr=127.0.0.1)
for required in 'maxsessions 0' 'allowtcpforwarding remote' 'permitlisten none' 'allowstreamlocalforwarding remote' 'streamlocalbindunlink yes'; do
  grep -Fxq "$required" <<< "$settings" || { echo "sshd 设置未生效 $required" >&2; exit 1; }
done
systemctl reload ssh
cat > /etc/systemd/system/codex-relay.socket <<'EOF'
[Unit]
Description=Codex Mobile TLS passthrough

[Socket]
ListenStream=0.0.0.0:443
NoDelay=true
Backlog=128

[Install]
WantedBy=sockets.target
EOF
cat > /etc/systemd/system/codex-relay.service <<'EOF'
[Unit]
Description=Forward encrypted Codex Mobile traffic to the desktop tunnel
Requires=codex-relay.socket
After=codex-relay.socket

[Service]
User=codex-relay
Group=codex-relay
ExecStart=/lib/systemd/systemd-socket-proxyd --connections-max=96 /var/lib/codex-relay/forward/https.sock
NoNewPrivileges=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectSystem=strict
ProtectHome=yes
RestrictAddressFamilies=AF_UNIX AF_INET
CapabilityBoundingSet=
Restart=on-failure
EOF
chmod 644 /etc/systemd/system/codex-relay.{socket,service}
systemctl daemon-reload
systemctl enable --now codex-relay.socket
if command -v ufw >/dev/null && ufw status | grep -q '^Status: active'; then
  ufw allow in proto tcp from 0.0.0.0/0 to any port 443 comment 'Codex Mobile TLS'
fi
systemctl is-active codex-relay.socket
