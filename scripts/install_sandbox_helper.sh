#!/usr/bin/env bash
# Build, install (root-owned, non-writable), and verify the vendored
# codex-linux-sandbox helper for Angela's tool gateway.
#
# Usage:
#   # 1. Build as normal user (never run cargo as root):
#   ./scripts/install_sandbox_helper.sh --build
#
#   # 2. Install as root (one-time operator step):
#   sudo ./scripts/install_sandbox_helper.sh --install \
#       --binary third_party/codex/codex-rs/target/release/codex-linux-sandbox
#
#   # 3. Verify deployment & run smoke test (as normal user):
#   ./scripts/install_sandbox_helper.sh --verify
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

INSTALL_DIR="/usr/local/lib/angela"
HELPER_NAME="codex-linux-sandbox"
DEFAULT_BUILD_BIN="${REPO_ROOT}/third_party/codex/codex-rs/target/release/${HELPER_NAME}"

MODE=""
BINARY_PATH=""
NO_PROC=0

usage() {
    cat <<'EOF'
Usage: install_sandbox_helper.sh [MODE] [OPTIONS]

Modes (pick one):
  --build                Build vendored codex-linux-sandbox in release mode (run as normal user)
  --install              Install verified binary to root-owned path and write .sha256 pin (run as root)
  --verify               Verify installed binary ownership, SHA-256 pin, and run bwrap smoke test

Options:
  --binary PATH          Path to built codex-linux-sandbox binary (for --install)
  --install-dir DIR      Target root-owned directory (default: /usr/local/lib/angela)
  --no-proc              Pass --no-proc during --verify smoke test (restricted containers only)
  -h, --help             Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --build)
            MODE="build"
            shift
            ;;
        --install)
            MODE="install"
            shift
            ;;
        --verify)
            MODE="verify"
            shift
            ;;
        --binary)
            BINARY_PATH="${2:-}"
            shift 2
            ;;
        --install-dir)
            INSTALL_DIR="${2:-}"
            shift 2
            ;;
        --no-proc)
            NO_PROC=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "Unknown argument: $1" >&2
            usage >&2
            exit 2
            ;;
    esac
done

if [[ -z "${MODE}" ]]; then
    usage >&2
    exit 2
fi

TARGET_BIN="${INSTALL_DIR}/${HELPER_NAME}"
TARGET_SHA="${TARGET_BIN}.sha256"

do_build() {
    if [[ "$(id -u)" -eq 0 ]]; then
        echo "Refusing to run cargo build as root; run --build as your normal user, then --install with sudo." >&2
        exit 1
    fi

    local codex_rs="${REPO_ROOT}/third_party/codex/codex-rs"
    if [[ ! -d "${codex_rs}" ]]; then
        echo "Vendored codex source directory not found: ${codex_rs}" >&2
        exit 1
    fi

    local env_args=()
    if [[ -d /usr/include/openssl-3 && -d /usr/lib/openssl-3 ]]; then
        env_args+=(
            "OPENSSL_DIR=/usr"
            "LIBRARY_PATH=/usr/lib/openssl-3"
            "CFLAGS=-I/usr/include/openssl-3"
        )
    fi

    echo "Building ${HELPER_NAME} (release) in ${codex_rs}..."
    (
        cd "${codex_rs}"
        env "${env_args[@]}" cargo build --release --package "${HELPER_NAME}"
    )

    if [[ ! -x "${DEFAULT_BUILD_BIN}" ]]; then
        echo "Build succeeded but binary not found at ${DEFAULT_BUILD_BIN}" >&2
        exit 1
    fi

    local digest
    digest="$(sha256sum "${DEFAULT_BUILD_BIN}" | awk '{print $1}')"
    echo "Built:  ${DEFAULT_BUILD_BIN}"
    echo "SHA256: ${digest}"
    echo ""
    echo "Next step (requires root):"
    echo "  sudo ${SCRIPT_DIR}/install_sandbox_helper.sh --install --binary ${DEFAULT_BUILD_BIN}"
}

