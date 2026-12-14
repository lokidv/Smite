#!/bin/bash
# Smite - Offline Bundle Builder
#
# Run this on a machine WITH internet access (ideally same OS/arch as the target
# Iran server, or inside a manylinux/Ubuntu container). It produces a single
# self-contained tarball:  smite-offline-<arch>.tar.gz
#
# The tarball contains everything needed to install the panel or node WITHOUT
# Docker, GitHub, PyPI, npm, or any international internet access:
#   - panel/ and node/ source
#   - prebuilt frontend (frontend-dist/)
#   - pip wheels (wheels/panel, wheels/node)
#   - tunnel binaries (bin/): gost, rathole, chisel, frpc, frps, backhaul, udp2raw, nfqws (zapret), rstund/rstunc (trusttunnel), xray (snispoof), hysteria (hysteria2), tuic-server/tuic-client (tuic), usque (warp)
#   - systemd units, CLIs, and the native installers
#
# Transfer the tarball to the offline server, extract it, then run:
#   sudo bash scripts/install-native.sh        # for the panel
#   sudo bash scripts/install-node-native.sh   # for a node
#
# Configuration via environment variables:
#   TARGET_ARCH       amd64 | arm64        (default: host arch)
#   TARGET_PY         e.g. 311, 312        (cross-download wheels for this CPython)
#   TARGET_PLATFORM   e.g. manylinux2014_x86_64 (enable cross-platform wheel download)
#   SKIP_FRONTEND     1 to skip npm build (reuse existing frontend/dist)

set -euo pipefail

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m'
progress() { echo -e "${GREEN}OK${NC} $1"; }
warn() { echo -e "${YELLOW}!${NC} $1"; }
fail() { echo -e "${RED}ERROR${NC} $1"; exit 1; }

# --- Pinned versions (kept in sync with panel/Dockerfile and node/Dockerfile) ---
FRP_VERSION="0.65.0"
RATHOLE_VERSION="0.5.0"
GOST_VERSION="2.12.0"
CHISEL_VERSION="1.11.3"
BACKHAUL_VERSION="0.7.2"
BACKHAUL_SHA256_AMD64="57bf95c2eabeddb1152d2e94ac42f4310883ce0fb909ee2a57bd53503b2dabbc"
BACKHAUL_SHA256_ARM64="9a424c97ff16fc3f682e8314c418790d2b5bf3136e008edbb6cd402ea00999f6"
UDP2RAW_VERSION="20230206.0"
ZAPRET_VERSION="v72.12"
# TrustTunnel ships the rstun (rstund/rstunc) QUIC binaries.
RSTUN_VERSION="0.7.4"
# Xray-core: front proxy for the snispoof core (SNI-spoof + zapret).
XRAY_VERSION="26.3.27"
# Hysteria2: QUIC/HTTP3 carrier core (WireGuard UDP + V2Ray TCP tunneling).
HYSTERIA_VERSION="2.9.2"
# TUIC: second QUIC carrier (Itsusinn/tuic, native TCP/UDP port forwarding).
TUIC_VERSION="1.8.6"
# usque: Cloudflare WARP-MASQUE client (Diniboy1123/usque) for SOCKS5 egress.
USQUE_VERSION="3.0.0"

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# --- Resolve target arch ---
ARCH="${TARGET_ARCH:-}"
if [ -z "$ARCH" ]; then
    case "$(uname -m)" in
        x86_64|amd64) ARCH="amd64" ;;
        aarch64|arm64) ARCH="arm64" ;;
        *) ARCH="amd64" ;;
    esac
