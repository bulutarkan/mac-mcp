from __future__ import annotations

import asyncio
import hmac
import json
import math
import os
import re
import secrets
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from fastapi import HTTPException, status
from starlette.routing import WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from . import paths


@dataclass
class _Pending:
    event: threading.Event
    response: Optional[Dict[str, Any]] = None


def chrome_companion_token_path() -> Path:
    configured = os.getenv("MAC_MCP_CHROME_BRIDGE_TOKEN_FILE", "").strip()
    if configured:
        return Path(configured).expanduser()
    state_dir = paths.state_dir()
    return state_dir / "chrome-companion-token"


def ensure_chrome_companion_token(path: Optional[Path] = None) -> str:
    token_file = (path or chrome_companion_token_path()).expanduser()
    token_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(token_file.parent, 0o700)
    except OSError:
        pass
    if token_file.is_symlink():
        raise RuntimeError("Chrome companion token path must not be a symlink")
    if token_file.exists():
        stat = token_file.stat()
        if hasattr(os, "getuid") and stat.st_uid != os.getuid():
            raise RuntimeError("Chrome companion token file is not owned by the current user")
        token = token_file.read_text(encoding="utf-8").strip()
        if len(token) >= 32:
            os.chmod(token_file, 0o600)
            return token

    token = secrets.token_urlsafe(48)
    fd, tmp_name = tempfile.mkstemp(prefix=".chrome-companion-token-", dir=str(token_file.parent), text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(token + "\n")
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, token_file)
        os.chmod(token_file, 0o600)
    finally:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
    return token


def _existing_chrome_companion_port(config_path: Optional[Path]) -> Optional[int]:
    if config_path is None or not config_path.is_file() or config_path.is_symlink():
        return None
    try:
        text = config_path.read_text(encoding="utf-8")
    except OSError:
        return None
    match = re.search(r'"port"\s*:\s*(\d+)', text)
    if not match:
        return None
    try:
        port = int(match.group(1))
    except ValueError:
        return None
    return port if 1 <= port <= 65535 else None


def _resolve_chrome_companion_port(existing_config: Optional[Path] = None) -> int:
    configured = str(os.getenv("MAC_MCP_PORT", "") or "").strip()
    if configured:
        try:
            port = int(configured)
            if 1 <= port <= 65535:
                return port
        except ValueError:
            pass

    args = list(sys.argv[1:])
    for index, arg in enumerate(args):
        value = ""
        if arg == "--port" and index + 1 < len(args):
            value = args[index + 1]
        elif arg.startswith("--port="):
            value = arg.split("=", 1)[1]
        if value:
            try:
                port = int(value)
                if 1 <= port <= 65535:
                    return port
            except ValueError:
                pass

    existing_port = _existing_chrome_companion_port(existing_config)
    if existing_port is not None:
        return existing_port
    return 8000


