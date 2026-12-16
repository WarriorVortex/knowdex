# Changelog

All notable changes to this project. Format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), versions follow
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- default knowledge-base directory renamed from `.kb` to `.knowdex`;
- `sync --images all|hybrid|none` (alias `--no-assets` -> `none`) and
  `parser_config_hash` cache invalidation when image policy changes;
- `search`/`show` `--cite MODE`: choose citation locator (`page`, `slide`,
  `sheet`, `heading`, `lines`, `auto` or a priority list);
- `citation` object and `source_state` / `source_uri` / `source_url` /
  `source_available` fields in search hits, `show` and `outline`;
- absolute `file://` source links for local documents when the source file
  still exists; portable/imported documents have no source link;

## [0.1.0.dev0] - 2026-12-16

### Added

- initial `knowdex` MVP: hash-addressed SQLite knowledge base with FTS5 search;
- independent SHA-256 hashing for source files, content, assets and chunks;
- pluggable parsers: `docmux`, `markdown`, `pandoc`, `markitdown`, entry points
  and local `path.py:Class` Python plugins;
- canonical `MarkdownNormalizer` with headings, line ranges and locator support
  for pages, slides and sheets;
- pluggable `SearchBackend` with built-in FTS5/BM25 implementation;
- storage policy `embedded` / `external` / `hybrid` with character/byte
  thresholds, content-addressed objects, `storage set`, `storage rebalance`;
- integrity commands `verify`, `gc`, and portable `.knowdex` snapshots
  (`export` / `import`) without source documents;
- CLI with JSON envelopes, exit codes, human output and schema `knowdex/cli/1`;
- agent skill `knowledge-base` with on-demand creation and citation workflow;
- CI workflow, README (English) and tests.
