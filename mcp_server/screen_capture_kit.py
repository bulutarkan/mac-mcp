"""Experimental in-memory window-scoped ScreenCaptureKit capture (macOS 14+)."""
from __future__ import annotations

import json
import os
import subprocess
import select
import time
import sys
import threading
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from . import swift_build
from .process_supervision import terminate_process_group
from .tool_cancellation import cancellation_checkpoint, register_cancellation_cleanup, unregister_cancellation_cleanup, ToolCancelledError

_SOURCE = Path(__file__).with_name("window_capture.swift")
_lock = threading.Lock()
_ready = threading.Event()
_building = False
_path: Optional[Path] = None


def enabled() -> bool:
    return sys.platform == "darwin" and os.environ.get("MAC_MCP_SCREEN_CAPTURE_KIT", "").lower() in {"1", "true", "yes"}


def _build() -> None:
    global _path, _building
    try:
        directory = swift_build.cache_dir("MAC_MCP_SCK_CACHE_DIR", "~/.mac-mcp/cache/sck")
        _path = swift_build.compile_cached(_SOURCE, directory, "capture-window", timeout_s=60)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        _path = None
    finally:
        with _lock:
            _building = False
            _ready.set()


def _helper(timeout_s: float) -> Optional[Path]:
    global _building
    with _lock:
        if _path is not None and _path.is_file():
            return _path
        if not _building:
            _ready.clear()
            _building = True
            threading.Thread(target=_build, daemon=True, name="sck-build").start()
    # A cold build must never delay the legacy path beyond a small budget.
    _ready.wait(min(0.1, max(0, timeout_s)))
    return _path


# Serialize request/response pairs; a busy worker falls back rather than blocking
# other background agents. No images are cached or retained beyond a single read.
_worker_lock = threading.Lock()
_worker: Optional[subprocess.Popen] = None
_worker_path: Optional[Path] = None
_idle: Optional[threading.Timer] = None


def _close_worker() -> None:
    global _worker, _worker_path
    proc, _worker, _worker_path = _worker, None, None
    if proc is None:
        return
    try:
        terminate_process_group(proc)
        proc.wait(timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        pass
    for pipe in (proc.stdin, proc.stdout):
        if pipe:
            pipe.close()


def _idle_close() -> None:
    if _worker_lock.acquire(blocking=False):
        try:
            _close_worker()
        finally:
            _worker_lock.release()


def _read(fd: int, deadline: float, length: int, *, newline: bool = False) -> bytes:
    out = bytearray()
    while len(out) < length:
        cancellation_checkpoint()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError()
        if not select.select([fd], [], [], min(remaining, 0.1))[0]:
            continue
        chunk = os.read(fd, 1 if newline else length - len(out))
        if not chunk:
            raise EOFError()
        if newline and chunk == b"\n":
            return bytes(out)
        out.extend(chunk)
    if newline:
        raise ValueError("oversized header")
    return bytes(out)


def capture(pid: int, window_id: int, frame: Dict[str, Any], edge: int, max_bytes: int,
            timeout_s: float) -> Tuple[Optional[bytes], str, Dict[str, Any]]:
    global _worker, _worker_path, _idle
    helper = _helper(timeout_s)
    if not helper:
        return None, "SCK_HELPER_WARMING", {}
    try:
        args = [str(pid), str(window_id), *(str(float(frame[k])) for k in ("x", "y", "width", "height")), str(edge), str(max_bytes)]
    except (KeyError, TypeError, ValueError):
        return None, "SCK_INVALID_TARGET", {}
    cancellation_checkpoint()
    if not _worker_lock.acquire(blocking=False):
        return None, "SCK_WORKER_BUSY", {}
    cleanup = None
    try:
        if _idle is not None:
            _idle.cancel()
        if _worker is None or _worker.poll() is not None or _worker_path != helper:
            _close_worker()
            _worker = subprocess.Popen([str(helper), "--serve"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.DEVNULL, start_new_session=True, bufsize=0)
            _worker_path = helper
        proc = _worker
        cleanup = register_cancellation_cleanup(lambda: terminate_process_group(proc))
        deadline = time.monotonic() + max(0.1, min(10.0, timeout_s))
        proc.stdin.write(json.dumps(args).encode() + b"\n")
        header = json.loads(_read(proc.stdout.fileno(), deadline, 512, newline=True))
        size = int(header["bytes"])
        if header.get("error"):
            if size != 0:
                raise ValueError("invalid error frame")
            code = str(header["error"])
            return None, code if code.startswith("SCK_") and code.isupper() and len(code) < 64 else "SCK_CAPTURE_FAILED", {}
        w, h = int(header["width"]), int(header["height"])
        if not 0 < size <= max_bytes or not 0 < w <= edge or not 0 < h <= edge:
            raise ValueError("invalid image")
        data = _read(proc.stdout.fileno(), deadline, size)
        if not data.startswith(b"\xff\xd8") or not data.endswith(b"\xff\xd9"):
            raise ValueError("invalid image")
        return data, "", {"output_width": w, "output_height": h, "encoded_bytes": len(data)}
    except ToolCancelledError:
        _close_worker()
        raise
    except TimeoutError:
        _close_worker()
        return None, "SCK_CAPTURE_TIMEOUT", {}
    except (ValueError, TypeError, KeyError, EOFError, OSError):
        _close_worker()
        return None, "SCK_INVALID_IMAGE", {}
    finally:
        unregister_cancellation_cleanup(cleanup)
        if _worker is not None:
            _idle = threading.Timer(15, _idle_close)
            _idle.daemon = True
            _idle.start()
        _worker_lock.release()
