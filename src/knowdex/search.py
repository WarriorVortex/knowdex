from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from typing import Any, Protocol

from knowdex.errors import CorruptData

TOKEN_RE = re.compile(r"\w+", re.UNICODE)


@dataclass(frozen=True)
class SearchFilters:
    source_prefix: str | None = None
    no_assets: bool = False
    kind: str | None = None


class SearchBackend(Protocol):
    name: str
    version: str

    def index_chunk(
        self, conn: sqlite3.Connection, chunk_id: int, heading: str | None, text: str
    ) -> None: ...

    def delete_document(self, conn: sqlite3.Connection, document_id: int) -> None: ...

    def rebuild(self, conn: sqlite3.Connection) -> None: ...

    def search(
        self,
        conn: sqlite3.Connection,
        query: str,
        filters: SearchFilters,
        limit: int,
    ) -> list[dict[str, Any]]: ...


def build_match_query(query: str) -> str | None:
    tokens = [token for token in TOKEN_RE.findall(query) if token.strip("_")]
    if not tokens:
        return None
    parts: list[str] = []
    for token in tokens:
        escaped = token.replace('"', '""')
        if escaped not in parts:
            parts.append(f'"{escaped}"')
    return " OR ".join(parts)


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class FTS5SearchBackend:
    name = "fts5"
    version = "1"

    def index_chunk(
        self, conn: sqlite3.Connection, chunk_id: int, heading: str | None, text: str
    ) -> None:
        conn.execute(
            "INSERT INTO chunks_fts(rowid, heading, text) VALUES (?, ?, ?)",
            (chunk_id, heading or "", text),
        )

    def delete_document(self, conn: sqlite3.Connection, document_id: int) -> None:
        rows = conn.execute(
            "SELECT id, heading, text FROM chunks WHERE document_id = ? ORDER BY ordinal",
            (document_id,),
        ).fetchall()
        for row in rows:
            conn.execute(
                "INSERT INTO chunks_fts(chunks_fts, rowid, heading, text) "
                "VALUES ('delete', ?, ?, ?)",
                (int(row["id"]), row["heading"] or "", row["text"]),
            )

    def rebuild(self, conn: sqlite3.Connection) -> None:
        conn.execute("INSERT INTO chunks_fts(chunks_fts) VALUES ('rebuild')")

    def search(
        self,
        conn: sqlite3.Connection,
        query: str,
        filters: SearchFilters,
        limit: int,
    ) -> list[dict[str, Any]]:
        match_query = build_match_query(query)
        if match_query is None:
            return []
        clauses = ["chunks_fts MATCH ?"]
        params: list[Any] = [match_query]
        if filters.source_prefix:
            clauses.append("d.rel_path LIKE ? ESCAPE '\\'")
            params.append(_escape_like(filters.source_prefix) + "%")
        if filters.no_assets:
            clauses.append("c.kind <> 'asset_text'")
        if filters.kind:
            clauses.append("c.kind = ?")
            params.append(filters.kind)
        params.append(max(limit, 1))
        sql = (
            "SELECT c.id AS chunk_id, c.document_id, c.ordinal, c.kind, c.heading, "
            "c.heading_path, c.page, c.slide, c.sheet, c.line_start, c.line_end, "
            "d.rel_path AS source, d.title, d.source_state, d.source_uri, "
            "bm25(chunks_fts, 10.0, 1.0) AS rank, "
            "snippet(chunks_fts, 1, '[', ']', '...', 16) AS snippet "
            "FROM chunks_fts JOIN chunks c ON c.id = chunks_fts.rowid "
            "JOIN documents d ON d.id = c.document_id "
            f"WHERE {' AND '.join(clauses)} ORDER BY rank LIMIT ?"
        )
        try:
            rows = conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError as exc:
            raise CorruptData(f"search index error: {exc}") from None
        hits: list[dict[str, Any]] = []
        for row in rows:
            try:
                heading_path = json.loads(row["heading_path"] or "[]")
            except ValueError:
                heading_path = []
            hits.append(
                {
                    "chunk_id": int(row["chunk_id"]),
                    "document_id": int(row["document_id"]),
                    "ordinal": int(row["ordinal"]),
                    "source": str(row["source"]),
                    "title": row["title"],
                    "source_state": str(row["source_state"]),
                    "source_uri": row["source_uri"],
                    "kind": str(row["kind"]),
                    "heading": row["heading"],
                    "heading_path": heading_path if isinstance(heading_path, list) else [],
                    "page": row["page"],
                    "slide": row["slide"],
                    "sheet": row["sheet"],
                    "line_start": int(row["line_start"]),
                    "line_end": int(row["line_end"]),
                    "score": round(-float(row["rank"]), 6),
                    "snippet": str(row["snippet"]),
                }
            )
        return hits


def builtin_search_backend() -> SearchBackend:
    return FTS5SearchBackend()
