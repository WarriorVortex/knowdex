from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as package_version
from pathlib import Path
from typing import Any, Protocol, cast

from knowdex.contracts import LOCATORS_SCHEMA
from knowdex.errors import ParserError, ParserUnavailable, UsageError
from knowdex.models import Locator, ParsedBundle, ParseRequest
from knowdex.plugins import (
    discover_entry_points,
    import_optional,
    load_plugin,
)

MARKDOWN_SUFFIXES = frozenset({".md", ".markdown", ".txt"})
PANDOC_SUFFIXES = frozenset({".docx", ".odt", ".html", ".htm", ".rtf", ".epub"})
SUPPORTED_SUFFIXES = frozenset(
    {".pdf", ".pptx", ".xlsx", ".docx", ".odt", ".html", ".htm", ".rtf", ".epub"}
    | set(MARKDOWN_SUFFIXES)
)


class Parser(Protocol):
    name: str
    version: str

    def parse(self, request: ParseRequest) -> ParsedBundle: ...


def find_docmux() -> Path | None:
    override = os.environ.get("KNOWDEX_DOCMUX")
    if override:
        candidate = Path(override)
        return candidate if candidate.is_file() else None
    found = shutil.which("docmux")
    return Path(found) if found else None


def _run_command(args: list[str], *, timeout: int = 300) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _docmux_version(binary: Path) -> str:
    try:
        proc = _run_command([str(binary), "version", "--json"], timeout=30)
        if proc.returncode == 0:
            payload: Any = json.loads(proc.stdout)
            version = payload.get("result", {}).get("version")
            if isinstance(version, str):
                return version
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    try:
        proc = _run_command([str(binary), "--version"], timeout=30)
        match = re.search(r"(\d+\.\d+\.\d+\S*)", proc.stdout or proc.stderr)
        if match:
            return match.group(1)
    except (OSError, subprocess.TimeoutExpired):
        pass
    return "unknown"


def _supports_images_mode(version: str) -> bool:
    match = re.match(r"(\d+)\.(\d+)", version)
    if match is None:
        return False
    return (int(match.group(1)), int(match.group(2))) >= (0, 11)


