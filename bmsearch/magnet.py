"""Magnet link assembly (bmsearch-design.md §5.4).

Rules that matter (all verified against the design doc):

* ``btih`` is the lower-case 40 char hex form -- never Base32.
* ``dn`` percent-encodes with RFC 3986 *unreserved* only; spaces become ``%20``
  (``urllib.parse.quote_plus`` is deliberately not used: it emits ``+``).
* parameter order is fixed: ``xt -> dn -> xl -> tr...`` so output is diffable.
* ``xl`` is omitted when size is 0/unknown; ``dn`` is omitted when name is empty.
"""

from __future__ import annotations

_UNRESERVED = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"
)


def rfc3986_quote(s: str) -> str:
    out: list[str] = []
    for byte in s.encode("utf-8"):
        ch = chr(byte)
        if ch in _UNRESERVED:
            out.append(ch)
        else:
            out.append(f"%{byte:02X}")
    return "".join(out)


def hash_hex(info_hash: bytes | str) -> str:
    if isinstance(info_hash, (bytes, bytearray, memoryview)):
        return bytes(info_hash).hex()
    return info_hash.strip().lower()


def build_magnet(
    info_hash: bytes | str,
    name: str,
    size: int | None,
    trackers: list[str] | None = None,
) -> str:
    parts = [f"xt=urn:btih:{hash_hex(info_hash)}"]
    if name:
        parts.append(f"dn={rfc3986_quote(name)}")
    if size:
        parts.append(f"xl={int(size)}")
    for tr in trackers or []:
        if tr:
            parts.append(f"tr={rfc3986_quote(tr)}")
    return "magnet:?" + "&".join(parts)
