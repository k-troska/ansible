#!/usr/bin/env python3
"""Keep IPv6 firewall pinholes open on an Orange Funbox / SoftAtHome router."""

import argparse
import http.cookiejar
import ipaddress
import json
from pathlib import Path
import socket
import sys
import urllib.error
import urllib.request

DEFAULT_CONFIG_PATH = "/etc/libreswan-funbox.json"
PROTOCOL_MAP = {"tcp": "6", "udp": "17", "esp": "50", "ah": "51"}
WS_CONTENT_TYPE = "application/x-sah-ws-4-call+json"


def resolve_protocol(proto):
    """Return the numeric protocol string for a protocol name or number."""
    text = str(proto).strip().lower()
    if text in PROTOCOL_MAP:
        return PROTOCOL_MAP[text]
    if text.isdigit():
        return str(int(text))
    raise ValueError(f"Unsupported protocol: {proto}")


def normalize_port(port):
    """Normalize port values, returning '' for empty/unspecified/zero ports."""
    if port is None:
        return ""
    text = str(port).strip()
    if not text or text == "0":
        return ""
    value = int(text)
    if value < 1 or value > 65535:
        raise ValueError(f"Port out of range: {port}")
    return str(value)


def detect_global_ipv6(configured_ipv6, probe_target):
    """Return and validate the host's global IPv6 address."""
    candidate = (configured_ipv6 or "").strip()
    if not candidate:
        with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as sock:
            sock.connect((probe_target, 53))
            candidate = sock.getsockname()[0]
    address = ipaddress.IPv6Address(candidate)
    if not address.is_global or address.is_private:
        raise ValueError(f"Resolved IPv6 address is not global: {address}")
    return str(address)


class FunboxClient:
    """Authenticated SoftAtHome /ws JSON-RPC client."""

    def __init__(self, host, username, password, timeout=10):
        self.url = f"http://{host}/ws"
        self.username = username
        self.password = password
        self.timeout = timeout
        self.context_id = None
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
        )

    def _post(self, payload, headers):
        req_headers = {"Content-Type": WS_CONTENT_TYPE}
        req_headers.update(headers)
        request = urllib.request.Request(
            self.url,
            data=json.dumps(payload).encode("utf-8"),
            headers=req_headers,
            method="POST",
        )
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                raw = response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as err:
            body = err.read().decode("utf-8", "replace")
            raise RuntimeError(f"Router HTTP {err.code}: {body[:200]}") from err
        except urllib.error.URLError as err:
            raise RuntimeError(f"Router request failed: {err.reason}") from err

        try:
            data = json.loads(raw)
        except ValueError as err:
            raise RuntimeError(f"Invalid JSON from router: {raw[:200]}") from err
        return data

    def __enter__(self):
        resp = self._post(
            {
                "service": "sah.Device.Information",
                "method": "createContext",
                "parameters": {
                    "applicationName": "webui",
                    "username": self.username,
                    "password": self.password,
                },
            },
            {"Authorization": "X-Sah-Login"},
        )
        if resp.get("errors"):
            raise RuntimeError(f"Router login failed: {resp['errors']}")
        context_id = (resp.get("data") or {}).get("contextID")
        if not context_id:
            raise RuntimeError("Router login did not return data.contextID")
        self.context_id = context_id
        return self

    def call(self, service, method, parameters=None):
        """Invoke an authenticated /ws service method."""
        if not self.context_id:
            raise RuntimeError("FunboxClient is not authenticated")
        resp = self._post(
            {
                "service": service,
                "method": method,
                "parameters": parameters or {},
            },
            {
                "Authorization": f"X-Sah {self.context_id}",
                "X-Context": self.context_id,
            },
        )
        if resp.get("errors"):
            raise RuntimeError(f"{service}.{method} failed: {resp['errors']}")
        if resp.get("status") is False:
            raise RuntimeError(f"{service}.{method} returned status=false: {resp}")
        return resp

    def __exit__(self, exc_type, exc, tb):
        if self.context_id:
            try:
                self._post(
                    {
                        "service": "sah.Device.Information",
                        "method": "releaseContext",
                        "parameters": {"applicationName": "webui"},
                    },
                    {
                        "Authorization": f"X-Sah-Logout {self.context_id}",
                        "X-Context": self.context_id,
                    },
                )
            except Exception:  # noqa: BLE001
                pass
            self.context_id = None


def find_existing_rule(pinholes, rule_id):
    """Find an existing pinhole entry matching rule_id or webui_<rule_id>."""
    targets = {rule_id.lower(), f"webui_{rule_id}".lower()}
    if isinstance(pinholes, dict):
        for key in (rule_id, f"webui_{rule_id}"):
            if isinstance(pinholes.get(key), dict):
                return pinholes[key]
        for key, entry in pinholes.items():
            if not isinstance(entry, dict):
                continue
            if str(key).lower() in targets:
                return entry
            if str(entry.get("id", "")).lower() in targets:
                return entry
            if str(entry.get("description", "")).lower() in targets:
                return entry
    elif isinstance(pinholes, list):
        for entry in pinholes:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("id", "")).lower() in targets:
                return entry
            if str(entry.get("description", "")).lower() in targets:
                return entry
    return None


