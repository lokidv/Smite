#!/bin/bash
# Smite Node - Offline Native Installer (Docker-free: systemd + Python venv)
#
# Installs the Smite node agent and all tunnel cores (gost, rathole, chisel,
# frpc/frps, backhaul, udp2raw) without Docker, from a self-contained offline
# bundle. Suitable for Iran servers with no Docker/GitHub/international internet.
#
# Run this from inside the extracted bundle: sudo bash scripts/install-node-native.sh
#
# Non-interactive mode (for self-update / automation):
#   sudo bash scripts/install-node-native.sh --yes
#   (or SMITE_NONINTERACTIVE=1)
#   - if /etc/smite-node/.env already exists it is preserved as-is (reinstall/
#     update path: no prompts, no CA paste needed)
#   - on a fresh install, configuration is taken from environment variables:
#     PANEL_ADDRESS (required), PANEL_API_PORT, NODE_API_PORT, NODE_NAME,
#     NODE_ROLE (iran|foreign), and the CA from PANEL_CA or PANEL_CA_FILE.
#
# Safe mode (a server that already runs other services, e.g. x-ui or a hand-built
# tunnel):  SMITE_SAFE_INSTALL=1  (or --safe)
#   - no sysctl / limits / BBR / kernel-module changes
#   - a binary that already exists in /usr/local/bin and differs is left alone; the
#     bundle's own copy is used from /opt/smite-node/bin instead (xray via XRAY_BINARY)

set -e

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m'

progress() { echo -e "${GREEN}OK${NC} $1"; }
warn() { echo -e "${YELLOW}!${NC} $1"; }

NONINTERACTIVE="${SMITE_NONINTERACTIVE:-0}"
CLEAN_TAKEOVER="${CLEAN_TAKEOVER:-0}"
SAFE_INSTALL="${SMITE_SAFE_INSTALL:-0}"
for arg in "$@"; do
    case "$arg" in
        --yes|-y|--non-interactive) NONINTERACTIVE=1 ;;
        --clean-takeover) CLEAN_TAKEOVER=1 ;;
        --safe) SAFE_INSTALL=1 ;;
    esac
done

# apt's needrestart hook restarts every service whose libraries changed, all by
# itself, when apt runs without a terminal. On a host that carries other
# people's services (nginx, x-ui, hand-built tunnels) that is an outage caused
# by installing a prerequisite, so switch it off for everything this script runs.
export NEEDRESTART_MODE=l NEEDRESTART_SUSPEND=1

echo "=== Smite Node Offline Native Installer (no Docker) ==="
echo ""

if [ "$EUID" -ne 0 ]; then
    echo -e "${RED}Please run as root (use sudo)${NC}"
    exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BUNDLE_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
INSTALL_DIR="/opt/smite-node"
CONFIG_DIR="/etc/smite-node"
DATA_DIR="/var/lib/smite-node"

if [ ! -d "$BUNDLE_DIR/node" ] || [ ! -d "$BUNDLE_DIR/wheels/node" ]; then
    echo -e "${RED}Error: this script must be run from inside an offline bundle.${NC}"
    echo "Expected $BUNDLE_DIR/node and $BUNDLE_DIR/wheels/node to exist."
    exit 1
fi

# --- Architecture sanity check ---
ARCH_RAW="$(uname -m)"
case "$ARCH_RAW" in
    x86_64|amd64) ARCH="amd64" ;;
    aarch64|arm64) ARCH="arm64" ;;
    *) ARCH="amd64" ;;
esac
if [ -f "$BUNDLE_DIR/ARCH" ]; then
    BUNDLE_ARCH="$(cat "$BUNDLE_DIR/ARCH" | tr -d '[:space:]')"
    if [ -n "$BUNDLE_ARCH" ] && [ "$BUNDLE_ARCH" != "$ARCH" ]; then
        warn "Bundle architecture ($BUNDLE_ARCH) differs from this system ($ARCH). Binaries/wheels may not run."
    fi
fi

# --- Local prerequisites ---
# Building the venv needs both the venv module AND ensurepip; on Debian/Ubuntu
# ensurepip ships in the version-specific python3.X-venv package. Note that
# `python3 -m venv --help` succeeds even when ensurepip is missing, so test
# ensurepip directly.
PYVER="$(python3 -c 'import sys;print("%d.%d"%sys.version_info[:2])' 2>/dev/null || true)"
need_pkgs=""
command -v python3 >/dev/null 2>&1 || need_pkgs="$need_pkgs python3"
if ! python3 -c 'import ensurepip, venv' >/dev/null 2>&1; then
    need_pkgs="$need_pkgs python3-venv"
    [ -n "$PYVER" ] && need_pkgs="$need_pkgs python${PYVER}-venv"
