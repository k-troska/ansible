#!/usr/bin/env python3
"""Lifecycle wrapper for llama-server containers with persistent slot-cache save/restore."""

from __future__ import annotations

import argparse
import errno
import http.client
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

GIB = 1024**3
MIB = 1024**2
BUF_SIZE = 65536


def log(msg: str) -> None:
    """Print a flushed status line for llama-swap/journald capture."""
    print(msg, flush=True)


def _runtime_dir() -> Path:
    """Return runtime directory for container state files."""
    return Path(os.environ.get("XDG_RUNTIME_DIR") or "/tmp")


def state_file_path(container: str) -> Path:
    """Return runtime state JSON path for a container."""
    return _runtime_dir() / f"llama-swap-cache-{container}.json"


def _read_state_file(st_path: Path) -> dict[str, Any] | None:
    """Read and parse a runtime state JSON file, or return None if missing/invalid."""
    if not st_path.is_file():
        return None
    try:
        data = json.loads(st_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _unlink_state_if_owned(
    st_path: Path,
    expected_run_id: str | None,
    expected_internal_port: int | None = None,
) -> None:
    """Unlink state file only if it still belongs to the expected container run."""
    cur = _read_state_file(st_path)
    if cur is None:
        return
    cur_run_id = cur.get("run_id") or None
    if expected_run_id is not None:
        if cur_run_id != expected_run_id:
            log(f"[slot-cache] keeping state file {st_path.name} (owned by newer run_id={cur_run_id})")
            return
    else:
        if cur_run_id is not None:
            log(f"[slot-cache] keeping state file {st_path.name} (owned by newer run_id={cur_run_id})")
            return
        if expected_internal_port is not None and cur.get("internal_port") != expected_internal_port:
            return
    try:
        st_path.unlink(missing_ok=True)
    except OSError:
        pass


def _pid_is_alive(pid: int) -> bool:
    """Return True if a process with the given PID exists."""
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True


def inspect_image_id(image: str) -> str:
    """Return the local Podman image ID, or empty string if unavailable."""
    if not image:
        return ""
    try:
        out = subprocess.check_output(
            ["/usr/bin/podman", "image", "inspect", "--format", "{{.Id}}", image],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5.0,
        )
        return out.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def http_json(
    url: str,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    timeout: float = 10.0,
) -> tuple[int, str, Any | None]:
    """Perform an HTTP request returning (status, raw_text, parsed_json)."""
    data = None
    headers = {"Accept": "application/json, */*"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace").strip()
            return resp.status, raw, _try_json(raw)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace").strip()
        return exc.code, raw, _try_json(raw)


def _try_json(text: str) -> Any | None:
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def _send_http_close(
    conn: socket.socket, status: int, reason: str, body: bytes, content_type: str = "application/json"
) -> None:
    hdr = (
        f"HTTP/1.1 {status} {reason}\r\n"
        f"Content-Type: {content_type}\r\n"
        f"Content-Length: {len(body)}\r\n"
        f"Connection: close\r\n\r\n"
    ).encode("ascii")
    conn.sendall(hdr + body)


def _probe_internal_health(internal_port: int) -> tuple[int, str, bytes]:
    """Query backend /health and return (status_code, content_type, body_bytes)."""
    url = f"http://127.0.0.1:{internal_port}/health"
    try:
        with urllib.request.urlopen(url, timeout=2.0) as resp:
            ctype = resp.headers.get("Content-Type", "application/json")
            return resp.status, ctype, resp.read()
    except urllib.error.HTTPError as exc:
        ctype = exc.headers.get("Content-Type", "application/json") if exc.headers else "application/json"
        return exc.code, ctype, exc.read()
    except (urllib.error.URLError, OSError, http.client.HTTPException):
        body = json.dumps(
            {"error": {"code": 503, "message": "Starting container", "type": "unavailable_error"}}
        ).encode("utf-8")
        return 503, "application/json", body


def _splice_one_way(src: socket.socket, dst: socket.socket) -> None:
    try:
        while True:
            chunk = src.recv(BUF_SIZE)
            if not chunk:
                break
            dst.sendall(chunk)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def _handle_client(
    client_sock: socket.socket, internal_port: int, ready_event: threading.Event
) -> None:
    try:
        client_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass

    if not ready_event.is_set():
        try:
            client_sock.settimeout(2.0)
            buf = b""
            while b"\r\n\r\n" not in buf and len(buf) < 16384:
                chunk = client_sock.recv(4096)
                if not chunk:
                    break
                buf += chunk
            code, ctype, body = _probe_internal_health(internal_port)
            if code == 200:
                if ready_event.is_set():
                    _send_http_close(client_sock, 200, "OK", b'{"status":"ok"}')
                else:
                    msg = json.dumps(
                        {
                            "error": {
                                "code": 503,
                                "message": "Restoring slot cache from disk",
                                "type": "unavailable_error",
                            }
                        }
                    ).encode("utf-8")
                    _send_http_close(client_sock, 503, "Service Unavailable", msg)
            else:
                reason = "Service Unavailable" if code == 503 else "Error"
                _send_http_close(client_sock, code, reason, body, ctype)
        except OSError:
            pass
        finally:
            try:
                client_sock.close()
            except OSError:
                pass
        return

    upstream: socket.socket | None = None
    try:
        client_sock.settimeout(None)
        upstream = socket.create_connection(("127.0.0.1", internal_port), timeout=5.0)
        upstream.settimeout(None)
        try:
            upstream.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        t1 = threading.Thread(target=_splice_one_way, args=(client_sock, upstream), daemon=True)
        t2 = threading.Thread(target=_splice_one_way, args=(upstream, client_sock), daemon=True)
        t1.start()
        t2.start()
        t1.join()
        t2.join()
    except OSError:
        pass
    finally:
        for sock in (client_sock, upstream):
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass


def _restore_worker(
    internal_port: int,
    cache_dir: Path,
    slots: int,
    restore_timeout: float,
    image_id: str,
    ready_event: threading.Event,
    stop_event: threading.Event,
) -> None:
    """Wait for backend /health == 200, restore saved slots, then open proxy gate."""
    health_url = f"http://127.0.0.1:{internal_port}/health"
    try:
        while not stop_event.is_set():
            try:
                code, _, _ = http_json(health_url, timeout=2.0)
                if code == 200:
                    break
            except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError):
                pass
            stop_event.wait(0.25)

        if stop_event.is_set():
            return

        for slot_id in range(slots):
            if stop_event.is_set():
                return
            bin_name = f"slot-{slot_id}.bin"
            bin_path = cache_dir / bin_name
            if not bin_path.is_file():
                continue

            meta_path = cache_dir / f"slot-{slot_id}.meta.json"
            if meta_path.is_file():
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    saved_image_id = str(meta.get("image_id") or "")
                    if saved_image_id and image_id and saved_image_id != image_id:
                        log(f"[slot-cache] skipping stale {bin_name} (image changed)")
                        continue
                except (OSError, json.JSONDecodeError) as exc:
                    log(f"[slot-cache] warning reading {meta_path.name}: {exc}")

            restore_url = f"http://127.0.0.1:{internal_port}/slots/{slot_id}?action=restore"
            try:
                code, raw, parsed = http_json(
                    restore_url,
                    method="POST",
                    payload={"filename": bin_name},
                    timeout=restore_timeout,
                )
                if code == 200 and isinstance(parsed, dict):
                    n_restored = int(parsed.get("n_restored", 0))
                    n_read = int(parsed.get("n_read", 0))
                    restore_ms = float(parsed.get("timings", {}).get("restore_ms", 0.0))
                    sec = restore_ms / 1000.0
                    mib_s = (n_read / MIB / sec) if sec > 0 else 0.0
                    log(
                        f"[slot-cache] restored slot {slot_id} from {bin_name}: "
                        f"{n_restored} tokens, {n_read / GIB:.2f} GiB in {sec:.2f}s ({mib_s:.1f} MiB/s)"
                    )
                else:
                    log(f"[slot-cache] warning restoring slot {slot_id}: HTTP {code} {raw[:200]}")
            except (urllib.error.URLError, OSError, ValueError) as exc:
                log(f"[slot-cache] warning restoring slot {slot_id}: {exc}")
    finally:
        ready_event.set()


def _bind_with_retry(port: int, timeout: float = 15.0, interval: float = 0.2) -> socket.socket:
    """Bind 127.0.0.1:<port>, retrying briefly on EADDRINUSE during hot restarts."""
    srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    deadline = time.monotonic() + timeout
    logged_wait = False
    while True:
        try:
            srv_sock.bind(("127.0.0.1", port))
            srv_sock.listen(64)
            srv_sock.settimeout(0.5)
            return srv_sock
        except OSError as exc:
            now = time.monotonic()
            if exc.errno == errno.EADDRINUSE and now < deadline:
                if not logged_wait:
                    log(f"[slot-cache] port {port} busy, waiting for previous instance to release...")
                    logged_wait = True
                time.sleep(min(interval, max(0.0, deadline - now)))
                continue
            try:
                srv_sock.close()
            except OSError:
                pass
            raise


def cmd_start(args: argparse.Namespace) -> int:
    """Start proxy gate, launch container command, restore slots, and forward traffic."""
    podman_cmd = list(args.cmd)
    if podman_cmd and podman_cmd[0] == "--":
        podman_cmd = podman_cmd[1:]
    if not podman_cmd:
        log("[slot-cache] error: missing command after --")
        return 2

    internal_port = args.port + 100
    resolved_cmd = [tok.replace("__INTERNAL_PORT__", str(internal_port)) for tok in podman_cmd]

    cache_dir = Path(args.cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    for tmp_file in cache_dir.glob("slot-*.tmp.bin"):
        try:
            tmp_file.unlink()
        except OSError:
            pass

    try:
        srv_sock = _bind_with_retry(args.port, timeout=15.0)
    except OSError as exc:
        log(f"[slot-cache] error: failed to bind 127.0.0.1:{args.port}: {exc}")
        return 1

    st_path = state_file_path(args.container)
    run_id = f"{os.getpid()}-{time.time_ns()}"
    try:
        image_id = inspect_image_id(args.image)
        state_payload = {
            "container": args.container,
            "port": args.port,
            "internal_port": internal_port,
            "cache_dir": str(cache_dir),
            "slots": args.slots,
            "min_tokens": args.min_tokens,
            "keep": max(1, int(args.keep)),
            "image": args.image,
            "image_id": image_id,
            "pid": os.getpid(),
            "run_id": run_id,
        }
        tmp_st = st_path.with_name(f"{st_path.name}.{os.getpid()}.tmp")
        tmp_st.write_text(json.dumps(state_payload, indent=2), encoding="utf-8")
        os.replace(tmp_st, st_path)
    except Exception:
        try:
            srv_sock.close()
        except OSError:
            pass
        raise

    ready_event = threading.Event()
    stop_event = threading.Event()

    def accept_loop() -> None:
        while not stop_event.is_set():
            try:
                client_sock, _ = srv_sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            t = threading.Thread(
                target=_handle_client,
                args=(client_sock, internal_port, ready_event),
                daemon=True,
            )
            t.start()

    accept_thread = threading.Thread(target=accept_loop, daemon=True)
    accept_thread.start()

    proc = subprocess.Popen(resolved_cmd)

    restore_thread = threading.Thread(
        target=_restore_worker,
        args=(
            internal_port,
            cache_dir,
            args.slots,
            args.restore_timeout,
            image_id,
            ready_event,
            stop_event,
        ),
        daemon=True,
    )
    restore_thread.start()

    def _forward_signal(signum: int, _frame: Any) -> None:
        stop_event.set()
        if proc.poll() is None:
            try:
                proc.send_signal(signum)
            except OSError:
                pass

    signal.signal(signal.SIGTERM, _forward_signal)
    signal.signal(signal.SIGINT, _forward_signal)

    rc = 0
    try:
        rc = proc.wait()
    finally:
        stop_event.set()
        try:
            srv_sock.close()
        except OSError:
            pass
        _unlink_state_if_owned(st_path, expected_run_id=run_id)
    return rc


def _slot_fingerprint(slot: dict[str, Any]) -> tuple[int | None, int | None, int | None]:
    """Extract (id_task, n_prompt_tokens, n_decoded) fingerprint from a /slots item."""
    raw_task = slot.get("id_task")
    id_task = int(raw_task) if isinstance(raw_task, int) else None
    raw_prompt = slot.get("n_prompt_tokens")
    n_prompt_tokens = int(raw_prompt) if isinstance(raw_prompt, int) else None
    n_decoded: int | None = None
    next_token = slot.get("next_token")
    if isinstance(next_token, list) and next_token and isinstance(next_token[0], dict):
        raw_dec = next_token[0].get("n_decoded")
        if isinstance(raw_dec, int):
            n_decoded = raw_dec
    return id_task, n_prompt_tokens, n_decoded


def _rotate_slot_cache(cache_dir: Path, slot_id: int, keep: int) -> None:
    """Rotate saved slot-cache generations so at most `keep` copies remain on disk."""
    pattern = re.compile(rf"^slot-{slot_id}\.(\d+)\.(bin|meta\.json)$")
    if keep <= 1:
        for entry in cache_dir.iterdir():
            if pattern.match(entry.name):
                try:
                    entry.unlink(missing_ok=True)
                except OSError:
                    pass
        return

    for entry in cache_dir.iterdir():
        m = pattern.match(entry.name)
        if m and int(m.group(1)) >= keep:
            try:
                entry.unlink(missing_ok=True)
            except OSError:
                pass

    for gen in range(keep - 1, 1, -1):
        src_bin = cache_dir / f"slot-{slot_id}.{gen - 1}.bin"
        dst_bin = cache_dir / f"slot-{slot_id}.{gen}.bin"
        if src_bin.is_file():
            os.replace(src_bin, dst_bin)
        src_meta = cache_dir / f"slot-{slot_id}.{gen - 1}.meta.json"
        dst_meta = cache_dir / f"slot-{slot_id}.{gen}.meta.json"
        if src_meta.is_file():
            os.replace(src_meta, dst_meta)
        else:
            try:
                dst_meta.unlink(missing_ok=True)
            except OSError:
                pass

    cur_bin = cache_dir / f"slot-{slot_id}.bin"
    bak_bin = cache_dir / f"slot-{slot_id}.1.bin"
    if cur_bin.is_file():
        os.replace(cur_bin, bak_bin)
    cur_meta = cache_dir / f"slot-{slot_id}.meta.json"
    bak_meta = cache_dir / f"slot-{slot_id}.1.meta.json"
    if cur_meta.is_file():
        os.replace(cur_meta, bak_meta)
    else:
        try:
            bak_meta.unlink(missing_ok=True)
        except OSError:
            pass


def save_slots_for_container(
    container: str,
    min_tokens_override: int | None = None,
    save_timeout: float = 100.0,
    wait_busy: float = 0.0,
    skip_unchanged: bool = False,
    quiet_unavailable: bool = False,
    keep_override: int | None = None,
) -> bool:
    """Save idle slots for a running container. Returns True if state was valid."""
    st_path = state_file_path(container)
    state = _read_state_file(st_path)
    if state is None:
        if not quiet_unavailable:
            log(f"[slot-cache] no state file for {container}; skipping save")
        return False

    internal_port = int(state["internal_port"])
    cache_dir = Path(state["cache_dir"])
    min_tokens = int(min_tokens_override if min_tokens_override is not None else state.get("min_tokens", 2048))
    keep = max(1, int(keep_override if keep_override is not None else state.get("keep", 4)))
    image = str(state.get("image") or "")
    image_id = str(state.get("image_id") or "")
    if state.get("run_id"):
        effective_run_id = str(state["run_id"])
    else:
        effective_run_id = f"legacy-{internal_port}-{st_path.stat().st_mtime_ns}"

    slots_url = f"http://127.0.0.1:{internal_port}/slots"
    try:
        code, raw, slots_data = http_json(slots_url, timeout=3.0)
    except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as exc:
        if not quiet_unavailable:
            log(f"[slot-cache] warning querying {slots_url}: {exc}")
        return False

    if code != 200 or not isinstance(slots_data, list):
        if not (quiet_unavailable and code == 503):
            log(f"[slot-cache] warning querying {slots_url}: HTTP {code} {raw[:200]}")
        return False

    save_budget = float(save_timeout)
    done_ids: set[int] = set()

    def _save_one_slot(slot: dict[str, Any]) -> None:
        nonlocal save_budget
        slot_id = int(slot.get("id", 0))
        id_task, n_prompt_tokens, n_decoded = _slot_fingerprint(slot)

        tmp_name = f"slot-{slot_id}.tmp.bin"
        final_name = f"slot-{slot_id}.bin"
        tmp_path = cache_dir / tmp_name
        final_path = cache_dir / final_name
        meta_path = cache_dir / f"slot-{slot_id}.meta.json"

        if skip_unchanged:
            if id_task is None:
                log(f"[slot-cache] skipped slot {slot_id}: no task run since start")
                return
            if isinstance(n_prompt_tokens, int) and (
                n_prompt_tokens + (n_decoded if isinstance(n_decoded, int) else 0) < min_tokens
            ):
                log(
                    f"[slot-cache] skipped slot {slot_id}: tokens={n_prompt_tokens} < "
                    f"min_tokens={min_tokens} (keeping previous cache)"
                )
                return
            if final_path.is_file() and final_path.stat().st_size > 0 and meta_path.is_file():
                try:
                    existing_meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    if (
                        isinstance(existing_meta, dict)
                        and existing_meta.get("run_id") == effective_run_id
                        and existing_meta.get("id_task") == id_task
                        and existing_meta.get("n_prompt_tokens") == n_prompt_tokens
                        and existing_meta.get("n_decoded") == n_decoded
                    ):
                        log(
                            f"[slot-cache] skipped slot {slot_id}: unchanged "
                            f"(task={id_task}, tokens={n_prompt_tokens})"
                        )
                        return
                except (OSError, json.JSONDecodeError):
                    pass

        if save_budget < 1.0:
            log(f"[slot-cache] skipping slot {slot_id}: save timeout budget exhausted")
            return

        save_url = f"http://127.0.0.1:{internal_port}/slots/{slot_id}?action=save"
        t0 = time.monotonic()
        try:
            s_code, s_raw, s_parsed = http_json(
                save_url,
                method="POST",
                payload={"filename": tmp_name},
                timeout=save_budget,
            )
        except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as exc:
            log(f"[slot-cache] warning saving slot {slot_id}: {exc}")
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            return
        finally:
            save_budget = max(0.0, save_budget - (time.monotonic() - t0))

        try:
            if s_code != 200 or not isinstance(s_parsed, dict):
                log(f"[slot-cache] warning saving slot {slot_id}: HTTP {s_code} {s_raw[:200]}")
                tmp_path.unlink(missing_ok=True)
                return

            n_saved = int(s_parsed.get("n_saved", 0))
            n_written = int(s_parsed.get("n_written", 0))
            save_ms = float(s_parsed.get("timings", {}).get("save_ms", 0.0))

            if n_saved < min_tokens:
                tmp_path.unlink(missing_ok=True)
                log(
                    f"[slot-cache] skipped slot {slot_id}: n_saved={n_saved} < "
                    f"min_tokens={min_tokens} (keeping previous cache)"
                )
                return

            if not tmp_path.is_file():
                log(f"[slot-cache] warning: expected {tmp_path} was not written")
                return

            _rotate_slot_cache(cache_dir, slot_id, keep)
            os.replace(tmp_path, final_path)
            meta = {
                "saved_at": datetime.now(timezone.utc).isoformat(),
                "container": container,
                "slot_id": slot_id,
                "n_saved": n_saved,
                "n_written": n_written,
                "save_ms": save_ms,
                "image": image,
                "image_id": image_id,
                "run_id": effective_run_id,
                "id_task": id_task,
                "n_prompt_tokens": n_prompt_tokens,
                "n_decoded": n_decoded,
            }
            tmp_meta = cache_dir / f"slot-{slot_id}.meta.tmp.json"
            tmp_meta.write_text(json.dumps(meta, indent=2), encoding="utf-8")
            os.replace(tmp_meta, meta_path)

            sec = save_ms / 1000.0
            mib_s = (n_written / MIB / sec) if sec > 0 else 0.0
            keep_note = f" (keep={keep})" if keep > 1 else ""
            log(
                f"[slot-cache] saved slot {slot_id} -> {final_name}: "
                f"{n_saved} tokens, {n_written / GIB:.2f} GiB in {sec:.2f}s ({mib_s:.1f} MiB/s){keep_note}"
            )
        except (OSError, ValueError) as exc:
            log(f"[slot-cache] warning saving slot {slot_id}: {exc}")
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

    for slot in slots_data:
        slot_id = int(slot.get("id", 0))
        if not slot.get("is_processing"):
            _save_one_slot(slot)
            done_ids.add(slot_id)

    busy_ids = {
        int(s.get("id", 0))
        for s in slots_data
        if s.get("is_processing") and int(s.get("id", 0)) not in done_ids
    }

    if busy_ids and wait_busy > 0:
        log(f"[slot-cache] waiting up to {wait_busy:.0f}s for busy slot(s): {sorted(busy_ids)}")
        wait_deadline = time.monotonic() + wait_busy
        while busy_ids and time.monotonic() < wait_deadline:
            time.sleep(min(1.0, max(0.0, wait_deadline - time.monotonic())))
            try:
                p_code, _, p_slots = http_json(slots_url, timeout=2.0)
            except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError):
                break
            if p_code != 200 or not isinstance(p_slots, list):
                break
            for s in p_slots:
                sid = int(s.get("id", 0))
                if sid in busy_ids and not s.get("is_processing"):
                    _save_one_slot(s)
                    done_ids.add(sid)
                    busy_ids.discard(sid)

    for slot_id in sorted(busy_ids):
        if wait_busy > 0:
            log(f"[slot-cache] skipping slot {slot_id}: still processing after {wait_busy:.0f}s")
        else:
            log(f"[slot-cache] skipping slot {slot_id}: currently processing")

    return True


def cmd_save(args: argparse.Namespace) -> int:
    """Save slots for an active container without stopping it."""
    ok = save_slots_for_container(
        args.container,
        args.min_tokens,
        args.save_timeout,
        wait_busy=args.wait_busy,
        skip_unchanged=args.skip_unchanged,
        keep_override=args.keep,
    )
    return 0 if ok else 1


def cmd_save_all(args: argparse.Namespace) -> int:
    """Best-effort idle slot save across all live containers."""
    for st_path in sorted(_runtime_dir().glob("llama-swap-cache-*.json")):
        state = _read_state_file(st_path)
        if state is None:
            continue
        pid = state.get("pid")
        if isinstance(pid, int) and pid > 0 and not _pid_is_alive(pid):
            continue
        container = state.get("container")
        if not isinstance(container, str) or not container:
            continue
        save_slots_for_container(
            container,
            min_tokens_override=args.min_tokens,
            save_timeout=args.save_timeout,
            wait_busy=0.0,
            skip_unchanged=args.skip_unchanged,
            quiet_unavailable=True,
            keep_override=args.keep,
        )
    return 0


def cmd_stop(args: argparse.Namespace) -> int:
    """Save slots (best-effort) then always stop the container."""
    st_path = state_file_path(args.container)
    orig_state = _read_state_file(st_path)
    orig_run_id = (orig_state.get("run_id") or None) if orig_state else None
    orig_port = orig_state.get("internal_port") if orig_state else None

    try:
        save_slots_for_container(
            args.container,
            args.min_tokens,
            args.save_timeout,
            wait_busy=args.wait_busy,
            skip_unchanged=args.skip_unchanged,
            keep_override=args.keep,
        )
    except Exception as exc:
        log(f"[slot-cache] warning during save before stop: {exc}")
    finally:
        subprocess.run(
            ["/usr/bin/podman", "stop", "--ignore", "-t", str(args.stop_timeout), args.container],
            check=False,
        )
        if orig_state is not None:
            _unlink_state_if_owned(
                st_path,
                expected_run_id=orig_run_id,
                expected_internal_port=orig_port,
            )
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    """List saved slot-cache binaries and metadata."""
    root = Path(args.cache_root)
    if not root.exists():
        print(f"Cache root does not exist: {root}")
        return 0

    subdirs = sorted(p for p in root.iterdir() if p.is_dir())
    if not subdirs:
        print(f"No cache directories under {root}")
        return 0

    bin_pattern = re.compile(r"^slot-(\d+)(?:\.(\d+))?\.bin$")
    for sub in subdirs:
        matched: list[tuple[tuple[int, int], Path]] = []
        for b in sub.glob("slot-*.bin"):
            m = bin_pattern.match(b.name)
            if m:
                sid = int(m.group(1))
                gen = int(m.group(2)) if m.group(2) is not None else 0
                matched.append(((sid, gen), b))
        matched.sort(key=lambda item: item[0])
        print(f"[{sub.name}] ({sub})")
        if not matched:
            print("  (empty)")
            continue
        for _, b in matched:
            size_gib = b.stat().st_size / GIB
            slot_stem = b.stem
            meta_path = sub / f"{slot_stem}.meta.json"
            if meta_path.is_file():
                try:
                    m = json.loads(meta_path.read_text(encoding="utf-8"))
                    print(
                        f"  {b.name}: {size_gib:.2f} GiB | n_saved={m.get('n_saved', '?')} | "
                        f"save_ms={m.get('save_ms', '?')} | saved_at={m.get('saved_at', '?')}"
                    )
                    continue
                except (OSError, json.JSONDecodeError):
                    pass
            print(f"  {b.name}: {size_gib:.2f} GiB (no metadata)")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Slot-cache lifecycle runner for llama-swap Podman backends.")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_start = sub.add_parser("start", help="Run proxy gate, container, and slot restore")
    p_start.add_argument("--port", type=int, required=True)
    p_start.add_argument("--container", required=True)
    p_start.add_argument("--cache-dir", required=True)
    p_start.add_argument("--slots", type=int, required=True)
    p_start.add_argument("--min-tokens", type=int, default=2048)
    p_start.add_argument("--keep", type=int, default=4, help="Number of slot-cache generations to keep per slot on disk")
    p_start.add_argument("--restore-timeout", type=float, default=180.0)
    p_start.add_argument("--image", default="")
    p_start.add_argument("cmd", nargs=argparse.REMAINDER)

    p_save = sub.add_parser("save", help="Save slots for a running container")
    p_save.add_argument("--container", required=True)
    p_save.add_argument("--min-tokens", type=int, default=None)
    p_save.add_argument("--keep", type=int, default=None)
    p_save.add_argument("--save-timeout", type=float, default=100.0)
    p_save.add_argument("--wait-busy", type=float, default=0.0)
    p_save.add_argument("--skip-unchanged", action="store_true")

    p_save_all = sub.add_parser("save-all", help="Best-effort idle slot save across all live containers")
    p_save_all.add_argument("--min-tokens", type=int, default=None)
    p_save_all.add_argument("--keep", type=int, default=None)
    p_save_all.add_argument("--save-timeout", type=float, default=90.0)
    p_save_all.add_argument("--skip-unchanged", action="store_true")

    p_stop = sub.add_parser("stop", help="Save slots (best-effort) and stop container")
    p_stop.add_argument("--container", required=True)
    p_stop.add_argument("--min-tokens", type=int, default=None)
    p_stop.add_argument("--keep", type=int, default=None)
    p_stop.add_argument("--save-timeout", type=float, default=80.0)
    p_stop.add_argument("--wait-busy", type=float, default=20.0)
    p_stop.add_argument("--stop-timeout", type=int, default=15)
    p_stop.add_argument("--skip-unchanged", action="store_true")

    p_status = sub.add_parser("status", help="Show saved slot-cache files")
    p_status.add_argument("--cache-root", default="/mnt/data/elleander/llama-slot-cache")

    args = parser.parse_args()
    if args.subcommand == "start":
        return cmd_start(args)
    if args.subcommand == "save":
        return cmd_save(args)
    if args.subcommand == "save-all":
        return cmd_save_all(args)
    if args.subcommand == "stop":
        return cmd_stop(args)
    return cmd_status(args)


if __name__ == "__main__":
    sys.exit(main())