fi
case "$ARCH" in
    # rathole publishes no gnu build for aarch64 -> use the static musl build there
    amd64) RATHOLE_TARGET="x86_64-unknown-linux-gnu"; UDP2RAW_ASSET="udp2raw_amd64"; ZAPRET_ARCH="linux-x86_64"; RSTUN_ASSET="rstun-linux-x86_64.tar.gz"; XRAY_ASSET="Xray-linux-64.zip"; HYSTERIA_ASSET="hysteria-linux-amd64"; TUIC_SERVER_ASSET="tuic-server-x86_64-linux"; TUIC_CLIENT_ASSET="tuic-client-x86_64-linux"; USQUE_ASSET="usque_${USQUE_VERSION}_linux_amd64.zip" ;;
    arm64) RATHOLE_TARGET="aarch64-unknown-linux-musl"; UDP2RAW_ASSET="udp2raw_arm"; ZAPRET_ARCH="linux-arm64"; RSTUN_ASSET="rstun-linux-aarch64.tar.gz"; XRAY_ASSET="Xray-linux-arm64-v8a.zip"; HYSTERIA_ASSET="hysteria-linux-arm64"; TUIC_SERVER_ASSET="tuic-server-aarch64-linux"; TUIC_CLIENT_ASSET="tuic-client-aarch64-linux"; USQUE_ASSET="usque_${USQUE_VERSION}_linux_arm64.zip" ;;
    *) fail "Unsupported TARGET_ARCH: $ARCH (use amd64 or arm64)" ;;
esac
progress "Target architecture: $ARCH"

for tool in curl tar unzip gzip python3; do
    command -v "$tool" >/dev/null 2>&1 || fail "Required tool not found: $tool"
done

if [ -f "$REPO_ROOT/VERSION" ]; then
    VERSION="$(cat "$REPO_ROOT/VERSION" | tr -d '[:space:]')"
else
    VERSION="$(git -C "$REPO_ROOT" describe --tags --abbrev=0 2>/dev/null || echo "offline")"
fi

STAGE_NAME="smite-offline-${ARCH}"
STAGE="$(mktemp -d)/${STAGE_NAME}"
mkdir -p "$STAGE/bin" "$STAGE/wheels/panel" "$STAGE/wheels/node" "$STAGE/scripts" "$STAGE/deploy/systemd"
DL="$(mktemp -d)"

cleanup() { rm -rf "$DL"; }
trap cleanup EXIT

echo ""
echo "=== Building Smite offline bundle ($STAGE_NAME, version $VERSION) ==="

# --- 1. Copy application source (exclude caches / VCS / local state) ---
echo ""
echo "[1/6] Copying source..."
copy_src() {
    local src="$1" dst="$2"
    mkdir -p "$dst"
    tar -C "$src" \
        --exclude='__pycache__' --exclude='*.pyc' --exclude='.git' \
        --exclude='.venv' --exclude='venv' --exclude='data' \
        --exclude='node_modules' \
        -cf - . | tar -C "$dst" -xf -
}
copy_src "$REPO_ROOT/panel" "$STAGE/panel"
copy_src "$REPO_ROOT/node" "$STAGE/node"
copy_src "$REPO_ROOT/cli" "$STAGE/cli"
cp "$REPO_ROOT/deploy/systemd/smite-panel.service" "$STAGE/deploy/systemd/"
cp "$REPO_ROOT/deploy/systemd/smite-node.service" "$STAGE/deploy/systemd/"
cp "$REPO_ROOT/scripts/install-native.sh" "$STAGE/scripts/"
cp "$REPO_ROOT/scripts/install-node-native.sh" "$STAGE/scripts/"
echo "$VERSION" > "$STAGE/VERSION"
echo "$ARCH" > "$STAGE/ARCH"
progress "Source copied"

# --- 2. Build frontend ---
echo ""
echo "[2/6] Building frontend..."
if [ "${SKIP_FRONTEND:-0}" = "1" ] && [ -d "$REPO_ROOT/frontend/dist" ]; then
    warn "SKIP_FRONTEND=1, reusing existing frontend/dist"
else
    command -v npm >/dev/null 2>&1 || fail "npm not found (needed to build frontend; set SKIP_FRONTEND=1 to reuse an existing build)"
    ( cd "$REPO_ROOT/frontend" && (npm ci --no-audit --no-fund || npm install --no-audit --no-fund) && npm run build )
fi
[ -f "$REPO_ROOT/frontend/dist/index.html" ] || fail "frontend/dist/index.html not found after build"
cp -r "$REPO_ROOT/frontend/dist" "$STAGE/frontend-dist"
progress "Frontend built and staged"

