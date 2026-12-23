#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
if (( EUID == 0 )); then echo '请用普通用户运行，不要用 sudo 启动 Codex。' >&2; exit 1; fi
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$UID}"
case "${1:-setup}" in
  setup) exec bash ./setup-service.sh ;;
  pair|migrate|revoke) exec /usr/bin/python3 -B mobile_service.py "$1" ;;
  status)
    result=0
    prefix=codex
    if [[ -f "$HOME/.config/codex-mobile/relay.env" ]] && grep -q '^NODE_PORT=' "$HOME/.config/codex-mobile/relay.env"; then
      prefix=codex-node
    fi
    for unit in codex-shared codex-mobile "$prefix-tunnel" "$prefix-https"; do
      enabled=$(systemctl --user is-enabled "$unit.service") || result=1
      running=$(systemctl --user is-active "$unit.service") || result=1
      printf '%-16s %s · %s\n' "$unit" "$enabled" "$running"
    done
    loginctl show-user "$USER" -p Linger
    /usr/bin/python3 -B mobile_service.py status || result=1
    /usr/bin/python3 -B mobile_service.py desktop-status || result=1
    name=$(/usr/bin/python3 -B -c 'from mobile_service import relay_host; print(relay_host())')
    echo "手机入口 https://$name/"
    curl --noproxy '*' -fsS --max-time 10 "https://$name/app.webmanifest" | /usr/bin/python3 -B -c '
import sys, json
try:
    print("公网 HTTPS 正常 · 网页", json.load(sys.stdin)["codex"]["version"])
except (ValueError, TypeError, KeyError):
    sys.exit("公网检查失败，请检查电脑网络、隧道与证书服务。")' || result=1
    exit "$result" ;;
  foreground) shift ;;
  --*) ;;
  *) echo '用法：bash start.sh [setup|status|pair|migrate|revoke|foreground]' >&2; exit 2 ;;
esac
case " ${*} " in
  *" --bind "*|*" --bind="*|*" --lan "*|*" --tailscale "*|*" --app "*) ;;
  *) set -- --bind 127.0.0.1 "$@" ;;
esac
exec python3 -B server.py "$@"
