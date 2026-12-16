from __future__ import annotations

import json
import mimetypes
import os
import shutil
import sqlite3
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from knowdex.citations import build_citation, parse_citation_spec, source_link
from knowdex.contracts import DB_SCHEMA
from knowdex.errors import (
    CorruptData,
    KnowdexError,
    NotFound,
    ParserUnavailable,
    UsageError,
)
from knowdex.hashing import assets_digest, sha256_bytes, sha256_file, sha256_text
from knowdex.models import (
    Locator,
    ParsedBundle,
    ParseRequest,
    StoragePolicy,
    SyncStats,
)
from knowdex.normalizers import Normalizer, get_normalizer
from knowdex.parsers import SUPPORTED_SUFFIXES, Parser, get_parser
from knowdex.search import FTS5SearchBackend, SearchFilters
from knowdex.storage import LocalStorageBackend, blob_uri, text_uri
from knowdex.version import __version__

SCHEMA_SQL = """
CREATE TABLE meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE storage_policy (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    content_mode TEXT NOT NULL CHECK (content_mode IN ('embedded', 'external', 'hybrid')),
    content_max_chars INTEGER,
    assets_mode TEXT NOT NULL CHECK (assets_mode IN ('embedded', 'external', 'hybrid')),
    assets_max_bytes INTEGER,
    updated_at TEXT NOT NULL,
    CHECK (content_mode <> 'hybrid' OR content_max_chars IS NOT NULL),
    CHECK (assets_mode <> 'hybrid' OR assets_max_bytes IS NOT NULL)
);

CREATE TABLE text_objects (
    sha256 TEXT PRIMARY KEY,
    format TEXT NOT NULL,
    chars INTEGER NOT NULL,
    bytes INTEGER NOT NULL,
    storage_kind TEXT NOT NULL CHECK (storage_kind IN ('embedded', 'external')),
    text_content TEXT,
    uri TEXT,
    CHECK (
        (storage_kind = 'embedded'
            AND text_content IS NOT NULL
            AND uri IS NULL
            AND length(text_content) = chars
            AND length(CAST(text_content AS BLOB)) = bytes)
        OR
        (storage_kind = 'external'
            AND text_content IS NULL
            AND uri IS NOT NULL)
    )
);

CREATE TABLE binary_objects (
    sha256 TEXT PRIMARY KEY,
    size_bytes INTEGER NOT NULL,
    media_type TEXT,
    storage_kind TEXT NOT NULL CHECK (storage_kind IN ('embedded', 'external')),
    blob_content BLOB,
    uri TEXT,
    CHECK (
        (storage_kind = 'embedded'
            AND blob_content IS NOT NULL
            AND uri IS NULL
            AND length(blob_content) = size_bytes)
        OR
        (storage_kind = 'external'
            AND blob_content IS NULL
            AND uri IS NOT NULL)
    )
);

CREATE TABLE documents (
    id INTEGER PRIMARY KEY,
    rel_path TEXT NOT NULL UNIQUE,
    source_uri TEXT,
    source_state TEXT NOT NULL DEFAULT 'local' CHECK (source_state IN ('local', 'portable')),
    source_sha256 TEXT NOT NULL,
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    parser_name TEXT NOT NULL,
    parser_version TEXT NOT NULL,
    parser_config_hash TEXT,
    content_format TEXT NOT NULL,
    content_sha256 TEXT NOT NULL REFERENCES text_objects(sha256),
    normalizer_name TEXT NOT NULL,
    normalizer_version TEXT NOT NULL,
    locators_json TEXT,
    outline_json TEXT,
    title TEXT,
    warnings_json TEXT,
    losses_json TEXT,
    assets_hash TEXT,
    indexed_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ok'
);

CREATE TABLE assets (
    id INTEGER PRIMARY KEY,
    document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    rel_path TEXT NOT NULL,
    sha256 TEXT NOT NULL REFERENCES binary_objects(sha256),
    media_type TEXT,
    UNIQUE(document_id, rel_path)
);

CREATE TABLE chunks (
    id INTEGER PRIMARY KEY,
    document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL,
    kind TEXT NOT NULL DEFAULT 'body',
    heading TEXT,
    heading_path TEXT NOT NULL DEFAULT '[]',
    page INTEGER,
    slide INTEGER,
    sheet TEXT,
    line_start INTEGER NOT NULL,
    line_end INTEGER NOT NULL,
    chunk_sha256 TEXT NOT NULL,
    text TEXT NOT NULL,
    UNIQUE(document_id, ordinal)
);

CREATE INDEX idx_chunks_document ON chunks(document_id);

CREATE VIRTUAL TABLE chunks_fts USING fts5(
    heading,
    text,
    content='chunks',
    content_rowid='id',
    tokenize='unicode61 remove_diacritics 2'
);
"""

SKIP_DIRS = frozenset(
    {
        ".knowdex",
        ".kb",
        ".git",
        ".venv",
        "venv",
        "__pycache__",
        "node_modules",
        ".mypy_cache",
        ".pytest_cache",
    }
)
IMAGES_MODES = ("all", "hybrid", "none")

PORTABLE_VALUES_SQL = "VALUES (?, NULL, 'portable', " + ", ".join(["?"] * 18) + ")"


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _json_or_none(value: Any) -> str | None:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _load_json(value: str | None, default: Any) -> Any:
    if value is None:
        return default
    try:
        return json.loads(value)
    except ValueError:
        return default


def _check_policy(policy: StoragePolicy) -> StoragePolicy:
    for mode in (policy.content_mode, policy.assets_mode):
        if mode not in {"embedded", "external", "hybrid"}:
            raise UsageError(f"invalid storage mode: {mode} (use embedded, external or hybrid)")
    if policy.content_mode == "hybrid" and (
        policy.content_max_chars is None or policy.content_max_chars < 0
    ):
        raise UsageError("hybrid content mode requires a non-negative --content-max-chars")
    if policy.assets_mode == "hybrid" and (
        policy.assets_max_bytes is None or policy.assets_max_bytes < 0
    ):
        raise UsageError("hybrid assets mode requires a non-negative --assets-max-bytes")
    if policy.content_max_chars is not None and policy.content_max_chars < 0:
        raise UsageError("--content-max-chars must be non-negative")
    if policy.assets_max_bytes is not None and policy.assets_max_bytes < 0:
        raise UsageError("--assets-max-bytes must be non-negative")
    return policy


