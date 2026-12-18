#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ANSIBLE_DIR="$(cd "${SCRIPT_DIR}/../.." && pwd)"
ANSIBLE_PLAYBOOK="${ANSIBLE_DIR}/.venv/bin/ansible-playbook"
ANIJELL_SRC="${ANIJELL_SRC:-/home/elleander/Projects/anijell}"
ANIJELL_MCP_SRC="${ANIJELL_MCP_SRC:-/home/elleander/Projects/anijell-mcp}"
export ANIJELL_SRC ANIJELL_MCP_SRC
IMAGE_NAME="anijell-test-fedora44:latest"
CONTAINER_NAME="anijell-mcp-test-$$"

if [ ! -x "${ANSIBLE_PLAYBOOK}" ]; then
    echo "[-] Error: ${ANSIBLE_PLAYBOOK} not found. Run ./setup-local.sh first." >&2
    exit 1
fi

PODMAN_ARGS=()
if [ "$(id -u)" -ne 0 ]; then
    PODMAN_ARGS=(
        --root "${HOME}/.local/share/containers/storage"
        --runroot "/run/user/$(id -u)/containers"
    )
fi

TMP_DIR="$(mktemp -d /tmp/anijell-mcp-ansible-test.XXXXXX)"
cleanup() {
    podman "${PODMAN_ARGS[@]}" rm -f "${CONTAINER_NAME}" >/dev/null 2>&1 || true
    rm -rf "${TMP_DIR}"
}
trap cleanup EXIT

echo "[*] Building Fedora 44 systemd test image (${IMAGE_NAME})..."
podman "${PODMAN_ARGS[@]}" build \
    -t "${IMAGE_NAME}" \
    -f "${SCRIPT_DIR}/../anijell/Containerfile.fedora44" \
    "${SCRIPT_DIR}/../anijell"

echo "[*] Generating ephemeral SSH keypair..."
ssh-keygen -t ed25519 -N "" -f "${TMP_DIR}/id_ed25519" >/dev/null

echo "[*] Starting Fedora 44 systemd container (${CONTAINER_NAME})..."
podman "${PODMAN_ARGS[@]}" run -d --rm --privileged \
    --name "${CONTAINER_NAME}" \
    --systemd=always \
    -p 127.0.0.1::22 \
    -v "${ANIJELL_SRC}:/home/user/Projects/anijell:ro,Z" \
    -v "${ANIJELL_MCP_SRC}:/home/user/Projects/anijell-mcp:ro,Z" \
    "${IMAGE_NAME}" >/dev/null

SSH_PORT="$(podman "${PODMAN_ARGS[@]}" port "${CONTAINER_NAME}" 22/tcp | awk -F: 'NR==1 {print $NF}')"
if [ -z "${SSH_PORT}" ]; then
    echo "[-] Error: Failed to determine mapped SSH port." >&2
    exit 1
fi

for _ in $(seq 1 30); do
    if podman "${PODMAN_ARGS[@]}" exec "${CONTAINER_NAME}" systemctl is-active --quiet sshd.service 2>/dev/null; then
        break
    fi
    sleep 1
done

podman "${PODMAN_ARGS[@]}" exec "${CONTAINER_NAME}" bash -c 'mkdir -p /root/.ssh && chmod 700 /root/.ssh'
podman "${PODMAN_ARGS[@]}" cp "${TMP_DIR}/id_ed25519.pub" "${CONTAINER_NAME}:/root/.ssh/authorized_keys"
podman "${PODMAN_ARGS[@]}" exec "${CONTAINER_NAME}" bash -c 'chown root:root /root/.ssh/authorized_keys && chmod 600 /root/.ssh/authorized_keys'

SSH_OPTS=(
    -F /dev/null
    -i "${TMP_DIR}/id_ed25519"
    -o BatchMode=yes
    -o ConnectTimeout=2
    -o StrictHostKeyChecking=no
    -o UserKnownHostsFile=/dev/null
)

