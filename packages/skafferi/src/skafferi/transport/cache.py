# SPDX-License-Identifier: Apache-2.0

"""Credential-partitioned bounded LRU cache for conditional GET (ETag / Last-Modified)."""

import hashlib
from collections import OrderedDict
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class CachedResponse:
    etag: str | None
    last_modified: str | None
    status_code: int
    headers: tuple[tuple[str, str], ...]
    body: bytes


def hash_credential_key(credential_id: str) -> str:
    """Return a deterministic SHA-256 partition key for credential isolation."""
    return hashlib.sha256(credential_id.encode("utf-8")).hexdigest()


class ConditionalGetCache:
    """Bounded LRU cache keyed by (credential_key_hash, url) to prevent cross-credential leaks."""

    def __init__(self, maxsize: int = 512) -> None:
        if maxsize < 1:
            raise ValueError(f"maxsize must be >= 1, got {maxsize}")
        self._maxsize = maxsize
        self._entries: OrderedDict[tuple[str, str], CachedResponse] = OrderedDict()

    @property
    def maxsize(self) -> int:
        return self._maxsize

    def get(self, credential_key_hash: str, url: str) -> CachedResponse | None:
        key = (credential_key_hash, url)
        entry = self._entries.get(key)
        if entry is None:
            return None
        self._entries.move_to_end(key)
        return entry

    def put(self, credential_key_hash: str, url: str, response: CachedResponse) -> None:
        key = (credential_key_hash, url)
        self._entries[key] = response
        self._entries.move_to_end(key)
        while len(self._entries) > self._maxsize:
            self._entries.popitem(last=False)

    def clear(self) -> None:
        self._entries.clear()

    def __len__(self) -> int:
        return len(self._entries)
