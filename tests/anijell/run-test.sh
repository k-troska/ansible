#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ANSIBLE_DIR="$(cd "${SCRIPT_DIR}/../.." && pwd)"
ANSIBLE_PLAYBOOK="${ANSIBLE_DIR}/.venv/bin/ansible-playbook"
ANIJELL_SRC="${ANIJELL_SRC:-/home/elleander/Projects/anijell}"
export ANIJELL_SRC
IMAGE_NAME="anijell-test-fedora44:latest"
CONTAINER_NAME="anijell-test-$$"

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

TMP_DIR="$(mktemp -d /tmp/anijell-ansible-test.XXXXXX)"
cleanup() {
    if [ "${KEEP_TEST_CONTAINER:-0}" != "1" ]; then
        podman "${PODMAN_ARGS[@]}" rm -f "${CONTAINER_NAME}" >/dev/null 2>&1 || true
    fi
    rm -rf "${TMP_DIR}"
}
trap cleanup EXIT

echo "[*] Building Fedora 44 systemd test image (${IMAGE_NAME})..."
podman "${PODMAN_ARGS[@]}" build \
    -t "${IMAGE_NAME}" \
    -f "${SCRIPT_DIR}/Containerfile.fedora44" \
    "${SCRIPT_DIR}"

echo "[*] Generating ephemeral SSH keypair..."
ssh-keygen -t ed25519 -N "" -f "${TMP_DIR}/id_ed25519" >/dev/null

echo "[*] Starting Fedora 44 systemd container (${CONTAINER_NAME})..."
podman "${PODMAN_ARGS[@]}" run -d --rm --privileged \
    --name "${CONTAINER_NAME}" \
    --systemd=always \
    -p 127.0.0.1::22 \
    -v "${ANIJELL_SRC}:/home/user/Projects/anijell:ro,Z" \
    "${IMAGE_NAME}" >/dev/null

SSH_PORT="$(podman "${PODMAN_ARGS[@]}" port "${CONTAINER_NAME}" 22/tcp | awk -F: 'NR==1 {print $NF}')"
if [ -z "${SSH_PORT}" ]; then
    echo "[-] Error: Failed to determine mapped SSH port." >&2
    exit 1
fi

echo "[*] Waiting for systemd and sshd inside container (port ${SSH_PORT})..."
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
    podman "${PODMAN_ARGS[@]}" logs "${CONTAINER_NAME}" || true
    exit 1
fi

cat > "${TMP_DIR}/hosts.ini" <<EOF
[anijell_test]
fedora44-test ansible_host=127.0.0.1 ansible_port=${SSH_PORT} ansible_user=root ansible_ssh_private_key_file=${TMP_DIR}/id_ed25519 ansible_python_interpreter=/usr/bin/python3 ansible_ssh_common_args='-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null'
EOF

cd "${ANSIBLE_DIR}"

echo "[*] Running syntax checks..."
"${ANSIBLE_PLAYBOOK}" site.yml --syntax-check
"${ANSIBLE_PLAYBOOK}" -i "${TMP_DIR}/hosts.ini" "${SCRIPT_DIR}/test-playbook.yml" --syntax-check

echo "[*] Running anijell role (converge run #1)..."
"${ANSIBLE_PLAYBOOK}" -i "${TMP_DIR}/hosts.ini" "${SCRIPT_DIR}/test-playbook.yml"

echo "[*] Running anijell role (idempotency check run #2)..."
"${ANSIBLE_PLAYBOOK}" -i "${TMP_DIR}/hosts.ini" "${SCRIPT_DIR}/test-playbook.yml" | tee "${TMP_DIR}/idempotency.log"

if ! grep -Eq '^fedora44-test[[:space:]]*:.*changed=0[[:space:]]+unreachable=0[[:space:]]+failed=0' "${TMP_DIR}/idempotency.log"; then
    echo "[-] Error: Idempotency check failed (expected changed=0 unreachable=0 failed=0)." >&2
    exit 1
fi

echo "[*] Verifying systemd unit, HTTP API, Apache proxy, and filesystem state inside Fedora 44 container..."
podman "${PODMAN_ARGS[@]}" exec "${CONTAINER_NAME}" bash -euo pipefail -c '
    systemctl is-enabled anijell.service | grep -Eq "^(generated|enabled)$"
    test "$(systemctl is-active anijell.service)" = "active"
    test "$(systemctl is-active httpd.service)" = "active"
    test -f /etc/containers/systemd/anijell.container
    test -f /etc/containers/systemd/anijell.network

    test "$(stat -c "%U:%G %a" /etc/anijell/config.yaml)" = "root:anijell 640"
    test "$(stat -c "%U:%G %a" /var/lib/anijell)" = "anijell:anijell 2770"
    test -f /opt/anijell/frontend/index.html

    grep -q "^Volume=/etc/anijell/config.yaml:/etc/anijell/config.yaml:ro,z$" /etc/containers/systemd/anijell.container
    grep -q "^Volume=/var/lib/anijell:/var/lib/anijell:z$" /etc/containers/systemd/anijell.container

    podman exec anijell /usr/local/bin/anijell --config /etc/anijell/config.yaml status >/dev/null
    podman exec anijell python3 -c "
