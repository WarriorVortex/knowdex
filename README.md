# knowdex

Local, hash-addressed knowledge base for document collections, built for agents.

knowdex parses a folder of documents once, stores the parsed content and chunks
in one SQLite file, and exposes deterministic search, reading and citation tools
for an AI agent. There is no local LLM and no mandatory vector database: the
agent uses `knowdex search` and `knowdex show` and writes the answer itself.

**Status:** pre-1.0 (`0.1.0.dev0`).

## Why knowdex

- **Parse once.** Source files are parsed only when their SHA-256 changes or
  the parser changes.
- **Independent hashes.** knowdex computes source, content, asset and chunk
  hashes itself; it never trusts a parser's hash.
- **Pluggable parsers.** `docmux` is the default; `pandoc`, `markitdown`,
  built-in Markdown and custom Python parsers are supported.
- **Pluggable formats and search.** Parsers return a native bundle; normalizers
  turn it into canonical chunks; search backends index those chunks.
- **Explicit storage policy.** Text and assets can live inside the knowledge
  base (`embedded`), outside it (`external`) or partly both (`hybrid`) with
  character/byte thresholds.
- **Portable snapshots.** Export a self-contained `.knowdex` file without
  source documents and keep searching offline.
- **Zero runtime dependencies.** Python 3.11+ and its bundled SQLite/FTS5 are
  enough for the core.

## Architecture

```text
Source files
    |
    v
Parser (docmux, pandoc, markitdown, markdown, Python plugin)
    |  returns ParsedBundle: format, entry, assets, locators, optional warnings/losses
    v
Normalizer + chunker (markdown/text built in; HTML, JSON or custom plugins later)
    |  returns canonical chunks with headings, pages, slides, sheets and line ranges
    v
KnowledgeStore (SQLite)
    |  objects (embedded/external), documents, assets, chunks, FTS5 index
    v
SearchBackend (FTS5/BM25 default; replaceable)
    |
    v
Python API / CLI / future HTTP and MCP adapters -> agent skill
```

There are four replaceable core contracts:

| Contract | Default | Replacements |
|---|---|---|
| `StorageBackend` | local files | future WebDAV/S3 and other backends |
| `Parser` | `docmux`, `markdown`, `pandoc`, `markitdown` | Python plugins via entry points or `path.py:Class` |
| `Normalizer` | `MarkdownNormalizer` | plugins via entry point `knowdex.normalizers` |
| `SearchBackend` | `FTS5SearchBackend` | future trigram, embeddings, hybrid backends |

The SQLite schema and API facade are the stable core. A search backend change
only rebuilds the derived index; a normalizer change only re-chunks cached text;
a parser change re-parses affected documents.

## Installation

```powershell
git clone <repository-url> knowdex
cd knowdex
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -e .
```

Optional extras:

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[markitdown]"
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

`docmux` is optional but recommended for PDF, DOCX, PPTX, XLSX, ODT, RTF, EPUB
and HTML parsing. Install it and make sure `docmux` or `KNOWDEX_DOCMUX` points
to the executable. `pandoc` is used when explicitly selected with
`--parser pandoc`. `markitdown` requires the `[markitdown]` extra.

```powershell
knowdex version
knowdex parsers --json
```

## Quick start

```powershell
# Index a folder. By default the database is created in FOLDER/.knowdex.
knowdex sync "C:\study\materials" --json

# Inspect and search the base (from anywhere, pass the same .knowdex path)
knowdex status --kb "C:\study\materials\.knowdex" --json
knowdex search "cost of poor software quality" --kb "C:\study\materials\.knowdex" --limit 8 --json
knowdex show 42 --kb "C:\study\materials\.knowdex" --around 1 --json
knowdex outline "lecture-4.pdf" --kb "C:\study\materials\.knowdex" --json

# Integrity and maintenance
knowdex verify --kb "C:\study\materials\.knowdex" --json
knowdex gc --kb "C:\study\materials\.knowdex" --json
```

Default paths:

- `knowdex sync FOLDER` without `--kb` uses `FOLDER/.knowdex`.
- `knowdex init [FOLDER]` without `--kb` uses `FOLDER/.knowdex` (current directory by default).
- `status`, `search`, `show`, `outline`, `verify`, `storage`, `gc`, `export` use `./.knowdex` unless `--kb PATH` is given.
- `--kb` may point to the `.knowdex/` directory or directly to a portable `.knowdex`
  file for read-only commands; directories are checked first.

Exit codes: `0` success, `2` usage error, `3` completed with warnings/errors,
`4` missing dependency, `5` corrupt or unreadable data, `6` verification failed.