def ensure_chrome_companion_config(runtime_root: Optional[Path] = None) -> Optional[Path]:
    runtime = (runtime_root or Path(__file__).resolve().parent.parent).resolve()
    extension_dir = runtime / "menu_app" / "ChromeVisualCompanion"
    if not extension_dir.is_dir():
        return None
    path = extension_dir / "bridge_config.js"
    token = str(os.getenv("MAC_MCP_CHROME_BRIDGE_TOKEN", "") or "").strip() or ensure_chrome_companion_token()
    port = _resolve_chrome_companion_port(path)
    payload = (
        "globalThis.MAC_MCP_CHROME_BRIDGE = "
        + json.dumps({"port": port, "token": token, "reconnect_ms": 1000}, separators=(",", ":"))
        + ";\n"
    )
    fd, tmp_name = tempfile.mkstemp(prefix=".bridge-config-", dir=str(extension_dir), text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
        os.chmod(path, 0o600)
    finally:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
    return path


# What the companion in this source reports in its hello (background.js FEATURES). A loaded
# companion missing any of them predates this server and needs one reload, even when its
# version number matches (same-version checkpoints add features too).
EXPECTED_COMPANION_FEATURES = frozenset({
    "dialogs", "gestures", "alarm_reconnect", "tab_queue", "dialog_memory", "dialog_session_hold", "keys", "frames",
    "open_window", "open_tab_window", "print_pdf",
})


_WAKE_RETRY_S = 60.0


class ChromeBackgroundBridge:
    """Thread-safe RPC broker for Chrome-only, non-focus-stealing tab creation."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._websocket: Optional[WebSocket] = None
        self._connection_id: Optional[str] = None
        self._pending: Dict[str, _Pending] = {}
        self._features: frozenset = frozenset()
        self._version: Optional[str] = None
        self._connected_at: Optional[float] = None
        self._last_seen_at: Optional[float] = None
        # Asks an open Chrome tab to wake the companion's worker (set by tools_browser; AppleScript).
        self._waker: Optional[Callable[[], bool]] = None
        self._wake_failed_at = 0.0

    def configured_token(self) -> str:
        configured = str(os.getenv("MAC_MCP_CHROME_BRIDGE_TOKEN", "") or "").strip()
        return configured or ensure_chrome_companion_token()

    def is_connected(self) -> bool:
        with self._lock:
            return self._loop is not None and self._websocket is not None

    def set_waker(self, waker: Optional[Callable[[], bool]]) -> None:
        self._waker = waker

    def wake(self, timeout_s: float = 4.0) -> bool:
        """Chrome stops an idle companion worker and its alarm does not always bring it back: ask an
        open tab to wake it, then wait briefly for it to connect. True when it is connected."""
        if self.is_connected():
            return True
        waker = self._waker
        # A companion that is not installed never answers: try again only after a quiet minute.
        if waker is None or time.monotonic() - self._wake_failed_at < _WAKE_RETRY_S:
            return False
        try:
            asked = bool(waker())
        except Exception:
            asked = False
        deadline = time.monotonic() + (max(0.0, float(timeout_s)) if asked else 0.0)
        while time.monotonic() < deadline:
            if self.is_connected():
                return True
            time.sleep(0.1)
        if self.is_connected():
            return True
        self._wake_failed_at = time.monotonic()
        return False

    def _attach(self, websocket: WebSocket, loop: asyncio.AbstractEventLoop, features: Any = None,
                version: Any = None) -> str:
        connection_id = uuid.uuid4().hex
        names = features if isinstance(features, list) else []
        now = time.time()
        with self._lock:
            self._loop = loop
            self._websocket = websocket
            self._connection_id = connection_id
            self._features = frozenset(str(name)[:40] for name in names[:20])
            # The extension's own manifest version; shown to the owner, so plain and short.
            self._version = re.sub(r"[^0-9A-Za-z.\-]", "", version)[:20] or None if isinstance(version, str) else None
            self._connected_at = now
            self._last_seen_at = now
        return connection_id

    def touch(self, connection_id: str) -> None:
        with self._lock:
            if self._connection_id == connection_id:
                self._last_seen_at = time.time()

    def status(self) -> Dict[str, Any]:
        """What the Settings checklist shows: connected, which companion, and whether it needs a reload."""
        with self._lock:
            connected = self._loop is not None and self._websocket is not None
            missing = sorted(EXPECTED_COMPANION_FEATURES - self._features) if connected else []
            return {
                "connected": connected,
                "version": self._version if connected else None,
                "connected_at": self._connected_at if connected else None,
                "last_seen_at": self._last_seen_at if connected else None,
                "missing_features": missing,
                "needs_reload": bool(missing),
            }

    def supports(self, feature: str) -> bool:
        with self._lock:
            return feature in self._features

    def require(self, feature: str) -> None:
        """Refuse before sending when the loaded companion predates a capability."""
        if self.is_connected() and not self.supports(feature):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "ok": False, "error": "chrome_companion_update_required", "retryable": False,
                    "feature": feature,
                    "message": "The loaded Mac MCP Chrome Companion is older than this server. Reload it once at "
                               "chrome://extensions (Mac MCP Chrome Companion -> reload) and retry.",
                },
            )

    def _detach(self, connection_id: str) -> None:
        with self._lock:
            if self._connection_id != connection_id:
                return
            self._loop = None
            self._websocket = None
            self._connection_id = None
            pending = list(self._pending.values())
            self._pending.clear()
        for item in pending:
            item.response = {"ok": False, "error": "chrome_background_transport_disconnected"}
            item.event.set()

    async def _send(self, websocket: WebSocket, payload: Dict[str, Any]) -> None:
        await websocket.send_json(payload)

    def _request(self, message_type: str, payload: Dict[str, Any], *, timeout_s: float) -> Dict[str, Any]:
        # Validate before registering a pending request, so invalid deadlines cannot orphan entries.
        try:
            timeout_value = float(timeout_s)
            if not math.isfinite(timeout_value):
                raise ValueError("nonfinite timeout")
            wait_timeout = max(1.0, timeout_value)
            if wait_timeout > threading.TIMEOUT_MAX:
                raise ValueError("timeout exceeds platform wait limit")
            deadline_unix_ms = None
            if message_type in {"execute_js", "dispatch_mouse", "set_file_input", "handle_dialog", "gesture", "print_pdf"} and "chrome_tab_id" in payload:
                deadline_unix_ms = int((time.time() + wait_timeout) * 1000) - 250
        except (TypeError, ValueError, OverflowError):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"ok": False, "error": "invalid_chrome_rpc_timeout", "retryable": False,
                        "message": "Chrome request timeout must be finite and within the platform wait limit."},
            ) from None
        request_id = uuid.uuid4().hex
        pending = _Pending(event=threading.Event())
        if not self.is_connected():
            self.wake()
        with self._lock:
            loop = self._loop
            websocket = self._websocket
            if loop is None or websocket is None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "ok": False,
                        "error": "chrome_background_transport_unavailable",
                        "retryable": True,
                        "message": "Chrome Background Companion is not connected. Load or reload it in Chrome and retry.",
                    },
                )
            self._pending[request_id] = pending

        try:
            message = {"type": message_type, "request_id": request_id, **payload}
            if deadline_unix_ms is not None:
                message["deadline_unix_ms"] = deadline_unix_ms
            future = asyncio.run_coroutine_threadsafe(self._send(websocket, message), loop)
            future.result(timeout=min(wait_timeout, 3.0))
            if not pending.event.wait(timeout=wait_timeout):
                raise HTTPException(
                    status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                    detail={
                        "ok": False,
                        "error": "chrome_background_transport_timeout",
                        "retryable": True,
                        "message": "Chrome did not acknowledge the background browser request in time.",
                    },
                )
            response = dict(pending.response or {})
            if not response.get("ok"):
                error = str(response.get("error") or "chrome_background_transport_failed")
                detail = {
                    "ok": False,
                    "error": error,
                    "retryable": error not in {"browser_dialog_open", "chrome_tab_queue_deadline_expired", "chrome_execute_js_deadline_before_dispatch", "chrome_tab_queue_stale_connection"},
                    "message": str(response.get("message") or "Chrome background browser request failed."),
                }
                if error in {"chrome_tab_queue_deadline_expired", "chrome_execute_js_deadline_before_dispatch", "chrome_tab_queue_stale_connection"}:
                    detail["outcome_unknown"] = False
                for key in ("dialog", "steps_done", "frames"):
                    if key in response:
                        detail[key] = response[key]
                if error == "browser_dialog_open":
                    detail["required_action"] = "browser_act with {type: 'dialog', decision: 'accept' or 'dismiss'}"
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT if error == "browser_dialog_open" else status.HTTP_502_BAD_GATEWAY,
                    detail=detail,
                )
            return response
        finally:
            with self._lock:
                self._pending.pop(request_id, None)

    def request_open_tab(
        self, url: str, *, window_id: Optional[int] = None, timeout_s: float = 6.0,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"url": str(url)}
        if window_id is not None:
            payload["window_id"] = int(window_id)
        return self._request("open_tab", payload, timeout_s=timeout_s)

    def request_open_window(self, url: Optional[str] = None, *, timeout_s: float = 6.0) -> Dict[str, Any]:
        """A new Chrome window that does not take focus (a new tab page when url is empty)."""
        self.require("open_window")
        return self._request("open_window", {"url": str(url or "")}, timeout_s=timeout_s)

    def request_execute_js(
        self, chrome_tab_id: str | int, js: str, *, timeout_s: float = 20.0, frame: Optional[str] = None,
    ) -> str:
        payload: Dict[str, Any] = {"chrome_tab_id": int(chrome_tab_id), "js": str(js)}
        if frame:
            self.require("frames")
            payload["frame"] = str(frame)[:300]
        response = self._request("execute_js", payload, timeout_s=timeout_s)
        return str(response.get("result") or "")

    def request_dispatch_mouse(
        self,
        chrome_tab_id: str | int,
        x: float,
        y: float,
        *,
        click_count: int = 1,
        timeout_s: float = 8.0,
    ) -> Dict[str, Any]:
        return self._request(
            "dispatch_mouse",
            {
                "chrome_tab_id": int(chrome_tab_id),
                "x": float(x),
                "y": float(y),
                "click_count": 2 if int(click_count) == 2 else 1,
            },
            timeout_s=timeout_s,
        )

    def request_handle_dialog(
        self, chrome_tab_id: str | int, accept: bool, prompt_text: Optional[str] = None, *, timeout_s: float = 8.0,
    ) -> Dict[str, Any]:
        self.require("dialogs")
        payload: Dict[str, Any] = {"chrome_tab_id": int(chrome_tab_id), "accept": bool(accept)}
        if prompt_text is not None:
            payload["prompt_text"] = str(prompt_text)[:2000]
        return self._request("handle_dialog", payload, timeout_s=timeout_s)

    def request_gesture(
        self, chrome_tab_id: str | int, steps: list, *, timeout_s: float = 15.0, feature: str = "gestures",
    ) -> Dict[str, Any]:
        self.require(feature)
        return self._request("gesture", {"chrome_tab_id": int(chrome_tab_id), "steps": list(steps)}, timeout_s=timeout_s)

    def request_set_file_input(
        self, chrome_tab_id: str | int, css_selector: str, file_path: str, *, timeout_s: float = 20.0,
    ) -> Dict[str, Any]:
        return self._request(
            "set_file_input",
            {
                "chrome_tab_id": int(chrome_tab_id),
                "css_selector": str(css_selector),
                "file_path": str(file_path),
            },
            timeout_s=timeout_s,
        )

    def request_print_pdf(self, chrome_tab_id: str | int, *, timeout_s: float = 60.0) -> Dict[str, Any]:
        """The tab as Chrome prints it (Page.printToPDF), base64 in data; the tab is never activated."""
        self.require("print_pdf")
        return self._request("print_pdf", {"chrome_tab_id": int(chrome_tab_id)}, timeout_s=timeout_s)

    def handle_message(self, message: Dict[str, Any]) -> None:
        message_type = str(message.get("type") or "")
        if message_type == "pong":
            return
        if message_type != "result":
            return
        request_id = str(message.get("request_id") or "")
        if not request_id:
            return
        with self._lock:
            pending = self._pending.get(request_id)
        if pending is None:
            return
        pending.response = dict(message)
        pending.event.set()


chrome_background_bridge = ChromeBackgroundBridge()


def _diag_line(diag: Any) -> str:
    """The companion's recent lifecycle notes as one short log line: when it woke, what it skipped, close codes."""
    parts = []
    for entry in (diag if isinstance(diag, list) else [])[-16:]:
        if not isinstance(entry, dict):
            continue
        stamp = time.strftime("%H:%M:%S", time.localtime(float(entry.get("t") or 0) / 1000.0))
        detail = ",".join(f"{key}={str(value)[:16]}" for key, value in entry.items()
                          if key in {"why", "r", "code", "clean", "accepted", "state"})
        parts.append(f"{stamp} {str(entry.get('e') or '?')[:16]}" + (f"({detail})" if detail else ""))
    return " | ".join(parts)


def _loopback_client(websocket: WebSocket) -> bool:
    host = str(getattr(websocket.client, "host", "") or "")
    return host in {"127.0.0.1", "::1"}


async def chrome_background_bridge_websocket(websocket: WebSocket) -> None:
    origin = str(websocket.headers.get("origin") or "")
    if not _loopback_client(websocket) or not origin.startswith("chrome-extension://"):
        await websocket.close(code=4403)
        return

    await websocket.accept()
    try:
        hello = await asyncio.wait_for(websocket.receive_json(), timeout=3.0)
    except (asyncio.TimeoutError, WebSocketDisconnect):
        await websocket.close(code=4401)
        return
    expected = chrome_background_bridge.configured_token()
    supplied = str(hello.get("token") or "") if isinstance(hello, dict) and hello.get("type") == "hello" else ""
    if not expected or not supplied or not hmac.compare_digest(expected, supplied):
        await websocket.close(code=4401)
        return

    loop = asyncio.get_running_loop()
    connection_id = chrome_background_bridge._attach(websocket, loop, hello.get("features"), hello.get("version"))
    await websocket.send_json({"type": "hello_ack"})
    try:
        while True:
            message = await websocket.receive_json()
            if isinstance(message, dict):
                chrome_background_bridge.touch(connection_id)
                if message.get("type") == "ping":
                    await websocket.send_json({"type": "pong"})
                elif message.get("type") == "diag":
                    line = _diag_line(message.get("notes"))
                    if line:
                        print(f"[chrome companion] connected; recent: {line}", file=sys.stderr, flush=True)
                else:
                    chrome_background_bridge.handle_message(message)
    except WebSocketDisconnect:
        pass
    finally:
        chrome_background_bridge._detach(connection_id)


def create_chrome_background_bridge_routes() -> list[WebSocketRoute]:
    try:
        ensure_chrome_companion_config()
    except (OSError, RuntimeError):
        # The server and Safari path must remain usable even if this optional
        # Chrome companion cannot prepare its local config file.
        pass
    return [WebSocketRoute("/chrome-background-bridge", chrome_background_bridge_websocket)]
