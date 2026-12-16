from __future__ import annotations

import os
import uuid
from pathlib import Path
from typing import Protocol

from knowdex.errors import CorruptData, ValidationError


class StorageBackend(Protocol):
    def write(self, uri: str, data: bytes) -> None: ...

    def read(self, uri: str) -> bytes: ...

    def exists(self, uri: str) -> bool: ...

    def delete(self, uri: str) -> None: ...


class LocalStorageBackend:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _resolve(self, uri: str) -> Path:
        if not uri or uri.startswith(("/", "\\")) or ":" in uri:
            raise ValidationError(f"invalid storage uri: {uri}")
        candidate = (self.root / uri).resolve()
        try:
            candidate.relative_to(self.root)
        except ValueError:
            raise ValidationError(f"storage uri escapes root: {uri}") from None
        return candidate

    def write(self, uri: str, data: bytes) -> None:
        target = self._resolve(uri)
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.parent / f".tmp-{uuid.uuid4().hex}"
        try:
            with temp.open("wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, target)
        finally:
            if temp.exists():
                temp.unlink()

    def read(self, uri: str) -> bytes:
        target = self._resolve(uri)
        try:
            return target.read_bytes()
        except OSError as exc:
            raise CorruptData(f"cannot read external object {uri}: {exc}") from None

    def exists(self, uri: str) -> bool:
        return self._resolve(uri).is_file()

    def delete(self, uri: str) -> None:
        target = self._resolve(uri)
        try:
            target.unlink()
        except FileNotFoundError:
            return
        except OSError as exc:
            raise ValidationError(f"cannot delete external object {uri}: {exc}") from None


def text_uri(sha256: str, content_format: str) -> str:
    extension = {
        "markdown": ".md",
        "html": ".html",
        "json": ".json",
        "text": ".txt",
    }.get(content_format, ".txt")
    return f"files/{sha256[:2]}/{sha256}{extension}"


def blob_uri(sha256: str) -> str:
    return f"blobs/{sha256[:2]}/{sha256}"
