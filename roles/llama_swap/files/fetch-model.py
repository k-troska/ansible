#!/usr/bin/env python3
"""Resumable, byte-size-verified GGUF model downloader using curl and atomic rename."""

from __future__ import annotations

import argparse
import grp
import os
import pwd
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit


def _hf_curl_config(url: str) -> str | None:
    """Return curl -K config snippet with HF Bearer token when applicable."""
    token = os.environ.get("HF_TOKEN", "").strip()
    host = (urlsplit(url).hostname or "").lower()
    if token and (host == "huggingface.co" or host.endswith(".huggingface.co")):
        safe_token = token.replace("\\", "\\\\").replace('"', '\\"')
        return f'header = "Authorization: Bearer {safe_token}"\n'
    return None


def _probe_expected_size(url: str, curl_cfg: str | None) -> int | None:
    """Query remote Content-Length (final redirect hop) or X-Linked-Size via curl HEAD."""
    cmd = ["curl", "-fsSIL", "--connect-timeout", "20", "--retry", "3", "--retry-delay", "2"]
    if curl_cfg:
        cmd.extend(["-K", "-"])
    cmd.append(url)
    proc = subprocess.run(cmd, input=curl_cfg, text=True, capture_output=True)
    if proc.returncode != 0:
        return None

    content_lengths: list[int] = []
    linked_sizes: list[int] = []
    for raw_line in proc.stdout.splitlines():
        line = raw_line.strip()
        lower = line.lower()
        if lower.startswith("content-length:"):
            val = line.split(":", 1)[1].strip()
            if val.isdigit():
                content_lengths.append(int(val))
        elif lower.startswith("x-linked-size:"):
            val = line.split(":", 1)[1].strip()
            if val.isdigit():
                linked_sizes.append(int(val))

    if content_lengths:
        return content_lengths[-1]
    if linked_sizes:
        return linked_sizes[-1]
    return None


def _apply_permissions(path: Path, mode_str: str, owner: str | None, group: str | None) -> None:
    os.chmod(path, int(mode_str, 8))
    uid = pwd.getpwnam(owner).pw_uid if owner else -1
    gid = grp.getgrnam(group).gr_gid if group else -1
    if uid != -1 or gid != -1:
        os.chown(path, uid, gid)


def main() -> int:
    parser = argparse.ArgumentParser(description="Download a model file atomically with resume and size verification.")
    parser.add_argument("--url", required=True, help="Source URL")
    parser.add_argument("--dest", required=True, help="Final destination file path")
    parser.add_argument("--owner", help="Target file owner username")
    parser.add_argument("--group", help="Target file group name")
    parser.add_argument("--mode", default="0644", help="Target octal file mode (default: 0644)")
    parser.add_argument("--retries", type=int, default=5, help="curl retry count (default: 5)")
    args = parser.parse_args()

    dest = Path(args.dest)
    if dest.is_file() and dest.stat().st_size > 0:
        print(f"EXISTS {dest}")
        return 0

    dest.parent.mkdir(parents=True, exist_ok=True)
    part = Path(f"{dest}.part")
    curl_cfg = _hf_curl_config(args.url)
    expected_size = _probe_expected_size(args.url, curl_cfg)

    need_download = True
    if part.is_file():
        part_size = part.stat().st_size
        if expected_size is not None:
            if part_size == expected_size:
                need_download = False
            elif part_size > expected_size:
                part.unlink()

    if need_download:
        cmd = [
            "curl",
            "-fSL",
            "-C",
            "-",
            "--connect-timeout",
            "20",
            "--retry",
            str(args.retries),
            "--retry-delay",
            "5",
            "--retry-all-errors",
        ]
        if curl_cfg:
            cmd.extend(["-K", "-"])
        cmd.extend(["-o", str(part), args.url])
        proc = subprocess.run(cmd, input=curl_cfg, text=True)
        if proc.returncode != 0:
            print(f"ERROR: curl failed (rc={proc.returncode}) for {args.url}", file=sys.stderr)
            return proc.returncode

    if not part.is_file():
        print(f"ERROR: expected partial file missing: {part}", file=sys.stderr)
        return 1

    actual_size = part.stat().st_size
    if actual_size == 0:
        print(f"ERROR: downloaded file is empty: {part}", file=sys.stderr)
        return 1

    if expected_size is not None and actual_size != expected_size:
        print(
            f"ERROR: size mismatch for {dest}: expected {expected_size} bytes, got {actual_size} bytes",
            file=sys.stderr,
        )
        return 1

    _apply_permissions(part, args.mode, args.owner, args.group)
    os.replace(part, dest)
    print(f"DOWNLOADED {dest} ({actual_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
