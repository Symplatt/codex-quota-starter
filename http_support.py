"""Shared HTTP input and asset handling for the loopback dashboard."""

import json
from pathlib import Path
from typing import Any, BinaryIO

STATIC_ASSETS = {
    "/favicon.svg": ("favicon.svg", "image/svg+xml"),
    "/ui.css": ("ui.css", "text/css; charset=utf-8"),
    "/ui.js": ("ui.js", "text/javascript; charset=utf-8"),
    "/chart-data.js": ("chart-data.js", "text/javascript; charset=utf-8"),
    "/navigation.js": ("navigation.js", "text/javascript; charset=utf-8"),
    "/tasks.js": ("tasks.js", "text/javascript; charset=utf-8"),
}


def load_assets(root: Path) -> dict[str, tuple[bytes, str]]:
    """Load only named assets at startup; never resolve a URL as a local path."""
    return {
        route: ((root / filename).read_bytes(), content_type)
        for route, (filename, content_type) in STATIC_ASSETS.items()
    }


def read_json_object(
    stream: BinaryIO, length_header: str | None, limit: int, error: str
) -> dict[str, Any]:
    """Bound allocation before reading and reject truncated or non-object input."""
    try:
        length = int(length_header or "0")
    except ValueError as exc:
        raise ValueError(error) from exc
    if not 0 < length <= limit:
        raise ValueError(error)
    raw = stream.read(length)
    if len(raw) != length:
        raise ValueError(error)
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeError) as exc:
        raise ValueError(error) from exc
    if not isinstance(body, dict):
        raise ValueError(error)
    return body