## Commands

| Command | Purpose |
|---|---|
| `knowdex version [--json]` | Package version and database schema |
| `knowdex parsers [--json]` | List built-in and installed parsers |
| `knowdex init [FOLDER] [--kb DIR]` | Initialize `.knowdex/kb.sqlite` and storage policy |
| `knowdex sync FOLDER [--kb DIR] [--parser SPEC] [--no-assets]` | Incrementally index a folder |
| `knowdex status [--kb PATH]` | Counts, storage policy and indexed documents |
| `knowdex search QUERY [--kb PATH] [--limit N] [--source PREFIX] [--no-assets] [--kind KIND] [--cite MODE]` | BM25 search over chunks |
| `knowdex show CHUNK_ID [--kb PATH] [--around N] [--cite MODE]` | Show a chunk with neighboring chunks |
| `knowdex outline SOURCE [--kb PATH]` | Show headings of a document |
| `knowdex verify [--kb PATH]` | Check SQLite, FTS, hashes and object counts |
| `knowdex storage show/set/rebalance [--kb PATH]` | Inspect or change storage policy and rebalance objects |
| `knowdex gc [--kb PATH]` | Remove unreferenced objects and orphan files |
| `knowdex export DEST [--kb PATH] [--assets embed\|omit] [--force]` | Create a portable `.knowdex` snapshot |
| `knowdex import SRC [--kb DIR] [--on-conflict skip\|replace]` | Import a portable snapshot |

Search and show accept `--cite` to select the citation locator:

- `auto` (default): priority `page, slide, sheet, heading, lines`;
- a single kind (`page`, `slide`, `sheet`, `heading`, `lines`) or a
  comma-separated priority list such as `page,heading,lines`.

Each hit and `show` result includes a `citation` object like
`{"source": "...", "url": "file:///...", "type": "page", "page": 4}` and source
fields `source_state`, `source_uri`, `source_url`, `source_available`.
`source_state` is `local` for documents linked to a source folder and
`portable` for imported or `.knowdex` documents; `source_url` is a `file://`
URI only when the source is local and still exists. `outline` and `status`
also report the document `source_state` (`status`) / `source_url` (`outline`).

All commands support `--json`. The JSON envelope is:

```json
{
  "schema": "knowdex/cli/1",
  "command": "search",
  "ok": true,
  "result": {"query": "...", "hits": []},
  "warnings": [],
  "error": null
}
```

## Image extraction modes

`knowdex sync --images MODE` forwards the extraction policy to the parser:

- `hybrid` (default): parser extracts content images including image-only pages
  and unique full-page images, skipping only repeated full-page backgrounds
  (`docmux` records `images.background`); `--no-assets` is an alias for `none`;
- `all`: extract every image object, including backgrounds and full-page scans;
- `none`: do not extract images (`images.disabled`).

The mode is part of the parser cache key (`parser_config_hash`): changing
`--images` causes affected local documents to be re-parsed on `sync`.
Portable/imported documents have no source files and cannot gain new assets
until re-imported from a local source.

## Incremental sync and hashing

For every supported source file knowdex computes `source_sha256` itself before
parsing. A document is skipped only when all of these match the stored record:

- `source_sha256`;
- `parser_name`;
- `parser_version`.

When a normalizer name or version changes, only chunks are rebuilt from the
stored text; the parser is not invoked. A removed local file removes its
document, chunks and asset links; unreferenced objects are garbage-collected.
`sync` never touches imported portable documents (`source_state = "portable"`).
Errors on individual files are reported in `warnings`/`errors` and exit code
`3`; existing records for failed files are preserved.

Parser results include `warnings` and `losses` as optional values. `null` means
the parser does not provide that kind of information; `[]` means the parser
supports it and found nothing.

## Storage policy

```powershell
knowdex storage show --kb .knowdex --json
knowdex storage set --kb .knowdex --content hybrid --content-max-chars 200000 `
                    --assets hybrid --assets-max-bytes 65536 --json
