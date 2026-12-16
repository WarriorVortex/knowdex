from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from knowdex.contracts import CLI_SCHEMA, DB_SCHEMA
from knowdex.errors import KnowdexError, UsageError, ValidationError
from knowdex.models import StoragePolicy
from knowdex.parsers import parser_listing
from knowdex.store import KnowledgeStore
from knowdex.version import __version__


def _print_json(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _envelope(
    command: str,
    *,
    result: Any,
    ok: bool = True,
    warnings: list[str] | None = None,
    error: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "schema": CLI_SCHEMA,
        "command": command,
        "ok": ok,
        "result": result,
        "warnings": warnings or [],
        "error": error,
    }


def _add_json(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")


def _kb_arg(args: argparse.Namespace) -> Path | None:
    value = getattr(args, "kb", None)
    return Path(value).expanduser() if value else None


def _read_kb_path(args: argparse.Namespace) -> Path:
    kb = _kb_arg(args)
    if kb is not None:
        return kb
    return Path.cwd() / ".knowdex"


def _sync_kb_path(args: argparse.Namespace) -> Path:
    kb = _kb_arg(args)
    if kb is not None:
        return kb
    return Path(args.folder).expanduser().resolve() / ".knowdex"


def _citation(hit: dict[str, Any]) -> str:
    parts = [str(hit["source"])]
    if hit.get("slide") is not None:
        parts.append(f"slide {hit['slide']}")
    if hit.get("page") is not None:
        parts.append(f"page {hit['page']}")
    if hit.get("sheet"):
        parts.append(f"sheet {hit['sheet']}")
    if hit.get("heading"):
        parts.append(str(hit["heading"]))
    parts.append(f"lines {hit['line_start']}-{hit['line_end']}")
    return " | ".join(parts)


def _human_version(result: dict[str, Any]) -> None:
    print(f"knowdex {result['version']} ({result['schema']})")


def _human_parsers(result: dict[str, Any]) -> None:
    for item in result["parsers"]:
        status = "ok" if item["available"] else "missing"
        version = item["version"] or "-"
        print(f"{status:8} {item['name']:12} {version}")


def _human_sync(result: dict[str, Any], warnings: list[str], kb_path: str) -> None:
    stats = result["stats"]
    print(f"synced: {kb_path}")
    print(
        "documents: "
        f"added={stats['added']} updated={stats['updated']} rechunked={stats['rechunked']} "
        f"unchanged={stats['unchanged']} removed={stats['removed']} errors={stats['errors']}"
    )
    for item in warnings:
        print(f"warning: {item}")


def _human_status(result: dict[str, Any]) -> None:
    counts = result["counts"]
    print(f"knowledge base: {result['kb_path']} ({result['kb_kind']})")
    print(
        f"documents={counts['documents']} chunks={counts['chunks']} "
        f"assets={counts['assets']} text_objects={counts['text_objects']} "
        f"binary_objects={counts['binary_objects']}"
    )
    policy = result["storage"]["policy"]
    print(
        f"storage: content={policy['content_mode']} assets={policy['assets_mode']} "
        f"pending={result['storage']['pending']}"
    )
    for doc in result["documents"]:
        print(
            f"{doc['rel_path']} | {doc['content_format']} | {doc['parser_name']} "
            f"{doc['parser_version']} | chunks={doc['chunks']} assets={doc['assets']} "
            f"| {doc['source_state']}"
        )


def _human_search(result: dict[str, Any]) -> None:
    hits = result["hits"]
    if not hits:
        print("no hits")
        return
    for index, hit in enumerate(hits, start=1):
        print(f"{index}. [{hit['score']}] {_citation(hit)}")
        print(f"   {hit['snippet']}")


def _human_show(result: dict[str, Any]) -> None:
    print(f"{result['source']} | {result['parser']['name']} {result['parser']['version']}")
    for chunk in result["chunks"]:
        marker = "*" if chunk["chunk_id"] == result["chunk"]["chunk_id"] else " "
        print(
            f"{marker} #{chunk['ordinal']} [{chunk['chunk_id']}] "
            f"{chunk['heading'] or ''} lines {chunk['line_start']}-{chunk['line_end']}"
        )
        print(chunk["text"])
        print()


def _human_outline(result: dict[str, Any]) -> None:
    print(result["source"])
    for item in result["headings"]:
        indent = "  " * max(int(item["level"]) - 1, 0)
        print(f"{indent}- {item['text']} (line {item['line']})")


def _human_verify(result: dict[str, Any]) -> None:
    if result["ok"]:
        print("verify: ok")
        return
    print("verify: failed")
    for issue in result["issues"]:
        print(f"- {issue}")


def _human_storage(result: dict[str, Any]) -> None:
    policy = result["policy"]
    print(f"content: mode={policy['content_mode']} max_chars={policy['content_max_chars']}")
    print(f"assets: mode={policy['assets_mode']} max_bytes={policy['assets_max_bytes']}")
    print(f"objects: {result['counts']}")
    print(f"pending: {result['pending']}")


def _human_rebalance(result: dict[str, Any]) -> None:
    prefix = "dry-run" if result["dry_run"] else "rebalanced"
    print(
        f"{prefix}: text={result['moved_text']} assets={result['moved_assets']} "
        f"planned={len(result['plan'])}"
    )
    for item in result["plan"]:
        print(f"- {item['kind']} {item['sha256'][:12]} -> {item['to']}")


def _human_gc(result: dict[str, Any]) -> None:
    print(
        f"gc: text_objects={result['text_objects']} binary_objects={result['binary_objects']} "
        f"orphan_files={result['orphan_files']}"
    )


def _human_export(result: dict[str, Any]) -> None:
    print(
        f"exported: {result['destination']} documents={result['documents']} "
        f"chunks={result['chunks']} assets={result['assets']}"
    )


def _human_import(result: dict[str, Any]) -> None:
    print(
        f"imported: added={result['added']} updated={result['updated']} skipped={result['skipped']}"
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="knowdex",
        description="Local, hash-addressed knowledge base for document collections",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    version_parser = sub.add_parser("version", help="show version")
    _add_json(version_parser)

    parsers_parser = sub.add_parser("parsers", help="list document parsers")
    _add_json(parsers_parser)

    init_parser = sub.add_parser("init", help="initialize a knowledge base")
    init_parser.add_argument("folder", nargs="?", default=".")
    init_parser.add_argument("--kb", metavar="DIR")
    init_parser.add_argument(
        "--content-mode", choices=("embedded", "external", "hybrid"), default="embedded"
    )
    init_parser.add_argument("--content-max-chars", type=int, default=200000)
    init_parser.add_argument(
        "--assets-mode", choices=("embedded", "external", "hybrid"), default="external"
    )
    init_parser.add_argument("--assets-max-bytes", type=int, default=65536)
    _add_json(init_parser)

    sync_parser = sub.add_parser("sync", help="incrementally index a folder")
    sync_parser.add_argument("folder")
    sync_parser.add_argument("--kb", metavar="DIR")
    sync_parser.add_argument("--parser", default="auto", metavar="NAME|PATH.py:Class")
    sync_parser.add_argument(
        "--images",
        choices=("all", "hybrid", "none"),
        default=None,
        help="image extraction mode: all, hybrid (default) or none",
    )
    sync_parser.add_argument("--no-assets", action="store_true", help="alias for --images none")
    _add_json(sync_parser)

    status_parser = sub.add_parser("status", help="show knowledge base status")
    status_parser.add_argument("--kb", metavar="PATH")
    _add_json(status_parser)

    search_parser = sub.add_parser("search", help="search the knowledge base")
    search_parser.add_argument("query")
    search_parser.add_argument("--kb", metavar="PATH")
    search_parser.add_argument("--limit", type=int, default=8)
    search_parser.add_argument("--source", metavar="PREFIX")
    search_parser.add_argument("--no-assets", action="store_true")
    search_parser.add_argument("--kind", metavar="KIND")
    search_parser.add_argument(
        "--cite",
        default="auto",
        metavar="MODE",
        help="citation locator: auto or comma-separated page,slide,sheet,heading,lines",
    )
    _add_json(search_parser)

    show_parser = sub.add_parser("show", help="show a chunk with neighbors")
    show_parser.add_argument("chunk_id", type=int)
    show_parser.add_argument("--kb", metavar="PATH")
    show_parser.add_argument("--around", type=int, default=1)
    show_parser.add_argument(
        "--cite",
        default="auto",
        metavar="MODE",
        help="citation locator: auto or comma-separated page,slide,sheet,heading,lines",
    )
    _add_json(show_parser)

    outline_parser = sub.add_parser("outline", help="show document headings")
    outline_parser.add_argument("source")
    outline_parser.add_argument("--kb", metavar="PATH")
    _add_json(outline_parser)

    verify_parser = sub.add_parser("verify", help="verify hashes and database integrity")
    verify_parser.add_argument("--kb", metavar="PATH")
    _add_json(verify_parser)

    storage_parser = sub.add_parser("storage", help="storage policy and rebalancing")
    storage_sub = storage_parser.add_subparsers(dest="storage_command", required=True)
    storage_show_parser = storage_sub.add_parser("show")
    storage_show_parser.add_argument("--kb", metavar="PATH")
    _add_json(storage_show_parser)
    storage_set_parser = storage_sub.add_parser("set")
    storage_set_parser.add_argument("--kb", metavar="PATH")
    storage_set_parser.add_argument("--content", choices=("embedded", "external", "hybrid"))
    storage_set_parser.add_argument("--content-max-chars", type=int)
    storage_set_parser.add_argument("--assets", choices=("embedded", "external", "hybrid"))
    storage_set_parser.add_argument("--assets-max-bytes", type=int)
    _add_json(storage_set_parser)
    storage_rebalance_parser = storage_sub.add_parser("rebalance")
    storage_rebalance_parser.add_argument("--kb", metavar="PATH")
    storage_rebalance_parser.add_argument("--dry-run", action="store_true")
    _add_json(storage_rebalance_parser)

    gc_parser = sub.add_parser("gc", help="remove unreferenced objects and orphan files")
    gc_parser.add_argument("--kb", metavar="PATH")
    _add_json(gc_parser)

    export_parser = sub.add_parser("export", help="create a portable .knowdex snapshot")
    export_parser.add_argument("destination")
    export_parser.add_argument("--kb", metavar="PATH")
    export_parser.add_argument("--assets", choices=("embed", "omit"), default="embed")
    export_parser.add_argument("--force", action="store_true")
    _add_json(export_parser)

    import_parser = sub.add_parser("import", help="import a portable .knowdex snapshot")
    import_parser.add_argument("source")
    import_parser.add_argument("--kb", metavar="DIR")
    import_parser.add_argument("--on-conflict", choices=("skip", "replace"), default="skip")
    _add_json(import_parser)

    return parser


def _open_read_store(args: argparse.Namespace) -> KnowledgeStore:
    return KnowledgeStore.open(_read_kb_path(args))


def _run(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    command = args.command
    result: dict[str, Any]
    if command == "version":
        result = {"version": __version__, "schema": DB_SCHEMA}
        if args.json:
            _print_json(_envelope("version", result=result))
        else:
            _human_version(result)
        return result, 0
    if command == "parsers":
        result = {"parsers": parser_listing()}
        if args.json:
            _print_json(_envelope("parsers", result=result))
        else:
            _human_parsers(result)
        return result, 0
    if command == "init":
        kb_root = _kb_arg(args) or (Path(args.folder).expanduser().resolve() / ".knowdex")
        policy = StoragePolicy(
            content_mode=args.content_mode,
            content_max_chars=args.content_max_chars,
            assets_mode=args.assets_mode,
            assets_max_bytes=args.assets_max_bytes,
        )
        with KnowledgeStore.initialize(kb_root, policy=policy) as store:
            result = {
                "kb_path": str(store.db_path),
                "root": str(store.root),
                "storage": store.storage_show(),
            }
            if args.json:
                _print_json(_envelope("init", result=result))
            else:
                print(f"initialized: {store.db_path}")
        return result, 0
    if command == "sync":
        if args.no_assets and args.images is not None and args.images != "none":
            raise UsageError("cannot combine --no-assets with --images " + args.images)
        images_mode = (
            args.images if args.images is not None else ("none" if args.no_assets else "hybrid")
        )
        kb_path = _sync_kb_path(args)
        if kb_path.is_file() or (kb_path.suffix == ".knowdex" and not kb_path.is_dir()):
            with KnowledgeStore.open(kb_path) as store:
                stats, warnings = store.sync(args.folder, parser=args.parser, images=images_mode)
                kb_display = str(store.db_path)
        else:
            with KnowledgeStore.initialize(kb_path) as store:
                stats, warnings = store.sync(args.folder, parser=args.parser, images=images_mode)
                kb_display = str(store.db_path)
        result = {"kb_path": kb_display, "stats": stats.as_dict(), "warnings": warnings}
        exit_code = 3 if warnings else 0
        if args.json:
            _print_json(_envelope("sync", result=result, warnings=warnings))
        else:
            _human_sync(result, warnings, kb_display)
        return result, exit_code
    if command == "status":
        with _open_read_store(args) as store:
            result = store.status()
        if args.json:
            _print_json(_envelope("status", result=result))
        else:
            _human_status(result)
        return result, 0
    if command == "search":
        with _open_read_store(args) as store:
            hits = store.search(
                args.query,
                limit=args.limit,
                source_prefix=args.source,
                no_assets=args.no_assets,
                kind=args.kind,
                citation=args.cite,
            )
        result = {"query": args.query, "hits": hits}
        if args.json:
            _print_json(_envelope("search", result=result))
        else:
            _human_search(result)
        return result, 0
    if command == "show":
        with _open_read_store(args) as store:
            result = store.show(args.chunk_id, around=args.around, citation=args.cite)
        if args.json:
            _print_json(_envelope("show", result=result))
        else:
            _human_show(result)
        return result, 0
    if command == "outline":
        with _open_read_store(args) as store:
            result = store.outline(args.source)
        if args.json:
            _print_json(_envelope("outline", result=result))
        else:
            _human_outline(result)
        return result, 0
    if command == "verify":
        with _open_read_store(args) as store:
            result = store.verify()
        if result["ok"]:
            if args.json:
                _print_json(_envelope("verify", result=result))
            else:
                _human_verify(result)
            return result, 0
        error = {
            "code": ValidationError.code,
            "message": "verification failed",
            "hint": "run knowdex verify for details or re-sync the source documents",
        }
        if args.json:
            _print_json(_envelope("verify", result=result, ok=False, error=error))
        else:
            _human_verify(result)
        return result, 6
    if command == "storage":
        if args.storage_command == "show":
            with _open_read_store(args) as store:
                result = store.storage_show()
            if args.json:
                _print_json(_envelope("storage show", result=result))
            else:
                _human_storage(result)
            return result, 0
        if args.storage_command == "set":
            with _open_read_store(args) as store:
                current = store.get_policy()
                policy = StoragePolicy(
                    content_mode=args.content if args.content is not None else current.content_mode,
                    content_max_chars=(
                        args.content_max_chars
                        if args.content_max_chars is not None
                        else current.content_max_chars
                    ),
                    assets_mode=args.assets if args.assets is not None else current.assets_mode,
                    assets_max_bytes=(
                        args.assets_max_bytes
                        if args.assets_max_bytes is not None
                        else current.assets_max_bytes
                    ),
                )
                result = store.set_policy(policy)
            if args.json:
                _print_json(_envelope("storage set", result=result))
            else:
                _human_storage(result)
            return result, 0
        with _open_read_store(args) as store:
            result = store.rebalance(dry_run=args.dry_run)
        if args.json:
            _print_json(_envelope("storage rebalance", result=result))
        else:
            _human_rebalance(result)
        return result, 0
    if command == "gc":
        with _open_read_store(args) as store:
            result = store.gc()
        if args.json:
            _print_json(_envelope("gc", result=result))
        else:
            _human_gc(result)
        return result, 0
    if command == "export":
        with _open_read_store(args) as store:
            result = store.export_portable(
                args.destination,
                include_assets=args.assets == "embed",
                force=args.force,
            )
        if args.json:
            _print_json(_envelope("export", result=result))
        else:
            _human_export(result)
        return result, 0
    if command == "import":
        kb_root = _kb_arg(args) or (Path.cwd() / ".knowdex")
        if kb_root.is_file() or kb_root.suffix == ".knowdex":
            raise UsageError("import target must be a knowledge base directory")
        with KnowledgeStore.initialize(kb_root) as store:
            result = store.import_portable(args.source, on_conflict=args.on_conflict)
        if args.json:
            _print_json(_envelope("import", result=result))
        else:
            _human_import(result)
        return result, 0
    raise UsageError(f"unknown command: {command}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    command = str(getattr(args, "command", "knowdex"))
    try:
        _, code = _run(args)
        return code
    except KnowdexError as exc:
        if getattr(args, "json", False):
            _print_json(
                _envelope(
                    command,
                    result=None,
                    ok=False,
                    error={"code": exc.code, "message": exc.message, "hint": exc.hint},
                )
            )
        else:
            print(f"error: {exc.message}", file=sys.stderr)
            if exc.hint:
                print(f"hint: {exc.hint}", file=sys.stderr)
        return int(exc.exit_code)
    except KeyboardInterrupt:
        return 130