def _detect_pandoc_version() -> str | None:
    try:
        proc = _run_command(["pandoc", "--version"], timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    first = proc.stdout.splitlines()[0] if proc.stdout else ""
    match = re.search(r"\d+\.\d+(?:\.\d+)?", first)
    return match.group(0) if match else None


def _markitdown_version() -> str | None:
    if import_optional("markitdown", "markitdown") is None:
        return None
    try:
        return package_version("markitdown")
    except PackageNotFoundError:
        return "unknown"


class MarkdownParser:
    name = "markdown"
    version = "1"

    def parse(self, request: ParseRequest) -> ParsedBundle:
        try:
            text = request.source.read_bytes().decode("utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            raise ParserError(f"cannot read markdown source: {exc}") from None
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        output = request.out_dir / "document.md"
        output.write_text(text, encoding="utf-8", newline="\n")
        return ParsedBundle(directory=request.out_dir, format="markdown", entry="document.md")


def _load_locators(path: Path) -> tuple[Locator, ...] | None:
    if not path.is_file():
        return None
    try:
        data: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ParserError(f"invalid locators file: {exc}") from None
    if not isinstance(data, dict) or data.get("schema") != LOCATORS_SCHEMA:
        raise ParserError("unsupported locators schema", hint=f"expected {LOCATORS_SCHEMA}")
    units = data.get("units")
    if not isinstance(units, list):
        raise ParserError("invalid locators file: units must be a list")
    result: list[Locator] = []
    for item in units:
        if not isinstance(item, dict):
            continue
        kind = item.get("kind")
        index = item.get("index")
        line_start = item.get("line_start")
        line_end = item.get("line_end")
        name = item.get("name")
        if (
            not isinstance(kind, str)
            or not isinstance(index, int)
            or not isinstance(line_start, int)
            or not isinstance(line_end, int)
        ):
            continue
        result.append(
            Locator(
                kind=kind,
                index=index,
                line_start=line_start,
                line_end=line_end,
                name=name if isinstance(name, str) else None,
            )
        )
    return tuple(result) if result else None


class DocmuxParser:
    name = "docmux"

    def __init__(self) -> None:
        binary = find_docmux()
        self.version = _docmux_version(binary) if binary is not None else "unavailable"

    def parse(self, request: ParseRequest) -> ParsedBundle:
        binary = find_docmux()
        if binary is None:
            raise ParserUnavailable(
                "docmux not found",
                hint="install docmux or set KNOWDEX_DOCMUX to its executable",
            )
        self.version = _docmux_version(binary)
        command = [
            str(binary),
            "read",
            str(request.source),
            "-o",
            str(request.out_dir),
            "--json",
        ]
        image_mode = "none" if not request.include_assets else request.images
        if image_mode not in {"all", "hybrid", "none"}:
            raise UsageError(f"unknown images mode: {image_mode}")
        if _supports_images_mode(self.version):
            command += ["--images", image_mode]
        elif image_mode == "none":
            command.append("--no-images")
        elif image_mode == "all":
            raise ParserError(
                "docmux does not support --images all",
                hint="install docmux 0.11 or newer",
            )
        try:
            proc = _run_command(command)
        except subprocess.TimeoutExpired:
            raise ParserError("docmux timed out") from None
        except OSError as exc:
            raise ParserUnavailable(f"cannot run docmux: {exc}") from None
        payload: Any = None
        if proc.stdout.strip():
            try:
                payload = json.loads(proc.stdout)
            except ValueError:
                payload = None
        if proc.returncode not in (0, 3) or not isinstance(payload, dict) or not payload.get("ok"):
            detail = proc.stderr.strip().splitlines()
            message = detail[-1] if detail else f"docmux exit code {proc.returncode}"
            if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
                message = str(payload["error"].get("message") or message)
            raise ParserError(f"docmux failed: {message}")
        result = payload.get("result")
        if not isinstance(result, dict):
            raise ParserError("docmux returned an invalid result")
        md_text = result.get("md")
        manifest_text = result.get("manifest")
        if not isinstance(md_text, str) or not isinstance(manifest_text, str):
            raise ParserError("docmux result is missing md or manifest")
        try:
            md_path = Path(md_text).resolve()
            entry = md_path.relative_to(request.out_dir.resolve()).as_posix()
        except ValueError:
            raise ParserError("docmux wrote markdown outside the requested directory") from None
        if not md_path.is_file():
            raise ParserError(f"docmux markdown not found: {md_path}")
        manifest_path = Path(manifest_text)
        manifest: dict[str, Any] = {}
        try:
            loaded: Any = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                manifest = loaded
        except (OSError, ValueError) as exc:
            raise ParserError(f"cannot read docmux manifest: {exc}") from None
        raw_assets = result.get("assets")
        assets = tuple(str(item) for item in raw_assets) if isinstance(raw_assets, list) else ()
        warnings = manifest.get("warnings")
        losses = manifest.get("losses")
        warning_list = [str(item) for item in warnings] if isinstance(warnings, list) else []
        loss_list = (
            [item for item in losses if isinstance(item, dict)]
            if isinstance(losses, list)
            else None
        )
        locators = _load_locators(request.out_dir / "locators.json")
        return ParsedBundle(
            directory=request.out_dir,
            format="markdown",
            entry=entry,
            assets=assets,
            locators=locators,
            warnings=warning_list,
            losses=loss_list,
            metadata={"docmux_version": self.version},
        )


class PandocParser:
    name = "pandoc"

    def __init__(self) -> None:
        version = _detect_pandoc_version()
        self.version = version or "unavailable"

    def parse(self, request: ParseRequest) -> ParsedBundle:
        version = _detect_pandoc_version()
        if version is None:
            raise ParserUnavailable("pandoc not found", hint="install pandoc 3.1 or newer")
        self.version = version
        output = request.out_dir / "document.md"
        command = [
            "pandoc",
            str(request.source),
            "-t",
            "gfm",
            "--wrap=none",
            "-o",
            str(output),
        ]
        media_dir = request.out_dir / "media"
        if request.include_assets:
            command.append(f"--extract-media={media_dir}")
        try:
            proc = _run_command(command)
        except subprocess.TimeoutExpired:
            raise ParserError("pandoc timed out") from None
        except OSError as exc:
            raise ParserUnavailable(f"cannot run pandoc: {exc}") from None
        if proc.returncode != 0:
            detail = proc.stderr.strip().splitlines()
            tail = detail[-1] if detail else f"exit code {proc.returncode}"
            raise ParserError(f"pandoc failed: {tail}")
        if not output.is_file():
            raise ParserError("pandoc produced no markdown output")
        assets: list[str] = []
        if request.include_assets and media_dir.is_dir():
            for item in sorted(media_dir.rglob("*")):
                if item.is_file():
                    assets.append(item.relative_to(request.out_dir).as_posix())
        return ParsedBundle(
            directory=request.out_dir,
            format="markdown",
            entry="document.md",
            assets=tuple(assets),
            warnings=None,
            losses=None,
        )


class MarkItDownParser:
    name = "markitdown"

    def __init__(self) -> None:
        self.version = _markitdown_version() or "unavailable"

    def parse(self, request: ParseRequest) -> ParsedBundle:
        module = import_optional("markitdown", "markitdown")
        if module is None:
            raise ParserUnavailable(
                "markitdown is not installed",
                hint='install it with: pip install "knowdex[markitdown]"',
            )
        self.version = _markitdown_version() or "unknown"
        try:
            converter = module.MarkItDown()
            result = converter.convert(str(request.source))
            text = result.text_content
        except Exception as exc:
            raise ParserError(f"markitdown failed: {exc}") from None
        if not isinstance(text, str):
            raise ParserError("markitdown returned no text content")
        output = request.out_dir / "document.md"
        output.write_text(
            text.replace("\r\n", "\n").replace("\r", "\n"), encoding="utf-8", newline="\n"
        )
        return ParsedBundle(
            directory=request.out_dir,
            format="markdown",
            entry="document.md",
            warnings=None,
            losses=None,
        )


BUILTIN_PARSERS: dict[str, type[Any]] = {
    "docmux": DocmuxParser,
    "markdown": MarkdownParser,
    "pandoc": PandocParser,
    "markitdown": MarkItDownParser,
}


def get_parser(spec: str, source: Path) -> Parser:
    if spec != "auto":
        if spec in BUILTIN_PARSERS:
            parser: Parser = BUILTIN_PARSERS[spec]()
            return parser
        plugin = load_plugin(spec, "knowdex.parsers")
        if plugin is not None and hasattr(plugin, "parse"):
            return cast(Parser, plugin)
        raise UsageError(f"unknown parser: {spec}", hint="run 'knowdex parsers' to list parsers")
    suffix = source.suffix.lower()
    if suffix in MARKDOWN_SUFFIXES:
        return MarkdownParser()
    if find_docmux() is not None:
        return DocmuxParser()
    if _detect_pandoc_version() is not None:
        return PandocParser()
    raise ParserUnavailable(
        f"no parser available for {suffix or 'file'}",
        hint="install docmux, install pandoc, or pass --parser markdown",
    )


def parser_listing() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    docmux_binary = find_docmux()
    docmux_version = _docmux_version(docmux_binary) if docmux_binary is not None else None
    pandoc_version = _detect_pandoc_version()
    markitdown_version = _markitdown_version()
    builtins = [
        {
            "name": "docmux",
            "builtin": True,
            "available": docmux_binary is not None,
            "version": docmux_version,
            "formats": ["pdf", "docx", "pptx", "xlsx", "odt", "html", "rtf", "epub", "md"],
        },
        {
            "name": "markdown",
            "builtin": True,
            "available": True,
            "version": MarkdownParser.version,
            "formats": ["md", "markdown", "txt"],
        },
        {
            "name": "pandoc",
            "builtin": True,
            "available": pandoc_version is not None,
            "version": pandoc_version,
            "formats": ["docx", "odt", "html", "htm", "rtf", "epub"],
        },
        {
            "name": "markitdown",
            "builtin": True,
            "available": markitdown_version is not None,
            "version": markitdown_version,
            "formats": ["*"],
        },
    ]
    rows.extend(builtins)
    for name, plugin in discover_entry_points("knowdex.parsers"):
        rows.append(
            {
                "name": name,
                "builtin": False,
                "available": True,
                "version": getattr(plugin, "version", "unknown"),
                "formats": sorted(getattr(plugin, "formats", [])),
            }
        )
    return rows
