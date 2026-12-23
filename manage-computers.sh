#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
case "${1:-}" in
  add) [[ $# == 2 && $2 =~ ^[A-Za-z0-9+/]{68}$ ]] || { echo '请提供新电脑生成的公钥'; exit 1; }
    read -r id _ < <(/usr/bin/python3 -B machines.py "$2")
    echo "登记电脑 $id。云端转发服务会短暂重连，原电脑的配对和任务会保留。";;
  remove) [[ $# == 2 && $2 =~ ^[0-9]{12}$ ]] || { echo '请提供要移除的 12 位电脑编号'; exit 1; };;
  list) [[ $# == 1 ]] || exit 1;;
  *) echo '用法：bash manage-computers.sh add 公钥 | list | remove 电脑编号';exit 1;;
esac
# Send only the two installer modules and public registration data.
{ sed '/^if __name__ ==/,$d' machines.py; sed '/^from machines import /d' relay_nodes.py; } |
  ssh -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=10 ubuntu@139.155.147.154 "sudo -n /usr/bin/python3 -B - $1 ${2:-}"
