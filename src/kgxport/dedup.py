"""Memory-compact "seen" sets for streaming de-duplication.

Large KGX graphs (hundreds of millions of edges) cannot afford a Python ``set`` of the raw
identifiers. :class:`DigestSet` stores a fixed 16-byte BLAKE2b digest per key instead, which
is smaller than typical CURIE/edge-id strings and has predictable size; the 128-bit width makes
accidental collisions negligible (~1e-20 at 1e9 keys).
"""

from __future__ import annotations

import hashlib
from typing import Hashable


def _canonical_bytes(key: object) -> bytes:
    """Encode a key (string, or tuple of scalars) to canonical bytes.

    Tuples are joined with the ASCII unit separator so ``("a", "b")`` and ``("ab",)`` differ;
    ``None`` members encode as the empty string.

    Args:
        key: The key to encode.

    Returns:
        The UTF-8 byte encoding.
    """
    if isinstance(key, tuple):
        raw = "\x1f".join("" if p is None else str(p) for p in key)
    else:
        raw = str(key)
    return raw.encode("utf-8")


def digest(key: object, size: int = 16) -> bytes:
    """Return the BLAKE2b digest of a key.

    Args:
        key: A string or tuple key.
        size: Digest size in bytes.

    Returns:
        The digest bytes.
    """
    return hashlib.blake2b(_canonical_bytes(key), digest_size=size).digest()


class DigestSet:
    """A set of keys stored as 128-bit digests.

    Example:
        >>> seen = DigestSet()
        >>> seen.add_if_new("MONDO:0005148")
        True
        >>> seen.add_if_new("MONDO:0005148")
        False
    """

    __slots__ = ("_seen",)

    def __init__(self) -> None:
        """Create an empty set."""
        self._seen: set[bytes] = set()

    def add_if_new(self, key: Hashable) -> bool:
        """Record ``key`` and report whether it had not been seen before.

        Args:
            key: The key to test and record (string or tuple).

        Returns:
            True if the key was new (and is now recorded), else False.
        """
        d = digest(key)
        if d in self._seen:
            return False
        self._seen.add(d)
        return True

    def __contains__(self, key: object) -> bool:
        """Membership test without recording.

        Args:
            key: The key to test.

        Returns:
            True if the key was recorded before.
        """
        return digest(key) in self._seen

    def __len__(self) -> int:
        """Number of distinct keys recorded."""
        return len(self._seen)
