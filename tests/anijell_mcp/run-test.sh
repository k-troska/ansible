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
"${ANSIBLE_PLAYBOOK}" -i "${TMP_DIR}/hosts.ini" "${SCRIPT_DIR}/test-standalone-playbook.yml" --syntax-check

echo "[*] Running anijell + anijell_mcp roles (converge run #1)..."
"${ANSIBLE_PLAYBOOK}" -i "${TMP_DIR}/hosts.ini" "${SCRIPT_DIR}/test-playbook.yml"

echo "[*] Running idempotency check (run #2)..."
"${ANSIBLE_PLAYBOOK}" -i "${TMP_DIR}/hosts.ini" "${SCRIPT_DIR}/test-playbook.yml" | tee "${TMP_DIR}/idempotency.log"

if ! grep -Eq '^fedora44-test[[:space:]]*:.*changed=0[[:space:]]+unreachable=0[[:space:]]+failed=0' "${TMP_DIR}/idempotency.log"; then
    echo "[-] Error: Idempotency check failed (expected changed=0 unreachable=0 failed=0)." >&2
    exit 1
fi

echo "[*] Running anijell_mcp role standalone (must discover shared paths without anijell role facts)..."
"${ANSIBLE_PLAYBOOK}" -i "${TMP_DIR}/hosts.ini" "${SCRIPT_DIR}/test-standalone-playbook.yml" | tee "${TMP_DIR}/standalone.log"

if ! grep -Eq '^fedora44-test[[:space:]]*:.*changed=0[[:space:]]+unreachable=0[[:space:]]+failed=0' "${TMP_DIR}/standalone.log"; then
    echo "[-] Error: Standalone anijell_mcp converge was not idempotent." >&2
    exit 1
fi

echo "[*] Verifying anijell-mcp systemd unit, shared mounts, Apache /mcp proxy, MCP initialize, and MCP health..."
podman "${PODMAN_ARGS[@]}" exec "${CONTAINER_NAME}" bash -euo pipefail -c '
    systemctl is-enabled anijell-mcp.service | grep -Eq "^(generated|enabled)$"
    test "$(systemctl is-active anijell-mcp.service)" = "active"
    test "$(systemctl is-active httpd.service)" = "active"
    test -f /etc/containers/systemd/anijell-mcp.container
    test -f /etc/containers/systemd/anijell.container

    test "$(stat -c "%U:%G %a" /etc/anijell/config.yaml)" = "root:anijell 640"
    test "$(stat -c "%U:%G %a" /etc/anijell-mcp/config.yaml)" = "root:anijell-mcp 640"
    test "$(stat -c "%U:%G %a" /var/lib/anijell)" = "anijell:anijell 2770"
    test "$(stat -c "%U:%G %a" /var/lib/anijell-mcp)" = "anijell-mcp:anijell-mcp 750"
    test -f /etc/httpd/conf.d/anijell.d/mcp.conf

    grep -q "^Volume=/etc/anijell/config.yaml:/etc/anijell/config.yaml:ro,z$" /etc/containers/systemd/anijell.container
    grep -q "^Volume=/etc/anijell/config.yaml:/etc/anijell/config.yaml:ro,z$" /etc/containers/systemd/anijell-mcp.container
    grep -q "^Volume=/var/lib/anijell:/var/lib/anijell:z$" /etc/containers/systemd/anijell.container
    grep -q "^Volume=/var/lib/anijell:/var/lib/anijell:z$" /etc/containers/systemd/anijell-mcp.container
    grep -q "^Wants=.*anijell.service" /etc/containers/systemd/anijell-mcp.container

    podman exec anijell-mcp test -r /etc/anijell/config.yaml

    python3 -c "
import urllib.request, json

def post_mcp(payload, session_id=None):
    headers = {
        \"Host\": \"anijell.local.example.com\",
        \"Accept\": \"application/json, text/event-stream\",
        \"Content-Type\": \"application/json\",
    }
    if session_id:
        headers[\"mcp-session-id\"] = session_id
    req = urllib.request.Request(
        \"http://127.0.0.1/mcp\",
        data=json.dumps(payload).encode(),
        headers=headers,
        method=\"POST\",
    )
    with urllib.request.urlopen(req) as r:
        raw = r.read().decode()
        content_type = r.headers.get(\"Content-Type\", \"\")
        if not raw.strip():
            return None, r.status, r.headers
        if \"text/event-stream\" in content_type or raw.lstrip().startswith(\"data:\"):
            for line in raw.splitlines():
                if line.startswith(\"data:\"):
                    return json.loads(line.split(\"data:\", 1)[1].strip()), r.status, r.headers
            raise AssertionError(raw)
        return json.loads(raw), r.status, r.headers

req_health = urllib.request.Request(\"http://127.0.0.1/mcp/health\", headers={\"Host\": \"anijell.local.example.com\"})
with urllib.request.urlopen(req_health) as r:
    data = json.loads(r.read().decode())
    assert data.get(\"ok\") is True, data

init_payload = {
    \"jsonrpc\": \"2.0\",
    \"id\": 1,
    \"method\": \"initialize\",
    \"params\": {
        \"protocolVersion\": \"2025-03-26\",
        \"capabilities\": {},
        \"clientInfo\": {\"name\": \"ansible-test\", \"version\": \"1.0\"},
    },
}
init_data, init_status, init_headers = post_mcp(init_payload)
assert init_status == 200, init_status
assert init_data and \"result\" in init_data, init_data
session_id = init_headers.get(\"mcp-session-id\")
assert session_id, \"missing mcp-session-id\"

post_mcp({\"jsonrpc\": \"2.0\", \"method\": \"notifications/initialized\"}, session_id)
health_payload, health_status, _ = post_mcp(
    {
        \"jsonrpc\": \"2.0\",
        \"id\": 2,
        \"method\": \"tools/call\",
        \"params\": {\"name\": \"get_health\", \"arguments\": {}},
    },
    session_id,
)
assert health_status == 200, health_status
assert health_payload and \"result\" in health_payload, health_payload
health_result = health_payload[\"result\"]
health = health_result.get(\"structuredContent\")
if health is None:
    health = json.loads(health_result[\"content\"][0][\"text\"])
assert health.get(\"ok\") is True, health
assert health.get(\"database\", {}).get(\"connected\") is True, health
"
'

echo "[+] All Fedora 44 anijell_mcp role tests passed!"
