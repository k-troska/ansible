#!/usr/bin/env python3
"""Discover ROCm GPUs and print their HIP-visible indices as JSON."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
AGENT_RE = re.compile(r"^Agent\s+\d+\s*$")
NODE_RE = re.compile(r"^\s*Node:\s*(\d+)\s*$", re.MULTILINE)
GPU_RE = re.compile(r"^\s*Device Type:\s+GPU\s*$", re.MULTILINE)


def gpus_from_rocminfo() -> list[dict[str, int]]:
    """Read GPU agent node IDs, excluding CPU and other HSA agents."""
    try:
        result = subprocess.run(
            ["rocminfo"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if result.returncode != 0:
        return []

    text = ANSI_RE.sub("", result.stdout)
    agents: list[list[str]] = []
    current_agent: list[str] | None = None
    for line in text.splitlines():
        if AGENT_RE.match(line):
            current_agent = []
            agents.append(current_agent)
        elif current_agent is not None:
            current_agent.append(line)

    nodes: set[int] = set()
    for lines in agents:
        block = "\n".join(lines)
        if not GPU_RE.search(block):
            continue
        node_match = NODE_RE.search(block)
        if node_match:
            nodes.add(int(node_match.group(1)))

    # HIP indices are contiguous in rocminfo GPU-node order. Keeping the node
    # ID in the result makes the discovery output useful for diagnostics.
    return [
        {"hip_index": hip_index, "node": node}
        for hip_index, node in enumerate(sorted(nodes))
    ]


def gpus_from_sysfs() -> list[dict[str, int]]:
    """Fallback for hosts with amdgpu sysfs VRAM counters but no rocminfo."""
    cards: list[str] = []
    for card in Path("/sys/class/drm").glob("card[0-9]*"):
        if "-" in card.name:
            continue
        device = card / "device"
        try:
            (device / "mem_info_vram_total").read_text(encoding="utf-8")
        except OSError:
            continue
        cards.append(str(device.resolve()))

    return [
        {"hip_index": hip_index, "node": hip_index + 1}
        for hip_index, _ in enumerate(sorted(cards))
    ]


def main() -> None:
    gpus = gpus_from_rocminfo()
    source = "rocminfo"
    if not gpus:
        gpus = gpus_from_sysfs()
        source = "sysfs"
    print(json.dumps({"source": source, "gpus": gpus}))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # Keep Ansible's failure output concise.
        print(f"GPU discovery failed: {exc}", file=sys.stderr)
        sys.exit(1)
