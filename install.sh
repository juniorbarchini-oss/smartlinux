#!/usr/bin/env bash
set -e

SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OPT_DIR="/opt/smartlinux"
BIN_FILE="/usr/local/bin/smartlinux"
DESKTOP_FILE="/usr/share/applications/smartlinux.desktop"
ICONS_BASE="/usr/share/icons/hicolor"

echo "=========================================="
echo "  SmartLinux System Installer (/opt)"
echo "=========================================="

if [ "$EUID" -ne 0 ]; then
    echo "⚠️ This installer requires root privileges to install into /opt and /usr/local/bin."
    echo "   Rerunning with sudo..."
    exec sudo bash "$0" "$@"
fi

# 1. Deploy application files
mkdir -p "$OPT_DIR"
rsync -a --delete --exclude=".git" --exclude="__pycache__" "$SOURCE_DIR/" "$OPT_DIR/"
chown -R root:root "$OPT_DIR"
chmod -R 755 "$OPT_DIR"

# 2. Setup Python virtual environment if missing
if [ ! -d "$OPT_DIR/.venv" ]; then
    echo "📦 Setting up Python virtual environment in $OPT_DIR/.venv..."
    python3 -m venv "$OPT_DIR/.venv"
    "$OPT_DIR/.venv/bin/pip" install --upgrade pip --quiet
    "$OPT_DIR/.venv/bin/pip" install -r "$OPT_DIR/requirements.txt" --quiet
fi

# 2b. Optional: PuTTY's plink, needed only for very old devices (ssh-dss host keys only,
#     e.g. WD My Cloud NAS). SmartLinux works without it for everything else.
if ! command -v plink >/dev/null 2>&1; then
    echo "ℹ️  Optional: 'plink' (PuTTY) not found. It is only needed for legacy SSH devices."
    echo "   Install it with one of:"
    echo "     Debian/Ubuntu:  sudo apt install putty-tools"
    echo "     Arch/Manjaro:   sudo pacman -S putty"
    echo "     Fedora:         sudo dnf install putty"
    echo "     macOS:          brew install putty"
fi

# 2c. Root helper for the USB compatibility mode (started only through pkexec) + polkit action
install -Dm755 "$OPT_DIR/packaging/common/usb-mode-helper" /usr/lib/smartlinux/usb-mode-helper
install -Dm644 "$OPT_DIR/packaging/common/org.smartlinux.usbmode.policy" \
    /usr/share/polkit-1/actions/org.smartlinux.usbmode.policy

# 2d. Root helper for surface scans and rescues (started only through pkexec) + polkit action
install -Dm755 "$OPT_DIR/packaging/common/disk-job-helper" /usr/lib/smartlinux/disk-job-helper
install -Dm644 "$OPT_DIR/packaging/common/org.smartlinux.diskjob.policy" \
    /usr/share/polkit-1/actions/org.smartlinux.diskjob.policy

# 3. Deploy binary wrapper
cat << 'EOF' > "$BIN_FILE"
#!/usr/bin/env bash
cd /opt/smartlinux
if [ -x /opt/smartlinux/.venv/bin/python3 ]; then
    exec /opt/smartlinux/.venv/bin/python3 -m smartlinux.main "$@"
else
    exec python3 -m smartlinux.main "$@"
fi
EOF
chmod 755 "$BIN_FILE"

# 3. Deploy system icons
mkdir -p "$ICONS_BASE/scalable/apps" "$ICONS_BASE/128x128/apps"
if [ -f "$OPT_DIR/smartlinux/assets/icon.svg" ]; then
    cp "$OPT_DIR/smartlinux/assets/icon.svg" "$ICONS_BASE/scalable/apps/smartlinux.svg"
fi
if [ -f "$OPT_DIR/smartlinux/assets/icon.png" ]; then
    cp "$OPT_DIR/smartlinux/assets/icon.png" "$ICONS_BASE/128x128/apps/smartlinux.png"
fi

# 4. Deploy Desktop Entry
cat << 'EOF' > "$DESKTOP_FILE"
[Desktop Entry]
Version=1.0
Type=Application
Name=SmartLinux
GenericName=Disk Diagnostic Tool
Comment=S.M.A.R.T. Disk Health Diagnostics & Monitoring
Exec=/usr/local/bin/smartlinux
Icon=smartlinux
Terminal=false
Categories=System;HardwareSettings;Utility;
Keywords=smart;disk;ssd;hdd;nvme;health;telemetry;diagnostic;storage;
StartupWMClass=smartlinux
StartupNotify=true
EOF
chmod 644 "$DESKTOP_FILE"

# 5. Refresh caches
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database /usr/share/applications/ || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
    gtk-update-icon-cache -f -t "$ICONS_BASE" || true
fi

echo "=========================================="
echo "✅ SmartLinux successfully installed in the OS!"
echo "   • Location:    $OPT_DIR"
echo "   • Binary:      $BIN_FILE"
echo "   • Application: $DESKTOP_FILE"
echo "=========================================="

