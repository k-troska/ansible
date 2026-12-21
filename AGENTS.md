# Guidelines & Conventions for AI Agents and Contributors

This document records architectural conventions, environment constraints, and critical lessons learned to ensure smooth automation and prevent regressions in future runs or edits.

---

## 0. Two-Repo Layout (Code vs Inventory)

- **This repo** contains only Ansible **code**: roles, `site.yml`, `tests/`, `setup-local.sh`, `requirements.yml`.
- **Inventory, variables, and secrets** live in the sibling private repo `../ansible-inventory/`: `inventory/hosts.ini`, `inventory/group_vars/` (incl. `all/vault.yml`), `vault.example.yml`, its own `ansible.cfg`, and `run.sh`.
- **Run playbooks via the inventory repo**: `../ansible-inventory/run.sh [ansible-playbook args]` (it cds into the inventory repo so that repo's `ansible.cfg` and inventory win; the playbook/roles come from this repo; `ANSIBLE_CODE_DIR` overrides the sibling path). Running `ansible-playbook site.yml` from this repo has **no inventory** — only `--syntax-check` works there.
- **No `vars_files:` in plays** — all variables come from inventory-relative `group_vars/` auto-loading in the inventory repo. Never re-add `vars_files:` for `group_vars/`.
- **Pitfall (verified on ansible-core 2.22):** when both `group_vars/all.yml` and a `group_vars/all/` directory exist, the **directory shadows the file** (the file silently stops loading). Keep the shared file inside the directory: `group_vars/all/all.yml` + `group_vars/all/vault.yml` (alphabetical load order = vault overrides all).
- **Vault layout:** real secrets at `inventory/group_vars/all/vault.yml` (git-ignored, auto-loaded because it is inside `all/`); `group_vars/vault.example.yml` at the `group_vars/` root is a copy-me template that is deliberately **never auto-loaded** (basename matches no group) — this prevents placeholder values from shadowing real ones.
- The two `ansible.cfg` files must be kept in sync manually (Ansible loads only one cfg, chosen from CWD/env).

---

## 1. Ansible Conventions & Deprecations

### Fact Referencing: Never Use Top-Level Injected Facts
- **Rule**: Always reference facts through `ansible_facts['<fact_name>']`, **never** top-level variables like `ansible_os_family` or `ansible_distribution`.
- **Reason**: Starting with `ansible-core` 2.21+, `INJECT_FACTS_AS_VARS` defaults to `True` with a deprecation warning and will be permanently removed in `ansible-core` 2.24.
- **Examples**:
  ```yaml
  # DO NOT DO THIS:
  when: ansible_os_family == "RedHat"
  when: ansible_distribution != "Fedora"
  name: "{{ 'apache2' if ansible_os_family == 'Debian' else 'httpd' }}"

  # ALWAYS DO THIS:
  when: ansible_facts['os_family'] == "RedHat"
  when: ansible_facts['distribution'] != "Fedora"
  name: "{{ 'apache2' if ansible_facts['os_family'] == 'Debian' else 'httpd' }}"
  ```

### Ansible Sandbox / Environment Isolation
- `ansible.cfg` (in **both** this repo and `../ansible-inventory/ansible.cfg`) must keep `local_tmp = /tmp/ansible-local-tmp` and `home = /tmp/ansible-home` for controller sandbox isolation, while using **`remote_tmp = ~/.ansible/tmp`** on target hosts.
- Never set `remote_tmp` to a shared `/tmp/...` path: it is created `0700` by the SSH user and breaks `become_user` tasks (e.g. `ai` in `llama_swap` / `comfyui`) with `PermissionError` when `AnsibleModule._set_cwd()` falls back to `tmpdir`.

### Use the Project Ansible Virtual Environment
- Run Ansible syntax checks and other validation with the project virtual environment, for example `./.venv/bin/ansible-playbook site.yml --syntax-check`.
- If `.venv` has not been created yet, run `./setup-local.sh` first. Do not use a system-installed Ansible executable for testing; its version or collections may differ from the project environment.

### Task & Package Portability Gotchas
- **`dnf5` (Fedora 45+):** Never pass `--available` and `--installed` together to `dnf list` (`dnf5` rejects the combination with `RC=2`). Either install directly via `ansible.builtin.dnf` or query `rpm -q` and `dnf -q list --available` separately.
- **Multi-line inline scripts in `ansible.builtin.command`:** Never use a folded scalar (`cmd: >-`) for inline Python/scripts; YAML folds single newlines into spaces and causes `IndentationError`. Use `argv:` with a literal block scalar (`|`) instead.
- **`podman image exists` error handling:** Never use `failed_when: false` on `podman image exists` checks — it masks module/`become_user` crashes that lack `rc`. Always guard with `failed_when: (<var>.rc is not defined) or (<var>.rc not in [0, 1])`.

---

## 2. Apache `httpd` & `mod_ssl` Gotchas

### RedHat/Fedora `mod_ssl` Fallback Certificate Requirement
- **Problem**: When `mod_ssl` is installed on RedHat/CentOS/Rocky/AlmaLinux/Fedora, it provides `/etc/httpd/conf.d/ssl.conf`. By default, this file contains `<VirtualHost _default_:443>` which requires `/etc/pki/tls/certs/localhost.crt` and `/etc/pki/tls/private/localhost.key`.
- If these dummy files do not exist, `apachectl configtest` immediately fails with:
  `AH00526: Syntax error on line 101 of /etc/httpd/conf.d/ssl.conf: SSLCertificateFile: file '/etc/pki/tls/certs/localhost.crt' does not exist or is empty`
- **Solution**: Ensure [roles/httpd/tasks/ssl.yml](roles/httpd/tasks/ssl.yml) checks for `/etc/pki/tls/certs/localhost.crt` and creates a self-signed fallback certificate using `openssl` before Apache tests or reloads.
- **Shared Roles (`httpd`, `firewall`, `podman`)**: Service roles call `roles/httpd` (`deploy_vhost.yml` / `deploy_snippet.yml`, passing **relative** template filenames, never `{{ role_path }}/templates/...`), `roles/firewall` (`allow_ports.yml` / `trust_podman_subnet.yml`), and `roles/podman` (`base.yml`, `pull_image.yml`, `setup_daemon_user.yml`, `setup_rootless_user.yml`).
- **Ordering**: Apache SSL virtual hosts (`99-jellyfin.conf`, `99-nextcloud.conf`) must only be deployed **after** certificates have been created on disk in `/etc/letsencrypt/live/`. Deploying virtual hosts referencing non-existent Let's Encrypt certificates will prevent Apache from starting.

---

## 3. Certificate Lifecycle Architecture

### Independent Systemd Units ("One Job Per Cert")
- Each certificate in `host_vars/<host>.yml` has its own parameterized systemd timer and service unit (`cert-renew-<name>.timer` and `cert-renew-<name>.service`).
- Do not combine multiple domain renewals into a single monolithic job; keeping them isolated ensures one service's network or transient downtime (e.g. iLO management controller rebooting) does not prevent other certificates from renewing.

### Certbot Certificate Naming
- Certbot names certificate directories after `--cert-name <name>`.
- Therefore, paths in `/etc/letsencrypt/live/` are keyed by `<name>`, e.g., `/etc/letsencrypt/live/nextcloud/fullchain.pem` and `/etc/letsencrypt/live/ilo/privkey.pem`. Ensure hooks and templates point to `/etc/letsencrypt/live/<name>/`, not `<domain>/` when `--cert-name` is used.

### Supermicro BMC TLS Deployment (No DCMS License)
- On Supermicro H12/X12 BMCs without a paid DCMS license, standard Redfish `CertificateService.ReplaceCertificate` returns `403 SMC.1.0.OemLicenseNotPassed`.
- Use the license-free Supermicro OEM Redfish endpoint `POST /redfish/v1/UpdateService/Oem/Supermicro/SSLCert/Actions/SmcSSLCert.Upload` (`multipart/form-data` with `cert_file` and `key_file`, authenticated via Redfish `X-Auth-Token` session), followed by `POST /redfish/v1/Managers/1/Actions/Manager.Reset` to activate the certificate.

---

## 4. Firewall Management (`firewalld` & `ufw`)

### Core-Only Module Compatibility
- Do not depend on the `ansible.posix` collection for `firewalld` unless guaranteed to be installed in the control environment (`ansible-core` default installation does not bundle external collections).
- Use `ansible.builtin.command` with `firewall-cmd` (for RedHat/Fedora) and `ufw` (for Debian/Ubuntu) with check/query commands to ensure idempotent execution without relying on `python3-firewall` bindings.
- Both `https` (port 443) and `http` (port 80) must be opened: `http` is needed so requests to `http://...` can be redirected to `https://...` by Apache instead of timing out at the network level.

---

## 5. Service Ownership & Systemd Policy

- **Non-human daemon accounts:** Run systemd units (`/etc/systemd/system/`) and Podman Quadlets (`/etc/containers/systemd/`) from `root`. Create daemon users via `roles/podman/tasks/setup_daemon_user.yml` (`system: true`, `shell: /sbin/nologin`, `home: /nonexistent`, `create_home: false`, no `loginctl enable-linger`, no `subuid`/`subgid`). Drop privileges inside containers via `User=` / `Group=` / `GroupAdd=` (Quadlet) or `--user` / `--group-add` (`podman run`), and set container `HOME` to a writable path (`/cache/xdg` or `/tmp`).
- **Real human-user services:** Run via system `/etc/systemd/system/*.service` with `User=<human>`, `Group=<group>`, `Delegate=yes`, `Wants=user@<uid>.service`, `After=user@<uid>.service`, `Environment=XDG_RUNTIME_DIR=/run/user/<uid>`, and `Environment=DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/<uid>/bus` (using `roles/podman/tasks/setup_rootless_user.yml` when rootless Podman is required).
- **Shared Podman bind mounts:** Use `:z` (shared) for host paths mounted by more than one container, such as `/etc/anijell/config.yaml` and `/var/lib/anijell` shared by `anijell` and `anijell-mcp`. `:Z` is private per container and relabels the files to the last-started container's SELinux MCS label, causing `Permission denied` in the other container. Reserve `:Z` for single-container paths.
