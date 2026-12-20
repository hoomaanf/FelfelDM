#!/usr/bin/env bash
set -e

GREEN='\033[0;32m'
BLUE='\033[0;34m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m'

APP_NAME="FelfelDM"
INSTALL_DIR="/opt/felfeldm"
REPO_URL="https://github.com/hoomaanf/FelfelDM.git"

echo -e "${BLUE}"
echo "=================================================="
echo "        $APP_NAME Installer"
echo "=================================================="
echo -e "${NC}"

# ============================================
# If started through sudo, drop back to the invoking user so the build runs
# as a normal user (root-owned build artifacts break later updates).
# ============================================
if [ "${EUID:-$(id -u)}" -eq 0 ] && [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != "root" ] && [ -f "${BASH_SOURCE[0]}" ]; then
    exec sudo -u "$SUDO_USER" -H bash "$(readlink -f "${BASH_SOURCE[0]}")" "$@"
fi

# ============================================
# Check root
# ============================================
if [ "$EUID" -ne 0 ]; then
    SUDO="sudo"
else
    SUDO=""
fi

# ============================================
# Detect distribution by package manager
# ============================================
detect_distro() {
    if command -v pacman &> /dev/null; then
        echo "arch"
    elif command -v apt &> /dev/null || command -v apt-get &> /dev/null; then
        echo "debian"
    elif command -v dnf &> /dev/null; then
        echo "fedora"
    elif command -v yum &> /dev/null; then
        echo "rhel"
    elif command -v zypper &> /dev/null; then
        echo "opensuse"
    elif command -v apk &> /dev/null; then
        echo "alpine"
    else
        echo "unknown"
    fi
}

DISTRO=$(detect_distro)

echo -e "${YELLOW}Detected package manager: $DISTRO${NC}"
echo ""

# ============================================
# Check if running from git clone or standalone
# ============================================
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [ -f "$SCRIPT_DIR/main.py" ]; then
    echo -e "${GREEN}✓ Found local files in: $SCRIPT_DIR${NC}"
    SOURCE_DIR="$SCRIPT_DIR"
else
    echo -e "${YELLOW}⚠ Local files not found. Cloning from GitHub...${NC}"

    if ! command -v git &> /dev/null; then
        echo -e "${RED}❌ git not found. Installing...${NC}"
        case "$DISTRO" in
            arch)   $SUDO pacman -S --needed git --noconfirm ;;
            debian) $SUDO apt update && $SUDO apt install -y git ;;
            fedora|rhel) $SUDO dnf install -y git ;;
            opensuse) $SUDO zypper install -y git ;;
            alpine) $SUDO apk add git ;;
            *) echo -e "${RED}Please install git manually${NC}"; exit 1 ;;
        esac
    fi

    TEMP_DIR=$(mktemp -d)
    echo -e "${YELLOW}📥 Cloning repository...${NC}"
    git clone --depth 1 "$REPO_URL" "$TEMP_DIR"
    SOURCE_DIR="$TEMP_DIR"
fi

# ============================================
# Install dependencies (runtime + build tools)
# ============================================
echo -e "${YELLOW}📦 Installing dependencies...${NC}"
echo ""

