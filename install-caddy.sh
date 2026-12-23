#!/usr/bin/env bash
# Shared by the original computer and additional Ubuntu x86_64 nodes.
set -euo pipefail
umask 077
cd -- "$(dirname -- "$0")"
bin="$HOME/.local/lib/codex-mobile"
[[ -x "$bin/caddy" && -f "$bin/caddy" ]] && exit 0
[[ $(uname -m) == x86_64 && $(uname -s) == Linux ]] || {
  echo '仅支持 Linux x86_64。' >&2
  exit 1
}
install -d -m 700 "$bin"
stage=$(mktemp -d "$bin/.install-caddy.XXXXXXXX")
cleanup() {
  for file in "$stage/caddy" "$stage/caddy.tar.gz"; do
    if [[ -f $file ]]; then unlink "$file"; fi
  done
  rmdir "$stage"
}
trap cleanup EXIT

if [[ -f tools/caddy ]]; then
  # Offline 3.18.0 ZIP contains the binary from the Caddy download API.
  cp -- tools/caddy "$stage/caddy"
  digest=c468de07b32535af21407735ab1ef5063b593da1d6f218a4281cfc513083fba1
  if ! echo "$digest  $stage/caddy" | sha256sum --check --status; then
    echo '安装包中的 Caddy 校验失败，已停止安装。' >&2
    exit 1
  fi
else
  # Pin the GitHub release and its official SHA-512 before unpacking.
  version=2.11.9
  digest=0e85544340290a16ce4bfb76fe7d65e9de1bf3a6e67f5ccfff30b30d27ea4c73e078077b7bf3e58ae60b6b12e44327705287059c775bca5782e8ee85ea7edd75
  echo "正在下载并校验 Caddy $version…"
  curl --proto '=https' --proto-redir '=https' -fsSL --retry 2 --connect-timeout 15 --max-time 180 \
    "https://github.com/caddyserver/caddy/releases/download/v$version/caddy_${version}_linux_amd64.tar.gz" \
    -o "$stage/caddy.tar.gz"
  if ! echo "$digest  $stage/caddy.tar.gz" | sha512sum --check --status; then
    echo 'Caddy 下载文件校验失败，已停止安装。请检查网络后重试。' >&2
    exit 1
  fi
  tar -xOzf "$stage/caddy.tar.gz" caddy > "$stage/caddy"
fi
chmod 700 "$stage/caddy"
mv -T -- "$stage/caddy" "$bin/caddy"
