"""Stateless continuation for rendered text. No URL, text or digest leaves in the cursor."""
from __future__ import annotations

import hmac
import json
import re
import secrets
from typing import Any

from .policy import current_policy_context

# Local to this server process; after restart clients must start at page one.
_KEY = secrets.token_bytes(32)
_FORMAT = re.compile(r"read1\.([1-9][0-9]{0,9})\.[0-9a-f]{64}")


def cursor_offset(cursor: Any) -> int | None:
    match = _FORMAT.fullmatch(cursor) if isinstance(cursor, str) else None
    return int(match[1]) if match else None


def make_cursor(browser: str, tab: str | None, frame: str | None, url: Any,
                document: Any, version: Any, action: dict, offset: int) -> str | None:
    if (not tab or not isinstance(url, str) or not url or not isinstance(document, list)
            or len(document) != 2 or not all(isinstance(x, str) for x in document)
            or not document[0] or not isinstance(version, str) or not re.fullmatch(r"[0-9a-f]{64}", version)):
        return None
    owner = current_policy_context()
    # A different chunk size or time budget is OK; neither changes the read semantics.
    ready = {k: v for k, v in (action.get("ready") or {}).items() if k != "timeout_s"}
    scope = ["read1", owner.actor, owner.agent_id, owner.team_id, browser, tab, frame, url,
             document, version, action.get("load_more") is not False,
             action.get("links") is not False, ready, offset]
    message = json.dumps(scope, separators=(",", ":"), sort_keys=True).encode()
    return f"read1.{offset}." + hmac.digest(_KEY, message, "sha256").hex()


def matches(cursor: str, expected: str | None) -> bool:
    return expected is not None and hmac.compare_digest(cursor, expected)


def stale() -> dict:
    return {"ok": False, "type": "read", "error": "stale_read_continuation",
            "reason_code": "stale_read_continuation", "restart_offset": 0,
            "message": "Discard previous chunks and restart without a cursor at offset 0.",
            "complete": False, "automatic_retry": False}