case "$DISTRO" in
    arch)
        echo -e "${GREEN}Installing with pacman...${NC}"
        $SUDO pacman -Sy --needed \
            python \
            python-pip \
            gcc \
            patchelf \
            aria2 \
            git \
            papirus-icon-theme \
            yt-dlp \
            --noconfirm
        ;;

    debian)
        echo -e "${GREEN}Installing with apt...${NC}"
        $SUDO apt update
        $SUDO apt install -y \
            python3 \
            python3-venv \
            python3-dev \
            python3-pip \
            gcc \
            patchelf \
            aria2 \
            git \
            papirus-icon-theme \
            yt-dlp
        ;;

    fedora)
        echo -e "${GREEN}Installing with dnf...${NC}"

        echo -e "${YELLOW}Enabling RPM Fusion for extra packages...${NC}"
        $SUDO dnf install -y \
            https://download1.rpmfusion.org/free/fedora/rpmfusion-free-release-$(rpm -E %fedora).noarch.rpm \
            https://download1.rpmfusion.org/nonfree/fedora/rpmfusion-nonfree-release-$(rpm -E %fedora).noarch.rpm 2>/dev/null || true

        $SUDO dnf install -y \
            python3 \
            python3-devel \
            python3-pip \
            gcc \
            patchelf \
            aria2 \
            git \
            yt-dlp || true

        # Papirus icon theme for Fedora - try different package names
        if ! rpm -q papirus-icon-theme &> /dev/null; then
            echo -e "${YELLOW}⚠ Installing papirus-icon-theme...${NC}"
            $SUDO dnf install -y papirus-icon-theme 2>/dev/null || \
            echo -e "${YELLOW}⚠ papirus-icon-theme not available via dnf${NC}"
        fi
        ;;

    rhel)
        echo -e "${GREEN}Installing with yum...${NC}"
        $SUDO yum install -y \
            python3 \
            python3-devel \
            python3-pip \
            gcc \
            patchelf \
            aria2 \
            git
        echo -e "${YELLOW}⚠ papirus-icon-theme not available${NC}"
        echo -e "${YELLOW}⚠ yt-dlp not available, installing via pip${NC}"
        ;;

    opensuse)
        echo -e "${GREEN}Installing with zypper...${NC}"
        $SUDO zypper install -y \
            python3 \
            python3-devel \
            python3-pip \
            gcc \
            patchelf \
            aria2 \
            git \
            yt-dlp || true
        ;;

    alpine)
        echo -e "${GREEN}Installing with apk...${NC}"
        $SUDO apk add \
            python3 \
            python3-dev \
            py3-pip \
            gcc \
            patchelf \
            aria2 \
            git \
            yt-dlp || true
        ;;

    *)
        echo -e "${RED}❌ No supported package manager found!${NC}"
        echo "Please install dependencies manually:"
        echo "  - Python 3.10+ (with venv and development headers)"
        echo "  - gcc, patchelf"
        echo "  - aria2"
        echo "  - git"
        echo "  - yt-dlp"
        exit 1
        ;;
esac

# ============================================
# Make sure yt-dlp is available on PATH
# ============================================
if ! command -v yt-dlp >/dev/null 2>&1; then
    echo -e "${YELLOW}📦 Installing yt-dlp...${NC}"
    pip3 install --break-system-packages yt-dlp 2>/dev/null || \
    pip3 install --user yt-dlp 2>/dev/null || \
    $SUDO pip3 install yt-dlp 2>/dev/null || \
    echo -e "${YELLOW}⚠ Could not install yt-dlp${NC}"
fi

# ============================================
# Build standalone application with Nuitka
# ============================================
echo ""
echo -e "${GREEN}🔨 Building application from source with Nuitka...${NC}"
echo -e "${YELLOW}(This can take several minutes on the first build)${NC}"
echo ""

BUILD_OUT="$SOURCE_DIR/build"
if ! bash "$SOURCE_DIR/build.sh" --output-dir "$BUILD_OUT"; then
    echo -e "${RED}❌ Build failed!${NC}" >&2
    exit 1
fi

EXE_PATH="$(find "$BUILD_OUT" -maxdepth 4 -type f -name 'FelfelDM' -perm -u+x | head -n 1)"
if [ -z "$EXE_PATH" ]; then
    echo -e "${RED}❌ Built executable not found in $BUILD_OUT${NC}" >&2
    exit 1
fi
DIST_ROOT="$(dirname "$EXE_PATH")"
echo -e "${GREEN}✓ Build complete: $EXE_PATH${NC}"

# ============================================
# Stop running instances of the old install
# ============================================
SERVICE_WAS_ACTIVE=0
if systemctl --user is-active --quiet felfeldm.service 2>/dev/null; then
    SERVICE_WAS_ACTIVE=1
    systemctl --user stop felfeldm.service 2>/dev/null || true
fi
for pattern in "/usr/share/felfeldm/main.py" "/opt/felfeldm/FelfelDM"; do
    pkill -f "$pattern" 2>/dev/null || true
done

# ============================================
# Install application into /opt/felfeldm
# ============================================
echo ""
echo -e "${GREEN}📁 Installing application to $INSTALL_DIR...${NC}"

$SUDO rm -rf "$INSTALL_DIR" /usr/share/felfeldm
$SUDO mkdir -p "$INSTALL_DIR"
$SUDO cp -a "$DIST_ROOT/." "$INSTALL_DIR/"
$SUDO chown -R root:root "$INSTALL_DIR"
$SUDO chmod -R a+rX "$INSTALL_DIR"

if [ -f "$SOURCE_DIR/LICENSE" ]; then
    $SUDO mkdir -p /usr/share/licenses/felfeldm
    $SUDO cp "$SOURCE_DIR/LICENSE" /usr/share/licenses/felfeldm/LICENSE
