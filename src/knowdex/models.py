from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class Locator:
    kind: str
    index: int
    line_start: int
    line_end: int
    name: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "kind": self.kind,
            "index": self.index,
            "line_start": self.line_start,
            "line_end": self.line_end,
        }
        if self.name is not None:
            data["name"] = self.name
        return data


@dataclass(frozen=True)
class ParsedBundle:
    directory: Path
    format: str
    entry: str
    assets: tuple[str, ...] = ()
    locators: tuple[Locator, ...] | None = None
    warnings: list[str] | None = None
    losses: list[dict[str, Any]] | None = None
    title: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ParseRequest:
    source: Path
    out_dir: Path
    include_assets: bool = True
    images: str = "hybrid"
    options: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ChunkDraft:
    ordinal: int
    kind: str
    heading: str | None
    heading_path: tuple[str, ...]
    page: int | None
    slide: int | None
    sheet: str | None
    line_start: int
    line_end: int
    chunk_sha256: str
    text: str


@dataclass(frozen=True)
class HeadingDraft:
    level: int
    text: str
    line: int

    def to_dict(self) -> dict[str, Any]:
        return {"level": self.level, "text": self.text, "line": self.line}


@dataclass(frozen=True)
class NormalizedDocument:
    title: str | None
    chunks: tuple[ChunkDraft, ...]
    headings: tuple[HeadingDraft, ...]


@dataclass(frozen=True)
class StoragePolicy:
    content_mode: str = "embedded"
    content_max_chars: int | None = 200000
    assets_mode: str = "external"
    assets_max_bytes: int | None = 65536

    def as_dict(self) -> dict[str, Any]:
        return {
            "content_mode": self.content_mode,
            "content_max_chars": self.content_max_chars,
            "assets_mode": self.assets_mode,
            "assets_max_bytes": self.assets_max_bytes,
        }


@dataclass(frozen=True)
class SyncStats:
    added: int = 0
    updated: int = 0
    rechunked: int = 0
    unchanged: int = 0
    removed: int = 0
    errors: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "added": self.added,
            "updated": self.updated,
            "rechunked": self.rechunked,
            "unchanged": self.unchanged,
            "removed": self.removed,
            "errors": self.errors,
        }
