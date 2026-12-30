"""Opt-in response deltas: only hashes/opaque IDs retained, never element values."""
from __future__ import annotations
import hashlib
import json
import os
import threading
import time
from collections import OrderedDict
from typing import Any

from . import privacy_policy

_LOCK = threading.Lock()
_CACHE: OrderedDict[tuple, tuple] = OrderedDict()
_MAX = 64
_TTL = 30.0


def enabled() -> bool:
    if os.environ.get("MAC_MCP_BROWSER_DOM_DELTA", "").strip().lower() not in {"1", "true", "yes"}:
        return False
    if privacy_policy.policy().get("private_mode"):
        with _LOCK:
            _CACHE.clear()
        return False
    return True


def _json(row: Any) -> bytes:
    return json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def diff_payload(payload: dict, key: tuple, previous: str = "") -> dict:
    """Compare two complete, same-scope observations. A delta never hides changed
    readiness, focus, text, values, geometry, ordering or modal state."""
    obs = str(payload.get("observation_id") or "")
    raw = payload.get("elements")
    if not obs or not key or not isinstance(raw, list) or payload.get("payload_limited"):
        return payload
    if payload.get("scan_complete") is False:
        return payload
    rows = [row for row in raw if isinstance(row, dict) and row.get("element_id")]
    order = [str(row["element_id"]) for row in rows]
    if len(order) != len(raw) or len(set(order)) != len(order):
        return payload
    current = {str(row["element_id"]): hashlib.sha256(_json(row)).digest() for row in rows}
    # These fields identify observation semantics. For any change use a full page.
    context = _json({k: payload.get(k) for k in ("url", "scope", "viewport", "scroll", "modal_scope", "ordering", "requested_max_elements")})
    # Store only the digest of context: no URL, modal text or input values.
    signature = hashlib.sha256(context).digest()
    now = time.monotonic()
    with _LOCK:
        old = _CACHE.get((*key, previous)) if previous else None
        _CACHE[(*key, obs)] = (now, signature, current)
        _CACHE.move_to_end((*key, obs))
        for cache_key in list(_CACHE):
            if now - _CACHE[cache_key][0] > _TTL:
                del _CACHE[cache_key]
        while len(_CACHE) > _MAX:
            _CACHE.popitem(last=False)
    if old is None or now-old[0]>_TTL or old[1]!=signature:
        return payload
    before = old[2]
    changes = [row for row in rows if current[str(row["element_id"])] != before.get(str(row["element_id"]))]
    removed = [element_id for element_id in before if element_id not in current]
    added = [element_id for element_id in order if element_id not in before]
    result = {**payload, "state_mode":"delta", "elements": changes, "element_order":order,
              "delta":{"removed_element_ids":removed,"added_element_ids":added,
                       "changed_count":len(changes)-len(added),"unchanged_count":len(order)-len(changes)},
              "delta_hint":"Apply changed/added elements, remove removed IDs, keep unchanged elements from previous observation; order is the current element_order. Omit previous_observation_id for a full refresh."}
    if len(_json(result)) >= len(_json(payload)) * 0.8:
        return payload
    return result
