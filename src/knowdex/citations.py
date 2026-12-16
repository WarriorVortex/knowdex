from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from knowdex.errors import UsageError

LOCATOR_KINDS = ("page", "slide", "sheet", "heading", "lines")
AUTO_ORDER = ("page", "slide", "sheet", "heading", "lines")


def parse_citation_spec(spec: str) -> tuple[str, ...]:
    raw = spec.strip().lower()
    if not raw or raw == "auto":
        return AUTO_ORDER
    parts: list[str] = []
    for item in raw.split(","):
        token = item.strip().lower()
        if token not in LOCATOR_KINDS:
            raise UsageError(
                f"invalid --cite value: {spec}",
                hint="use auto or a comma-separated list of page,slide,sheet,heading,lines",
            )
        if token not in parts:
            parts.append(token)
    if not parts:
        raise UsageError("--cite must not be empty")
    return tuple(parts)


def _locator_for(kind: str, payload: Mapping[str, Any]) -> dict[str, Any] | None:
    if kind == "page" and payload.get("page") is not None:
        return {"type": "page", "page": payload["page"]}
    if kind == "slide" and payload.get("slide") is not None:
        return {"type": "slide", "slide": payload["slide"]}
    if kind == "sheet" and payload.get("sheet"):
        return {"type": "sheet", "sheet": payload["sheet"]}
    if kind == "heading" and payload.get("heading"):
        return {"type": "heading", "heading": payload["heading"]}
    if kind == "lines" and payload.get("line_start") is not None:
        return {
            "type": "lines",
            "line_start": payload["line_start"],
            "line_end": payload["line_end"],
        }
    return None


def build_citation(payload: Mapping[str, Any], spec: str, source_url: str | None) -> dict[str, Any]:
    order = parse_citation_spec(spec)
    chosen: dict[str, Any] | None = None
    for kind in order:
        chosen = _locator_for(kind, payload)
        if chosen is not None:
            break
    result: dict[str, Any] = {
        "source": payload.get("source"),
        "url": source_url,
        "type": chosen["type"] if chosen is not None else None,
    }
    if chosen is not None:
        for key, value in chosen.items():
            if key != "type":
                result[key] = value
    return result


def source_link(state: str, uri: str | None) -> tuple[str | None, bool]:
    if state != "local" or not uri:
        return None, False
    path = Path(uri)
    try:
        if path.is_file():
            return path.resolve().as_uri(), True
    except OSError:
        return None, False
    return None, False
