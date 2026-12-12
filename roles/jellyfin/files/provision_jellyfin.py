#!/usr/bin/env python3
"""Provision Jellyfin initial wizard (if fresh), libraries, and Anijell API key."""

from __future__ import annotations

import argparse
import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

CLIENT_AUTH_HEADER = (
    'MediaBrowser Client="Ansible", Device="Ansible", '
    'DeviceId="ansible-provisioning", Version="1.0.0"'
)


def _http_json(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    payload: dict[str, Any] | None = None,
    timeout: int = 15,
) -> Any:
    req_headers = {"Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    data: bytes | None = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        req_headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))


def _wait_for_jellyfin(base_url: str, wait_seconds: int) -> dict[str, Any]:
    deadline = time.monotonic() + max(wait_seconds, 1)
    last_err: Exception | None = None
    while time.monotonic() <= deadline:
        try:
            with urllib.request.urlopen(f"{base_url}/health", timeout=5) as resp:
                body = resp.read().decode("utf-8", errors="replace").strip().lower()
                if resp.status != 200 or (body and body != "healthy"):
                    raise RuntimeError(f"Unexpected /health response: {resp.status} {body!r}")
            info = _http_json("GET", f"{base_url}/System/Info/Public")
            if isinstance(info, dict) and info.get("Id") and info.get("Version"):
                return info
            raise RuntimeError(f"Incomplete /System/Info/Public payload: {info!r}")
        except Exception as exc:
            last_err = exc
            time.sleep(1)
    raise RuntimeError(f"Jellyfin did not become ready at {base_url}: {last_err}")


def _complete_startup_wizard(base_url: str, admin_user: str, admin_password: str) -> None:
    _http_json(
        "POST",
        f"{base_url}/Startup/Configuration",
        payload={
            "UICulture": "en-US",
            "MetadataCountryCode": "US",
            "PreferredMetadataLanguage": "en",
        },
    )
    try:
        _http_json("GET", f"{base_url}/Startup/User")
    except Exception:
        pass
    _http_json(
        "POST",
        f"{base_url}/Startup/User",
        payload={"Name": admin_user, "Password": admin_password},
    )
    _http_json(
        "POST",
        f"{base_url}/Startup/RemoteAccess",
        payload={"EnableRemoteAccess": True, "EnableAutomaticPortMapping": False},
    )
    _http_json("POST", f"{base_url}/Startup/Complete")


def _authenticate(base_url: str, username: str, password: str) -> str:
    resp = _http_json(
        "POST",
        f"{base_url}/Users/AuthenticateByName",
        headers={"Authorization": CLIENT_AUTH_HEADER},
        payload={"Username": username, "Pw": password},
    )
    token = str(resp.get("AccessToken") or "")
    if not token:
        raise RuntimeError(f"Failed to obtain AccessToken for Jellyfin user {username!r}")
    return token


def _authenticate_with_retry(
    base_url: str,
    username: str,
    password: str,
    wait_seconds: int,
) -> str:
    deadline = time.monotonic() + max(wait_seconds, 1)
    last_err: Exception | None = None
    while True:
        try:
            return _authenticate(base_url, username, password)
        except urllib.error.HTTPError as exc:
            if exc.code not in {404, 500, 502, 503, 504} or time.monotonic() >= deadline:
                raise
            last_err = exc
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
            if time.monotonic() >= deadline:
                raise
            last_err = exc
        time.sleep(1)
    raise RuntimeError(f"Failed to authenticate to Jellyfin at {base_url}: {last_err}")


def _match_library(
    folders: list[dict[str, Any]],
    *,
    name: str,
    paths: list[str],
) -> dict[str, Any] | None:
    norm_name = name.strip().casefold()
    norm_paths = {p.rstrip("/").casefold() for p in paths if p}
    for folder in folders:
        if str(folder.get("Name") or "").strip().casefold() == norm_name:
            return folder
        locations = {
            str(loc).rstrip("/").casefold()
            for loc in (folder.get("Locations") or [])
            if loc
        }
        if norm_paths and (norm_paths & locations):
            return folder
    return None


def provision(
    *,
    base_url: str,
    admin_user: str,
    admin_password: str,
    app_name: str,
    libraries: list[dict[str, Any]],
    anime_library_name: str,
    anime_library_path: str,
    wait_seconds: int = 60,
) -> dict[str, Any]:
    base = base_url.rstrip("/")
    changed = False
    wizard_completed = False

    public_info = _wait_for_jellyfin(base, wait_seconds)
    if not bool(public_info.get("StartupWizardCompleted", True)):
        _complete_startup_wizard(base, admin_user, admin_password)
        changed = True
        wizard_completed = True

    token = _authenticate_with_retry(base, admin_user, admin_password, wait_seconds)
    auth_headers = {"Authorization": f'{CLIENT_AUTH_HEADER}, Token="{token}"'}

    folders = _http_json("GET", f"{base}/Library/VirtualFolders", headers=auth_headers)
    if not isinstance(folders, list):
        folders = []

    for lib in libraries:
        lib_name = str(lib.get("name") or "").strip()
        collection_type = str(lib.get("collection_type") or "tvshows").strip()
        paths = [str(p).strip() for p in (lib.get("paths") or []) if p]
        if not lib_name:
            continue
        if _match_library(folders, name=lib_name, paths=paths) is None:
            query = urllib.parse.urlencode(
                {
                    "name": lib_name,
                    "collectionType": collection_type,
                    "refreshLibrary": "false",
                }
            )
            body = {
                "LibraryOptions": {
                    "PathInfos": [{"Path": p} for p in paths],
                }
            }
            _http_json(
                "POST",
                f"{base}/Library/VirtualFolders?{query}",
                headers=auth_headers,
                payload=body,
            )
            changed = True

    if changed:
        folders = _http_json("GET", f"{base}/Library/VirtualFolders", headers=auth_headers)
        if not isinstance(folders, list):
            folders = []

    anime_folder = _match_library(
        folders,
        name=anime_library_name,
        paths=[anime_library_path] if anime_library_path else [],
    )
    anime_library_id = str(anime_folder.get("ItemId") or "") if anime_folder else ""

    keys_resp = _http_json("GET", f"{base}/Auth/Keys", headers=auth_headers)
    key_items = keys_resp.get("Items", []) if isinstance(keys_resp, dict) else []
    api_key = ""
    for item in key_items:
        if str(item.get("AppName") or "").strip().casefold() == app_name.strip().casefold():
            api_key = str(item.get("AccessToken") or "")
            if api_key:
                break

    if not api_key:
        query = urllib.parse.urlencode({"app": app_name})
        _http_json("POST", f"{base}/Auth/Keys?{query}", headers=auth_headers)
        changed = True
        keys_resp = _http_json("GET", f"{base}/Auth/Keys", headers=auth_headers)
        key_items = keys_resp.get("Items", []) if isinstance(keys_resp, dict) else []
        for item in key_items:
            if str(item.get("AppName") or "").strip().casefold() == app_name.strip().casefold():
                api_key = str(item.get("AccessToken") or "")
                if api_key:
                    break

    return {
        "changed": changed,
        "wizard_completed": wizard_completed,
        "anime_library_id": anime_library_id,
        "anijell_api_key": api_key,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Provision Jellyfin admin, library, and API key.")
    parser.add_argument("--url", required=True)
    parser.add_argument("--admin-user", required=True)
    parser.add_argument("--app-name", default="Anijell")
    parser.add_argument("--libraries-json", default="[]")
    parser.add_argument("--anime-library-name", default="Anime")
    parser.add_argument("--anime-library-path", default="")
    parser.add_argument("--wait-seconds", type=int, default=60)
    args = parser.parse_args(argv)

    password = os.environ.get("JF_ADMIN_PASSWORD", "")
    if not password:
        raise ValueError("JF_ADMIN_PASSWORD environment variable is required")

    libraries = json.loads(args.libraries_json)
    result = provision(
        base_url=args.url,
        admin_user=args.admin_user,
        admin_password=password,
        app_name=args.app_name,
        libraries=libraries if isinstance(libraries, list) else [],
        anime_library_name=args.anime_library_name,
        anime_library_path=args.anime_library_path,
        wait_seconds=args.wait_seconds,
    )
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
