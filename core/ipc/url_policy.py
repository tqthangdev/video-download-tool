"""Validation and canonicalization for URLs that can perform network requests.

This is the 7.0a input boundary, not a DNS/egress firewall. Hostnames that
resolve to private addresses are intentionally still accepted here; the
controlled egress milestone must validate the resolved address and pin it.
"""

from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlsplit, urlunsplit

import idna

MAX_URL_LENGTH = 4096
_MAX_HOST_LENGTH = 253
_MAX_LABEL_LENGTH = 63
_SPECIAL_IPV6_NETWORKS = (
    ipaddress.ip_network("::/96"),
    ipaddress.ip_network("64:ff9b::/96"),
)


def _has_controls(value: str) -> bool:
    return any(ord(char) < 0x20 or ord(char) == 0x7F for char in value)


def _looks_like_ip_literal(host: str) -> bool:
    if ":" in host:
        return True
    if host.startswith("[") or host.endswith("]"):
        return True
    parts = host.split(".")
    if all(part.isdigit() for part in parts):
        return True
    if all(
        re.fullmatch(r"(?:0[xX][0-9a-fA-F]+|[0-9]+)", part or "")
        for part in parts
    ):
        return True
    return False


def _canonical_hostname(host: str) -> str:
    value = host.strip().lower()
    if value.endswith("."):
        value = value[:-1]
    if not value or len(value) > _MAX_HOST_LENGTH or "%" in value:
        raise ValueError("Invalid URL host")
    try:
        ascii_host = idna.encode(value, uts46=True).decode("ascii").lower()
    except (UnicodeError, idna.IDNAError) as exc:
        raise ValueError("Invalid URL host") from exc
    labels = ascii_host.split(".")
    if any(
        not label
        or len(label) > _MAX_LABEL_LENGTH
        or label.startswith("-")
        or label.endswith("-")
        for label in labels
    ):
        raise ValueError("Invalid URL host")
    if ascii_host == "localhost" or ascii_host.endswith(".localhost"):
        raise ValueError("Local hostnames are not allowed")
    return ascii_host


def _validate_ip_literal(host: str) -> str:
    try:
        address = ipaddress.ip_address(host)
    except ValueError as exc:
        raise ValueError("Invalid IP literal") from exc

    mapped = getattr(address, "ipv4_mapped", None)
    if mapped is not None:
        raise ValueError("IPv4-mapped IPv6 addresses are not allowed")
    if isinstance(address, ipaddress.IPv6Address):
        if address.sixtofour is not None or address.teredo is not None:
            raise ValueError("IPv6 transition addresses are not allowed")
        if any(address in network for network in _SPECIAL_IPV6_NETWORKS):
            raise ValueError("IPv6 translation addresses are not allowed")
    if (
        not address.is_global
        or address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
    ):
        raise ValueError("Non-public IP addresses are not allowed")
    return str(address)


def _canonical_authority(host: str, port: int | None) -> str:
    if _looks_like_ip_literal(host):
        canonical_host = _validate_ip_literal(host)
        authority = f"[{canonical_host}]" if ":" in canonical_host else canonical_host
    else:
        authority = _canonical_hostname(host)
    if port is not None:
        authority = f"{authority}:{port}"
    return authority


def validate_public_url(value: str) -> str:
    """Validate and return a canonical absolute HTTP(S) URL.

    Only the authority is canonicalized (lowercase/IDNA, IP normalization and
    explicit port). Path, query and fragment are preserved byte-for-byte so
    signed media URLs are not broken. Hostname resolution is deliberately not
    performed here; that belongs to the controlled egress layer.
    """
    text = str(value or "").strip()
    if not text or len(text) > MAX_URL_LENGTH:
        raise ValueError("Invalid URL")
    if _has_controls(text) or any(char.isspace() for char in text):
        raise ValueError("Invalid URL")
    if "\\" in text:
        raise ValueError("Invalid URL")
    try:
        parsed = urlsplit(text)
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Invalid URL") from exc

    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or not parsed.netloc
        or "@" in parsed.netloc
        or parsed.netloc.endswith(":")
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValueError("Invalid URL")
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("Invalid URL port")

    authority = _canonical_authority(parsed.hostname, port)
    return urlunsplit(
        (parsed.scheme.lower(), authority, parsed.path, parsed.query, parsed.fragment)
    )