do_install() {
    if [[ "$(id -u)" -ne 0 ]]; then
        echo "--install must be run as root (e.g. via sudo)." >&2
        exit 1
    fi

    local src="${BINARY_PATH:-${DEFAULT_BUILD_BIN}}"
    if [[ ! -f "${src}" || -L "${src}" ]]; then
        echo "Source binary must be a regular non-symlink file: ${src}" >&2
        exit 1
    fi
    if [[ "$(basename "${src}")" != "${HELPER_NAME}" ]]; then
        echo "Source binary filename must be ${HELPER_NAME}, got: $(basename "${src}")" >&2
        exit 1
    fi
    if [[ "${INSTALL_DIR}" != /* || "${INSTALL_DIR}" == "/" ]]; then
        echo "Install directory must be an absolute non-root path: ${INSTALL_DIR}" >&2
        exit 1
    fi

    install -d -o root -g root -m 0755 "${INSTALL_DIR}"
    install -o root -g root -m 0755 "${src}" "${TARGET_BIN}"

    local digest
    digest="$(sha256sum "${TARGET_BIN}" | awk '{print $1}')"
    printf '%s  %s\n' "${digest}" "${HELPER_NAME}" > "${TARGET_SHA}"
    chown root:root "${TARGET_SHA}"
    chmod 0644 "${TARGET_SHA}"

    echo "Installed: ${TARGET_BIN} (root:root 0755)"
    echo "Pinned:    ${TARGET_SHA} (root:root 0644)"
    echo "SHA256:    ${digest}"
    echo ""
    echo "Optional .env pin (Gateway also reads ${TARGET_SHA} automatically):"
    echo "  ANGELA_SANDBOX_HELPER_BIN=${TARGET_BIN}"
    echo "  ANGELA_SANDBOX_HELPER_SHA256=${digest}"
}

do_verify() {
    if ! command -v bwrap >/dev/null 2>&1; then
        echo "ERROR: system bubblewrap (bwrap) not found in PATH." >&2
        exit 1
    fi
    echo "bwrap: $(command -v bwrap) ($(bwrap --version))"

    local py="${REPO_ROOT}/.venv/bin/python"
    if [[ ! -x "${py}" ]]; then
        py="$(command -v python3)"
    fi

    local no_proc_flag="0"
    if [[ "${NO_PROC}" -eq 1 ]]; then
        no_proc_flag="1"
    fi

    PYTHONPATH="${REPO_ROOT}" "${py}" - "${TARGET_BIN}" "${no_proc_flag}" <<'PY'
import os
from pathlib import Path
import sys
import tempfile

from services.tool_gateway.codex_sandbox import CodexSandboxConfig, CodexSandboxRunner

helper_path = Path(sys.argv[1])
no_proc = sys.argv[2] == "1"

cfg = CodexSandboxConfig(
    helper_path=helper_path,
    no_proc=no_proc,
    require_root_helper=True,
)
runner = CodexSandboxRunner(cfg)
verified = runner.verify()
print(f"Verified helper: {verified.path} (sha256={verified.sha256})")

with tempfile.TemporaryDirectory(prefix="angela-sandbox-verify-") as tmp:
    root = Path(tmp)
    result = runner.run(
        ["/bin/sh", "-c", "printf ok > probe.txt && cat probe.txt"],
        writable_roots=[root],
        timeout_seconds=10,
    )
    if result.exit_code != 0 or result.stdout.strip() != "ok":
        print(f"Smoke test FAILED: exit={result.exit_code} stdout={result.stdout!r} stderr={result.stderr!r}", file=sys.stderr)
        sys.exit(1)
    if (root / "probe.txt").read_text(encoding="utf-8") != "ok":
        print("Smoke test FAILED: written file not visible in writable root", file=sys.stderr)
        sys.exit(1)

print("Smoke test PASSED (writable root isolated, network restricted).")
PY
}

case "${MODE}" in
    build)
        do_build
        ;;
    install)
        do_install
        ;;
    verify)
        do_verify
        ;;
esac