# --- 3. Download Python wheels ---
echo ""
echo "[3/6] Downloading Python wheels..."
PIP_XARGS=()
if [ -n "${TARGET_PLATFORM:-}" ]; then
    PIP_XARGS+=("--platform" "$TARGET_PLATFORM" "--only-binary=:all:")
    [ -n "${TARGET_PY:-}" ] && PIP_XARGS+=("--python-version" "$TARGET_PY")
    warn "Cross-downloading wheels for platform=$TARGET_PLATFORM py=${TARGET_PY:-host}"
else
    PIP_XARGS+=("--prefer-binary")
    warn "Downloading wheels for the host interpreter ($(python3 -V 2>&1)); run this on the same OS/arch/python as the target for best results"
fi
python3 -m pip download "${PIP_XARGS[@]}" -r "$REPO_ROOT/panel/requirements.txt" -d "$STAGE/wheels/panel"
python3 -m pip download "${PIP_XARGS[@]}" -r "$REPO_ROOT/node/requirements.txt" -d "$STAGE/wheels/node"

# Some packages have no prebuilt wheel on PyPI for this arch/python (e.g. psutil
# on aarch64). pip then downloads the sdist, which the OFFLINE server could not
# build (no compiler). Build those into real wheels here, on the build machine.
build_missing_wheels() {
    local dir="$1" f found=0
    for f in "$dir"/*.tar.gz "$dir"/*.zip; do
        [ -e "$f" ] || continue
        found=1
        warn "No PyPI wheel for $(basename "$f") - building it locally"
        python3 -m pip wheel --no-deps --wheel-dir "$dir" "$f" \
            || fail "Could not build a wheel from $(basename "$f"). Install build tools on THIS machine (apt install -y build-essential python3-dev) and re-run."
        rm -f "$f"
    done
    [ "$found" = "1" ] && progress "Built wheels from sdists in $(basename "$dir")"
    return 0
}
build_missing_wheels "$STAGE/wheels/panel"
build_missing_wheels "$STAGE/wheels/node"
progress "Wheels downloaded"

# --- 4. Download tunnel binaries ---
echo ""
echo "[4/6] Downloading tunnel binaries for $ARCH..."

dl() { curl -fsSL "$1" -o "$2" || fail "Download failed: $1"; }

# frp (frpc + frps)
dl "https://github.com/fatedier/frp/releases/download/v${FRP_VERSION}/frp_${FRP_VERSION}_linux_${ARCH}.tar.gz" "$DL/frp.tar.gz"
tar -xzf "$DL/frp.tar.gz" -C "$DL"
install -m 0755 "$(find "$DL" -type f -name frpc | head -n1)" "$STAGE/bin/frpc"
install -m 0755 "$(find "$DL" -type f -name frps | head -n1)" "$STAGE/bin/frps"
progress "frp ${FRP_VERSION} (frpc, frps)"

# rathole
dl "https://github.com/rapiz1/rathole/releases/download/v${RATHOLE_VERSION}/rathole-${RATHOLE_TARGET}.zip" "$DL/rathole.zip"
unzip -qo "$DL/rathole.zip" -d "$DL/rathole"
install -m 0755 "$(find "$DL/rathole" -type f -name rathole | head -n1)" "$STAGE/bin/rathole"
progress "rathole ${RATHOLE_VERSION}"

# gost
dl "https://github.com/ginuerzh/gost/releases/download/v${GOST_VERSION}/gost_${GOST_VERSION}_linux_${ARCH}.tar.gz" "$DL/gost.tar.gz"
tar -xzf "$DL/gost.tar.gz" -C "$DL"
install -m 0755 "$(find "$DL" -type f -name gost | head -n1)" "$STAGE/bin/gost"
progress "gost ${GOST_VERSION}"

# chisel
dl "https://github.com/jpillora/chisel/releases/download/v${CHISEL_VERSION}/chisel_${CHISEL_VERSION}_linux_${ARCH}.gz" "$DL/chisel.gz"
gunzip -c "$DL/chisel.gz" > "$DL/chisel"
install -m 0755 "$DL/chisel" "$STAGE/bin/chisel"
progress "chisel ${CHISEL_VERSION}"

# backhaul (with SHA256 verification)
dl "https://github.com/Musixal/Backhaul/releases/download/v${BACKHAUL_VERSION}/backhaul_linux_${ARCH}.tar.gz" "$DL/backhaul.tar.gz"
if [ "$ARCH" = "amd64" ]; then EXPECTED_SHA="$BACKHAUL_SHA256_AMD64"; else EXPECTED_SHA="$BACKHAUL_SHA256_ARM64"; fi
echo "${EXPECTED_SHA}  $DL/backhaul.tar.gz" | sha256sum -c - || fail "backhaul checksum mismatch"
tar -xzf "$DL/backhaul.tar.gz" -C "$DL"
install -m 0755 "$(find "$DL" -type f -name backhaul | head -n1)" "$STAGE/bin/backhaul"
progress "backhaul ${BACKHAUL_VERSION} (sha256 verified)"

# udp2raw
dl "https://github.com/wangyu-/udp2raw/releases/download/${UDP2RAW_VERSION}/udp2raw_binaries.tar.gz" "$DL/udp2raw.tar.gz"
mkdir -p "$DL/udp2raw"
tar -xzf "$DL/udp2raw.tar.gz" -C "$DL/udp2raw"
UDP2RAW_BIN="$(find "$DL/udp2raw" -type f -name "$UDP2RAW_ASSET" | head -n1)"
[ -n "$UDP2RAW_BIN" ] || fail "udp2raw asset $UDP2RAW_ASSET not found in release archive"
install -m 0755 "$UDP2RAW_BIN" "$STAGE/bin/udp2raw"
[ "$ARCH" = "arm64" ] && warn "udp2raw arm64 uses the 32-bit ARM build; ensure armhf/multiarch libs exist or rebuild from source"
progress "udp2raw ${UDP2RAW_VERSION}"

# zapret / nfqws (DPI desync, single-node SNI bypass)
dl "https://github.com/bol-van/zapret/releases/download/${ZAPRET_VERSION}/zapret-${ZAPRET_VERSION}.tar.gz" "$DL/zapret.tar.gz"
mkdir -p "$DL/zapret"
tar -xzf "$DL/zapret.tar.gz" -C "$DL/zapret"
NFQWS_BIN="$(find "$DL/zapret" -type f -path "*/binaries/${ZAPRET_ARCH}/nfqws" | head -n1)"
[ -n "$NFQWS_BIN" ] || fail "nfqws asset for ${ZAPRET_ARCH} not found in zapret release archive"
install -m 0755 "$NFQWS_BIN" "$STAGE/bin/nfqws"
progress "zapret/nfqws ${ZAPRET_VERSION}"

# smite-udp-relay (Multi-Port Hopping high-performance userspace UDP relay)
if command -v gcc >/dev/null 2>&1 && [ -f "$REPO_ROOT/node/smite-udp-relay.c" ]; then
    gcc -O3 -o "$STAGE/bin/smite-udp-relay" "$REPO_ROOT/node/smite-udp-relay.c"
    chmod 0755 "$STAGE/bin/smite-udp-relay"
    progress "smite-udp-relay compiled"
elif [ -f "$REPO_ROOT/bin/smite-udp-relay" ]; then
    cp "$REPO_ROOT/bin/smite-udp-relay" "$STAGE/bin/smite-udp-relay"
    chmod 0755 "$STAGE/bin/smite-udp-relay"
    progress "smite-udp-relay copied from repo bin/"
fi

# rstun / TrustTunnel (rstund server + rstunc client, QUIC reverse tunnel)
# Self-hosted mirror: upstream neevek/rstun was deleted, so the original v0.7.4
# binaries are preserved as a release asset on this repo (deps-rstun-<ver>).
dl "https://github.com/lokidv/Smite/releases/download/deps-rstun-${RSTUN_VERSION}/${RSTUN_ASSET}" "$DL/rstun.tar.gz"
mkdir -p "$DL/rstun"
tar -xzf "$DL/rstun.tar.gz" -C "$DL/rstun"
RSTUND_BIN="$(find "$DL/rstun" -type f -name rstund | head -n1)"
RSTUNC_BIN="$(find "$DL/rstun" -type f -name rstunc | head -n1)"
[ -n "$RSTUND_BIN" ] || fail "rstund not found in rstun release archive"
[ -n "$RSTUNC_BIN" ] || fail "rstunc not found in rstun release archive"
install -m 0755 "$RSTUND_BIN" "$STAGE/bin/rstund"
install -m 0755 "$RSTUNC_BIN" "$STAGE/bin/rstunc"
progress "rstun/TrustTunnel ${RSTUN_VERSION} (rstund, rstunc)"

# xray-core / snispoof front proxy (local VLESS inbound + WS/TLS fronting outbound)
dl "https://github.com/XTLS/Xray-core/releases/download/v${XRAY_VERSION}/${XRAY_ASSET}" "$DL/xray.zip"
mkdir -p "$DL/xray"
unzip -qo "$DL/xray.zip" -d "$DL/xray"
XRAY_BIN="$(find "$DL/xray" -type f -name xray | head -n1)"
[ -n "$XRAY_BIN" ] || fail "xray binary not found in Xray-core release archive"
install -m 0755 "$XRAY_BIN" "$STAGE/bin/xray"
progress "xray-core ${XRAY_VERSION}"

# hysteria2 / QUIC carrier core (apernet/hysteria, single static binary)
dl "https://github.com/apernet/hysteria/releases/download/app/v${HYSTERIA_VERSION}/${HYSTERIA_ASSET}" "$DL/hysteria"
install -m 0755 "$DL/hysteria" "$STAGE/bin/hysteria"
progress "hysteria ${HYSTERIA_VERSION}"

# tuic / second QUIC carrier core (separate server + client binaries).
# Upstream (Itsusinn/tuic) deleted the v1.8.6 release assets when it moved to v2
# (Nov 2026) and v2 is not a drop-in replacement, so take the exact v1.8.6 binaries
# from our own v0.9.23 offline bundle for this arch (same binaries for every label).
TUIC_FROM_BUNDLE="https://github.com/lokidv/Smite/releases/download/v0.9.23/smite-offline-${ARCH}-ubuntu22.04-py310.tar.gz"
dl "$TUIC_FROM_BUNDLE" "$DL/tuic-src.tar.gz"
mkdir -p "$DL/tuic-src"
tar -xzf "$DL/tuic-src.tar.gz" -C "$DL/tuic-src" "smite-offline-${ARCH}/bin/tuic-server" "smite-offline-${ARCH}/bin/tuic-client"
install -m 0755 "$DL/tuic-src/smite-offline-${ARCH}/bin/tuic-server" "$STAGE/bin/tuic-server"
install -m 0755 "$DL/tuic-src/smite-offline-${ARCH}/bin/tuic-client" "$STAGE/bin/tuic-client"
rm -rf "$DL/tuic-src" "$DL/tuic-src.tar.gz"
progress "tuic ${TUIC_VERSION} (from the v0.9.23 bundle)"

# usque / Cloudflare WARP-MASQUE client (Diniboy1123/usque, zip with a single binary)
dl "https://github.com/Diniboy1123/usque/releases/download/v${USQUE_VERSION}/${USQUE_ASSET}" "$DL/usque.zip"
mkdir -p "$DL/usque"
unzip -qo "$DL/usque.zip" -d "$DL/usque"
USQUE_BIN="$(find "$DL/usque" -type f -name usque | head -n1)"
[ -n "$USQUE_BIN" ] || fail "usque binary not found in release archive"
install -m 0755 "$USQUE_BIN" "$STAGE/bin/usque"
progress "usque ${USQUE_VERSION}"

# --- 5. Make scripts executable ---
chmod +x "$STAGE/scripts/"*.sh

# --- 6. Package ---
echo ""
echo "[5/6] Packaging..."
OUT="$REPO_ROOT/${STAGE_NAME}.tar.gz"
tar -C "$(dirname "$STAGE")" -czf "$OUT" "$STAGE_NAME"
progress "Bundle created: $OUT"

echo ""
echo "[6/6] Done."
echo ""
echo "Transfer ${STAGE_NAME}.tar.gz to the offline server, then:"
echo "  tar -xzf ${STAGE_NAME}.tar.gz && cd ${STAGE_NAME}"
echo "  sudo bash scripts/install-native.sh        # panel"
echo "  sudo bash scripts/install-node-native.sh   # node"
echo ""
echo "Bundle size: $(du -h "$OUT" | cut -f1)"