def _target_embedded(mode: str, threshold: int | None, size: int) -> bool:
    if mode == "embedded":
        return True
    if mode == "external":
        return False
    return threshold is not None and size <= threshold


class KnowledgeStore:
    name = "knowdex"
    version = __version__

    def __init__(
        self,
        root: Path,
        db_path: Path | None = None,
        *,
        read_only: bool = False,
    ) -> None:
        self.root = root.resolve()
        self.db_path = (db_path or (self.root / "kb.sqlite")).resolve()
        self.storage = LocalStorageBackend(self.root)
        self.search_backend = FTS5SearchBackend()
        self.conn = sqlite3.connect(
            self.db_path,
            timeout=5.0,
            isolation_level="DEFERRED",
        )
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("PRAGMA busy_timeout = 5000")
        if not read_only:
            self.conn.execute("PRAGMA journal_mode = WAL")

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> KnowledgeStore:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    @classmethod
    def initialize(
        cls,
        root: Path,
        *,
        db_path: Path | None = None,
        kb_kind: str = "local",
        policy: StoragePolicy | None = None,
    ) -> KnowledgeStore:
        root = root.resolve()
        root.mkdir(parents=True, exist_ok=True)
        actual_db = (db_path or (root / "kb.sqlite")).resolve()
        actual_db.parent.mkdir(parents=True, exist_ok=True)
        if actual_db.exists() and actual_db.stat().st_size > 0:
            existing = cls(root, actual_db)
            try:
                existing._verify_schema()
                return existing
            except Exception:
                existing.close()
                raise
        store = cls(root, actual_db)
        try:
            store.conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
            store.conn.executescript(SCHEMA_SQL)
            store.conn.execute("INSERT INTO meta(key, value) VALUES ('schema', ?)", (DB_SCHEMA,))
            store.conn.execute(
                "INSERT INTO meta(key, value) VALUES ('app_version', ?)", (__version__,)
            )
            store.conn.execute("INSERT INTO meta(key, value) VALUES ('kb_kind', ?)", (kb_kind,))
            store.conn.execute("INSERT INTO meta(key, value) VALUES ('created_at', ?)", (_now(),))
            active_policy = _check_policy(policy or StoragePolicy())
            store.conn.execute(
                "INSERT INTO storage_policy("
                "id, content_mode, content_max_chars, assets_mode, assets_max_bytes, updated_at"
                ") VALUES (1, ?, ?, ?, ?, ?)",
                (
                    active_policy.content_mode,
                    active_policy.content_max_chars,
                    active_policy.assets_mode,
                    active_policy.assets_max_bytes,
                    _now(),
                ),
            )
            store.conn.commit()
        except sqlite3.OperationalError as exc:
            store.close()
            raise ParserUnavailable(
                f"SQLite initialization failed (FTS5 may be missing): {exc}"
            ) from None
        except Exception:
            store.close()
            if actual_db.exists():
                actual_db.unlink()
            raise
        return store

    @classmethod
    def open(cls, path: str | Path, *, read_only: bool = False) -> KnowledgeStore:
        raw = Path(path).expanduser()
        if raw.is_dir():
            root = raw.resolve()
            db_path = root / "kb.sqlite"
        elif raw.is_file() or raw.suffix in {".knowdex", ".sqlite", ".db"}:
            db_path = raw.resolve()
            root = db_path.parent
        else:
            root = raw.resolve()
            db_path = root / "kb.sqlite"
        if not db_path.is_file():
            raise UsageError(
                f"knowledge base not found: {path}",
                hint="run 'knowdex init' or 'knowdex sync FOLDER' first",
            )
        store = cls(root, db_path, read_only=read_only)
        try:
            store._verify_schema()
        except Exception:
            store.close()
            raise
        return store

    def _verify_schema(self) -> None:
        try:
            row = self.conn.execute("SELECT value FROM meta WHERE key = 'schema'").fetchone()
        except sqlite3.Error as exc:
            raise CorruptData(f"not a knowdex database: {exc}") from None
        if row is None or row["value"] != DB_SCHEMA:
            raise CorruptData(
                f"unsupported database schema: {row['value'] if row else None}",
                hint=f"expected {DB_SCHEMA}",
            )

    def _meta(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return None if row is None else str(row["value"])

    def _set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO meta(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def get_policy(self) -> StoragePolicy:
        row = self.conn.execute("SELECT * FROM storage_policy WHERE id = 1").fetchone()
        if row is None:
            raise CorruptData("storage policy is missing")
        return _check_policy(
            StoragePolicy(
                content_mode=str(row["content_mode"]),
                content_max_chars=row["content_max_chars"],
                assets_mode=str(row["assets_mode"]),
                assets_max_bytes=row["assets_max_bytes"],
            )
        )

    def set_policy(self, policy: StoragePolicy) -> dict[str, Any]:
        active = _check_policy(policy)
        with self.conn:
            self.conn.execute(
                "UPDATE storage_policy SET content_mode = ?, content_max_chars = ?, "
                "assets_mode = ?, assets_max_bytes = ?, updated_at = ? WHERE id = 1",
                (
                    active.content_mode,
                    active.content_max_chars,
                    active.assets_mode,
                    active.assets_max_bytes,
                    _now(),
                ),
            )
        return self.storage_show()

    def _store_text_object(self, sha: str, text: str, content_format: str) -> None:
        existing = self.conn.execute(
            "SELECT sha256 FROM text_objects WHERE sha256 = ?", (sha,)
        ).fetchone()
        if existing is not None:
            return
        policy = self.get_policy()
        data = text.encode("utf-8")
        chars = len(text)
        size = len(data)
        embedded = _target_embedded(policy.content_mode, policy.content_max_chars, chars)
        if embedded:
            self.conn.execute(
                "INSERT INTO text_objects(sha256, format, chars, bytes, storage_kind, "
                "text_content, uri) VALUES (?, ?, ?, ?, 'embedded', ?, NULL)",
                (sha, content_format, chars, size, text),
            )
            return
        uri = text_uri(sha, content_format)
        self.storage.write(uri, data)
        self.conn.execute(
            "INSERT INTO text_objects(sha256, format, chars, bytes, storage_kind, "
            "text_content, uri) VALUES (?, ?, ?, ?, 'external', NULL, ?)",
            (sha, content_format, chars, size, uri),
        )

    def _store_binary_object(self, sha: str, data: bytes, media_type: str | None) -> None:
        existing = self.conn.execute(
            "SELECT sha256 FROM binary_objects WHERE sha256 = ?", (sha,)
        ).fetchone()
        if existing is not None:
            return
        policy = self.get_policy()
        embedded = _target_embedded(policy.assets_mode, policy.assets_max_bytes, len(data))
        if embedded:
            self.conn.execute(
                "INSERT INTO binary_objects(sha256, size_bytes, media_type, storage_kind, "
                "blob_content, uri) VALUES (?, ?, ?, 'embedded', ?, NULL)",
                (sha, len(data), media_type, sqlite3.Binary(data)),
            )
            return
        uri = blob_uri(sha)
        self.storage.write(uri, data)
        self.conn.execute(
            "INSERT INTO binary_objects(sha256, size_bytes, media_type, storage_kind, "
            "blob_content, uri) VALUES (?, ?, ?, 'external', NULL, ?)",
            (sha, len(data), media_type, uri),
        )

    def read_text_object(self, sha: str) -> str:
        row = self.conn.execute("SELECT * FROM text_objects WHERE sha256 = ?", (sha,)).fetchone()
        if row is None:
            raise CorruptData(f"text object not found: {sha}")
        if row["storage_kind"] == "embedded":
            text = str(row["text_content"])
        else:
            data = self.storage.read(str(row["uri"]))
            if sha256_bytes(data) != sha:
                raise CorruptData(f"external text object hash mismatch: {row['uri']}")
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                raise CorruptData(f"external text object is not utf-8: {row['uri']}") from None
        if sha256_text(text) != sha:
            raise CorruptData(f"text object hash mismatch: {sha}")
        return text

    def read_binary_object(self, sha: str) -> bytes:
        row = self.conn.execute("SELECT * FROM binary_objects WHERE sha256 = ?", (sha,)).fetchone()
        if row is None:
            raise CorruptData(f"binary object not found: {sha}")
        if row["storage_kind"] == "embedded":
            data = bytes(row["blob_content"])
        else:
            data = self.storage.read(str(row["uri"]))
        if sha256_bytes(data) != sha:
            raise CorruptData(f"binary object hash mismatch: {sha}")
        return data

    def _scan_sources(self, folder: Path) -> list[tuple[str, Path]]:
        results: list[tuple[str, Path]] = []
        for current, dirs, files in os.walk(folder):
            dirs[:] = sorted(
                name for name in dirs if name not in SKIP_DIRS and not name.startswith(".")
            )
            current_path = Path(current)
            for name in sorted(files):
                if name.startswith("."):
                    continue
                path = current_path / name
                if path.suffix.lower() not in SUPPORTED_SUFFIXES:
                    continue
                rel = path.relative_to(folder).as_posix()
                results.append((rel, path))
        return results

    def _parser_for_file(self, spec: str, path: Path, cache: dict[str, Parser]) -> Parser:
        if spec == "auto":
            key = (
                "auto:markdown"
                if path.suffix.lower() in {".md", ".markdown", ".txt"}
                else "auto:doc"
            )
        else:
            key = f"spec:{spec}"
        if key not in cache:
            try:
                cache[key] = get_parser(spec, path)
            except KnowdexError:
                raise
        return cache[key]

    def sync(
        self,
        folder: str | Path,
        *,
        parser: str = "auto",
        images: str = "hybrid",
        include_assets: bool | None = None,
    ) -> tuple[SyncStats, list[str]]:
        if include_assets is not None:
            images = "hybrid" if include_assets else "none"
        image_mode = images.strip().lower()
        if image_mode not in IMAGES_MODES:
            raise UsageError(
                f"unknown images mode: {images}",
                hint="use --images all|hybrid|none",
            )
        config_hash = sha256_text(json.dumps({"images": image_mode}, sort_keys=True))
        if self._meta("kb_kind") == "portable":
            raise UsageError(
                "portable knowledge base is read-only for sync",
                hint="import it into a local knowledge base first",
            )
        source_dir = Path(folder).expanduser().resolve()
        if not source_dir.is_dir():
            raise UsageError(f"source directory not found: {folder}")
        sources = self._scan_sources(source_dir)
        existing_rows = self.conn.execute("SELECT * FROM documents").fetchall()
        existing = {str(row["rel_path"]): row for row in existing_rows}
        seen: set[str] = set()
        added = updated = rechunked = unchanged = removed = errors = 0
        warnings: list[str] = []
        parser_cache: dict[str, Parser] = {}

        for rel_path, source_path in sources:
            seen.add(rel_path)
            row = existing.get(rel_path)
            try:
                digest = sha256_file(source_path)
                stat = source_path.stat()
                parser_obj = self._parser_for_file(parser, source_path, parser_cache)
                parser_version = getattr(parser_obj, "version", "unknown")
                if (
                    row is not None
                    and str(row["source_sha256"]) == digest
                    and str(row["parser_name"]) == parser_obj.name
                    and str(row["parser_version"]) == str(parser_version)
                    and str(row["parser_config_hash"] or "") == config_hash
                ):
                    normalizer = get_normalizer(str(row["content_format"]))
                    if normalizer.name != str(row["normalizer_name"]) or normalizer.version != str(
                        row["normalizer_version"]
                    ):
                        self._rechunk_document(row, normalizer)
                        rechunked += 1
                    else:
                        if str(row["source_state"]) != "local":
                            with self.conn:
                                self.conn.execute(
                                    "UPDATE documents SET source_state = 'local', source_uri = ? "
                                    "WHERE id = ?",
                                    (str(source_path), int(row["id"])),
                                )
                        unchanged += 1
                    continue
                parse_dir = self.root / "tmp" / uuid.uuid4().hex
                parse_dir.mkdir(parents=True, exist_ok=True)
                try:
                    bundle = parser_obj.parse(
                        ParseRequest(
                            source=source_path,
                            out_dir=parse_dir,
                            include_assets=image_mode != "none",
                            images=image_mode,
                        )
                    )
                    entry_path = (parse_dir / bundle.entry).resolve()
                    try:
                        entry_path.relative_to(parse_dir.resolve())
                    except ValueError:
                        raise CorruptData("parser entry escapes output directory") from None
                    try:
                        text = entry_path.read_bytes().decode("utf-8")
                    except (OSError, UnicodeDecodeError) as exc:
                        raise CorruptData(f"cannot read parser output: {exc}") from None
                    normalizer = get_normalizer(bundle.format)
                    normalized = normalizer.normalize(text, bundle.locators)
                    assets_payload: list[tuple[str, bytes, str | None]] = []
                    for asset_rel in bundle.assets:
                        asset_path = (parse_dir / asset_rel).resolve()
                        try:
                            asset_path.relative_to(parse_dir.resolve())
                        except ValueError:
                            raise CorruptData(
                                f"asset escapes output directory: {asset_rel}"
                            ) from None
                        if not asset_path.is_file():
                            raise CorruptData(f"parser asset not found: {asset_rel}")
                        media_type = mimetypes.guess_type(asset_path.name)[0]
                        assets_payload.append(
                            (asset_rel.replace("\\", "/"), asset_path.read_bytes(), media_type)
                        )
                    self._upsert_document(
                        rel_path=rel_path,
                        source_path=source_path,
                        digest=digest,
                        size=stat.st_size,
                        mtime_ns=stat.st_mtime_ns,
                        parser_name=parser_obj.name,
                        parser_version=str(parser_version),
                        parser_config_hash=config_hash,
                        content_format=bundle.format,
                        text=text,
                        normalized=normalized,
                        bundle=bundle,
                        assets_payload=assets_payload,
                        existing_id=int(row["id"]) if row is not None else None,
                    )
                    if row is None:
                        added += 1
                    else:
                        updated += 1
                finally:
                    shutil.rmtree(parse_dir, ignore_errors=True)
            except Exception as exc:
                errors += 1
                warnings.append(f"{rel_path}: {exc}")

        for rel_path, row in existing.items():
            if rel_path in seen:
                continue
            if str(row["source_state"]) != "local":
                continue
            self._delete_document(int(row["id"]))
            removed += 1
        self._gc_unreferenced()
        stats = SyncStats(
            added=added,
            updated=updated,
            rechunked=rechunked,
            unchanged=unchanged,
            removed=removed,
            errors=errors,
        )
        return stats, warnings

    def _rechunk_document(self, row: sqlite3.Row, normalizer: Normalizer) -> None:
        text = self.read_text_object(str(row["content_sha256"]))
        locators_raw = _load_json(row["locators_json"], None)
        locators: tuple[Locator, ...] | None = None
        if isinstance(locators_raw, list):
            parsed: list[Locator] = []
            for item in locators_raw:
                if isinstance(item, dict):
                    parsed.append(
                        Locator(
                            kind=str(item.get("kind", "")),
                            index=int(item.get("index", 0)),
                            line_start=int(item.get("line_start", 0)),
                            line_end=int(item.get("line_end", 0)),
                            name=item.get("name") if isinstance(item.get("name"), str) else None,
                        )
                    )
            locators = tuple(parsed)
        normalized = normalizer.normalize(text, locators)
        doc_id = int(row["id"])
        with self.conn:
            self.search_backend.delete_document(self.conn, doc_id)
            self.conn.execute("DELETE FROM chunks WHERE document_id = ?", (doc_id,))
            self.conn.execute(
                "UPDATE documents SET normalizer_name = ?, normalizer_version = ?, "
                "outline_json = ?, title = COALESCE(?, title), indexed_at = ? WHERE id = ?",
                (
                    normalizer.name,
                    normalizer.version,
                    _json_or_none([h.to_dict() for h in normalized.headings]),
                    normalized.title,
                    _now(),
                    doc_id,
                ),
            )
            self._insert_chunks(doc_id, normalized.chunks)

    def _insert_chunks(self, doc_id: int, chunks: Sequence[Any]) -> None:
        for chunk in chunks:
            cursor = self.conn.execute(
                "INSERT INTO chunks(document_id, ordinal, kind, heading, heading_path, "
                "page, slide, sheet, line_start, line_end, chunk_sha256, text) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    doc_id,
                    chunk.ordinal,
                    chunk.kind,
                    chunk.heading,
                    json.dumps(list(chunk.heading_path), ensure_ascii=False),
                    chunk.page,
                    chunk.slide,
                    chunk.sheet,
                    chunk.line_start,
                    chunk.line_end,
                    chunk.chunk_sha256,
                    chunk.text,
                ),
            )
            chunk_id = int(cursor.lastrowid or 0)
            self.search_backend.index_chunk(self.conn, chunk_id, chunk.heading, chunk.text)

    def _upsert_document(
        self,
        *,
        rel_path: str,
        source_path: Path,
        digest: str,
        size: int,
        mtime_ns: int,
        parser_name: str,
        parser_version: str,
        parser_config_hash: str,
        content_format: str,
        text: str,
        normalized: Any,
        bundle: ParsedBundle,
        assets_payload: list[tuple[str, bytes, str | None]],
        existing_id: int | None,
    ) -> None:
        content_sha = sha256_text(text)
        normalizer = get_normalizer(content_format)
        assets_pairs: list[tuple[str, str]] = []
        asset_rows: list[tuple[str, str, str | None]] = []
        seen_asset_paths: set[str] = set()
        with self.conn:
            if existing_id is not None:
                self.search_backend.delete_document(self.conn, existing_id)
                self.conn.execute("DELETE FROM documents WHERE id = ?", (existing_id,))
            self._store_text_object(content_sha, text, content_format)
            for asset_rel, data, media_type in assets_payload:
                if asset_rel in seen_asset_paths:
                    continue
                seen_asset_paths.add(asset_rel)
                asset_sha = sha256_bytes(data)
                self._store_binary_object(asset_sha, data, media_type)
                assets_pairs.append((asset_rel, asset_sha))
                asset_rows.append((asset_rel, asset_sha, media_type))
            assets_hash = assets_digest(assets_pairs)
            locators_json = (
                _json_or_none([loc.to_dict() for loc in bundle.locators])
                if bundle.locators is not None
                else None
            )
            cursor = self.conn.execute(
                "INSERT INTO documents(rel_path, source_uri, source_state, source_sha256, "
                "size, mtime_ns, parser_name, parser_version, parser_config_hash, "
                "content_format, content_sha256, normalizer_name, normalizer_version, "
                "locators_json, outline_json, title, warnings_json, losses_json, "
                "assets_hash, indexed_at, status) "
                "VALUES (?, ?, 'local', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                "?, 'ok')",
                (
                    rel_path,
                    str(source_path),
                    digest,
                    size,
                    mtime_ns,
                    parser_name,
                    parser_version,
                    parser_config_hash,
                    content_format,
                    content_sha,
                    normalizer.name,
                    normalizer.version,
                    locators_json,
                    _json_or_none([h.to_dict() for h in normalized.headings]),
                    bundle.title or normalized.title,
                    _json_or_none(bundle.warnings),
                    _json_or_none(bundle.losses),
                    assets_hash,
                    _now(),
                ),
            )
            doc_id = int(cursor.lastrowid or 0)
            self._insert_chunks(doc_id, normalized.chunks)
            for asset_rel, asset_sha, media_type in asset_rows:
                self.conn.execute(
                    "INSERT INTO assets(document_id, rel_path, sha256, media_type) "
                    "VALUES (?, ?, ?, ?)",
                    (doc_id, asset_rel, asset_sha, media_type),
                )

    def _delete_document(self, doc_id: int) -> None:
        with self.conn:
            self.search_backend.delete_document(self.conn, doc_id)
            self.conn.execute("DELETE FROM documents WHERE id = ?", (doc_id,))

    def _object_rows(self, table: str) -> list[sqlite3.Row]:
        return self.conn.execute(f"SELECT * FROM {table} ORDER BY sha256").fetchall()

    def _policy_target_for_text(self, policy: StoragePolicy, chars: int) -> bool:
        return _target_embedded(policy.content_mode, policy.content_max_chars, chars)

    def _policy_target_for_asset(self, policy: StoragePolicy, size: int) -> bool:
        return _target_embedded(policy.assets_mode, policy.assets_max_bytes, size)

    def storage_show(self) -> dict[str, Any]:
        policy = self.get_policy()
        text_rows = self._object_rows("text_objects")
        binary_rows = self._object_rows("binary_objects")
        pending_text = sum(
            1
            for row in text_rows
            if (str(row["storage_kind"]) == "embedded")
            != self._policy_target_for_text(policy, int(row["chars"]))
        )
        pending_assets = sum(
            1
            for row in binary_rows
            if (str(row["storage_kind"]) == "embedded")
            != self._policy_target_for_asset(policy, int(row["size_bytes"]))
        )
        return {
            "policy": policy.as_dict(),
            "counts": {
                "text": {
                    "embedded": sum(1 for r in text_rows if r["storage_kind"] == "embedded"),
                    "external": sum(1 for r in text_rows if r["storage_kind"] == "external"),
                },
                "assets": {
                    "embedded": sum(1 for r in binary_rows if r["storage_kind"] == "embedded"),
                    "external": sum(1 for r in binary_rows if r["storage_kind"] == "external"),
                },
            },
            "pending": {"text": pending_text, "assets": pending_assets},
        }

    def rebalance(self, *, dry_run: bool = False) -> dict[str, Any]:
        policy = self.get_policy()
        moved_text = 0
        moved_assets = 0
        plan: list[dict[str, Any]] = []
        for row in self._object_rows("text_objects"):
            target = self._policy_target_for_text(policy, int(row["chars"]))
            current = str(row["storage_kind"]) == "embedded"
            if target == current:
                continue
            if dry_run:
                plan.append(
                    {
                        "kind": "text",
                        "sha256": row["sha256"],
                        "to": "embedded" if target else "external",
                    }
                )
            else:
                self._move_text_object(str(row["sha256"]), target)
                moved_text += 1
        for row in self._object_rows("binary_objects"):
            target = self._policy_target_for_asset(policy, int(row["size_bytes"]))
            current = str(row["storage_kind"]) == "embedded"
            if target == current:
                continue
            if dry_run:
                plan.append(
                    {
                        "kind": "asset",
                        "sha256": row["sha256"],
                        "to": "embedded" if target else "external",
                    }
                )
            else:
                self._move_binary_object(str(row["sha256"]), target)
                moved_assets += 1
        return {
            "dry_run": dry_run,
            "moved_text": moved_text,
            "moved_assets": moved_assets,
            "plan": plan,
        }

    def _move_text_object(self, sha: str, embed: bool) -> None:
        row = self.conn.execute("SELECT * FROM text_objects WHERE sha256 = ?", (sha,)).fetchone()
        if row is None:
            raise CorruptData(f"text object not found: {sha}")
        current_embed = str(row["storage_kind"]) == "embedded"
        if current_embed == embed:
            return
        if embed:
            data = self.storage.read(str(row["uri"]))
            if sha256_bytes(data) != sha:
                raise CorruptData(f"external text object hash mismatch: {row['uri']}")
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                raise CorruptData(f"external text object is not utf-8: {row['uri']}") from None
            with self.conn:
                self.conn.execute(
                    "UPDATE text_objects SET storage_kind = 'embedded', text_content = ?, "
                    "uri = NULL WHERE sha256 = ?",
                    (text, sha),
                )
            self.storage.delete(str(row["uri"]))
            return
        text = str(row["text_content"])
        data = text.encode("utf-8")
        uri = text_uri(sha, str(row["format"]))
        self.storage.write(uri, data)
        with self.conn:
            self.conn.execute(
                "UPDATE text_objects SET storage_kind = 'external', text_content = NULL, uri = ? "
                "WHERE sha256 = ?",
                (uri, sha),
            )

    def _move_binary_object(self, sha: str, embed: bool) -> None:
        row = self.conn.execute("SELECT * FROM binary_objects WHERE sha256 = ?", (sha,)).fetchone()
        if row is None:
            raise CorruptData(f"binary object not found: {sha}")
        current_embed = str(row["storage_kind"]) == "embedded"
        if current_embed == embed:
            return
        if embed:
            data = self.storage.read(str(row["uri"]))
            if sha256_bytes(data) != sha:
                raise CorruptData(f"external binary object hash mismatch: {row['uri']}")
            with self.conn:
                self.conn.execute(
                    "UPDATE binary_objects SET storage_kind = 'embedded', blob_content = ?, "
                    "uri = NULL WHERE sha256 = ?",
                    (sqlite3.Binary(data), sha),
                )
            self.storage.delete(str(row["uri"]))
            return
        data = bytes(row["blob_content"])
        uri = blob_uri(sha)
        self.storage.write(uri, data)
        with self.conn:
            self.conn.execute(
                "UPDATE binary_objects SET storage_kind = 'external', blob_content = NULL, uri = ? "
                "WHERE sha256 = ?",
                (uri, sha),
            )

    def _gc_unreferenced(self) -> dict[str, int]:
        text_rows = self.conn.execute(
            "SELECT sha256, storage_kind, uri FROM text_objects "
            "WHERE sha256 NOT IN (SELECT content_sha256 FROM documents)"
        ).fetchall()
        binary_rows = self.conn.execute(
            "SELECT sha256, storage_kind, uri FROM binary_objects "
            "WHERE sha256 NOT IN (SELECT sha256 FROM assets)"
        ).fetchall()
        uris_to_delete = [
            str(row["uri"])
            for row in [*text_rows, *binary_rows]
            if str(row["storage_kind"]) == "external" and row["uri"] is not None
        ]
        with self.conn:
            for row in text_rows:
                self.conn.execute("DELETE FROM text_objects WHERE sha256 = ?", (row["sha256"],))
            for row in binary_rows:
                self.conn.execute("DELETE FROM binary_objects WHERE sha256 = ?", (row["sha256"],))
        for uri in uris_to_delete:
            self.storage.delete(uri)
        return {"text_objects": len(text_rows), "binary_objects": len(binary_rows)}

    def gc(self) -> dict[str, int]:
        removed = self._gc_unreferenced()
        active_uris: set[str] = set()
        for row in self.conn.execute(
            "SELECT uri FROM text_objects WHERE storage_kind = 'external'"
        ):
            if row["uri"]:
                active_uris.add(str(row["uri"]))
        for row in self.conn.execute(
            "SELECT uri FROM binary_objects WHERE storage_kind = 'external'"
        ):
            if row["uri"]:
                active_uris.add(str(row["uri"]))
        orphan_files = 0
        for sub in ("files", "blobs"):
            base = self.root / sub
            if not base.is_dir():
                continue
            for path in sorted(base.rglob("*")):
                if not path.is_file():
                    continue
                rel = path.relative_to(self.root).as_posix()
                if rel not in active_uris:
                    try:
                        path.unlink()
                        orphan_files += 1
                    except OSError:
                        continue
        return {
            "text_objects": removed["text_objects"],
            "binary_objects": removed["binary_objects"],
            "orphan_files": orphan_files,
        }

    def search(
        self,
        query: str,
        *,
        limit: int = 8,
        source_prefix: str | None = None,
        no_assets: bool = False,
        kind: str | None = None,
        citation: str = "auto",
    ) -> list[dict[str, Any]]:
        parse_citation_spec(citation)
        filters = SearchFilters(source_prefix=source_prefix, no_assets=no_assets, kind=kind)
        hits = self.search_backend.search(self.conn, query, filters, limit)
        for hit in hits:
            url, available = source_link(str(hit["source_state"]), hit.get("source_uri"))
            hit["source_url"] = url
            hit["source_available"] = available
            hit["citation"] = build_citation(hit, citation, url)
        return hits

    def _chunk_payload(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "chunk_id": int(row["id"]),
            "ordinal": int(row["ordinal"]),
            "kind": str(row["kind"]),
            "heading": row["heading"],
            "heading_path": _load_json(row["heading_path"], []),
            "page": row["page"],
            "slide": row["slide"],
            "sheet": row["sheet"],
            "line_start": int(row["line_start"]),
            "line_end": int(row["line_end"]),
            "text": str(row["text"]),
        }

    def show(self, chunk_id: int, *, around: int = 1, citation: str = "auto") -> dict[str, Any]:
        parse_citation_spec(citation)
        row = self.conn.execute(
            "SELECT c.*, d.rel_path, d.title, d.content_format, d.parser_name, "
            "d.parser_version, d.source_state, d.source_uri "
            "FROM chunks c JOIN documents d ON d.id = c.document_id WHERE c.id = ?",
            (chunk_id,),
        ).fetchone()
        if row is None:
            raise NotFound(f"chunk not found: {chunk_id}")
        doc_id = int(row["document_id"])
        ordinal = int(row["ordinal"])
        neighbors = self.conn.execute(
            "SELECT * FROM chunks WHERE document_id = ? AND ordinal BETWEEN ? AND ? "
            "ORDER BY ordinal",
            (doc_id, ordinal - max(around, 0), ordinal + max(around, 0)),
        ).fetchall()
        source = str(row["rel_path"])
        url, available = source_link(str(row["source_state"]), row["source_uri"])
        chunk_payload = self._chunk_payload(row)
        chunk_payload["source"] = source
        return {
            "source": source,
            "title": row["title"],
            "source_state": str(row["source_state"]),
            "source_uri": row["source_uri"],
            "source_url": url,
            "source_available": available,
            "content_format": str(row["content_format"]),
            "parser": {"name": str(row["parser_name"]), "version": str(row["parser_version"])},
            "chunk": self._chunk_payload(row),
            "chunks": [self._chunk_payload(item) for item in neighbors],
            "citation": build_citation(chunk_payload, citation, url),
        }

    def _find_document(self, source: str) -> sqlite3.Row:
        row = self.conn.execute("SELECT * FROM documents WHERE rel_path = ?", (source,)).fetchone()
        if row is not None:
            return cast(sqlite3.Row, row)
        normalized = source.replace("\\", "/")
        rows = self.conn.execute(
            "SELECT * FROM documents WHERE rel_path = ? OR rel_path LIKE ?",
            (normalized, "%/" + normalized),
        ).fetchall()
        if len(rows) == 1:
            return cast(sqlite3.Row, rows[0])
        if len(rows) > 1:
            raise UsageError(
                f"ambiguous source: {source}",
                hint="pass the full relative path shown by knowdex status",
            )
        raise NotFound(f"document not found: {source}")

    def outline(self, source: str) -> dict[str, Any]:
        row = self._find_document(source)
        headings = _load_json(row["outline_json"], [])
        if not isinstance(headings, list):
            headings = []
        url, available = source_link(str(row["source_state"]), row["source_uri"])
        return {
            "source": str(row["rel_path"]),
            "title": row["title"],
            "source_state": str(row["source_state"]),
            "source_uri": row["source_uri"],
            "source_url": url,
            "source_available": available,
            "headings": headings,
        }

    def status(self) -> dict[str, Any]:
        docs = self.conn.execute("SELECT * FROM documents ORDER BY rel_path").fetchall()
        documents: list[dict[str, Any]] = []
        for row in docs:
            doc_id = int(row["id"])
            chunk_count = int(
                self.conn.execute(
                    "SELECT COUNT(*) FROM chunks WHERE document_id = ?", (doc_id,)
                ).fetchone()[0]
            )
            asset_count = int(
                self.conn.execute(
                    "SELECT COUNT(*) FROM assets WHERE document_id = ?", (doc_id,)
                ).fetchone()[0]
            )
            warnings = _load_json(row["warnings_json"], None)
            losses = _load_json(row["losses_json"], None)
            documents.append(
                {
                    "rel_path": str(row["rel_path"]),
                    "source_state": str(row["source_state"]),
                    "source_sha256": str(row["source_sha256"]),
                    "parser_name": str(row["parser_name"]),
                    "parser_version": str(row["parser_version"]),
                    "content_format": str(row["content_format"]),
                    "normalizer_name": str(row["normalizer_name"]),
                    "normalizer_version": str(row["normalizer_version"]),
                    "chunks": chunk_count,
                    "assets": asset_count,
                    "title": row["title"],
                    "warnings": len(warnings) if isinstance(warnings, list) else None,
                    "losses": len(losses) if isinstance(losses, list) else None,
                    "indexed_at": str(row["indexed_at"]),
                }
            )
        counts = {
            "documents": len(documents),
            "chunks": int(self.conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]),
            "text_objects": int(
                self.conn.execute("SELECT COUNT(*) FROM text_objects").fetchone()[0]
            ),
            "binary_objects": int(
                self.conn.execute("SELECT COUNT(*) FROM binary_objects").fetchone()[0]
            ),
            "assets": int(self.conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0]),
        }
        return {
            "kb_path": str(self.db_path),
            "kb_kind": self._meta("kb_kind") or "local",
            "counts": counts,
            "storage": self.storage_show(),
            "documents": documents,
        }

    def verify(self) -> dict[str, Any]:
        issues: list[str] = []
        try:
            integrity = self.conn.execute("PRAGMA integrity_check").fetchall()
            for row in integrity:
                value = str(row[0])
                if value != "ok":
                    issues.append(f"integrity_check: {value}")
            foreign = self.conn.execute("PRAGMA foreign_key_check").fetchall()
            if foreign:
                issues.append(f"foreign_key_check: {len(foreign)} violation(s)")
        except sqlite3.Error as exc:
            issues.append(f"sqlite error: {exc}")
        try:
            self.conn.execute("INSERT INTO chunks_fts(chunks_fts) VALUES ('integrity-check')")
        except sqlite3.Error as exc:
            issues.append(f"fts integrity: {exc}")
        for row in self.conn.execute("SELECT * FROM text_objects ORDER BY sha256"):
            sha = str(row["sha256"])
            try:
                if row["storage_kind"] == "embedded":
                    text = str(row["text_content"])
                else:
                    data = self.storage.read(str(row["uri"]))
                    if sha256_bytes(data) != sha:
                        issues.append(f"text object hash mismatch: {sha}")
                        continue
                    text = data.decode("utf-8")
                if sha256_text(text) != sha:
                    issues.append(f"text object hash mismatch: {sha}")
                if len(text) != int(row["chars"]):
                    issues.append(f"text object chars mismatch: {sha}")
                if len(text.encode("utf-8")) != int(row["bytes"]):
                    issues.append(f"text object bytes mismatch: {sha}")
            except (KnowdexError, UnicodeDecodeError) as exc:
                issues.append(f"text object {sha}: {exc}")
        for row in self.conn.execute("SELECT * FROM binary_objects ORDER BY sha256"):
            sha = str(row["sha256"])
            try:
                if row["storage_kind"] == "embedded":
                    data = bytes(row["blob_content"])
                else:
                    data = self.storage.read(str(row["uri"]))
                if sha256_bytes(data) != sha:
                    issues.append(f"binary object hash mismatch: {sha}")
                if len(data) != int(row["size_bytes"]):
                    issues.append(f"binary object size mismatch: {sha}")
            except KnowdexError as exc:
                issues.append(f"binary object {sha}: {exc}")
        for row in self.conn.execute("SELECT * FROM chunks WHERE line_start > line_end"):
            issues.append(f"chunk line range mismatch: {row['id']}")
        return {"ok": not issues, "issues": issues}

    def export_portable(
        self,
        destination: str | Path,
        *,
        include_assets: bool = True,
        force: bool = False,
    ) -> dict[str, Any]:
        dest = Path(destination).expanduser()
        if dest.exists():
            if not force:
                raise UsageError(f"destination already exists: {dest}", hint="use --force")
            if dest.is_file():
                dest.unlink()
        dest.parent.mkdir(parents=True, exist_ok=True)
        portable_policy = StoragePolicy(
            content_mode="embedded",
            content_max_chars=self.get_policy().content_max_chars,
            assets_mode="embedded" if include_assets else "external",
            assets_max_bytes=self.get_policy().assets_max_bytes,
        )
        portable = KnowledgeStore.initialize(
            dest.parent, db_path=dest, kb_kind="portable", policy=portable_policy
        )
        documents_count = 0
        chunks_count = 0
        assets_count = 0
        try:
            with portable.conn:
                portable._set_meta("portable_assets", "true" if include_assets else "false")
                portable._set_meta("exported_at", _now())
                rows = self.conn.execute("SELECT * FROM documents ORDER BY id").fetchall()
                for row in rows:
                    text = self.read_text_object(str(row["content_sha256"]))
                    content_sha = str(row["content_sha256"])
                    portable._store_text_object(content_sha, text, str(row["content_format"]))
                    asset_rows = self.conn.execute(
                        "SELECT * FROM assets WHERE document_id = ? ORDER BY rel_path",
                        (int(row["id"]),),
                    ).fetchall()
                    copied_assets: list[tuple[str, str, str | None]] = []
                    if include_assets:
                        for asset in asset_rows:
                            data = self.read_binary_object(str(asset["sha256"]))
                            portable._store_binary_object(
                                str(asset["sha256"]), data, asset["media_type"]
                            )
                            copied_assets.append(
                                (
                                    str(asset["rel_path"]),
                                    str(asset["sha256"]),
                                    asset["media_type"],
                                )
                            )
                    assets_hash = (
                        assets_digest([(rel, sha) for rel, sha, _ in copied_assets])
                        if include_assets
                        else str(row["assets_hash"] or assets_digest([]))
                    )
                    cursor = portable.conn.execute(
                        "INSERT INTO documents(rel_path, source_uri, source_state, source_sha256, "
                        "size, mtime_ns, parser_name, parser_version, parser_config_hash, "
                        "content_format, content_sha256, normalizer_name, normalizer_version, "
                        "locators_json, outline_json, title, warnings_json, losses_json, "
                        "assets_hash, indexed_at, status) " + PORTABLE_VALUES_SQL,
                        (
                            row["rel_path"],
                            row["source_sha256"],
                            row["size"],
                            row["mtime_ns"],
                            row["parser_name"],
                            row["parser_version"],
                            row["parser_config_hash"],
                            row["content_format"],
                            content_sha,
                            row["normalizer_name"],
                            row["normalizer_version"],
                            row["locators_json"],
                            row["outline_json"],
                            row["title"],
                            row["warnings_json"],
                            row["losses_json"],
                            assets_hash,
                            row["indexed_at"],
                            row["status"],
                        ),
                    )
                    new_doc_id = int(cursor.lastrowid or 0)
                    for rel, sha, media_type in copied_assets:
                        portable.conn.execute(
                            "INSERT INTO assets(document_id, rel_path, sha256, media_type) "
                            "VALUES (?, ?, ?, ?)",
                            (new_doc_id, rel, sha, media_type),
                        )
                        assets_count += 1
                    chunk_rows = self.conn.execute(
                        "SELECT * FROM chunks WHERE document_id = ? ORDER BY ordinal",
                        (int(row["id"]),),
                    ).fetchall()
                    for chunk in chunk_rows:
                        chunk_cursor = portable.conn.execute(
                            "INSERT INTO chunks(document_id, ordinal, kind, heading, heading_path, "
                            "page, slide, sheet, line_start, line_end, chunk_sha256, text) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (
                                new_doc_id,
                                chunk["ordinal"],
                                chunk["kind"],
                                chunk["heading"],
                                chunk["heading_path"],
                                chunk["page"],
                                chunk["slide"],
                                chunk["sheet"],
                                chunk["line_start"],
                                chunk["line_end"],
                                chunk["chunk_sha256"],
                                chunk["text"],
                            ),
                        )
                        portable.search_backend.index_chunk(
                            portable.conn,
                            int(chunk_cursor.lastrowid or 0),
                            chunk["heading"],
                            str(chunk["text"]),
                        )
                        chunks_count += 1
                    documents_count += 1
            result: dict[str, Any] = {
                "destination": str(dest.resolve()),
                "documents": documents_count,
                "chunks": chunks_count,
                "assets": assets_count,
                "assets_included": include_assets,
            }
        except Exception:
            portable.close()
            if dest.exists():
                dest.unlink()
            raise
        else:
            portable.close()
            return result

    def import_portable(
        self,
        source: str | Path,
        *,
        on_conflict: str = "skip",
    ) -> dict[str, int]:
        if on_conflict not in {"skip", "replace"}:
            raise UsageError("--on-conflict must be skip or replace")
        portable = KnowledgeStore.open(source, read_only=True)
        added = updated = skipped = 0
        try:
            rows = portable.conn.execute("SELECT * FROM documents ORDER BY rel_path").fetchall()
            for row in rows:
                rel_path = str(row["rel_path"])
                existing = self.conn.execute(
                    "SELECT id, source_sha256 FROM documents WHERE rel_path = ?", (rel_path,)
                ).fetchone()
                if existing is not None:
                    if str(existing["source_sha256"]) == str(row["source_sha256"]):
                        skipped += 1
                        continue
                    if on_conflict == "skip":
                        skipped += 1
                        continue
                    self._delete_document(int(existing["id"]))
                    updated += 1
                else:
                    added += 1
                text = portable.read_text_object(str(row["content_sha256"]))
                content_sha = str(row["content_sha256"])
                asset_rows = portable.conn.execute(
                    "SELECT * FROM assets WHERE document_id = ? ORDER BY rel_path",
                    (int(row["id"]),),
                ).fetchall()
                with self.conn:
                    self._store_text_object(content_sha, text, str(row["content_format"]))
                    cursor = self.conn.execute(
                        "INSERT INTO documents(rel_path, source_uri, source_state, source_sha256, "
                        "size, mtime_ns, parser_name, parser_version, parser_config_hash, "
                        "content_format, content_sha256, normalizer_name, normalizer_version, "
                        "locators_json, outline_json, title, warnings_json, losses_json, "
                        "assets_hash, indexed_at, status) " + PORTABLE_VALUES_SQL,
                        (
                            rel_path,
                            row["source_sha256"],
                            row["size"],
                            row["mtime_ns"],
                            row["parser_name"],
                            row["parser_version"],
                            row["parser_config_hash"],
                            row["content_format"],
                            content_sha,
                            row["normalizer_name"],
                            row["normalizer_version"],
                            row["locators_json"],
                            row["outline_json"],
                            row["title"],
                            row["warnings_json"],
                            row["losses_json"],
                            row["assets_hash"],
                            row["indexed_at"],
                            row["status"],
                        ),
                    )
                    new_doc_id = int(cursor.lastrowid or 0)
                    for asset in asset_rows:
                        asset_sha = str(asset["sha256"])
                        data = portable.read_binary_object(asset_sha)
                        self._store_binary_object(asset_sha, data, asset["media_type"])
                        self.conn.execute(
                            "INSERT INTO assets(document_id, rel_path, sha256, media_type) "
                            "VALUES (?, ?, ?, ?)",
                            (new_doc_id, asset["rel_path"], asset_sha, asset["media_type"]),
                        )
                    chunk_rows = portable.conn.execute(
                        "SELECT * FROM chunks WHERE document_id = ? ORDER BY ordinal",
                        (int(row["id"]),),
                    ).fetchall()
                    for chunk in chunk_rows:
                        chunk_cursor = self.conn.execute(
                            "INSERT INTO chunks(document_id, ordinal, kind, heading, heading_path, "
                            "page, slide, sheet, line_start, line_end, chunk_sha256, text) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (
                                new_doc_id,
                                chunk["ordinal"],
                                chunk["kind"],
                                chunk["heading"],
                                chunk["heading_path"],
                                chunk["page"],
                                chunk["slide"],
                                chunk["sheet"],
                                chunk["line_start"],
                                chunk["line_end"],
                                chunk["chunk_sha256"],
                                chunk["text"],
                            ),
                        )
                        self.search_backend.index_chunk(
                            self.conn,
                            int(chunk_cursor.lastrowid or 0),
                            chunk["heading"],
                            str(chunk["text"]),
                        )
            return {"added": added, "updated": updated, "skipped": skipped}
        finally:
            portable.close()
