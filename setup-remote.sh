#!/usr/bin/env bash
# Bootstrap a dedicated relay through the owner's already trusted SSH connection.
set -euo pipefail
umask 077
cd -- "$(dirname -- "$0")"
[[ $EUID != 0 && $(pwd -P) == "$HOME/mobile codex" && $(uname -m) == x86_64 ]] || {
  echo '请用普通用户在 x86_64 Ubuntu 的 ~/mobile codex 目录运行。' >&2; exit 1;
}
host=139.155.147.154
config="$HOME/.config/codex-mobile"
bin="$HOME/.local/lib/codex-mobile"
install -d -m 700 "$config" "$bin"
key="$config/relay_ed25519"
if [[ -e $config/relay.env && $(cat "$config/relay.env") != "RELAY_HOST=$host" ]]; then
  echo '已有其他服务器配置，未覆盖。' >&2; exit 1
fi
ssh_admin=(ssh -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=10 "ubuntu@$host")
"${ssh_admin[@]}" 'sudo -n true'
if [[ ! -x $bin/caddy ]]; then
  tmp=$(mktemp "$bin/caddy.XXXXXXXX")
  trap 'rm -f -- "$tmp"' EXIT
  curl --proto '=https' --proto-redir '=https' -fLSs --max-time 180 'https://caddyserver.com/api/download?os=linux&arch=amd64' -o "$tmp"
  echo "c468de07b32535af21407735ab1ef5063b593da1d6f218a4281cfc513083fba1  $tmp" | sha256sum -c - || {
    echo '下载内容与已验证版本不同，请核对 Caddy 发布版本及校验值。' >&2; exit 1;
  }
  install -m700 "$tmp" "$bin/caddy"
fi
RELAY_HOST="$host" XDG_RUNTIME_DIR="/run/user/$UID" "$bin/caddy" adapt --config ./Caddyfile >/dev/null
if [[ ! -e $key && ! -e $key.pub ]]; then
  ssh-keygen -q -t ed25519 -N '' -C codex-mobile-relay -f "$key"
fi
[[ -f $key && -f $key.pub ]] || { echo '转发密钥不完整，未更新服务器。' >&2; exit 1; }
read -r algorithm pubkey _ < "$key.pub"
[[ $algorithm == ssh-ed25519 && $pubkey =~ ^[A-Za-z0-9+/=]+$ ]]
"${ssh_admin[@]}" "sudo -n bash -s -- ssh-ed25519 $pubkey" < ./relay-cloud.sh
printf 'RELAY_HOST=%s\n' "$host" > "$config/relay.env"
exec bash ./start.sh