SSH_READY=false
for _ in $(seq 1 30); do
    if ssh "${SSH_OPTS[@]}" -p "${SSH_PORT}" root@127.0.0.1 true 2>/dev/null; then
        SSH_READY=true
        break
    fi
    sleep 1
done

if [ "${SSH_READY}" != "true" ]; then
    echo "[-] Error: Timed out waiting for SSH access to container." >&2
    exit 1
fi

cat > "${TMP_DIR}/hosts.ini" <<EOF
[anijell_mcp_test]
fedora44-test ansible_host=127.0.0.1 ansible_port=${SSH_PORT} ansible_user=root ansible_ssh_private_key_file=${TMP_DIR}/id_ed25519 ansible_python_interpreter=/usr/bin/python3 ansible_ssh_common_args='-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null'
EOF

cd "${ANSIBLE_DIR}"

echo "[*] Running syntax checks..."
"${ANSIBLE_PLAYBOOK}" site.yml --syntax-check
"${ANSIBLE_PLAYBOOK}" -i "${TMP_DIR}/hosts.ini" "${SCRIPT_DIR}/test-playbook.yml" --syntax-check

echo "[*] Running anijell + anijell_mcp roles (converge run #1)..."
"${ANSIBLE_PLAYBOOK}" -i "${TMP_DIR}/hosts.ini" "${SCRIPT_DIR}/test-playbook.yml"

echo "[*] Running idempotency check (run #2)..."
"${ANSIBLE_PLAYBOOK}" -i "${TMP_DIR}/hosts.ini" "${SCRIPT_DIR}/test-playbook.yml" | tee "${TMP_DIR}/idempotency.log"

if ! grep -Eq '^fedora44-test[[:space:]]*:.*changed=0[[:space:]]+unreachable=0[[:space:]]+failed=0' "${TMP_DIR}/idempotency.log"; then
    echo "[-] Error: Idempotency check failed (expected changed=0 unreachable=0 failed=0)." >&2
    exit 1
fi

echo "[*] Verifying anijell-mcp systemd unit, Apache /mcp proxy, and MCP initialize..."
podman "${PODMAN_ARGS[@]}" exec "${CONTAINER_NAME}" bash -euo pipefail -c '
    systemctl is-enabled anijell-mcp.service | grep -Eq "^(generated|enabled)$"
    test "$(systemctl is-active anijell-mcp.service)" = "active"
    test "$(systemctl is-active httpd.service)" = "active"
    test -f /etc/containers/systemd/anijell-mcp.container
    test -f /etc/containers/systemd/anijell.container

    test "$(stat -c "%U:%G %a" /etc/anijell-mcp/config.yaml)" = "root:anijell-mcp 640"
    test "$(stat -c "%U:%G %a" /var/lib/anijell-mcp)" = "anijell-mcp:anijell-mcp 750"
    test -f /etc/httpd/conf.d/anijell.d/mcp.conf

    python3 -c "
import urllib.request, json

req_health = urllib.request.Request(\"http://127.0.0.1/mcp/health\", headers={\"Host\": \"anijell.local.example.com\"})
with urllib.request.urlopen(req_health) as r:
    data = json.loads(r.read().decode())
    assert data.get(\"ok\") is True, data

payload = json.dumps({
    \"jsonrpc\": \"2.0\",
    \"id\": 1,
    \"method\": \"initialize\",
    \"params\": {
        \"protocolVersion\": \"2025-03-26\",
        \"capabilities\": {},
        \"clientInfo\": {\"name\": \"ansible-test\", \"version\": \"1.0\"}
    }
}).encode()
req_mcp = urllib.request.Request(
    \"http://127.0.0.1/mcp\",
    data=payload,
    headers={
        \"Host\": \"anijell.local.example.com\",
        \"Accept\": \"application/json, text/event-stream\",
        \"Content-Type\": \"application/json\",
    },
    method=\"POST\",
)
with urllib.request.urlopen(req_mcp) as r:
    assert r.status == 200, r.status
    assert r.headers.get(\"mcp-session-id\"), \"missing mcp-session-id\"
"
'

echo "[+] All Fedora 44 anijell_mcp role tests passed!"
