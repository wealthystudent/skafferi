# SPDX-License-Identifier: Apache-2.0

"""Recursive PII and secret scrubbing for MCP outputs and errors (Spec 04 §5.4)."""

import functools
import html
import re
from collections.abc import Mapping, Sequence

SENSITIVE_KEYS: frozenset[str] = frozenset(
    {
        "address",
        "api_key",
        "authorization",
        "cookie",
        "delivery_address",
        "delivery_address_ref",
        "email",
        "oda_email",
        "oda_password",
        "password",
        "secret",
        "set-cookie",
        "token",
        "token_hash",
        "x-csrftoken",
    }
)

_TOKEN_PREFIX = "skafferi_" + "mcp_"
_BEARER_RE = re.compile(r"(?:skafferi|oida)_mcp_[A-Za-z0-9_-]{8,}")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")


@functools.lru_cache(maxsize=64)
def _compiled_label_re(labels: tuple[str, ...]) -> re.Pattern[str] | None:
    variants: list[str] = []
    seen: set[str] = set()
    for label in labels:
        stripped = label.strip()
        if len(stripped) < 3:
            continue
        for variant in (stripped, html.escape(stripped, quote=True)):
            if variant not in seen:
                seen.add(variant)
                variants.append(variant)
    if not variants:
        return None
    # Match longest variants first so full names redact cleanly before shorter prefixes.
    variants.sort(key=len, reverse=True)
    return re.compile("|".join(re.escape(v) for v in variants), flags=re.IGNORECASE)


def _scrub_str_compiled(text: str, label_re: re.Pattern[str] | None) -> str:
    if len(text) < 3:
        return text
    cleaned = text
    if "_mcp_" in cleaned:
        cleaned = _BEARER_RE.sub("[redacted]", cleaned)
    if "@" in cleaned:
        cleaned = _EMAIL_RE.sub("[redacted]", cleaned)
    if label_re is not None:
        cleaned = label_re.sub("[redacted]", cleaned)
    return cleaned


def scrub_text(text: str, *, member_labels: Sequence[str] = ()) -> str:
    """Redact credentials, emails, and household member labels (raw & HTML-escaped, len >= 3)."""
    label_re = _compiled_label_re(tuple(member_labels)) if member_labels else None
    return _scrub_str_compiled(text, label_re)


def _scrub_value(value: object, label_re: re.Pattern[str] | None) -> object:
    if isinstance(value, str):
        return _scrub_str_compiled(value, label_re)
    if isinstance(value, Mapping):
        out: dict[str, object] = {}
        for k, v in value.items():
            key_str = str(k)
            if key_str.casefold() in SENSITIVE_KEYS:
                continue
            out[key_str] = _scrub_value(v, label_re)
        return out
    if isinstance(value, list):
        return [_scrub_value(item, label_re) for item in value]
    if isinstance(value, tuple):
        return [_scrub_value(item, label_re) for item in value]
    return value


def scrub_pii(value: object, *, member_labels: Sequence[str] = ()) -> object:
    """Recursively strip sensitive keys and redact PII from arbitrary JSON-like values."""
    label_re = _compiled_label_re(tuple(member_labels)) if member_labels else None
    return _scrub_value(value, label_re)
