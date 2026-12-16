from __future__ import annotations

import importlib
import importlib.util
import sys
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any


def is_local_spec(spec: str) -> bool:
    return ".py:" in spec


def load_local_object(spec: str) -> Any:
    path_text, separator, attribute = spec.rpartition(":")
    if not separator or not path_text or not attribute:
        raise ValueError(f"invalid python parser spec: {spec}")
    path = Path(path_text).expanduser().resolve()
    if not path.is_file():
        raise ValueError(f"python module not found: {path}")
    module_name = f"_knowdex_plugin_{path.stem}_{abs(hash(path))}"
    module_spec = importlib.util.spec_from_file_location(module_name, path)
    if module_spec is None or module_spec.loader is None:
        raise ValueError(f"cannot load python module: {path}")
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_name] = module
    module_spec.loader.exec_module(module)
    if not hasattr(module, attribute):
        raise ValueError(f"attribute not found in {path}: {attribute}")
    return getattr(module, attribute)


def entry_point_group(group: str) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for entry_point in entry_points(group=group):
        try:
            result[entry_point.name] = entry_point.load()
        except Exception:
            continue
    return result


def instantiate(factory: Any) -> Any:
    if isinstance(factory, type):
        return factory()
    if callable(factory):
        return factory()
    return factory


def load_plugin(spec: str, group: str) -> Any | None:
    if is_local_spec(spec):
        return instantiate(load_local_object(spec))
    entry = entry_point_group(group).get(spec)
    if entry is None:
        return None
    return instantiate(entry)


def discover_entry_points(group: str) -> list[tuple[str, Any]]:
    loaded: list[tuple[str, Any]] = []
    for name, factory in entry_point_group(group).items():
        try:
            loaded.append((name, instantiate(factory)))
        except Exception:
            continue
    return loaded


def import_optional(module_name: str, package_name: str | None = None) -> Any | None:
    if package_name is not None and importlib.util.find_spec(package_name) is None:
        return None
    try:
        return importlib.import_module(module_name)
    except ImportError:
        return None
