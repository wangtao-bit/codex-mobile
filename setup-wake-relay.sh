#!/usr/bin/env bash
# Install only on a separate, always-on device in the computer's LAN.
set -euo pipefail
cd -- "$(dirname -- "$0")"
if (( EUID == 0 || $# != 1 )); then
  echo '请在另一台常开设备上用普通用户运行 bash setup-wake-relay.sh 目标电脑有线MAC地址' >&2
  exit 1
fi
export XDG_RUNTIME_DIR="/run/user/$UID"
name=$(/usr/bin/python3 -B - "$1" <<'PY'
import json, subprocess, sys
from pathlib import Path
from wake_relay import magic_packet
mac = sys.argv[1].lower()
magic_packet(mac)
if any(path.read_text().strip().lower() == mac for path in Path('/sys/class/net').glob('*/address')):
    sys.exit('不能在待唤醒电脑上安装，请换用同一局域网内的常开设备。')
s = json.loads(subprocess.check_output(['tailscale','status','--json'],timeout=8))
me = s['Self']
name = me['DNSName'].rstrip('.')
if not me.get('Online') or me.get('Tags') or name not in (s.get('CertDomains') or []):
    sys.exit('请先登录本人 Tailscale 账号并启用 HTTPS，使用无标签设备。')
print(name)
PY
)
target="unix:$XDG_RUNTIME_DIR/codex-wake/wake.sock"
route=$(tailscale serve status --json | /usr/bin/python3 -c '
import json,sys
cfg=json.load(sys.stdin)
host,target=sys.argv[1:]
def used(c):
    return ("8744" in (c.get("TCP") or {}) or
            any(k.endswith(":8744") for group in ("Web","AllowFunnel") for k in (c.get(group) or {})) or
            any(used(f) for f in (c.get("Foreground") or {}).values()))
if not used(cfg): print("new")
elif ((cfg.get("TCP") or {}).get("8744")=={"HTTPS":True} and
      {k:v for k,v in (cfg.get("Web") or {}).items() if k.endswith(":8744")}=={host:{"Handlers":{"/":{"Proxy":target}}}} and
      not any(k.endswith(":8744") and v for k,v in (cfg.get("AllowFunnel") or {}).items()) and
      not any(used(f) for f in (cfg.get("Foreground") or {}).values())): print("ready")
else: sys.exit("8744 已被占用，未修改原有服务。")' "$name:8744" "$target")
if [[ $(loginctl show-user "$USER" -p Linger --value) != yes ]]; then loginctl enable-linger "$USER"; fi
umask 077
install -Dm600 wake_relay.py "$HOME/.local/share/codex-wake/wake_relay.py"
install -Dm600 codex-wake.service "$HOME/.config/systemd/user/codex-wake.service"
mkdir -p "$HOME/.config/codex-wake"
printf 'TARGET_MAC=%s\n' "$1" > "$HOME/.config/codex-wake/target"
systemctl --user daemon-reload
systemctl --user enable codex-wake.service
systemctl --user restart codex-wake.service
for _ in {1..20}; do
  if [[ -S $XDG_RUNTIME_DIR/codex-wake/wake.sock ]]; then break; fi
  sleep 1
done
if [[ ! -S $XDG_RUNTIME_DIR/codex-wake/wake.sock ]]; then
  echo '唤醒页未启动，请检查 journalctl --user -u codex-wake.service -n 20' >&2; exit 1
fi
if [[ $route == new ]]; then sudo tailscale serve --bg --https=8744 "$target"; fi
echo "请用手机打开 https://$name:8744/ 并加入主屏幕。唤醒设备名为 ${name%%.*}"
