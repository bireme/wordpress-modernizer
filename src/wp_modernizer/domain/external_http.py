"""Value extraction and location data for the external HTTP report."""

from __future__ import annotations

import ipaddress
import re
from bisect import bisect_right
from dataclasses import dataclass
from html import unescape
from typing import Iterator
from urllib.parse import SplitResult, urlsplit

from wp_modernizer.domain.multisite import valid_domain

# Match explicit schemes in text, HTML attributes and stored PHP string payloads.
_URL = re.compile(
    r"""(?<![\w+.-])https?://(?:[\w.!$&'()*+,;=:%~-]+@)?"""
    r"""[^,\s<>"'`\\{}|\x00-\x1f\x7f]+(?:,(?!https?://)[^,\s<>"'`\\{}|\x00-\x1f\x7f]+)*""",
    re.IGNORECASE,
)
_ESCAPE = re.compile(
    r"\\(?:\\|/|u[0-9a-f]{4})|&(?:#[0-9]{1,10}|#[xX][0-9a-f]{1,10}|[A-Za-z][A-Za-z0-9]+);", re.I
)


@dataclass(frozen=True)
class HttpScanRow:
    site_id: int | None
    source: str
    record_id: int
    field: str
    content_type: str
    value: str


@dataclass(frozen=True)
class HttpReportResult:
    installation: str
    status: str
    path: str | None = None
    unique_urls: int | None = None
    occurrences: int | None = None
    reason: str | None = None


def _authority(value: str) -> tuple[SplitResult, str] | None:
    try:
        parts = urlsplit(value)
        if (
            parts.scheme not in {"http", "https"}
            or not parts.hostname
            or parts.netloc.count("@") > 1
        ):
            return None
        host = parts.hostname.removesuffix(".").encode("idna").decode("ascii").lower()
        authority = parts.netloc.rsplit("@", 1)[-1]
        if ":" in host:
            if not re.fullmatch(r"\[[0-9a-f:.]+\](?::[0-9]+)?", authority, re.IGNORECASE):
                return None
            host = ipaddress.IPv6Address(host).compressed
        elif "[" in authority or "]" in authority or not valid_domain(host):
            return None
        if parts.port is None and parts.netloc.endswith(":"):
            return None
    except (ValueError, UnicodeError):
        return None
    return parts, host


def hostname(value: str) -> str | None:
    authority = _authority(value)
    return authority[1] if authority else None


@dataclass(frozen=True)
class HttpMatch:
    original: str
    display: str
    start: int
    end: int


def _normalize(text: str) -> tuple[str, list[int], list[int]]:
    """Decode stored escapes and keep a sparse map back to the original field."""
    pieces: list[str] = []
    boundaries: list[int] = []
    offsets = [0]
    previous = 0
    for match in _ESCAPE.finditer(text):
        encoded = match[0]
        decoded = encoded
        if encoded.startswith("&"):
            decoded = unescape(encoded)
        elif encoded.endswith("/") and len(encoded) == 2:
            decoded = "/"
        elif len(encoded) == 6:
            character = int(encoded[2:], 16)
            if not 0xD800 <= character <= 0xDFFF:
                decoded = chr(character)
        if decoded == encoded:
            continue
        pieces.extend((text[previous : match.start()], decoded))
        offsets.append(offsets[-1] + len(encoded) - len(decoded))
        boundaries.append(match.end() - offsets[-1])
        previous = match.end()
    pieces.append(text[previous:])
    return "".join(pieces), boundaries, offsets


def external_http_urls(text: str, internal_hosts: set[str]) -> Iterator[HttpMatch]:
    normalized, boundaries, offsets = _normalize(text)
    for match in _URL.finditer(normalized):
        candidate = match[0]
        after = normalized[match.end() : match.end() + 1]
        if after == "\\" and normalized[match.end() + 1 : match.end() + 2] not in {"'", '"'}:
            continue
        # Preserve legal path punctuation in delimited attributes and string values.
        if after not in {"'", '"', ">"}:
            candidate = candidate.rstrip(".,;!")
            if "[" not in candidate:
                candidate = candidate.removesuffix("]")
            excess = candidate.count(")") - candidate.count("(")
            trailing = len(candidate) - len(candidate.rstrip(")"))
            if excess > 0 and trailing:
                candidate = candidate[: -min(excess, trailing)]
        authority = _authority(candidate)
        if authority is None:
            continue
        parts, host = authority
        if parts.scheme != "http" or host in internal_hosts:
            continue
        shown_host = f"[{host}]" if ":" in host else host
        port = f":{parts.port}" if parts.port is not None else ""
        start, end = match.start(), match.start() + len(candidate)
        yield HttpMatch(
            candidate,
            f"http://{shown_host}{port}",
            start + offsets[bisect_right(boundaries, start)],
            end + offsets[bisect_right(boundaries, end)],
        )
