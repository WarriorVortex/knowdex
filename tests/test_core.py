from __future__ import annotations

import sqlite3
import textwrap
from pathlib import Path
from typing import Any

import pytest

from knowdex.citations import parse_citation_spec
from knowdex.errors import CorruptData, NotFound, ParserError, ParserUnavailable, UsageError
from knowdex.hashing import assets_digest, sha256_bytes, sha256_file, sha256_text
from knowdex.models import Locator, ParseRequest, StoragePolicy
from knowdex.normalizers import MarkdownNormalizer, get_normalizer
from knowdex.parsers import DocmuxParser, MarkdownParser, get_parser, parser_listing
from knowdex.store import KnowledgeStore


def write_text(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def make_store(tmp_path: Path, policy: StoragePolicy | None = None) -> KnowledgeStore:
    return KnowledgeStore.initialize(tmp_path / ".knowdex", policy=policy)


def test_hashing_helpers(tmp_path: Path) -> None:
    path = tmp_path / "sample.bin"
    path.write_bytes(b"abc")
    assert sha256_bytes(b"abc") == sha256_file(path)
    assert sha256_text("abc") == sha256_bytes(b"abc")
    digest = assets_digest([("assets/a.png", "11"), ("assets/b.png", "22")])
    assert digest == assets_digest([("assets/b.png", "22"), ("assets/a.png", "11")])


def test_normalizer_headings_chunks_and_ignores_fences_and_images() -> None:
    text = textwrap.dedent(
        """\
        # Title

        Intro paragraph.

        ## Section

        ![image](assets/x.png)

        Body line one.
        Body line two.

        ```
        # not a heading
        code
        ```
        """
    )
    result = MarkdownNormalizer().normalize(text, None)
    assert result.title == "Title"
    assert [heading.text for heading in result.headings] == ["Title", "Section"]
    assert len(result.chunks) == 2
    first = result.chunks[0]
    assert first.heading == "Title"
    assert first.heading_path == ("Title",)
    assert first.text == "Intro paragraph."
    assert (first.line_start, first.line_end) == (3, 3)
    second = result.chunks[1]
    assert second.heading == "Section"
    assert second.heading_path == ("Title", "Section")
    assert "not a heading" in second.text
    assert second.text.startswith("Body line one.")
    assert (second.line_start, second.line_end) == (9, 15)


def test_normalizer_locators_and_threshold_split() -> None:
    text = "\n".join(["alpha", "beta", "gamma", "delta"]) + "\n"
    locators = (
        Locator(kind="page", index=1, line_start=1, line_end=2),
        Locator(kind="page", index=2, line_start=3, line_end=4),
    )
    result = MarkdownNormalizer().normalize(text, locators)
    assert [(c.page, c.text) for c in result.chunks] == [
        (1, "alpha\nbeta"),
        (2, "gamma\ndelta"),
    ]
    sheet_locator = (Locator(kind="sheet", index=1, line_start=1, line_end=4, name="Лист1"),)
    sheet_result = MarkdownNormalizer().normalize(text, sheet_locator)
    assert sheet_result.chunks[0].sheet == "Лист1"
    slide_locator = (Locator(kind="slide", index=7, line_start=1, line_end=4),)
    slide_result = MarkdownNormalizer().normalize(text, slide_locator)
    assert slide_result.chunks[0].slide == 7


def test_get_normalizer_unknown_raises() -> None:
    with pytest.raises(ParserError, match="no normalizer"):
        get_normalizer("binary-unknown")


def test_markdown_parser_and_parse_request(tmp_path: Path) -> None:
    source = write_text(tmp_path / "doc.md", "# T\n\nBody\r\n")
    out = tmp_path / "out"
    out.mkdir()
    bundle = MarkdownParser().parse(ParseRequest(source=source, out_dir=out))
    assert bundle.format == "markdown"
    assert bundle.entry == "document.md"
    assert bundle.warnings is None
    assert bundle.losses is None
    assert (out / "document.md").read_text(encoding="utf-8") == "# T\n\nBody\n"


def test_get_parser_local_spec(tmp_path: Path) -> None:
    module = tmp_path / "my_parser.py"
    write_text(
        module,
        textwrap.dedent(
            """\
            from pathlib import Path
            from knowdex.models import ParsedBundle, ParseRequest

            class CustomParser:
                name = "custom"
                version = "2"

                def parse(self, request: ParseRequest) -> ParsedBundle:
                    out = request.out_dir / "content.md"
                    out.write_text("# Custom\\n\\nFrom " + request.source.name, encoding="utf-8")
                    return ParsedBundle(
                        directory=request.out_dir, format="markdown", entry="content.md"
                    )

            def create_parser():
                return CustomParser()
            """
        ),
    )
    parser = get_parser(f"{module}:CustomParser", tmp_path / "a.md")
    assert parser.name == "custom"
    out = tmp_path / "out"
    out.mkdir()
    bundle = parser.parse(ParseRequest(source=tmp_path / "a.md", out_dir=out))
    assert bundle.format == "markdown"
    parser2 = get_parser(f"{module}:create_parser", tmp_path / "a.md")
    assert parser2.name == "custom"
    with pytest.raises(UsageError, match="unknown parser"):
        get_parser("missing-parser", tmp_path / "a.md")


def test_sync_add_update_unchanged_remove_and_search(tmp_path: Path) -> None:
    folder = tmp_path / "materials"
    write_text(folder / "a.md", "# Alpha\n\nQuality costs money.\n")
    write_text(folder / "sub" / "b.md", "# Beta\n\nAnother quality mention.\n")
    with make_store(tmp_path) as store:
        stats, warnings = store.sync(folder)
        assert stats.as_dict() == {
            "added": 2,
            "updated": 0,
            "rechunked": 0,
            "unchanged": 0,
            "removed": 0,
            "errors": 0,
        }
        assert warnings == []
        hits = store.search("quality")
        assert {hit["source"] for hit in hits} == {"a.md", "sub/b.md"}
        source_filtered = store.search("quality", source_prefix="sub/")
        assert [hit["source"] for hit in source_filtered] == ["sub/b.md"]
        stats, warnings = store.sync(folder)
        assert stats.unchanged == 2
        assert warnings == []
        write_text(folder / "a.md", "# Alpha\n\nUpdated body.\n")
        (folder / "sub" / "b.md").unlink()
        stats, warnings = store.sync(folder)
        assert (stats.updated, stats.removed, stats.unchanged) == (1, 1, 0)
        assert store.search("Another") == []
        assert "Updated" in store.search("Updated")[0]["snippet"]
        status = store.status()
        assert status["counts"]["documents"] == 1
        assert status["documents"][0]["rel_path"] == "a.md"
        assert status["documents"][0]["warnings"] is None
        assert status["documents"][0]["losses"] is None
        verify = store.verify()
        assert verify == {"ok": True, "issues": []}


def test_sync_errors_are_reported_without_destroying_old_document(tmp_path: Path) -> None:
    folder = tmp_path / "materials"
    source = write_text(folder / "bad.md", "# Good\n\nContent.\n")
    with make_store(tmp_path) as store:
        stats, warnings = store.sync(folder)
        assert stats.added == 1
        assert warnings == []
        source.write_bytes(b"\xff\xfe\x00broken")
        stats, warnings = store.sync(folder)
        assert stats.errors == 1
        assert len(warnings) == 1
        assert "bad.md" in warnings[0]
        assert store.status()["counts"]["documents"] == 1
        assert store.search("Content")


def test_custom_python_parser_assets_dedup_locators_and_warnings(tmp_path: Path) -> None:
    parser_file = tmp_path / "asset_parser.py"
    write_text(
        parser_file,
        textwrap.dedent(
            """\
            from pathlib import Path
            from knowdex.models import Locator, ParsedBundle, ParseRequest

            IMAGE = b"same-image-bytes"

            class AssetParser:
                name = "asset-parser"
                version = "1"

                def parse(self, request: ParseRequest) -> ParsedBundle:
                    text = "# Doc " + request.source.stem + "\\n\\nBody for " + request.source.stem
                    (request.out_dir / "doc.md").write_text(text, encoding="utf-8")
                    assets = request.out_dir / "assets"
                    assets.mkdir(parents=True, exist_ok=True)
                    (assets / "img.bin").write_bytes(IMAGE)
                    (assets / "other.png").write_bytes(IMAGE + b"-2")
                    return ParsedBundle(
                        directory=request.out_dir,
                        format="markdown",
                        entry="doc.md",
                        assets=("assets/img.bin", "assets/other.png"),
                        locators=(Locator(kind="page", index=1, line_start=1, line_end=10),),
                        warnings=None,
                        losses=None,
                    )
            """
        ),
    )
    folder = tmp_path / "materials"
    write_text(folder / "one.md", "one")
    write_text(folder / "two.md", "two")
    spec = f"{parser_file}:AssetParser"
    with make_store(tmp_path) as store:
        stats, warnings = store.sync(folder, parser=spec)
        assert stats.added == 2
        assert warnings == []
        status = store.status()
        assert status["counts"]["documents"] == 2
        assert status["counts"]["assets"] == 4
        assert status["counts"]["binary_objects"] == 2
        hits = store.search("Body")
        assert len(hits) == 2
        assert all(hit["page"] == 1 for hit in hits)
        assert store.status()["documents"][0]["warnings"] is None
        assert store.status()["documents"][0]["losses"] is None
        assert store.verify()["ok"] is True


def test_sync_without_assets_and_missing_assets_flag(tmp_path: Path) -> None:
    parser_file = tmp_path / "asset_parser2.py"
    write_text(
        parser_file,
        textwrap.dedent(
            """\
            from knowdex.models import ParsedBundle, ParseRequest

            class Parser2:
                name = "parser2"
                version = "1"

                def parse(self, request: ParseRequest) -> ParsedBundle:
                    (request.out_dir / "doc.md").write_text("# T\\n\\nBody text", encoding="utf-8")
                    if request.include_assets:
                        (request.out_dir / "a.bin").write_bytes(b"asset")
                        return ParsedBundle(
                            directory=request.out_dir,
                            format="markdown",
                            entry="doc.md",
                            assets=("a.bin",),
                            warnings=["w1"],
                            losses=[{"code": "x", "severity": "info"}],
                        )
                    return ParsedBundle(
                        directory=request.out_dir,
                        format="markdown",
                        entry="doc.md",
                        assets=(),
                        warnings=["no assets requested"],
                        losses=[],
                    )
            """
        ),
    )
    folder = tmp_path / "materials"
    write_text(folder / "a.md", "x")
    spec = f"{parser_file}:Parser2"
    with make_store(tmp_path) as store:
        stats, warnings = store.sync(folder, parser=spec, include_assets=False)
        assert stats.errors == 0
        assert warnings == []
        assert store.status()["counts"]["assets"] == 0
        doc = store.status()["documents"][0]
        assert doc["warnings"] == 1
        assert doc["losses"] == 0


def test_docmux_parser_fake_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_binary = tmp_path / "docmux.exe"
    fake_binary.write_bytes(b"x")
    monkeypatch.setattr("knowdex.parsers.find_docmux", lambda: fake_binary)

    def fake_run(args: list[str], *, timeout: int = 300) -> Any:
        class Proc:
            def __init__(self, rc: int, out: str, err: str = "") -> None:
                _ = timeout
                self.returncode = rc
                self.stdout = out
                self.stderr = err

        if "version" in args:
            return Proc(0, '{"result": {"version": "9.9.9"}}')
        out_dir = Path(args[args.index("-o") + 1])
        md_path = out_dir / "note.md"
        md_path.write_text("# From docmux\n\nHello", encoding="utf-8")
        assets_dir = out_dir / "assets"
        assets_dir.mkdir()
        (assets_dir / "img.png").write_bytes(b"png")
        manifest = {
            "schema": "docmux/manifest/1",
            "warnings": ["one warning"],
            "losses": [{"code": "x", "severity": "info", "count": 1}],
        }
        manifest_path = out_dir / "manifest.json"
        manifest_path.write_text(__import__("json").dumps(manifest), encoding="utf-8")
        (out_dir / "locators.json").write_text(
            __import__("json").dumps(
                {
                    "schema": "docmux/locators/1",
                    "units": [{"kind": "page", "index": 2, "line_start": 1, "line_end": 3}],
                }
            ),
            encoding="utf-8",
        )
        result = {
            "ok": True,
            "result": {
                "md": str(md_path),
                "manifest": str(manifest_path),
                "assets": ["assets/img.png"],
            },
        }
        return Proc(3, __import__("json").dumps(result))

    monkeypatch.setattr("knowdex.parsers._run_command", fake_run)
    parser = DocmuxParser()
    assert parser.version == "9.9.9"
    source = write_text(tmp_path / "note.md", "ignored")
    out = tmp_path / "out"
    out.mkdir()
    bundle = parser.parse(ParseRequest(source=source, out_dir=out))
    assert bundle.format == "markdown"
    assert bundle.entry == "note.md"
    assert bundle.assets == ("assets/img.png",)
    assert bundle.warnings == ["one warning"]
    assert bundle.losses == [{"code": "x", "severity": "info", "count": 1}]
    assert bundle.locators is not None
    assert bundle.locators[0].index == 2


def test_docmux_parser_missing_and_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("knowdex.parsers.find_docmux", lambda: None)
    parser = DocmuxParser()
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(ParserUnavailable, match="docmux not found"):
        parser.parse(ParseRequest(source=tmp_path / "x.md", out_dir=out))
    fake = tmp_path / "docmux.exe"
    fake.write_bytes(b"x")
    monkeypatch.setattr("knowdex.parsers.find_docmux", lambda: fake)

    def failing_run(args: list[str], *, timeout: int = 300) -> Any:
        class Proc:
            returncode = 5
            stdout = '{"ok": false, "error": {"message": "boom"}}'
            stderr = ""

        return Proc()

    monkeypatch.setattr("knowdex.parsers._run_command", failing_run)
    with pytest.raises(ParserError, match="docmux failed: boom"):
        parser.parse(ParseRequest(source=tmp_path / "x.md", out_dir=out))


def test_parser_listing_contains_builtins() -> None:
    rows = {item["name"]: item for item in parser_listing()}
    assert {"docmux", "markdown", "pandoc", "markitdown"} <= set(rows)
    assert rows["markdown"]["available"] is True


def test_search_show_outline_and_citation_metadata(tmp_path: Path) -> None:
    folder = tmp_path / "materials"
    write_text(
        folder / "lecture.md",
        "# First\n\nIntro alpha.\n\n## Second\n\nQuality beta target.\n\nQuality gamma tail.\n",
    )
    write_text(folder / "other.md", "# Other\n\nUnrelated beta.\n")
    with make_store(tmp_path) as store:
        store.sync(folder)
        hits = store.search("beta")
        assert len(hits) == 2
        target = next(hit for hit in hits if hit["source"] == "lecture.md")
        assert target["heading"] == "Second"
        assert target["heading_path"] == ["First", "Second"]
        assert "[beta]" in target["snippet"]
        shown = store.show(int(target["chunk_id"]), around=1)
        assert shown["source"] == "lecture.md"
        assert len(shown["chunks"]) == 2
        assert (
            "Quality beta target."
            in [c["text"] for c in shown["chunks"] if c["chunk_id"] == target["chunk_id"]][0]
        )
        outline = store.outline("lecture.md")
        assert [item["text"] for item in outline["headings"]] == ["First", "Second"]
        assert store.outline("other.md")["source"] == "other.md"
        with pytest.raises(NotFound):
            store.show(99999)
        with pytest.raises(NotFound):
            store.outline("missing.md")


def test_ambiguous_outline_suffix(tmp_path: Path) -> None:
    folder = tmp_path / "materials"
    write_text(folder / "x" / "note.md", "# A\n\ntext")
    write_text(folder / "y" / "note.md", "# B\n\ntext")
    with make_store(tmp_path) as store:
        store.sync(folder)
        with pytest.raises(UsageError, match="ambiguous source"):
            store.outline("note.md")


def test_storage_modes_thresholds_and_rebalance(tmp_path: Path) -> None:
    parser_file = tmp_path / "storage_parser.py"
    write_text(
        parser_file,
        textwrap.dedent(
            """\
            from knowdex.models import ParsedBundle, ParseRequest

            class StorageParser:
                name = "storage-parser"
                version = "1"

                def parse(self, request: ParseRequest) -> ParsedBundle:
                    body = "# S\\n\\n" + ("x" * 50)
                    (request.out_dir / "doc.md").write_text(body, encoding="utf-8")
                    assets = request.out_dir / "assets"
                    assets.mkdir()
                    (assets / "small.bin").write_bytes(b"small")
                    (assets / "large.bin").write_bytes(b"L" * 100)
                    return ParsedBundle(
                        directory=request.out_dir,
                        format="markdown",
                        entry="doc.md",
                        assets=("assets/small.bin", "assets/large.bin"),
                    )
            """
        ),
    )
    folder = tmp_path / "materials"
    write_text(folder / "a.md", "source")
    spec = f"{parser_file}:StorageParser"
    policy = StoragePolicy(
        content_mode="hybrid",
        content_max_chars=40,
        assets_mode="hybrid",
        assets_max_bytes=10,
    )
    with make_store(tmp_path, policy) as store:
        store.sync(folder, parser=spec)
        shown = store.storage_show()
        assert shown["counts"]["text"] == {"embedded": 0, "external": 1}
        assert shown["counts"]["assets"] == {"embedded": 1, "external": 1}
        assert shown["pending"] == {"text": 0, "assets": 0}
        assert (store.root / "files").exists()
        assert (store.root / "blobs").exists()
        assert store.verify()["ok"] is True
        store.set_policy(
            StoragePolicy(
                content_mode="embedded",
                content_max_chars=0,
                assets_mode="embedded",
                assets_max_bytes=0,
            )
        )
        pending = store.storage_show()["pending"]
        assert pending == {"text": 1, "assets": 1}
        dry = store.rebalance(dry_run=True)
        assert dry["dry_run"] is True
        assert len(dry["plan"]) == 2
        moved = store.rebalance()
        assert (moved["moved_text"], moved["moved_assets"]) == (1, 1)
        after = store.storage_show()
        assert after["counts"]["text"] == {"embedded": 1, "external": 0}
        assert after["counts"]["assets"] == {"embedded": 2, "external": 0}
        assert store.verify()["ok"] is True
        store.set_policy(
            StoragePolicy(
                content_mode="external",
                content_max_chars=1000,
                assets_mode="external",
                assets_max_bytes=1000,
            )
        )
        store.rebalance()
        final = store.storage_show()
        assert final["counts"]["text"] == {"embedded": 0, "external": 1}
        assert final["counts"]["assets"] == {"embedded": 0, "external": 2}
        assert store.verify()["ok"] is True


def test_verify_detects_corruption_and_gc_cleans(tmp_path: Path) -> None:
    with make_store(tmp_path) as store:
        folder = tmp_path / "materials"
        write_text(folder / "a.md", "# T\n\nContent\n")
        store.sync(folder)
        row = store.conn.execute(
            "SELECT uri FROM text_objects WHERE storage_kind = 'external'"
        ).fetchone()
        if row is None:
            store.set_policy(
                StoragePolicy(
                    content_mode="external",
                    content_max_chars=100,
                    assets_mode="external",
                    assets_max_bytes=100,
                )
            )
            store.rebalance()
            row = store.conn.execute(
                "SELECT uri FROM text_objects WHERE storage_kind = 'external'"
            ).fetchone()
        assert row is not None
        target = store.root / str(row["uri"])
        target.write_bytes(b"corrupted")
        result = store.verify()
        assert result["ok"] is False
        assert any("hash mismatch" in issue for issue in result["issues"])
        orphan = store.root / "blobs" / "zz" / "orphan"
        orphan.parent.mkdir(parents=True, exist_ok=True)
        orphan.write_bytes(b"orphan")
        (folder / "a.md").unlink()
        store.sync(folder)
        gc_result = store.gc()
        assert gc_result["orphan_files"] >= 1
        assert not orphan.exists()
        assert store.verify()["ok"] is True


def test_portable_export_import_and_direct_open(tmp_path: Path) -> None:
    source_kb = tmp_path / "source"
    folder = tmp_path / "materials"
    write_text(folder / "a.md", "# Portable\n\nSearchable portable text.\n")
    write_text(folder / "b.txt", "Plain portable appendix.")
    with KnowledgeStore.initialize(source_kb) as store:
        store.sync(folder)
        dest = tmp_path / "exam.knowdex"
        exported = store.export_portable(dest, include_assets=True)
        assert exported["documents"] == 2
        assert exported["chunks"] >= 2
        portable = KnowledgeStore.open(dest)
        try:
            assert portable.status()["kb_kind"] == "portable"
            assert portable.status()["documents"][0]["source_state"] == "portable"
            hits = portable.search("portable")
            assert hits
            assert portable.outline("a.md")["source"] == "a.md"
            assert portable.verify()["ok"] is True
            with pytest.raises(UsageError, match="portable knowledge base is read-only"):
                portable.sync(folder)
        finally:
            portable.close()
        no_assets = tmp_path / "exam-no-assets.knowdex"
        exported_no_assets = store.export_portable(no_assets, include_assets=False)
        assert exported_no_assets["assets"] == 0
        target = tmp_path / "target"
        with KnowledgeStore.initialize(target) as imported_store:
            result = imported_store.import_portable(dest)
            assert result == {"added": 2, "updated": 0, "skipped": 0}
            assert imported_store.search("portable")
            again = imported_store.import_portable(dest)
            assert again == {"added": 0, "updated": 0, "skipped": 2}
            assert imported_store.verify()["ok"] is True


def test_read_text_object_checks_hash_and_errors(tmp_path: Path) -> None:
    with make_store(tmp_path) as store:
        with pytest.raises(CorruptData, match="text object not found"):
            store.read_text_object("0" * 64)
        with pytest.raises(CorruptData, match="binary object not found"):
            store.read_binary_object("0" * 64)


def test_store_schema_rejects_foreign_database(tmp_path: Path) -> None:
    bad = tmp_path / "bad.knowdex"
    conn = sqlite3.connect(bad)
    conn.execute("CREATE TABLE foo (x INTEGER)")
    conn.commit()
    conn.close()
    with pytest.raises(CorruptData, match="not a knowdex database"):
        KnowledgeStore.open(bad)


def test_parse_request_and_models_roundtrip() -> None:
    locator = Locator(kind="slide", index=3, line_start=1, line_end=2, name=None)
    assert locator.to_dict() == {"kind": "slide", "index": 3, "line_start": 1, "line_end": 2}
    policy = StoragePolicy().as_dict()
    assert policy["content_mode"] == "embedded"
    assert policy["assets_mode"] == "external"


def test_citation_modes_and_source_links(tmp_path: Path) -> None:
    parser_file = tmp_path / "cite_parser.py"
    write_text(
        parser_file,
        textwrap.dedent(
            """\
            from knowdex.models import Locator, ParsedBundle, ParseRequest

            class CiteParser:
                name = "cite-parser"
                version = "1"

                def parse(self, request: ParseRequest) -> ParsedBundle:
                    (request.out_dir / "doc.md").write_text(
                        "# Heading\\n\\nCitable body text", encoding="utf-8"
                    )
                    return ParsedBundle(
                        directory=request.out_dir,
                        format="markdown",
                        entry="doc.md",
                        locators=(Locator(kind="page", index=7, line_start=1, line_end=3),),
                    )
            """
        ),
    )
    folder = tmp_path / "materials"
    source = write_text(folder / "lecture.md", "source")
    spec = f"{parser_file}:CiteParser"
    with make_store(tmp_path) as store:
        store.sync(folder, parser=spec)
        hits = store.search("Citable", citation="page")
        assert len(hits) == 1
        hit = hits[0]
        assert hit["source_state"] == "local"
        assert hit["source_available"] is True
        assert hit["source_url"] == source.resolve().as_uri()
        assert hit["citation"] == {
            "source": "lecture.md",
            "url": source.resolve().as_uri(),
            "type": "page",
            "page": 7,
        }
        lines_hit = store.search("Citable", citation="lines")[0]
        assert lines_hit["citation"]["type"] == "lines"
        assert lines_hit["citation"]["line_start"] <= lines_hit["citation"]["line_end"]
        heading_hit = store.search("Citable", citation="heading")[0]
        assert heading_hit["citation"] == {
            "source": "lecture.md",
            "url": source.resolve().as_uri(),
            "type": "heading",
            "heading": "Heading",
        }
        missing_kind = store.search("Citable", citation="slide")[0]
        assert missing_kind["citation"]["type"] is None
        assert missing_kind["citation"]["url"] == source.resolve().as_uri()
        shown = store.show(int(hit["chunk_id"]), citation="page")
        assert shown["citation"]["type"] == "page"
        assert shown["source_url"] == source.resolve().as_uri()
        outline = store.outline("lecture.md")
        assert outline["source_state"] == "local"
        assert outline["source_url"] == source.resolve().as_uri()
        portable = tmp_path / "portable.knowdex"
        store.export_portable(portable)
        with KnowledgeStore.open(portable) as portable_store:
            portable_hits = portable_store.search("Citable")
            assert portable_hits[0]["source_state"] == "portable"
            assert portable_hits[0]["source_available"] is False
            assert portable_hits[0]["source_url"] is None
            assert portable_hits[0]["citation"]["url"] is None
        source.unlink()
        after_delete = store.search("Citable")[0]
        assert after_delete["source_available"] is False
        assert after_delete["source_url"] is None
    with pytest.raises(UsageError, match="invalid --cite"):
        parse_citation_spec("bogus")
    assert parse_citation_spec("page,lines") == ("page", "lines")
    assert parse_citation_spec("auto") == ("page", "slide", "sheet", "heading", "lines")


def test_sync_images_policy_invalidates_parser_cache(tmp_path: Path) -> None:
    parser_file = tmp_path / "images_parser.py"
    write_text(
        parser_file,
        textwrap.dedent(
            """\
            from knowdex.models import ParsedBundle, ParseRequest

            class ImagesParser:
                name = "images-parser"
                version = "1"

                def parse(self, request: ParseRequest) -> ParsedBundle:
                    (request.out_dir / "doc.md").write_text("# Images\\n\\nBody", encoding="utf-8")
                    assets = ()
                    if request.include_assets:
                        assets_dir = request.out_dir / "assets"
                        assets_dir.mkdir()
                        name = f"{request.images}.bin"
                        (assets_dir / name).write_bytes(b"image:" + request.images.encode())
                        assets = (f"assets/{name}",)
                    return ParsedBundle(
                        directory=request.out_dir,
                        format="markdown",
                        entry="doc.md",
                        assets=assets,
                    )
            """
        ),
    )
    folder = tmp_path / "materials"
    write_text(folder / "a.md", "source")
    spec = f"{parser_file}:ImagesParser"
    with make_store(tmp_path) as store:
        stats, warnings = store.sync(folder, parser=spec)
        assert (stats.added, stats.errors, warnings) == (1, 0, [])
        first_hash = store.conn.execute(
            "SELECT parser_config_hash FROM documents WHERE rel_path = 'a.md'"
        ).fetchone()["parser_config_hash"]
        assert first_hash
        assert store.status()["counts"]["assets"] == 1
        stats, _ = store.sync(folder, parser=spec)
        assert stats.unchanged == 1
        stats, _ = store.sync(folder, parser=spec, images="none")
        assert stats.updated == 1
        assert store.status()["counts"]["assets"] == 0
        none_hash = store.conn.execute(
            "SELECT parser_config_hash FROM documents WHERE rel_path = 'a.md'"
        ).fetchone()["parser_config_hash"]
        assert none_hash != first_hash
        stats, _ = store.sync(folder, parser=spec, images="all")
        assert stats.updated == 1
        assert store.status()["counts"]["assets"] == 1
        all_hash = store.conn.execute(
            "SELECT parser_config_hash FROM documents WHERE rel_path = 'a.md'"
        ).fetchone()["parser_config_hash"]
        assert all_hash not in {first_hash, none_hash}
        stats, _ = store.sync(folder, parser=spec, images="all")
        assert stats.unchanged == 1
        with pytest.raises(UsageError, match="unknown images mode"):
            store.sync(folder, parser=spec, images="bogus")


def test_docmux_parser_passes_images_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_binary = tmp_path / "docmux.exe"
    fake_binary.write_bytes(b"x")
    monkeypatch.setattr("knowdex.parsers.find_docmux", lambda: fake_binary)
    calls: list[list[str]] = []

    def fake_run(args: list[str], *, timeout: int = 300) -> Any:
        _ = timeout
        calls.append(list(args))

        class Proc:
            def __init__(self, rc: int, out: str) -> None:
                self.returncode = rc
                self.stdout = out
                self.stderr = ""

        if "version" in args:
            return Proc(0, '{"result": {"version": "0.11.0.dev0"}}')
        out_dir = Path(args[args.index("-o") + 1])
        md_path = out_dir / "doc.md"
        md_path.write_text("# Doc\n\nBody", encoding="utf-8")
        manifest_path = out_dir / "manifest.json"
        manifest_path.write_text('{"warnings": [], "losses": []}', encoding="utf-8")
        result = {"ok": True, "result": {"md": str(md_path), "manifest": str(manifest_path)}}
        return Proc(0, __import__("json").dumps(result))

    monkeypatch.setattr("knowdex.parsers._run_command", fake_run)
    parser = DocmuxParser()
    source = write_text(tmp_path / "doc.md", "x")
    for mode in ("hybrid", "all", "none"):
        out = tmp_path / f"out-{mode}"
        out.mkdir()
        parser.parse(
            ParseRequest(source=source, out_dir=out, images=mode, include_assets=mode != "none")
        )
    read_calls = [call for call in calls if "read" in call]
    assert len(read_calls) == 3
    assert all("--images" in call for call in read_calls)
    modes = [call[call.index("--images") + 1] for call in read_calls]
    assert modes == ["hybrid", "all", "none"]
