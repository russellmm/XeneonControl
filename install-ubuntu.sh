#!/usr/bin/env bash
set -euo pipefail
task_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
permissions_only=false
system_only=false
for arg in "$@"; do
    case "$arg" in
        --permissions-only) permissions_only=true ;;
        --system-only) system_only=true ;;
        -h|--help)
            echo 'Usage: bash install-ubuntu.sh [--permissions-only]'
            echo 'Install Ubuntu dependencies, monitor USB permissions, and an application-menu shortcut.'
            echo '--permissions-only skips package installation when dependencies are already installed.'
            exit 0 ;;
        *) echo "Unknown option: $arg" >&2; exit 2 ;;
    esac
done

if (( EUID != 0 )); then
    system_args=(--system-only)
    if $permissions_only; then system_args+=(--permissions-only); fi
    if [[ -t 0 ]]; then
        sudo /bin/bash "$task_dir/install-ubuntu.sh" "${system_args[@]}"
    elif command -v pkexec >/dev/null; then
        pkexec /bin/bash "$task_dir/install-ubuntu.sh" "${system_args[@]}"
    else
        echo 'Administrator authentication is required. Run this installer in a terminal.' >&2
        exit 1
    fi
else
    if ! $permissions_only; then
        apt-get update
        apt-get install -y --no-install-recommends python3 python3-tk libusb-1.0-0 python3-gi gir1.2-gtk-3.0 gir1.2-ayatanaappindicator3-0.1
    fi
    install -m 0644 "$task_dir/70-xeneon-control.rules" /etc/udev/rules.d/70-xeneon-control.rules
    udevadm control --reload-rules
    udevadm trigger --action=add --subsystem-match=usb --attr-match=idVendor=1b1c --attr-match=idProduct=0d05
    udevadm settle --timeout=10
    echo 'XENEON USB permission rule installed.'
    if $system_only; then exit 0; fi
fi

# Keep desktop files owned by the desktop user, never root.
if (( EUID != 0 )); then
    /usr/bin/python3 - "$task_dir" <<'PYDESKTOP'
import os
from pathlib import Path
import sys

project = Path(sys.argv[1])
applications = Path(os.environ.get('XDG_DATA_HOME', str(Path.home() / '.local/share'))) / 'applications'
applications.mkdir(parents=True, exist_ok=True)
# Desktop Entry escaping is separate from shell quoting. Percent starts a field code.
script = str(project / 'xeneon_control.py').replace('%', '%%')
for char in ('\\', '"', '`', '$'):
    script = script.replace(char, '\\' + char)
script = script.replace('\\', '\\\\')
entry = applications / 'xeneon-control.desktop'
entry.write_text(
    '[Desktop Entry]\nType=Application\nName=Xeneon Control\n'
    'Comment=Control the Corsair XENEON 32UHD144 monitor\n'
    f'Exec=/usr/bin/python3 "{script}"\n'
    'Icon=video-display\nTerminal=false\nCategories=Settings;HardwareSettings;\n',
    encoding='utf-8')
print('Application shortcut installed:', entry)
PYDESKTOP
fi
echo 'Setup complete. Open Xeneon Control from the application menu, or run: bash launch-ubuntu.sh'
echo 'If USB is still unavailable, reconnect the monitor USB data cable and click Refresh.'
