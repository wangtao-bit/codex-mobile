#!/usr/bin/env bash
# Run as the ordinary desktop user on an additional Ubuntu PC.
set -euo pipefail
umask 077
cd -- "$(dirname -- "$0")"
fail(){ printf '%s\n' "$*" >&2; exit 1; }
[[ $EUID != 0 && $(pwd -P) == "$HOME/mobile codex" && $(uname -m) == x86_64 ]] ||
  fail '请将仓库放在新电脑的 ~/mobile codex 目录，使用 Ubuntu x86_64 普通用户运行。'
export XDG_RUNTIME_DIR="/run/user/$UID"
export DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"
cfg="$HOME/.config/codex-mobile"
base="$HOME/.local/lib/codex-mobile"
key="$cfg/node_ed25519"
[[ ! -e $cfg/relay_ed25519 && ! -e $cfg/relay_ed25519.pub ]] || fail '检测到原电脑，已停止。请在另一台电脑运行。'
if [[ -e $cfg/relay.env ]] && ! grep -q '^NODE_PORT=' "$cfg/relay.env"; then
  fail '已有其他入口配置，未覆盖。'
fi
[[ -x /usr/lib/chatgpt/resources/codex && -f /usr/share/applications/chatgpt.desktop ]] ||
  fail '请先在这台 Ubuntu 电脑安装 ChatGPT 桌面版，登录 Codex 并打开会话。'
for program in ssh-keygen ssh systemctl curl; do command -v "$program" >/dev/null || fail "缺少 $program"; done
/usr/bin/python3 -c 'import sys;assert sys.version_info >= (3,10)' || fail '需要 Python 3.10 或更高版本。'
install -d -m 700 "$cfg" "$base"
if [[ ! -e $key && ! -e $key.pub ]]; then
  ssh-keygen -q -t ed25519 -N '' -C codex-mobile-node -f "$key"
fi
[[ -f $key && -f $key.pub ]] || fail '电脑密钥不完整，请检查 ~/.config/codex-mobile。'
read -r alg pub _ < "$key.pub"
[[ $alg == ssh-ed25519 && "$(ssh-keygen -y -P '' -f "$key" | cut -d' ' -f2)" == "$pub" ]] || fail '电脑公私钥不匹配。'
read -r number host port < <(/usr/bin/python3 -B machines.py "$pub")
env_text=$(printf 'RELAY_HOST=%s\nNODE_PORT=%s' "$host" "$port")
if [[ -e $cfg/relay.env ]]; then
  [[ $(cat "$cfg/relay.env") == "$env_text" ]] || fail '电脑编号与原入口不一致，未覆盖。'
fi
if ! PYTHONPATH="$base/packages" /usr/bin/python3 -B -c 'from aiohttp.web import RequestKey' 2>/dev/null; then
  /usr/bin/python3 -m pip --version >/dev/null 2>&1 || fail '请先安装 python3-pip 后重新运行。'
  /usr/bin/python3 -m pip install --target "$base/packages" --upgrade 'aiohttp==3.14.5'
fi
/usr/bin/python3 -B -c 'import server, shared_cli; from aiohttp import web' || fail '请检查 Python 和 aiohttp 依赖。'
bash ./install-caddy.sh
RELAY_HOST="$host" "$base/caddy" adapt --config ./Caddyfile >/dev/null
printf '这台电脑的编号是 %s %s %s\n' "${number:0:4}" "${number:4:4}" "${number:8:4}"
# shellcheck disable=SC2016  # Expand HOME on the original computer.
printf '首次接入时，在原电脑运行下面这一行（仅含公钥）\n\ncd "$HOME/mobile codex" && bash manage-computers.sh add %s\n\n' "$pub"
if [[ ! -e $cfg/relay.env ]]; then
  read -r -p '原电脑提示登记成功后，在这里按回车继续安装。'
fi
printf '%s\n' "$env_text" > "$cfg/relay.env"
chmod 700 shared_cli.py
if [[ $(loginctl show-user "$USER" -p Linger --value) != yes ]]; then loginctl enable-linger "$USER"; fi
bash ./setup-shared.sh --node
systemctl --user daemon-reload
systemctl --user enable --now "$PWD/codex-mobile.service" "$PWD/codex-node-tunnel.service" "$PWD/codex-node-https.service"
echo '正在等待独立 HTTPS 入口，首次签发证书可能需要几分钟。'
for _ in {1..50}; do
  if systemctl --user is-active --quiet codex-node-tunnel.service && /usr/bin/python3 -B mobile_service.py status >/dev/null 2>&1 &&
      curl --noproxy '*' -fsS --max-time 4 "https://$host/app.webmanifest" >/dev/null 2>&1; then
    printf '安卓 App → 切换电脑 → 添加电脑，输入编号 %s\n浏览器入口 https://%s/\n' "$number" "$host"
    exec /usr/bin/python3 -B mobile_service.py pair
  fi
  sleep 3
done
echo '安装超时，下面显示三个服务状态及最近日志。' >&2
systemctl --user --no-pager --full status \
  codex-mobile.service codex-node-tunnel.service codex-node-https.service >&2 || true
journalctl --user --no-pager -u codex-mobile.service \
  -u codex-node-tunnel.service -u codex-node-https.service -n 60 >&2 || true
fail '请先检查上述日志。若证书或 DNS 暂时失败，修复网络后运行 bash join-computer.sh 重试；此编号和云端登记会保留。'