fi
command -v iptables >/dev/null 2>&1 || need_pkgs="$need_pkgs iptables"
command -v ip >/dev/null 2>&1 || need_pkgs="$need_pkgs iproute2"
command -v pkill >/dev/null 2>&1 || need_pkgs="$need_pkgs procps"
command -v modprobe >/dev/null 2>&1 || need_pkgs="$need_pkgs kmod"
# gcc is only needed to build smite-udp-relay when the bundle does not ship it prebuilt.
if [ ! -x "$BUNDLE_DIR/bin/smite-udp-relay" ]; then
    command -v gcc >/dev/null 2>&1 || need_pkgs="$need_pkgs gcc"
fi
if [ -n "$need_pkgs" ]; then
    warn "Missing prerequisites:$need_pkgs - attempting local install"
    if command -v apt-get >/dev/null 2>&1; then
        DEBIAN_FRONTEND=noninteractive apt-get update -y >/dev/null 2>&1 || true
        # Install each package independently so a version-specific package that
        # is absent on this release (e.g. python3.12-venv on Ubuntu 22.04) does
        # not abort installing the generic python3-venv.
        for pkg in $need_pkgs; do
            DEBIAN_FRONTEND=noninteractive apt-get install -y "$pkg" >/dev/null 2>&1 || true
        done
    fi
fi
if ! python3 -c 'import ensurepip, venv' >/dev/null 2>&1; then
    echo -e "${RED}python3 venv/ensurepip is unavailable and could not be installed.${NC}"
    echo "Install 'python3-venv' (and 'python${PYVER}-venv') from your OS mirror and re-run."
    exit 1
fi
progress "Prerequisites present (python ${PYVER:-unknown})"

