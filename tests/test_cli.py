from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from knowdex.cli import main


def write_md(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def run_json(capsys: pytest.CaptureFixture[str], argv: list[str]) -> tuple[int, dict[str, Any]]:
    code = main(argv)
    payload = json.loads(capsys.readouterr().out)
    return code, payload


def test_cli_version_and_parsers(capsys: pytest.CaptureFixture[str]) -> None:
    code, payload = run_json(capsys, ["version", "--json"])
    assert code == 0
    assert payload["schema"] == "knowdex/cli/1"
    assert payload["result"]["version"] == "0.1.0.dev0"
    assert payload["result"]["schema"] == "knowdex/db/1"
    code, payload = run_json(capsys, ["parsers", "--json"])
    assert code == 0
    names = {item["name"] for item in payload["result"]["parsers"]}
    assert {"docmux", "markdown", "pandoc", "markitdown"} <= names
    code = main(["version"])
    assert code == 0
    assert "knowdex 0.1.0.dev0" in capsys.readouterr().out


def test_cli_end_to_end(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    materials = tmp_path / "materials"
    write_md(
        materials / "a.md", "# Alpha\n\nQuality costs money.\n\n## Details\n\nMore quality text.\n"
    )
    kb = tmp_path / "kb"
    code, payload = run_json(capsys, ["sync", str(materials), "--kb", str(kb), "--json"])
    assert code == 0
    assert payload["result"]["stats"]["added"] == 1
    code, payload = run_json(capsys, ["status", "--kb", str(kb), "--json"])
    assert code == 0
    assert payload["result"]["counts"]["documents"] == 1
    assert payload["result"]["storage"]["policy"]["content_mode"] == "embedded"
    code, payload = run_json(capsys, ["search", "quality", "--kb", str(kb), "--json"])
    assert code == 0
    hits = payload["result"]["hits"]
    assert len(hits) == 2
    chunk_id = hits[0]["chunk_id"]
    code, payload = run_json(capsys, ["show", str(chunk_id), "--kb", str(kb), "--json"])
    assert code == 0
    assert payload["result"]["source"] == "a.md"
    code, payload = run_json(capsys, ["outline", "a.md", "--kb", str(kb), "--json"])
    assert code == 0
    assert [h["text"] for h in payload["result"]["headings"]] == ["Alpha", "Details"]
    code, payload = run_json(capsys, ["verify", "--kb", str(kb), "--json"])
    assert code == 0
    assert payload["result"]["ok"] is True
    code, payload = run_json(capsys, ["storage", "show", "--kb", str(kb), "--json"])
    assert code == 0
    assert payload["result"]["counts"]["text"]["embedded"] == 1
    code, payload = run_json(
        capsys,
        [
            "storage",
            "set",
            "--kb",
            str(kb),
            "--content",
            "hybrid",
            "--content-max-chars",
            "10",
            "--assets",
            "embedded",
            "--json",
        ],
    )
    assert code == 0
    assert payload["result"]["policy"]["content_mode"] == "hybrid"
    code, payload = run_json(
        capsys, ["storage", "rebalance", "--kb", str(kb), "--dry-run", "--json"]
    )
    assert code == 0
    assert payload["result"]["dry_run"] is True
    assert len(payload["result"]["plan"]) == 1
    code, payload = run_json(capsys, ["storage", "rebalance", "--kb", str(kb), "--json"])
    assert code == 0
    assert payload["result"]["moved_text"] == 1
    code, payload = run_json(capsys, ["verify", "--kb", str(kb), "--json"])
    assert code == 0
    dest = tmp_path / "snapshot.knowdex"
    code, payload = run_json(
        capsys,
        ["export", str(dest), "--kb", str(kb), "--json"],
    )
    assert code == 0
    assert payload["result"]["documents"] == 1
    portable = tmp_path / "reimport"
    code, payload = run_json(capsys, ["import", str(dest), "--kb", str(portable), "--json"])
    assert code == 0
    assert payload["result"]["added"] == 1
    code, payload = run_json(capsys, ["gc", "--kb", str(portable), "--json"])
    assert code == 0
    assert payload["result"]["text_objects"] == 0


def test_cli_human_output(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    materials = tmp_path / "materials"
    write_md(materials / "a.md", "# A\n\nHello human search world.\n")
    kb = tmp_path / "kb"
    assert main(["init", str(materials), "--kb", str(kb)]) == 0
    assert "initialized" in capsys.readouterr().out
    assert main(["sync", str(materials), "--kb", str(kb)]) == 0
    out = capsys.readouterr().out
    assert "synced:" in out
    assert main(["status", "--kb", str(kb)]) == 0
    assert "knowledge base:" in capsys.readouterr().out
    assert main(["search", "human", "--kb", str(kb)]) == 0
    assert "Hello" in capsys.readouterr().out or "human" in capsys.readouterr().out


def test_cli_warning_exit_and_error_envelopes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    materials = tmp_path / "materials"
    write_md(materials / "a.md", "plain text")
    (materials / "bad.md").write_bytes(b"\xff\xfe\x00")
    kb = tmp_path / "kb"
    code, payload = run_json(capsys, ["sync", str(materials), "--kb", str(kb), "--json"])
    assert code == 3
    assert payload["result"]["warnings"]
    code, payload = run_json(
        capsys, ["search", "plain", "--kb", str(tmp_path / "missing"), "--json"]
    )
    assert code == 2
    assert payload["ok"] is False
    assert payload["error"]["code"] == "usage_error"
    code, payload = run_json(capsys, ["verify", "--kb", str(kb), "--json"])
    assert code == 0
    external = kb / "files"
    for path in external.rglob("*"):
        if path.is_file():
            path.write_bytes(b"tampered")
    code, payload = run_json(
        capsys,
        [
            "storage",
            "set",
            "--kb",
            str(kb),
            "--content",
            "external",
            "--assets",
            "external",
            "--json",
        ],
    )
    assert code == 0
    code, payload = run_json(capsys, ["storage", "rebalance", "--kb", str(kb), "--json"])
    assert code == 0
    for path in (kb / "files").rglob("*"):
        if path.is_file():
            path.write_bytes(b"tampered")
    code, payload = run_json(capsys, ["verify", "--kb", str(kb), "--json"])
    assert code == 6
    assert payload["ok"] is False
    assert payload["error"]["code"] == "validation_failed"
    assert payload["result"]["issues"]
    code = main(["search", "x", "--kb", str(tmp_path / "missing")])
    assert code == 2
    assert "error:" in capsys.readouterr().err


def test_default_kb_directory_is_dot_knowdex(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    materials = tmp_path / "materials"
    write_md(materials / "a.md", "# T\n\nDefault directory test\n")
    code, payload = run_json(capsys, ["sync", str(materials), "--json"])
    assert code == 0
    kb_dir = materials / ".knowdex"
    assert (kb_dir / "kb.sqlite").is_file()
    assert payload["result"]["kb_path"] == str((kb_dir / "kb.sqlite").resolve())
    code, payload = run_json(capsys, ["search", "Default", "--kb", str(kb_dir), "--json"])
    assert code == 0
    assert payload["result"]["hits"]
    code, payload = run_json(capsys, ["sync", str(materials), "--images", "none", "--json"])
    assert code == 0
    assert payload["result"]["stats"]["updated"] == 1
    code, payload = run_json(
        capsys, ["sync", str(materials), "--no-assets", "--images", "all", "--json"]
    )
    assert code == 2
    assert payload["error"]["code"] == "usage_error"