fi

# ============================================
# Create launcher symlinks
# ============================================
$SUDO ln -sfn "$INSTALL_DIR/FelfelDM" /usr/local/bin/FelfelDM
$SUDO ln -sfn "$INSTALL_DIR/FelfelDM" /usr/bin/FelfelDM

# ============================================
# Install icons
# ============================================
echo -e "${YELLOW}🎨 Installing icons...${NC}"

ICON_SRC="$SOURCE_DIR/logo/icon512.png"
if [ -f "$ICON_SRC" ]; then
    for size in 16 32 48 64 128 256 512; do
        $SUDO mkdir -p "/usr/share/icons/hicolor/${size}x${size}/apps"
        $SUDO cp "$ICON_SRC" "/usr/share/icons/hicolor/${size}x${size}/apps/felfeldm.png"
    done
    $SUDO mkdir -p /usr/share/pixmaps
    $SUDO cp "$ICON_SRC" /usr/share/pixmaps/felfeldm.png
    echo -e "${GREEN}✓ Icons installed${NC}"
else
    echo -e "${YELLOW}⚠ Icon file not found${NC}"
fi

# ============================================
# Create desktop file
# ============================================
echo -e "${YELLOW}📁 Creating desktop entry...${NC}"

cat <<'EOF' | $SUDO tee /usr/share/applications/felfeldm.desktop >/dev/null
[Desktop Entry]
Version=1.0
Type=Application
Name=FelfelDM
Comment=Modern Download Manager
Exec=/usr/local/bin/FelfelDM
Icon=felfeldm
Terminal=false
Categories=Network;Utility;
MimeType=x-scheme-handler/magnet;
StartupWMClass=felfeldm
StartupNotify=true
EOF

# ============================================
# Update system caches
# ============================================
echo -e "${YELLOW}🔄 Updating system caches...${NC}"

if command -v update-desktop-database >/dev/null; then
    $SUDO update-desktop-database /usr/share/applications 2>/dev/null || true
fi

if command -v gtk-update-icon-cache >/dev/null; then
    $SUDO gtk-update-icon-cache -f /usr/share/icons/hicolor 2>/dev/null || true
fi

# ============================================
# Update existing user service paths (if the app created one before)
# ============================================
SERVICE_FILE="$HOME/.config/systemd/user/felfeldm.service"
if [ -f "$SERVICE_FILE" ]; then
    sed -i \
        -e "s|^ExecStart=.*|ExecStart=$INSTALL_DIR/FelfelDM --daemon|" \
        -e "s|^WorkingDirectory=.*|WorkingDirectory=$INSTALL_DIR|" \
        "$SERVICE_FILE"
    systemctl --user daemon-reload 2>/dev/null || true
    if [ "$SERVICE_WAS_ACTIVE" = "1" ]; then
        systemctl --user start felfeldm.service 2>/dev/null || true
    fi
fi

# ============================================
# Cleanup temporary clone
# ============================================
if [ -d "${TEMP_DIR:-}" ] && [ "$SOURCE_DIR" = "${TEMP_DIR:-}" ]; then
    rm -rf "$TEMP_DIR"
    echo -e "${GREEN}✓ Cleaned up temporary files${NC}"
fi

# ============================================
# Test
# ============================================
echo ""
echo -e "${YELLOW}🔍 Testing installation...${NC}"

if command -v FelfelDM >/dev/null; then
    echo -e "${GREEN}✅ Command 'FelfelDM' is available${NC}"
else
    echo -e "${RED}❌ Command 'FelfelDM' not found in PATH${NC}"
fi

# ============================================
# Done
# ============================================
echo ""
echo -e "${GREEN}====================================${NC}"
echo -e "${GREEN} ✅ Installation completed successfully${NC}"
echo -e "${GREEN}====================================${NC}"
echo ""
echo -e "${YELLOW}📖 How to run:${NC}"
echo ""
echo -e "  ${GREEN}1. From terminal:${NC}"
echo "     FelfelDM"
echo ""
echo -e "  ${GREEN}2. From application menu:${NC}"
echo "     Search for 'FelfelDM'"
echo ""
echo -e "  ${GREEN}3. Browser extension:${NC}"
echo "     Found in: $INSTALL_DIR/FelfelDM-extension"
echo ""
echo -e "${GREEN}🌶️  Enjoy FelfelDM!${NC}"
