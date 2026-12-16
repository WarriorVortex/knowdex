from __future__ import annotations

import re
from typing import Any, Protocol, cast

from knowdex.errors import ParserError
from knowdex.hashing import sha256_text
from knowdex.models import ChunkDraft, HeadingDraft, Locator, NormalizedDocument
from knowdex.plugins import discover_entry_points, load_plugin

HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$")
IMAGE_ONLY_RE = re.compile(r"^\s*!\[[^\]]*\]\([^)]+\)\s*$")
FENCE_RE = re.compile(r"^\s*(```|~~~)")
MAX_CHUNK_CHARS = 1200


class Normalizer(Protocol):
    name: str
    version: str
    formats: frozenset[str]

    def normalize(self, text: str, locators: tuple[Locator, ...] | None) -> NormalizedDocument: ...


def _locator_at(line: int, locators: tuple[Locator, ...] | None) -> Locator | None:
    if not locators:
        return None
    for locator in locators:
        if locator.line_start <= line <= locator.line_end:
            return locator
    return None


def _locator_key(locator: Locator | None) -> tuple[str, int, str] | None:
    if locator is None:
        return None
    return (locator.kind, locator.index, locator.name or "")


class MarkdownNormalizer:
    name = "markdown"
    version = "1"
    formats = frozenset({"markdown", "text"})

    def normalize(self, text: str, locators: tuple[Locator, ...] | None) -> NormalizedDocument:
        lines = text.splitlines()
        headings: list[HeadingDraft] = []
        chunks: list[ChunkDraft] = []
        stack: list[tuple[int, str]] = []
        buffer: list[tuple[int, str]] = []
        in_fence = False
        current_heading: str | None = None
        current_path: tuple[str, ...] = ()
        current_locator: tuple[str, int, str] | None = None

        def flush() -> None:
            nonlocal buffer, current_locator
            while buffer and not buffer[0][1].strip():
                buffer.pop(0)
            while buffer and not buffer[-1][1].strip():
                buffer.pop()
            if not buffer:
                buffer = []
                current_locator = None
                return
            body = "\n".join(line for _, line in buffer).strip()
            line_start = buffer[0][0]
            line_end = buffer[-1][0]
            locator = _locator_at(line_start, locators)
            page = locator.index if locator is not None and locator.kind == "page" else None
            slide = locator.index if locator is not None and locator.kind == "slide" else None
            sheet: str | None = None
            if locator is not None and locator.kind == "sheet":
                sheet = locator.name or str(locator.index)
            chunk = ChunkDraft(
                ordinal=len(chunks),
                kind="body",
                heading=current_heading,
                heading_path=current_path,
                page=page,
                slide=slide,
                sheet=sheet,
                line_start=line_start,
                line_end=line_end,
                chunk_sha256=sha256_text(body),
                text=body,
            )
            chunks.append(chunk)
            buffer = []
            current_locator = None

        for number, line in enumerate(lines, start=1):
            if FENCE_RE.match(line):
                in_fence = not in_fence
            if not in_fence:
                heading_match = HEADING_RE.match(line)
                if heading_match:
                    flush()
                    level = len(heading_match.group(1))
                    title = heading_match.group(2).strip()
                    headings.append(HeadingDraft(level=level, text=title, line=number))
                    while stack and stack[-1][0] >= level:
                        stack.pop()
                    stack.append((level, title))
                    current_heading = title
                    current_path = tuple(item for _, item in stack)
                    continue
                if IMAGE_ONLY_RE.match(line):
                    continue
            locator = _locator_at(number, locators)
            key = _locator_key(locator)
            if buffer and key != current_locator:
                flush()
            if buffer and sum(len(item[1]) + 1 for item in buffer) + len(line) > MAX_CHUNK_CHARS:
                flush()
            if not buffer:
                current_locator = key
            buffer.append((number, line))
        flush()
        title_text = headings[0].text if headings else None
        return NormalizedDocument(
            title=title_text,
            chunks=tuple(chunks),
            headings=tuple(headings),
        )


def builtin_normalizers() -> dict[str, Normalizer]:
    markdown = MarkdownNormalizer()
    return {fmt: markdown for fmt in markdown.formats}


def get_normalizer(content_format: str) -> Normalizer:
    registry = builtin_normalizers()
    if content_format in registry:
        return registry[content_format]
    plugin = load_plugin(content_format, "knowdex.normalizers")
    if plugin is not None:
        formats: Any = getattr(plugin, "formats", frozenset())
        if content_format in formats:
            return cast(Normalizer, plugin)
    for name, candidate in discover_entry_points("knowdex.normalizers"):
        candidate_formats: Any = getattr(candidate, "formats", frozenset())
        if content_format in candidate_formats or name == content_format:
            return cast(Normalizer, candidate)
    raise ParserError(
        f"no normalizer for format: {content_format}",
        hint="use a markdown/text format or register a knowdex.normalizers plugin",
    )
