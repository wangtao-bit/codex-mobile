#!/usr/bin/env bash
# Install the desktop services. They must also start without a desktop login.
set -euo pipefail
cd -- "$(dirname -- "$0")"
if [[ $EUID == 0 || $(pwd -P) != "$HOME/mobile codex" ]]; then
  echo '请把项目放在 ~/mobile codex，以普通用户运行。' >&2; exit 1
fi
export XDG_RUNTIME_DIR="/run/user/$UID"
if [[ -f "$HOME/.config/codex-mobile/relay.env" ]] && grep -q '^NODE_PORT=' "$HOME/.config/codex-mobile/relay.env"; then
  exec bash ./join-computer.sh
fi
if [[ ! -x "$HOME/.local/lib/codex-mobile/caddy" || ! -f "$HOME/.config/codex-mobile/relay_ed25519" || ! -f "$HOME/.config/codex-mobile/relay.env" ]]; then
  echo '尚未部署服务器，请先运行 bash setup-remote.sh。' >&2; exit 1
fi
name=$(/usr/bin/python3 -B -c 'from mobile_service import relay_host; print(relay_host())')
if [[ $(loginctl show-user "$USER" -p Linger --value) != yes ]]; then
  loginctl enable-linger "$USER"
fi
bash ./setup-shared.sh
systemctl --user daemon-reload
systemctl --user enable --now "$PWD/codex-mobile.service" "$PWD/codex-tunnel.service" "$PWD/codex-https.service"
for _ in {1..45}; do
  if /usr/bin/python3 -B mobile_service.py status >/dev/null 2>&1 && curl -fsS --noproxy '*' --max-time 3 \
      --unix-socket "$XDG_RUNTIME_DIR/codex-mobile/relay.sock" \
      -H "X-Forwarded-Host: $name" -H 'X-Forwarded-Proto: https' \
      http://localhost/app.webmanifest >/dev/null 2>&1; then
    echo "已配置开机自启，手机地址 https://$name/"
    echo '首次签发证书可能需要几分钟，可用 bash start.sh status 检查公网连接。'
    exec /usr/bin/python3 -B mobile_service.py pair
  fi
  sleep 1
done
echo '服务未就绪。旧版升级请等手机任务结束后重启 codex-mobile.service，再运行 bash start.sh status。' >&2
exit 1
