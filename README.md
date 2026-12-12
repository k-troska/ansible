# Let's Encrypt Certificate Lifecycle Automation (`example.com`)

Ansible-powered automation for issuing, renewing, and distributing Let's Encrypt SSL/TLS certificates via **OVH DNS-01 validation**, with automatic deployment to Apache `httpd` (Nextcloud, Jellyfin) and HP iLO 5/6 (Lights-Out Management).

---

## Architecture Overview

- **DNS-01 Challenge via OVH API**: Certificates are issued and renewed by creating temporary DNS TXT records (`_acme-challenge`) in OVH DNS. No open inbound HTTP/HTTPS ports (80/443) or public IP reachability required.
- **Remote Host Self-Sufficiency**: The remote server runs `certbot`, manages local Apache `httpd` certificates, and directly interfaces with the HP iLO management processor on LAN via Redfish REST API.
- **One Systemd Job Per Certificate**: Every certificate has its own dedicated systemd timer and service unit (`cert-renew-<name>.timer` and `cert-renew-<name>.service`), giving isolated renewal windows, separate logs, and dedicated post-hooks.
- **Optional Dynamic DNS**: An independent systemd timer updates existing OVH A and AAAA records from the host's public IPv4 and IPv6 addresses.
- **Android VPN access**: Libreswan provides an IPv6-only IKEv2/IPSec PSK endpoint with split access to the configured internal IPv4 and IPv6 networks.
- **Manage on the Fly**: Adding, updating, or removing domains is done in `group_vars/all.yml` (inventory repo) and deployed with a single command.

---

## Directory Structure

```
.
├── ansible.cfg                        # Ansible configuration
├── (inventory lives in the sibling private repo `../ansible-inventory/`:
│   inventory/hosts.ini + inventory/group_vars/ incl. all/vault.yml)
├── roles/
│   └── cert_manager/
│       ├── defaults/main.yml          # Default paths
│       ├── tasks/                     # Task modular breakdown
│       │   ├── main.yml               # Entrypoint
│       │   ├── prerequisites.yml      # Package installation (certbot, dns-ovh, requests)
│       │   ├── configure_ovh.yml      # Secure /etc/letsencrypt/ovh.ini (mode 0600)
│       │   ├── deploy_scripts.yml     # iLO 5/6 Redfish deployer (/usr/local/bin/deploy-ilo.py)
│       │   ├── certificates.yml       # Checks & issues initial certificates
│       │   ├── configure_httpd.yml    # Deploys SSL virtual hosts for httpd (Nextcloud/Jellyfin)
│       │   ├── configure_firewall.yml # Configures firewalld/ufw to allow HTTP and HTTPS
│       │   └── systemd.yml            # Generates & enables systemd service/timer per cert
│       ├── templates/
│       │   ├── ovh.ini.j2             # OVH credentials template
│       │   ├── ilo.conf.j2            # iLO credentials template
│       │   ├── deploy-ilo.py.j2       # Python Redfish API importer script
│       │   ├── httpd/                 # Apache SSL virtual host templates
│       │   │   ├── 99-jellyfin.conf.j2
│       │   │   ├── 99-nextcloud.conf.j2
│       │   │   └── 99-server.conf.j2
│       │   ├── cert-renew.service.j2  # Systemd service template
│       │   └── cert-renew.timer.j2    # Systemd timer template
│       └── handlers/main.yml          # Systemd reload & httpd reload handlers
│   └── ddns/                          # Provider-extensible Dynamic DNS role
│       ├── defaults/main.yml          # Generic DDNS paths and timer defaults
│       ├── tasks/                     # Shared lifecycle and provider dispatch
│       ├── handlers/main.yml          # Systemd daemon reload
│       └── templates/                 # Generic units and OVH implementation
│   └── anijell/                       # Anijell anime automation daemon & GPU auto-detection
│       ├── defaults/main.yml          # Service, encoder, and Apache proxy defaults
│       ├── files/detect_gpu_encoder.py # NVIDIA/AMD/Intel/FFmpeg auto-detection script
│       ├── handlers/main.yml          # Systemd and httpd reload handlers
│       ├── tasks/                     # Discovery, install, GPU detection, config, systemd, httpd
│       └── templates/                 # config.yaml, anijell.service, 99-anijell.conf
│   └── anijell_mcp/                   # Standalone Anijell MCP server & Apache /mcp proxy drop-in
│       ├── defaults/main.yml          # Service, /mcp path, DNS rebinding, and Apache defaults
│       ├── handlers/main.yml          # Systemd and httpd reload handlers
│       ├── tasks/                     # Install, configure, systemd, and Apache drop-in tasks
│       └── templates/                 # config.yaml, anijell-mcp.service, anijell-mcp-apache.conf
│   └── postgresql/                    # PostgreSQL server & reusable DB/role provisioning
│   └── jellyfin/                      # Jellyfin server, RPM Fusion, library & API key setup
│   └── transmission/                  # Transmission Podman Quadlet & Apache proxy
│   └── linux/                         # Baseline OS settings (system crypto-policy, RedHat-family only)
├── site.yml                           # Main playbook
└── setup-local.sh                     # Bootstraps local Python venv with ansible-core
                                       # (execution runner lives in ../ansible-inventory/run.sh)
```