def _is_truthy(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value != 0
    return str(value).strip().lower() in ("1", "true", "yes")


def rule_matches(existing, internal_ipv6, proto_num, port_str, source_interface):
    """Return True if an existing router rule matches the desired configuration."""
    if not existing:
        return False
    norm = {str(k).lower(): v for k, v in existing.items()}

    if not _is_truthy(norm.get("enable", False)):
        return False

    try:
        existing_ip = ipaddress.IPv6Address(str(norm.get("destinationipaddress", "")).strip())
        target_ip = ipaddress.IPv6Address(internal_ipv6)
    except ValueError:
        return False
    if existing_ip != target_ip:
        return False

    if str(norm.get("protocol", "")).strip() != proto_num:
        return False

    try:
        existing_port = normalize_port(norm.get("destinationport", ""))
    except ValueError:
        return False
    if existing_port != port_str:
        return False

    existing_iface = str(norm.get("sourceinterface", "")).strip()
    if existing_iface and existing_iface != source_interface:
        return False

    status = norm.get("status")
    if isinstance(status, str) and status.strip().lower() in ("error", "invalid"):
        return False

    return True


def _extract_pinholes(resp):
    status = resp.get("status")
    if isinstance(status, (dict, list)):
        return status
    data = resp.get("data")
    if isinstance(data, dict):
        if isinstance(data.get("pinholeList"), (dict, list)):
            return data["pinholeList"]
        return data
    return {}


def show_status(config):
    """Print resolved IPv6 address and router pinhole state without modifying rules."""
    internal_ipv6 = detect_global_ipv6(
        config.get("internal_ipv6", ""),
        config.get("ipv6_probe_target", "2606:4700:4700::1111"),
    )
    source_interface = config.get("source_interface", "data")
    print(f"Router: http://{config['host']}/ws | Local global IPv6: {internal_ipv6}")

    with FunboxClient(config["host"], config["username"], config["password"]) as client:
        resp = client.call("Firewall", "getPinhole", {})
    pinholes = _extract_pinholes(resp)

    for rule in config["rules"]:
        rule_id = rule["id"]
        proto_num = resolve_protocol(rule["protocol"])
        port_str = normalize_port(rule.get("port", ""))
        existing = find_existing_rule(pinholes, rule_id)
        if existing is None:
            state = "MISSING"
        elif rule_matches(existing, internal_ipv6, proto_num, port_str, source_interface):
            state = "OK"
        else:
            state = f"DRIFTED ({existing})"
        print(
            f"  {rule_id}: proto={proto_num} port={port_str or 'any'} -> {state}"
        )
    return 0


def sync_pinholes(config, force=False):
    """Ensure all configured IPv6 firewall rules exist and match on the router."""
    internal_ipv6 = detect_global_ipv6(
        config.get("internal_ipv6", ""),
        config.get("ipv6_probe_target", "2606:4700:4700::1111"),
    )
    source_interface = config.get("source_interface", "data")
    failures = []

    with FunboxClient(config["host"], config["username"], config["password"]) as client:
        pinholes = _extract_pinholes(client.call("Firewall", "getPinhole", {}))
        for rule in config["rules"]:
            rule_id = rule["id"]
            try:
                proto_num = resolve_protocol(rule["protocol"])
                port_str = normalize_port(rule.get("port", ""))
                existing = find_existing_rule(pinholes, rule_id)
                if not force and rule_matches(
                    existing, internal_ipv6, proto_num, port_str, source_interface
                ):
                    print(
                        f"Rule {rule_id} is already current "
                        f"({internal_ipv6}, proto={proto_num}, port={port_str or 'any'})"
                    )
                    continue

                client.call(
                    "Firewall",
                    "setPinhole",
                    {
                        "id": rule_id,
                        "origin": "webui",
                        "sourceInterface": source_interface,
                        "sourcePort": "",
                        "sourcePrefix": "",
                        "destinationPort": port_str,
                        "destinationIPAddress": internal_ipv6,
                        "ipversion": 6,
                        "protocol": proto_num,
                        "enable": True,
                        "persistent": True,
                        "description": rule_id,
                    },
                )
                print(
                    f"Applied rule {rule_id} -> {internal_ipv6} "
                    f"(proto={proto_num}, port={port_str or 'any'})"
                )
            except (RuntimeError, ValueError) as err:
                failures.append(f"{rule_id}: {err}")
                print(f"Failed to apply rule {rule_id}: {err}", file=sys.stderr)

    if failures:
        raise RuntimeError("; ".join(failures))
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config",
        default=DEFAULT_CONFIG_PATH,
        help=f"Path to JSON configuration file (default: {DEFAULT_CONFIG_PATH})",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Show router IPv6 pinhole status without modifying rules",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-apply all configured rules even if they already match",
    )
    args = parser.parse_args()

    config = json.loads(Path(args.config).read_text(encoding="utf-8"))
    if args.status:
        return show_status(config)
    return sync_pinholes(config, force=args.force)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001
        print(f"libreswan-funbox-pinhole failed: {exc}", file=sys.stderr)
        sys.exit(1)
