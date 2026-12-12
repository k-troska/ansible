#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="${SCRIPT_DIR}/.venv"

echo "=== Setting up local Ansible environment ==="

if [ ! -d "${VENV_DIR}" ]; then
    echo "[*] Creating Python virtual environment in ${VENV_DIR}..."
    python3 -m venv "${VENV_DIR}"
fi

echo "[*] Upgrading pip and installing ansible-core..."
"${VENV_DIR}/bin/pip" install --upgrade pip
"${VENV_DIR}/bin/pip" install ansible-core pyyaml

echo "[+] Setup complete!"
echo "You can now run playbooks using ../ansible-inventory/run.sh or source .venv/bin/activate"