knowdex storage rebalance --kb .knowdex --dry-run --json
knowdex storage rebalance --kb .knowdex --json
```

| Mode | Text/Markdown | Assets (images/media) |
|---|---|---|
| `embedded` | inside SQLite (`text_objects.text_content`) | BLOB in SQLite (`binary_objects.blob_content`) |
| `external` | files under `.knowdex/files/<sha>/` | files under `.knowdex/blobs/<sha>/` |
| `hybrid` | `<= content_max_chars` embedded, else external | `<= assets_max_bytes` embedded, else external |

Defaults: `content_mode=embedded`, `content_max_chars=200000`,
`assets_mode=external`, `assets_max_bytes=65536`.

Content is content-addressed by SHA-256, so identical text or images are
deduplicated. Changing the policy affects new objects immediately; existing
objects are moved explicitly by `storage rebalance` after verifying hashes.
`storage show` reports how many objects do not match the current policy yet.
`verify` checks missing or modified external files and inline hash/length
constraints.

## Parsers

### Built-in parsers

- `docmux` (default): calls `docmux read SRC -o OUT --json`; reads Markdown,
  `manifest.json` and optional `locators.json` (`docmux/locators/1`). Supports
  warnings and losses. Set `KNOWDEX_DOCMUX` to override the executable.
- `markdown`: normalizes `.md`, `.markdown`, `.txt` to UTF-8.
- `pandoc`: calls `pandoc SRC -t gfm --wrap=none`; supports `--extract-media`.
  `warnings`/`losses` are `null`.
- `markitdown`: uses the optional `markitdown` package; `warnings`/`losses` are
  `null`.

`--parser auto` selects `markdown` for text files, otherwise `docmux` if
available, otherwise `pandoc`.

### Custom Python parsers

A parser is any class or factory with `name`, `version` and a `parse(request)`
method returning `ParsedBundle`:

```python
from knowdex.models import Locator, ParsedBundle, ParseRequest


class MyParser:
    name = "my-parser"
    version = "1"

    def parse(self, request: ParseRequest) -> ParsedBundle:
        text = convert_somehow(request.source)
        (request.out_dir / "document.md").write_text(text, encoding="utf-8")
        return ParsedBundle(
            directory=request.out_dir,
            format="markdown",
            entry="document.md",
            assets=(),
            locators=(Locator(kind="page", index=1, line_start=1, line_end=10),),
            warnings=None,
            losses=None,
        )
```

Use it directly or in a config:

```powershell
knowdex sync materials --parser "C:\path\my_parser.py:MyParser" --json
```

Installed Python packages can expose parsers through the
`knowdex.parsers` entry point group. Normalizers are discovered through
`knowdex.normalizers`; a normalizer must provide `name`, `version`, `formats`
and `normalize(text, locators) -> NormalizedDocument`.

## Portable snapshots

`knowdex export exam.knowdex` creates a single SQLite-backed portable file with
all parsed text, chunks, metadata, headings and locators. Source documents are
never included. `--assets embed` (default) also embeds images/media as BLOBs;
`--assets omit` keeps the snapshot small and searchable but without images.

```powershell
knowdex export exam.knowdex --kb .knowdex --assets embed --json
knowdex search "exam question" --kb exam.knowdex --json
knowdex import exam.knowdex --kb .knowdex-new --json
```

Portable documents have `source_state = "portable"`, `source_uri = NULL` and
are read-only for `sync`. `import` copies them into a local knowledge base
(respecting the target storage policy); conflicts are handled by
`--on-conflict skip` (default) or `replace`.

## Agent skill

The `knowledge-base` skill in `skills/knowledge-base` activates on requests to
create or update a knowledge base, index materials, prepare a base for an exam,
or search materials/lectures (the SKILL.md description lists the exact Russian
trigger phrases). It instructs the agent to run `knowdex sync` on demand,
search with `knowdex search`, expand hits with `knowdex show`, and answer with
citations. For one or two files it defers to direct document tools instead of
building a base.

```sh
sh skills/install.sh "$HOME/.config/opencode/skills"
sh skills/install.sh --force "$HOME/.config/opencode/skills"
```

The directory name of the skill is `knowledge-base`; the installer copies it to
`TARGET_DIR/knowledge-base`.

## Development

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m pytest
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m mypy
```

CI runs lint, type checking and tests on Ubuntu and Windows with Python 3.11,
3.12 and 3.13.

## Known limitations

- Version `0.1.0.dev0` is pre-1.0; HTTP/MCP servers, embeddings and remote
  storage backends are not implemented yet (their contracts are reserved).
- FTS5 `unicode61` is lexical; Russian morphology and semantic matches may need
  agent query reformulation or future normalizer/search plugins.
- Page/slide/sheet citations depend on parser locators (`locators.json`);
  without them citations use headings and line ranges.
- Images inside PPTX/DOCX are stored as assets but not OCR'd or searchable as
  text; image references are skipped by the Markdown chunker.
- `verify` checks database and object integrity, not whether source files on
  disk still match indexed hashes; run `sync` to detect source changes.

## License

MIT — see [LICENSE](LICENSE).
