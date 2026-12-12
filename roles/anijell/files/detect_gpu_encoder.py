#!/usr/bin/env python3
"""Detect GPU hardware and FFmpeg encoder support for Anijell."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

VENDOR_NVIDIA = "0x10de"
VENDOR_AMD = "0x1002"
VENDOR_INTEL = "0x8086"


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="ignore").strip().lower()
    except OSError:
        return ""


def _scan_pci_gpus(pci_root: Path) -> dict[str, bool]:
    detected = {"nvidia": False, "amd": False, "intel": False}
    if not pci_root.is_dir():
        return detected
    for device_dir in sorted(pci_root.iterdir()):
        if not device_dir.is_dir():
            continue
        pci_class = _read_text(device_dir / "class")
        if not pci_class.startswith("0x03"):
            continue
        vendor = _read_text(device_dir / "vendor")
        if vendor == VENDOR_NVIDIA:
            detected["nvidia"] = True
        elif vendor == VENDOR_AMD:
            detected["amd"] = True
        elif vendor == VENDOR_INTEL:
            detected["intel"] = True
    return detected


def _scan_drm_render_devices(drm_root: Path, dev_root: Path) -> dict[str, list[str]]:
    devices: dict[str, list[str]] = {"amd": [], "intel": [], "nvidia": []}
    if not drm_root.is_dir():
        return devices
    for entry in sorted(drm_root.iterdir(), key=lambda p: p.name):
        if not entry.name.startswith("renderD"):
            continue
        dev_node = dev_root / "dri" / entry.name
        if not dev_node.exists():
            continue
        vendor = _read_text(entry / "device" / "vendor")
        canonical_path = f"/dev/dri/{entry.name}"
        if vendor == VENDOR_AMD:
            devices["amd"].append(canonical_path)
        elif vendor == VENDOR_INTEL:
            devices["intel"].append(canonical_path)
        elif vendor == VENDOR_NVIDIA:
            devices["nvidia"].append(canonical_path)
    return devices


def _check_nvidia_driver(dev_root: Path, *, skip_nvidia_smi: bool) -> bool:
    nvidia_dev_present = (dev_root / "nvidiactl").exists() or (dev_root / "nvidia0").exists()
    nvidia_smi_ok = False
    if not skip_nvidia_smi:
        nvidia_smi = shutil.which("nvidia-smi")
        if nvidia_smi:
            try:
                proc = subprocess.run(
                    [nvidia_smi, "-L"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                if proc.returncode == 0 and "GPU" in proc.stdout:
                    nvidia_smi_ok = True
            except (OSError, subprocess.TimeoutExpired):
                nvidia_smi_ok = False
    return nvidia_smi_ok or nvidia_dev_present


def _resolve_ffmpeg_binary(ffmpeg_arg: str) -> str | None:
    candidate = Path(ffmpeg_arg)
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    return shutil.which(ffmpeg_arg)


def _check_ffmpeg_encoders(ffmpeg_arg: str) -> dict[str, bool]:
    result = {
        "available": False,
        "hevc_nvenc": False,
        "hevc_vaapi": False,
        "libx265": False,
    }
    ffmpeg_bin = _resolve_ffmpeg_binary(ffmpeg_arg)
    if not ffmpeg_bin:
        return result
    result["available"] = True
    try:
        proc = subprocess.run(
            [ffmpeg_bin, "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return result
    if proc.returncode != 0:
        return result
    output = proc.stdout
    result["hevc_nvenc"] = bool(re.search(r"\bhevc_nvenc\b", output))
    result["hevc_vaapi"] = bool(re.search(r"\bhevc_vaapi\b", output))
    result["libx265"] = bool(re.search(r"\blibx265\b", output))
    return result


def _resolve_explicit_vaapi_device(vaapi_device: str, dev_root: Path) -> str | None:
    if vaapi_device.startswith("/dev/"):
        rel = vaapi_device[len("/dev/") :]
        mapped = dev_root / rel
    else:
        mapped = Path(vaapi_device)
    return vaapi_device if mapped.exists() else None


def detect_encoder(
    *,
    ffmpeg: str = "ffmpeg",
    vaapi_device: str = "auto",
    prefer: str = "nvidia",
    fallback: str = "software",
    no_check_ffmpeg: bool = False,
    pci_root: Path = Path("/sys/bus/pci/devices"),
    drm_root: Path = Path("/sys/class/drm"),
    dev_root: Path = Path("/dev"),
    skip_nvidia_smi: bool = False,
) -> dict[str, object]:
    """Detect GPU hardware and FFmpeg capabilities and choose an encoder."""
    detected_gpus = _scan_pci_gpus(pci_root)
    drm_devices = _scan_drm_render_devices(drm_root, dev_root)
    nvidia_driver_ready = _check_nvidia_driver(dev_root, skip_nvidia_smi=skip_nvidia_smi)
    ffmpeg_info = _check_ffmpeg_encoders(ffmpeg)

    check_ffmpeg = (not no_check_ffmpeg) and ffmpeg_info["available"]
    nvidia_usable = nvidia_driver_ready and (ffmpeg_info["hevc_nvenc"] if check_ffmpeg else True)

    if vaapi_device != "auto":
        selected_vaapi_device = _resolve_explicit_vaapi_device(vaapi_device, dev_root)
    else:
        vaapi_candidates = drm_devices["amd"] + drm_devices["intel"]
        selected_vaapi_device = vaapi_candidates[0] if vaapi_candidates else None

    vaapi_usable = (selected_vaapi_device is not None) and (
        ffmpeg_info["hevc_vaapi"] if check_ffmpeg else True
    )

    warnings: list[str] = []
    if detected_gpus["nvidia"] and not nvidia_driver_ready:
        warnings.append(
            "NVIDIA GPU detected on PCI bus, but NVIDIA driver is not ready "
            "(/dev/nvidiactl and nvidia-smi unavailable)."
        )
    if nvidia_driver_ready and check_ffmpeg and not ffmpeg_info["hevc_nvenc"]:
        warnings.append(
            "NVIDIA driver is ready, but ffmpeg lacks hevc_nvenc "
            "(on Fedora, ensure RPM Fusion ffmpeg is installed instead of ffmpeg-free)."
        )
    if (
        detected_gpus["amd"]
        or detected_gpus["intel"]
        or drm_devices["amd"]
        or drm_devices["intel"]
    ) and check_ffmpeg and not ffmpeg_info["hevc_vaapi"]:
        warnings.append("AMD/Intel GPU or DRM render node detected, but ffmpeg lacks hevc_vaapi.")

    if prefer == "nvidia":
        if nvidia_usable:
            encoder = "nvidia"
            reason = "Selected nvidia (NVENC) based on GPU/driver availability and preference."
        elif vaapi_usable:
            encoder = "vaapi"
            reason = f"Selected vaapi ({selected_vaapi_device}) as nvidia is unavailable."
        else:
            encoder = fallback
            reason = f"Selected fallback '{fallback}' as neither nvidia nor vaapi is usable."
    else:
        if vaapi_usable:
            encoder = "vaapi"
            reason = f"Selected vaapi ({selected_vaapi_device}) based on preference."
        elif nvidia_usable:
            encoder = "nvidia"
            reason = "Selected nvidia (NVENC) as vaapi is unavailable."
        else:
            encoder = fallback
            reason = f"Selected fallback '{fallback}' as neither vaapi nor nvidia is usable."

    if encoder == "software" and check_ffmpeg and not ffmpeg_info["libx265"]:
        warnings.append("Selected software fallback, but ffmpeg lacks libx265.")

    resolved_vaapi_device = selected_vaapi_device or (
        vaapi_device if vaapi_device != "auto" else "/dev/dri/renderD128"
    )

    return {
        "encoder": encoder,
        "vaapi_device": resolved_vaapi_device,
        "reason": reason,
        "detected_gpus": detected_gpus,
        "nvidia_driver_ready": nvidia_driver_ready,
        "amd_render_devices": drm_devices["amd"],
        "intel_render_devices": drm_devices["intel"],
        "nvidia_render_devices": drm_devices["nvidia"],
        "ffmpeg": ffmpeg_info,
        "warnings": warnings,
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Detect GPU hardware and FFmpeg encoder support for Anijell."
    )
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--vaapi-device", default="auto")
    parser.add_argument("--prefer", choices=("nvidia", "vaapi"), default="nvidia")
    parser.add_argument(
        "--fallback", choices=("software", "vaapi", "nvidia"), default="software"
    )
    parser.add_argument("--no-check-ffmpeg", action="store_true")
    parser.add_argument("--pci-root", type=Path, default=Path("/sys/bus/pci/devices"))
    parser.add_argument("--drm-root", type=Path, default=Path("/sys/class/drm"))
    parser.add_argument("--dev-root", type=Path, default=Path("/dev"))
    parser.add_argument("--skip-nvidia-smi", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    payload = detect_encoder(
        ffmpeg=args.ffmpeg,
        vaapi_device=args.vaapi_device,
        prefer=args.prefer,
        fallback=args.fallback,
        no_check_ffmpeg=args.no_check_ffmpeg,
        pci_root=args.pci_root,
        drm_root=args.drm_root,
        dev_root=args.dev_root,
        skip_nvidia_smi=args.skip_nvidia_smi,
    )
    print(json.dumps(payload))
    return 0


if __name__ == "__main__":
    sys.exit(main())
