#!/usr/bin/env bash
# Install only the current user's launcher. Keep the packaged desktop file intact.
set -euo pipefail
cd -- "$(dirname -- "$0")"
export XDG_RUNTIME_DIR="/run/user/$UID"
export DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"
[[ $EUID != 0 && $(pwd -P) == "$HOME/mobile codex" && -x ./shared_cli.py ]]
case "${1:-}" in
    --launcher-only) systemctl --user is-active --quiet codex-shared.service ;;
    ''|--node) ;;
    *) echo '用法：bash setup-shared.sh [--launcher-only | --node]' >&2; exit 2 ;;
esac
if [[ ${1:-} == --launcher-only && ! -f /usr/share/applications/chatgpt.desktop ]]; then
    echo '没有找到 ChatGPT 桌面应用启动器。' >&2
    exit 1
fi
/usr/bin/python3 -B - <<'PY'
from pathlib import Path
import os, tempfile
src = Path('/usr/share/applications/chatgpt.desktop')
if src.is_file():
    dest = Path.home()/'.local/share/applications'/src.name
    tag = 'X-Codex-Mobile-Shared=true'
    if dest.is_symlink():
        raise SystemExit('已有符号链接形式的 ChatGPT 启动器，未覆盖。请先移除或改为普通文件。')
    text = src.read_text()
    if 'Exec=chatgpt %U\n' not in text:
        raise SystemExit('桌面启动命令已变化，请先核对。')
    if dest.exists() and tag not in dest.read_text().splitlines():
        backup = dest.with_name(dest.name + '.before-codex-mobile')
        if backup.exists() or backup.is_symlink():
            raise SystemExit(f'已有备份文件 {backup}，未覆盖。请先核对。')
        os.replace(dest, backup)
    dest.parent.mkdir(parents=True, exist_ok=True)
    launcher = str(Path.cwd()/'shared_cli.py')
    if any(x in launcher for x in '\n"$`%\\'):
        raise SystemExit('路径包含特殊字符，无法写入桌面启动器。')
    text = text.replace('Exec=chatgpt %U\n', f'{tag}\nExec=/usr/bin/env "CODEX_CLI_PATH={launcher}" /usr/bin/chatgpt %U\n')
    with tempfile.NamedTemporaryFile('w',dir=dest.parent,delete=False) as f:
        f.write(text)
    os.replace(f.name, dest)
PY
if [[ ${1:-} == --launcher-only ]]; then
    echo '双端共享启动器已恢复。已有的独立桌面进程需退出后从应用菜单重新打开。'
    exit 0
fi
systemctl --user enable --now "$PWD/codex-shared.service"
systemctl --user daemon-reload
if [[ ${1:-} != --node ]] && command -v gsettings >/dev/null && gsettings list-schemas | grep -Fx org.gnome.settings-daemon.plugins.power >/dev/null; then
    for source in ac battery; do
        gsettings set org.gnome.settings-daemon.plugins.power "sleep-inactive-$source-type" nothing
    done
fi