import yaml
cfg = yaml.safe_load(open(\"/etc/anijell/config.yaml\"))
assert cfg[\"metadata\"][\"providers\"] == [\"jellyfin\", \"tmdb\"], cfg[\"metadata\"]
assert cfg[\"metadata\"][\"omdb_api_key\"] is None, cfg[\"metadata\"]
assert cfg[\"tmdb\"][\"api_key\"] is None, cfg[\"tmdb\"]
assert cfg[\"rss\"][\"parsers\"] == [\"regex\"], cfg[\"rss\"]
assert cfg[\"ingest\"][\"naming_scheme\"] == \"jellyfin_ids\", cfg[\"ingest\"]
assert cfg[\"ingest\"][\"process_untracked_torrents\"] is True, cfg[\"ingest\"]
"

    python3 -c "
import urllib.request, json
with urllib.request.urlopen(\"http://127.0.0.1:8765/api/health\") as r:
    data = json.loads(r.read().decode())
    assert data.get(\"ok\") is True, data
req = urllib.request.Request(\"http://127.0.0.1/api/health\", headers={\"Host\": \"anijell.local.example.com\"})
with urllib.request.urlopen(req) as r:
    data = json.loads(r.read().decode())
    assert data.get(\"ok\") is True, data
"
'

echo "[*] Running GPU auto-detection checks (NVIDIA, AMD, software fallback)..."
python3 - <<'PYEOF'
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

script = Path("roles/anijell/files/detect_gpu_encoder.py").resolve()

def make_fake_ffmpeg(bin_dir: Path, encoders: list[str]) -> Path:
    ff = bin_dir / "ffmpeg"
    ff.write_text(
        "#!/usr/bin/env python3\n"
        f"print('\\n'.join({encoders!r}))\n",
        encoding="utf-8",
    )
    ff.chmod(0o755)
    return ff

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    # 1. NVIDIA case
    pci = root / "nv_pci" / "0000:01:00.0"
    pci.mkdir(parents=True)
    (pci / "class").write_text("0x030000\n")
    (pci / "vendor").write_text("0x10de\n")
    dev = root / "nv_dev"
    dev.mkdir()
    (dev / "nvidiactl").touch()
    ff_nv = make_fake_ffmpeg(root, [" V....D hevc_nvenc"])
    res = json.loads(subprocess.check_output([
        sys.executable, str(script),
        "--ffmpeg", str(ff_nv),
        "--pci-root", str(root / "nv_pci"),
        "--drm-root", str(root / "empty_drm"),
        "--dev-root", str(dev),
        "--skip-nvidia-smi",
    ], text=True))
    assert res["encoder"] == "nvidia", res

    # 2. AMD case
    pci_amd = root / "amd_pci" / "0000:02:00.0"
    pci_amd.mkdir(parents=True)
    (pci_amd / "class").write_text("0x030000\n")
    (pci_amd / "vendor").write_text("0x1002\n")
    drm_amd = root / "amd_drm" / "renderD128" / "device"
    drm_amd.mkdir(parents=True)
    (drm_amd / "vendor").write_text("0x1002\n")
    dev_amd = root / "amd_dev" / "dri"
    dev_amd.mkdir(parents=True)
    (dev_amd / "renderD128").touch()
    ff_va = make_fake_ffmpeg(root, [" V....D hevc_vaapi"])
    res = json.loads(subprocess.check_output([
        sys.executable, str(script),
        "--ffmpeg", str(ff_va),
        "--pci-root", str(root / "amd_pci"),
        "--drm-root", str(root / "amd_drm"),
        "--dev-root", str(root / "amd_dev"),
        "--skip-nvidia-smi",
    ], text=True))
    assert res["encoder"] == "vaapi" and res["vaapi_device"] == "/dev/dri/renderD128", res

    # 3. Software fallback case
    res = json.loads(subprocess.check_output([
        sys.executable, str(script),
        "--ffmpeg", str(ff_va),
        "--pci-root", str(root / "empty_pci"),
        "--drm-root", str(root / "empty_drm"),
        "--dev-root", str(root / "empty_dev"),
        "--skip-nvidia-smi",
    ], text=True))
    assert res["encoder"] == "software", res
PYEOF

echo "[+] All Fedora 44 anijell role tests passed!"