---

## Quick Start Guide

### 1. Initialize Local Environment
Install `ansible-core` in an isolated virtualenv on your local machine:
```bash
./setup-local.sh
```

### 2. Configure Remote Server Inventory
Edit `inventory/hosts.ini` **in the inventory repo** (`../ansible-inventory`) with your remote server's IP address and SSH credentials:
```ini
[cert_servers]
remote_server ansible_host=192.0.2.50 ansible_user=root
# Or if using a sudo user with SSH key:
# remote_server ansible_host=192.0.2.50 ansible_user=user ansible_ssh_private_key_file=~/.ssh/id_rsa ansible_become=true

[ddns]
remote_server
```

### 3. Configure OVH API & iLO Credentials
1. Generate an OVH API token at [OVH API Token Generator](https://eu.api.ovh.com/createToken/):
   - **Endpoint**: `ovh-eu`
   - **Rights**:
     - `GET /domain/zone/`
     - `GET /domain/zone/example.com/*`
     - `POST /domain/zone/example.com/*`
     - `DELETE /domain/zone/example.com/*`
     - **Validity**: Unlimited
2. Copy the vault template and insert your keys:
   ```bash
   cp inventory/group_vars/vault.example.yml inventory/group_vars/all/vault.yml
   chmod 600 inventory/group_vars/all/vault.yml   # run inside the inventory repo
   ```
3. (Optional) Encrypt with Ansible Vault:
   ```bash
   ../ansible/.venv/bin/ansible-vault encrypt inventory/group_vars/all/vault.yml   # run inside the inventory repo
   ```

### 4. Configure Certificates on the Fly
Edit `group_vars/all.yml` in the inventory repo to define your certificates:
```yaml
certificates:
  - name: "nextcloud"
    domain: "nextcloud.example.com"
    post_hook: "systemctl reload httpd"
    timer_calendar: "*-*-* 03:00:00"

  - name: "jellyfin"
    domain: "jellyfin.example.com"
    post_hook: "systemctl reload httpd"
    timer_calendar: "*-*-* 03:30:00"

  - name: "ilo"
    domain: "server-ilo.local.example.com"
    post_hook: "/usr/local/bin/deploy-ilo.py --cert /etc/letsencrypt/live/ilo/cert.pem --key /etc/letsencrypt/live/ilo/privkey.pem"
    timer_calendar: "*-*-* 04:00:00"
```

### Configure OVH Dynamic DNS Records
Hosts listed in the inventory's `[ddns]` group receive the updater. This group is independent of `[cert_servers]`; a host may belong to both. Configure the target in `group_vars/ddns.yml` (inventory repo):
  ```yaml
  ddns_provider: ovh
  ddns_zone: "example.com"
  ddns_domain: "home.example.com"
  ddns_ipv4_lookup_url: "https://api.ipify.org"
  ddns_ipv6_lookup_url: "https://api64.ipify.org"
  ddns_update_ipv4: false
  ddns_update_ipv6: true
  ddns_interval: "5m"
  ```
The updater validates enabled address families (`ddns_update_ipv4` / `ddns_update_ipv6`), updates existing A and/or AAAA records, and skips API writes when a record is already current. Enabled address families are processed independently; a failure for either is reported and causes the service to fail after attempting the other. It fails if an enabled record is missing or duplicated and does not create records. DDNS credentials can reuse `vault_ovh_*` by default, or be separated with `vault_ddns_ovh_*` variables in `inventory/group_vars/all/vault.yml`. The token needs `PUT /domain/zone/<zone>/record/*` and zone-scoped `POST` permission to refresh the zone.

To decommission DDNS on a host, keep it in `[ddns]` and run the cleanup-only role before removing it from the group:
```bash
../ansible-inventory/run.sh --limit remote_server --tags ddns -e ddns_cleanup_only=true
```
This stops and removes both generic and legacy OVH units/files. Removing a host from `[ddns]` alone does not run cleanup.

### 5. Apache `httpd` SSL Configuration
The playbook automatically configures Apache `httpd` with SSL once the certificates are created:
- Installs `mod_ssl` to enable HTTPS listening on port 443.
- Deploys `/etc/httpd/conf.d/99-jellyfin.conf` with:
  - Port 80 redirecting to HTTPS (`jellyfin.example.com`).
  - Port 443 VirtualHost with SSL certificates (`/etc/letsencrypt/live/jellyfin/fullchain.pem` and `privkey.pem`) and WebSocket/reverse proxy rules.
- Deploys `/etc/httpd/conf.d/99-nextcloud.conf` with:
  - Port 80 redirecting to HTTPS (`nextcloud.example.com`).
  - Port 443 VirtualHost with SSL certificates (`/etc/letsencrypt/live/nextcloud/fullchain.pem` and `privkey.pem`), Nextcloud DocumentRoot, Aliases, and HSTS headers.
- Deploys `/etc/httpd/conf.d/99-server.conf` with:
  - Port 80 redirecting to HTTPS (`server.local.example.com`).
  - Port 443 VirtualHost with SSL certificates (`/etc/letsencrypt/live/server/fullchain.pem` and `privkey.pem`) serving `/var/www/html` with directory listing disabled (`Options -Indexes`).
- Runs `apachectl configtest` before gracefully reloading `httpd`.
 
### 6. Firewall Configuration (`firewalld` & `ufw`)
To ensure inbound traffic can reach Nextcloud and Jellyfin:
- Automatically manages active host firewalls (`firewalld` on RedHat/Fedora/Rocky/AlmaLinux, `ufw` on Debian/Ubuntu).
- Configures permanent and runtime rules for `https` (port 443) and `http` (port 80 for SSL redirects).
- Can be customized or disabled in `group_vars/all.yml` (inventory repo):
  ```yaml
  configure_firewall: true
  firewall_allowed_services:
    - https
    - http
  firewall_allowed_ports: []
  ```

### 7. Android VPN Access
The `libreswan` role configures `vpn.example.com` to listen on IPv6 and resolves that hostname as the local IKE address. The `ddns` inventory group maintains its AAAA record; restart/reload Libreswan after the record changes so the daemon picks up a new address. The server and upstream router must allow inbound IPv6 UDP ports 500 and 4500, plus ESP (IP protocol 50). The host firewall rules managed by the role are restricted to IPv6.

Set a unique, random PSK in `inventory/group_vars/all/vault.yml` (inventory repo):
```yaml
vault_libreswan_psk: "<64-character value from openssl rand -hex 32>"
```
Keep that file protected and encrypt it with Ansible Vault. The PSK is deployed only to `/etc/ipsec.secrets`, owned by root with mode `0600`. It is shared by all clients using this profile; changing it requires updating every client.

On Android, add a VPN profile with:
- Type: `IKEv2/IPSec PSK`
- Server address: `vpn.example.com`
- IPSec identifier: `vpn.example.com`
- IPSec pre-shared key: the value of `vault_libreswan_psk`

The profile receives split routes for `192.0.2.0/24` and `2001:db8:abcd::/56`, with Cloudflare DNS. Public internet traffic stays on the phone's regular connection. VPN client pools default to `198.51.100.0/24` and `fd00:db8:100::/64`; check the server's routes and change these values in `group_vars/all.yml` if either overlaps an existing network. VPN traffic is NATed by the server, so LAN services see the VPN server's LAN address as the source. Update `libreswan_lan_ipv6_subnet` if the delegated IPv6 prefix changes.

#### Orange Funbox IPv6 Firewall Rule Keeper
When enabled (`libreswan_router_firewall_enabled: true`) with `vault_orange_router_password` set in `inventory/group_vars/all/vault.yml`, the `libreswan` role deploys a systemd timer (`libreswan-funbox-pinhole.timer`) and service (`libreswan-funbox-pinhole.service`) running `/usr/local/bin/libreswan-funbox-pinhole.py` every `libreswan_router_firewall_interval` (default `5m`). It authenticates to the Orange Funbox `/ws` JSON-RPC API on `libreswan_router_firewall_host` (`192.0.2.1`), checks existing rules via `Firewall:getPinhole`, and creates or restores missing/drifted IPv6 rules via `Firewall:setPinhole` for `libreswan_router_firewall_rules` (`500/udp`, `4500/udp`, and `esp` protocol 50).

### 8. PostgreSQL, Jellyfin, Transmission & Anijell Stack
- **`[postgresql]` (`roles/postgresql`)**: Installs and initializes PostgreSQL (`postgresql.service`) with `scram-sha-256` local authentication and exposes `provision_db.yml` for service roles (`jellyfin`, `anijell`).
- **`[jellyfin]` (`roles/jellyfin`)**: Installs Jellyfin from RPM Fusion, provisions the `jellyfin` PostgreSQL DB/role (without overwriting an existing `database.xml`), manages Apache `httpd` for public domain `jellyfin.example.com`, and uses Jellyfin's REST API (`vault_jellyfin_admin_password`) to ensure user `admin`, the `Anime` library (`/srv/media/Anime`), and the `Anijell` API key exist.
- **`[transmission]` (`roles/transmission`)**: Deploys `lscr.io/linuxserver/transmission:latest` via Podman Quadlet (`/etc/containers/systemd/transmission.container`), configures shared `/var/lib/transmission/{downloads/complete,watch}` (`2775`, SELinux `:z`), opens peer ports (`51413/tcp`, `51413/udp`), and proxies `transmission.local.example.com` via Apache `httpd`.
- **`[anijell]` (`roles/anijell`)**: Discovers `[postgresql]`, `[jellyfin]`, and `[transmission]` automatically:
  - Uses PostgreSQL when `[postgresql]` and `vault_anijell_db_password` are configured.
  - Uses direct local filesystem writes to `/srv/media/Anime` (`no_ssh: true`) when colocated with `[jellyfin]` (or SSH transfer when remote), and injects the discovered Jellyfin API key and `Anime` library ID into `/etc/anijell/config.yaml`.
  - Connects to Transmission RPC (`http://127.0.0.1:9091/transmission/rpc`) for `.torrent` upload with magnet fallback, and watches `/var/lib/transmission/downloads/complete`.
  - Runs GPU auto-detection (`roles/anijell/files/detect_gpu_encoder.py`) for NVIDIA NVENC, AMD/Intel VAAPI, or software fallback.
- **`[anijell_mcp]` (`roles/anijell_mcp`)**: Installs a standalone `anijell-mcp` service (`anijell-mcp.service` on `127.0.0.1:8766`) and mounts `/mcp` inside `anijell.local.example.com` via `/etc/httpd/conf.d/anijell.d/mcp.conf`.

One-time SQLite-to-PostgreSQL migration (run manually on the workstation/server after PostgreSQL provisioning):
```bash
/opt/anijell/.venv/bin/python /home/user/Projects/anijell/scripts/migrate_sqlite_to_postgres.py \
  --sqlite /home/user/.local/share/anijell/anijell.db \
  --postgres 'postgresql://anijell:<PASSWORD>@127.0.0.1:5432/anijell'
```

Verify on the remote server:
```bash
systemctl status postgresql.service jellyfin.service transmission.service anijell.service
journalctl -u anijell.service -n 50
curl -s http://127.0.0.1:8765/api/health
```

---

### 9. Linux Baseline (`[linux]` / `roles/linux`)

Baseline OS configuration applied to every Linux server before the service plays:

- **Crypto policy (RedHat-family only):** Applies `update-crypto-policies --set FUTURE:RSA2048` (`linux_crypto_policy_enabled`, `linux_crypto_policy`, `linux_crypto_policy_subpolicies` in `roles/linux/defaults/main.yml`). The `RSA2048` module is **not shipped** by the `crypto-policies` package; the role distributes `roles/linux/files/RSA2048.pmod` to `/etc/crypto-policies/policies/modules/` before applying the policy. Restart long-running services (or reboot) when the policy changes (`update-crypto-policies --show` → `FUTURE:RSA2048`).
- **Auto-detected GPU power cap (`tasks/gpu_power_cap.yml`):** Probes `/sys/bus/pci/devices/*/device` for `linux_gpu_power_cap_pci_device_id` (default `0x7551`). When detected, deploys and enables `gpu-power-cap.service` (`linux_gpu_power_cap_microwatts`, default `210000000`) and runs it on unit change; when not detected, disables and removes `gpu-power-cap.service` if present.
- Run only this part: `../ansible-inventory/run.sh --tags linux`.

---

## Deploying

### Test Run (Let's Encrypt Staging)
To test issuance without hitting Let's Encrypt rate limits:
```bash
../ansible-inventory/run.sh -e certbot_staging=true
```

### Production Deployment
When ready for real, trusted certificates:
```bash
../ansible-inventory/run.sh
```
*(If you encrypted `vault.yml`, add `--ask-vault-pass`)*

---

## Managing & Verifying on the Remote Server

### Check Active Renewal Timers
```bash
systemctl list-timers 'cert-renew-*'
```
Output will display the next scheduled execution time for each certificate:
```
NEXT                         LEFT          LAST  PASSED  UNIT                       ACTIVATES
Fri 2026-10-10 03:12:00 CEST 14h left      -     -       cert-renew-nextcloud.timer cert-renew-nextcloud.service
Fri 2026-10-10 03:45:00 CEST 15h left      -     -       cert-renew-jellyfin.timer  cert-renew-jellyfin.service
Fri 2026-10-10 04:18:00 CEST 15h left      -     -       cert-renew-ilo.timer       cert-renew-ilo.service
```

### Check the OVH DDNS Timer
```bash
systemctl list-timers ddns.timer
systemctl start ddns.service
journalctl -u ddns.service
dig A home.example.com
dig AAAA home.example.com
```
Replace the `dig` name with the configured `ddns_domain`. The VPN endpoint still uses its AAAA record.

### Check the Libreswan Orange Funbox IPv6 Firewall Timer
```bash
systemctl list-timers libreswan-funbox-pinhole.timer
systemctl start libreswan-funbox-pinhole.service
journalctl -u libreswan-funbox-pinhole.service -n 20
/usr/local/bin/libreswan-funbox-pinhole.py --status
```

### Test HP iLO Redfish Connectivity
On the remote server, run the diagnostic command:
```bash
/usr/local/bin/deploy-ilo.py --test-connection
```
Output:
```
[*] Testing connection to iLO Redfish API at https://server-ilo.local.example.com:443...
[+] Successfully connected to iLO! Model: ProLiant DL380 Gen10, Firmware: 2.70
[+] Current iLO HTTPS Certificate:
    Subject: server-ilo.local.example.com
    Issuer:  Let's Encrypt
    Expires: 2027-01-07T12:00:00Z
```

### Manually Trigger a Renewal Test (Dry-Run)
```bash
certbot renew --cert-name nextcloud --dry-run
certbot renew --cert-name ilo --dry-run
```

### Trigger a Immediate Renewal Run for a Specific Cert
```bash
systemctl start cert-renew-nextcloud.service
journalctl -u cert-renew-nextcloud.service -f
```

---

## Troubleshooting & Known Caveats

### 1. Missing Apache `localhost.crt` on RedHat/Fedora
When `mod_ssl` is installed on RedHat/Fedora systems, `/etc/httpd/conf.d/ssl.conf` defines a default `<VirtualHost _default_:443>` that expects `/etc/pki/tls/certs/localhost.crt`. If missing, `httpd` fails syntax validation.
The `cert_manager` role automatically detects this in `tasks/prerequisites.yml` and generates a self-signed fallback localhost certificate with `openssl` to ensure Apache boots cleanly.

### 2. Ansible Fact Referencing (`INJECT_FACTS_AS_VARS`)
Always access system facts through `ansible_facts['os_family']` or `ansible_facts['distribution']` rather than legacy top-level variables (`ansible_os_family`). This avoids deprecation warnings and ensures compatibility with `ansible-core` >= 2.24.

See [AGENTS.md](AGENTS.md) for full developer and agent guidelines.
