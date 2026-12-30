"""Only exact freshly captured JPEG duplicates may reuse a prior visual.
No screenshots or readable page content are cached.
"""
from __future__ import annotations

import hashlib
import os
import threading
import time
from collections import OrderedDict
from . import privacy_policy

_LOCK = threading.Lock()
_CACHE: OrderedDict = OrderedDict()
_TTL = 30.0


def enabled() -> bool:
    if os.environ.get("MAC_MCP_VISUAL_FRAME_GATE", "").strip().lower() not in {"1","true","yes"}:
        return False
    if privacy_policy.policy().get("private_mode"):
        with _LOCK:
            _CACHE.clear()
        return False
    return True


def previous(key: tuple, obs: str):
    with _LOCK:
        row = _CACHE.get((*key, obs))
        return row[1:] if row and time.monotonic()-row[0] <= _TTL else None


def remember(key: tuple, obs: str, digest: str, image_obs: str):
    if not obs or not digest or not image_obs:
        return
    now = time.monotonic()
    with _LOCK:
        _CACHE[(*key, obs)] = (now, digest, image_obs)
        for cache_key in list(_CACHE):
            if now-_CACHE[cache_key][0]>_TTL:
                del _CACHE[cache_key]
        while len(_CACHE)>64:
            _CACHE.popitem(last=False)


def key_for(owner: str, browser: str, tab: str, frame: str, mode: str, element_id: str, context: str) -> tuple:
    return (owner,browser,tab,frame,mode,element_id,hashlib.sha256(context.encode()).digest())