# --- Configuration ---
# An existing /etc/smite-node/.env means this is a reinstall/update: preserve
# the configuration (and CA) instead of prompting again.
KEEP_ENV=0
RECONFIGURE=0
if [ "$CLEAN_TAKEOVER" = "1" ]; then
    warn "Clean takeover mode enabled: wiping prior panel identity and state..."
    rm -f "$CONFIG_DIR/.env" 2>/dev/null || true
    rm -rf "$CONFIG_DIR/certs"/* 2>/dev/null || true
    rm -f "$DATA_DIR/node_id" "$DATA_DIR/node.json" "$DATA_DIR/health.json" 2>/dev/null || true
    mkdir -p "$DATA_DIR"
    echo "{}" > "$DATA_DIR/tunnels.json"
fi

if [ -f "$CONFIG_DIR/.env" ]; then
    if [ "$NONINTERACTIVE" = "1" ]; then
        if [ -n "$PANEL_ADDRESS" ]; then
            # Panel-driven (re)install: the panel passed fresh connection
            # settings, so update them in place. This is what lets an admin fix
            # a node that points at the wrong panel host/port (or carries a
            # stale CA) by simply reinstalling it from the panel. Everything
            # else in the .env (node name, custom API port, ...) is preserved.
            RECONFIGURE=1
        else
            # Self-update path: the updater re-runs this script with no
            # connection info, so keep the existing configuration untouched.
            KEEP_ENV=1
        fi
    else
        echo "Existing configuration found at $CONFIG_DIR/.env"
        read -p "Keep existing configuration? [Y/n]: " KEEP_CHOICE
        KEEP_CHOICE=${KEEP_CHOICE:-Y}
        case "$KEEP_CHOICE" in
            [Nn]*) KEEP_ENV=0 ;;
            *) KEEP_ENV=1 ;;
        esac
    fi
fi

if [ "$KEEP_ENV" = "1" ]; then
    progress "Keeping existing configuration ($CONFIG_DIR/.env)"
    NODE_API_PORT="$(grep -E '^NODE_API_PORT=' "$CONFIG_DIR/.env" | head -n1 | cut -d= -f2)"
    NODE_API_PORT=${NODE_API_PORT:-8888}
    mkdir -p "$INSTALL_DIR" "$CONFIG_DIR/certs" "$DATA_DIR"
elif [ "$RECONFIGURE" = "1" ]; then
    # Patch only the panel-connection settings (and CA) into the existing .env,
    # so a misconfigured node is corrected by a panel reinstall while its node
    # name / custom API port are preserved.
    PANEL_API_PORT=${PANEL_API_PORT:-8000}
    NODE_ROLE=${NODE_ROLE:-iran}
    mkdir -p "$INSTALL_DIR" "$CONFIG_DIR/certs" "$DATA_DIR"

    if [ -n "$PANEL_CA_FILE" ] && [ -f "$PANEL_CA_FILE" ]; then
        cp "$PANEL_CA_FILE" "$CONFIG_DIR/certs/ca.crt"
    elif [ -n "$PANEL_CA" ]; then
        printf '%s\n' "$PANEL_CA" > "$CONFIG_DIR/certs/ca.crt"
    fi

    set_env_var() {
        _k="$1"; _v="$2"
        if grep -q "^${_k}=" "$CONFIG_DIR/.env"; then
            sed -i "s|^${_k}=.*|${_k}=\"${_v}\"|" "$CONFIG_DIR/.env"
        else
            echo "${_k}=\"${_v}\"" >> "$CONFIG_DIR/.env"
        fi
    }
    set_env_var PANEL_ADDRESS "$PANEL_ADDRESS"
    set_env_var PANEL_API_PORT "$PANEL_API_PORT"
    set_env_var NODE_ROLE "$NODE_ROLE"
    set_env_var PANEL_CA_PATH "$CONFIG_DIR/certs/ca.crt"

    NODE_API_PORT="$(grep -E '^NODE_API_PORT=' "$CONFIG_DIR/.env" | head -n1 | cut -d= -f2 | tr -d '"')"
    NODE_API_PORT=${NODE_API_PORT:-8888}
    progress "Updated panel connection in $CONFIG_DIR/.env (panel=$PANEL_ADDRESS:$PANEL_API_PORT role=$NODE_ROLE)"
elif [ "$NONINTERACTIVE" = "1" ]; then
    # Fresh non-interactive install: everything comes from the environment.
    if [ -z "$PANEL_ADDRESS" ]; then
        echo -e "${RED}Error: PANEL_ADDRESS environment variable is required in non-interactive mode${NC}"
        exit 1
    fi
    PANEL_API_PORT=${PANEL_API_PORT:-8000}
    NODE_API_PORT=${NODE_API_PORT:-8888}
    NODE_NAME=${NODE_NAME:-node-1}
    NODE_ROLE=${NODE_ROLE:-iran}

    mkdir -p "$INSTALL_DIR" "$CONFIG_DIR/certs" "$DATA_DIR"

    if [ -n "$PANEL_CA_FILE" ] && [ -f "$PANEL_CA_FILE" ]; then
        cp "$PANEL_CA_FILE" "$CONFIG_DIR/certs/ca.crt"
    elif [ -n "$PANEL_CA" ]; then
        printf '%s\n' "$PANEL_CA" > "$CONFIG_DIR/certs/ca.crt"
    fi
    if [ ! -s "$CONFIG_DIR/certs/ca.crt" ]; then
        echo -e "${RED}Error: CA certificate is required (set PANEL_CA or PANEL_CA_FILE)${NC}"
        exit 1
    fi
    progress "Non-interactive configuration: panel=$PANEL_ADDRESS role=$NODE_ROLE"
else
    echo ""
    echo "Configuration:"
    read -p "Panel address (host or host:port, e.g. panel.example.com): " PANEL_ADDRESS
    if [ -z "$PANEL_ADDRESS" ]; then
        echo -e "${RED}Error: Panel address is required${NC}"
        exit 1
    fi

    read -p "Panel API port (must match panel PANEL_PORT, default: 8000): " PANEL_API_PORT
    PANEL_API_PORT=${PANEL_API_PORT:-8000}

    read -p "Node API port (default: 8888): " NODE_API_PORT
    NODE_API_PORT=${NODE_API_PORT:-8888}

    read -p "Node name (default: node-1): " NODE_NAME
    NODE_NAME=${NODE_NAME:-node-1}

    echo ""
    echo "=== Server Role ==="
    echo "1) Iran Server (runs tunnel servers, accepts connections from foreign side)"
    echo "2) Foreign Server (runs tunnel clients, connects out to Iran side)"
    read -p "Enter choice [1 or 2] (default: 1): " ROLE_CHOICE
    ROLE_CHOICE=${ROLE_CHOICE:-1}
    if [ "$ROLE_CHOICE" = "2" ]; then
        NODE_ROLE="foreign"
        CA_SOURCE="Servers > View CA Certificate"
        echo "Selected: Foreign Server"
    else
        NODE_ROLE="iran"
        CA_SOURCE="Nodes > View CA Certificate"
        echo "Selected: Iran Server"
    fi

    echo ""
    echo "=== CA Certificate ==="
    echo "Paste the CA certificate from the panel (copy from $CA_SOURCE)."
    echo "Press Enter on an empty line to finish:"
    echo ""
    PANEL_CA_CONTENT=""
    has_content=false
    while IFS= read -r line; do
        if [ -z "$line" ]; then
            if [ "$has_content" = true ]; then break; fi
            continue
        else
            has_content=true
            PANEL_CA_CONTENT="${PANEL_CA_CONTENT}${line}\n"
        fi
    done

    if [ -z "$PANEL_CA_CONTENT" ]; then
        echo -e "${RED}Error: CA certificate is required${NC}"
        exit 1
    fi

    # --- Directories ---
    mkdir -p "$INSTALL_DIR" "$CONFIG_DIR/certs" "$DATA_DIR"

    # --- Save CA certificate ---
    echo -e "$PANEL_CA_CONTENT" > "$CONFIG_DIR/certs/ca.crt"
    if [ ! -s "$CONFIG_DIR/certs/ca.crt" ]; then
        echo -e "${RED}Error: Failed to save CA certificate${NC}"
        exit 1
    fi
    progress "CA certificate saved to $CONFIG_DIR/certs/ca.crt"
fi

# --- Copy application source ---
rm -rf "$INSTALL_DIR/app" "$INSTALL_DIR/main.py" "$INSTALL_DIR/requirements.txt"
cp -r "$BUNDLE_DIR/node/app" "$INSTALL_DIR/app"
cp "$BUNDLE_DIR/node/main.py" "$INSTALL_DIR/main.py"
cp "$BUNDLE_DIR/node/requirements.txt" "$INSTALL_DIR/requirements.txt"
if [ -f "$BUNDLE_DIR/node/smite-udp-relay.c" ]; then
    cp "$BUNDLE_DIR/node/smite-udp-relay.c" "$INSTALL_DIR/smite-udp-relay.c"
fi
rm -rf "$INSTALL_DIR/cli"
cp -r "$BUNDLE_DIR/cli" "$INSTALL_DIR/cli"
# Version marker so the node reports the installed bundle version
if [ -f "$BUNDLE_DIR/VERSION" ]; then
    cp "$BUNDLE_DIR/VERSION" "$INSTALL_DIR/VERSION"
fi
progress "Application files installed to $INSTALL_DIR"

# --- Tunnel binaries ---
if [ -d "$BUNDLE_DIR/bin" ]; then
    OWN_XRAY=""
    for b in "$BUNDLE_DIR/bin/"*; do
        [ -f "$b" ] || continue
        name="$(basename "$b")"
        dest="/usr/local/bin/$name"
        if [ "$SAFE_INSTALL" = "1" ] && [ -e "$dest" ] && ! cmp -s "$b" "$dest"; then
            # Somebody else's binary (x-ui, a hand-built tunnel...) already owns this
            # name: leave it alone and run ours from our own directory.
            warn "safe mode: $dest exists and differs - left untouched, using our own copy"
            mkdir -p "$INSTALL_DIR/bin"
            install -m 0755 "$b" "$INSTALL_DIR/bin/$name"
            [ "$name" = "xray" ] && OWN_XRAY="$INSTALL_DIR/bin/xray"
            continue
        fi
        install -m 0755 "$b" "$dest"
    done
    progress "Tunnel binaries installed to /usr/local/bin (gost, rathole, chisel, frpc, frps, backhaul, udp2raw, nfqws, smite-udp-relay, rstund, rstunc, xray, hysteria, tuic-server, tuic-client, usque)"
else
    echo -e "${RED}No bin/ directory in bundle; node cannot run tunnels without binaries.${NC}"
    exit 1
fi

# Ensure smite-udp-relay is compiled and executable in /usr/local/bin
if [ ! -x "/usr/local/bin/smite-udp-relay" ]; then
    relay_src=""
    if [ -f "$INSTALL_DIR/smite-udp-relay.c" ]; then
        relay_src="$INSTALL_DIR/smite-udp-relay.c"
    elif [ -f "$BUNDLE_DIR/node/smite-udp-relay.c" ]; then
        relay_src="$BUNDLE_DIR/node/smite-udp-relay.c"
    fi
    if [ -n "$relay_src" ] && command -v gcc >/dev/null 2>&1; then
        gcc -O3 -o /usr/local/bin/smite-udp-relay "$relay_src" 2>/dev/null && chmod 0755 /usr/local/bin/smite-udp-relay || true
        progress "smite-udp-relay compiled into /usr/local/bin/smite-udp-relay"
    fi
fi

# --- Python virtual environment (offline-first, PyPI fallback if reachable) ---
echo ""
echo "Creating Python virtual environment (offline)..."
python3 -m venv "$INSTALL_DIR/.venv"
VENV_PIP="$INSTALL_DIR/.venv/bin/pip"
WHEEL_DIR="$BUNDLE_DIR/wheels/node"
REQ_FILE="$INSTALL_DIR/requirements.txt"
"$VENV_PIP" install --no-index --upgrade pip 2>/dev/null || true
if "$VENV_PIP" install --no-index --find-links="$WHEEL_DIR" -r "$REQ_FILE"; then
    progress "Python dependencies installed from offline wheels"
else
    # The bundle is missing one or more wheels for this Python/arch (e.g. a
    # partial download, or a bundle built for a different Python). If this
    # server can reach PyPI, pull only the missing wheels from there.
    warn "Offline wheels are incomplete for this Python ($(python3 -V 2>&1 | awk '{print $2}'))."
    warn "Trying PyPI for the missing wheels (this server appears to have internet)..."
    if "$VENV_PIP" install --find-links="$WHEEL_DIR" -r "$REQ_FILE"; then
        progress "Python dependencies installed (offline wheels + PyPI for the gaps)"
    else
        echo -e "${RED}Could not install Python dependencies.${NC}"
        echo "The offline bundle is missing wheels for this Python version and PyPI is not reachable."
        echo "Fix one of these and re-run:"
        echo "  - Re-download the bundle matching this server's Python (py310/py311/py312);"
        echo "    a truncated download silently drops wheels."
        echo "  - Or give this server internet access to PyPI."
        exit 1
    fi
fi

# --- .env ---
# Only a true fresh install writes the whole file. KEEP_ENV (self-update) leaves
# it untouched and RECONFIGURE (panel reinstall) has already patched it in place.
if [ "$KEEP_ENV" != "1" ] && [ "$RECONFIGURE" != "1" ]; then
    cat > "$CONFIG_DIR/.env" << EOF
NODE_API_PORT="$NODE_API_PORT"
NODE_NAME="$NODE_NAME"
NODE_ROLE="$NODE_ROLE"

PANEL_CA_PATH="$CONFIG_DIR/certs/ca.crt"
PANEL_ADDRESS="$PANEL_ADDRESS"
PANEL_API_PORT="$PANEL_API_PORT"
EOF
    progress "Configuration written to $CONFIG_DIR/.env"
fi

# A binary kept out of /usr/local/bin (safe mode) is handed to the node explicitly.
if [ -n "${OWN_XRAY:-}" ] && [ -f "$CONFIG_DIR/.env" ]; then
    sed -i '/^XRAY_BINARY=/d' "$CONFIG_DIR/.env"
    echo "XRAY_BINARY=\"$OWN_XRAY\"" >> "$CONFIG_DIR/.env"
    progress "XRAY_BINARY set to $OWN_XRAY"
fi

# Refresh SMITE_VERSION in .env so the node reports the installed version
if [ -f "$BUNDLE_DIR/VERSION" ]; then
    BUNDLE_VERSION="$(cat "$BUNDLE_DIR/VERSION" | tr -d '[:space:]')"
    if [ -n "$BUNDLE_VERSION" ] && [ "$BUNDLE_VERSION" != "offline" ]; then
        if grep -q "^SMITE_VERSION=" "$CONFIG_DIR/.env"; then
            sed -i "s|^SMITE_VERSION=.*|SMITE_VERSION=$BUNDLE_VERSION|" "$CONFIG_DIR/.env"
        else
            echo "SMITE_VERSION=$BUNDLE_VERSION" >> "$CONFIG_DIR/.env"
        fi
        progress "Version set to $BUNDLE_VERSION"
    fi
fi

# --- Network optimizations ---
if [ "$SAFE_INSTALL" = "1" ]; then
    progress "Safe mode: sysctl, limits, BBR and kernel-module changes skipped"
else
echo ""
echo "Applying network optimizations..."
if [ -f "/etc/sysctl.conf" ]; then
    if [ ! -f "/etc/sysctl.conf.smite-backup" ]; then
        cp /etc/sysctl.conf /etc/sysctl.conf.smite-backup
    fi
    if ! grep -q "# Smite Network Optimizations" /etc/sysctl.conf; then
        cat >> /etc/sysctl.conf << 'EOF'

# Smite Network Optimizations
net.core.somaxconn = 65535
net.core.netdev_max_backlog = 5000
net.ipv4.tcp_max_syn_backlog = 8192
net.ipv4.ip_local_port_range = 10000 65535
net.ipv4.tcp_tw_reuse = 1
net.ipv4.tcp_fin_timeout = 30
net.ipv4.tcp_keepalive_time = 600
net.ipv4.tcp_keepalive_intvl = 60
net.ipv4.tcp_keepalive_probes = 3
net.ipv4.tcp_slow_start_after_idle = 0
net.core.rmem_max = 16777216
net.core.wmem_max = 16777216
net.ipv4.tcp_rmem = 4096 87380 16777216
net.ipv4.tcp_wmem = 4096 65536 16777216
net.ipv4.udp_mem = 3145728 4194304 16777216
net.ipv4.ip_forward = 1
net.ipv6.conf.all.forwarding = 1
EOF
        sysctl -p > /dev/null 2>&1 || true
        progress "Network optimizations applied"
    else
        progress "Network optimizations already applied"
    fi
fi

if [ -f "/etc/security/limits.conf" ]; then
    if ! grep -q "# Smite File Descriptor Limits" /etc/security/limits.conf; then
        cat >> /etc/security/limits.conf << 'EOF'

# Smite File Descriptor Limits
* soft nofile 65535
* hard nofile 65535
root soft nofile 65535
root hard nofile 65535
EOF
        progress "File descriptor limits increased"
    fi
    ulimit -n 65535 2>/dev/null || true
fi

if modprobe -n tcp_bbr 2>/dev/null; then
    if ! grep -q "tcp_bbr" /etc/modules-load.d/*.conf 2>/dev/null && ! grep -q "tcp_bbr" /etc/modules 2>/dev/null; then
        echo "tcp_bbr" | tee -a /etc/modules-load.d/smite.conf > /dev/null 2>&1 || echo "tcp_bbr" >> /etc/modules 2>/dev/null || true
        modprobe tcp_bbr 2>/dev/null || true
        sysctl -w net.ipv4.tcp_congestion_control=bbr > /dev/null 2>&1 || true
        sysctl -w net.core.default_qdisc=fq > /dev/null 2>&1 || true
        progress "BBR congestion control enabled"
    fi
fi

# Ensure tun device is available for tun-based cores
if [ ! -e /dev/net/tun ]; then
    mkdir -p /dev/net
    mknod /dev/net/tun c 10 200 2>/dev/null || true
    chmod 600 /dev/net/tun 2>/dev/null || true
fi
modprobe tun 2>/dev/null || true

# Ensure netfilter and queue modules for zapret and nextgen tunnels
for mod in nfnetlink nfnetlink_queue xt_NFQUEUE xt_mark ip_tables iptable_nat iptable_mangle; do
    modprobe "$mod" 2>/dev/null || true
    if ! grep -q "^${mod}$" /etc/modules-load.d/*.conf 2>/dev/null && ! grep -q "^${mod}$" /etc/modules 2>/dev/null; then
        echo "$mod" | tee -a /etc/modules-load.d/smite.conf > /dev/null 2>&1 || echo "$mod" >> /etc/modules 2>/dev/null || true
    fi
done
fi

# --- CLI ---
echo ""
echo "Installing CLI..."
cp "$INSTALL_DIR/cli/smite-node.py" /usr/local/bin/smite-node
chmod +x /usr/local/bin/smite-node
progress "CLI installed (smite-node)"

# --- systemd service ---
echo ""
echo "Installing systemd service..."
cp "$BUNDLE_DIR/deploy/systemd/smite-node.service" /etc/systemd/system/smite-node.service
systemctl daemon-reload
systemctl enable smite-node >/dev/null 2>&1 || true
systemctl restart smite-node
progress "smite-node service enabled and started"

sleep 4

echo ""
if systemctl is-active --quiet smite-node; then
    echo -e "${GREEN}Smite Node installed successfully (native, no Docker)!${NC}"
    echo ""
    echo "Node API: http://localhost:$NODE_API_PORT"
    echo ""
    echo "Manage with: smite-node status | smite-node restart | smite-node logs"
else
    echo -e "${RED}Installation completed but the node service is not active.${NC}"
    echo "Check logs with: journalctl -u smite-node -n 100 --no-pager"
    exit 1
fi
