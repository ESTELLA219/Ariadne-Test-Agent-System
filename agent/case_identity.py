"""Stable identifiers for Agent execution state.

The Agent no longer owns a durable case/artifact cache.  These helpers remain
because execution state and platform writeback still need deterministic keys;
they deliberately contain no case storage or reuse behaviour.
"""

from __future__ import annotations

import hashlib
import json
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


def normalize_instruction(instruction: str) -> str:
    """Collapse whitespace for stable execution-state identity."""

    return re.sub(r"\s+", " ", (instruction or "").strip())


def normalize_url(url: str | None) -> str:
    """Normalize an URL without retaining fragments used only by the UI."""

    cleaned = (url or "").strip()
    if not cleaned:
        return ""
    parts = urlsplit(cleaned)
    scheme = parts.scheme.lower()
    netloc = parts.netloc.lower()
    path = parts.path.rstrip("/") or "/"
    query_pairs = parse_qsl(parts.query, keep_blank_values=True)
    query = urlencode(sorted(query_pairs), doseq=True)
    return urlunsplit((scheme, netloc, path, query, ""))


def case_key(initial_url: str | None, instruction: str) -> dict[str, str]:
    return {
        "target_url": normalize_url(initial_url),
        "instruction": normalize_instruction(instruction),
    }


def case_id_for(initial_url: str | None, instruction: str) -> str:
    """Return an execution-state key; this is not a persisted case id."""

    digest = hashlib.sha256(
        json.dumps(case_key(initial_url, instruction), ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    return f"case_{digest[:16]}"
