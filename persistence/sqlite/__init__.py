"""SQLite backend for the persistence contracts.

The package's public names load every public module under it on first use, so each repository module's
``register_repository`` call runs before the first store handle is opened. Importing a private module (the holder,
the registry) loads only what that module imports.
"""

from __future__ import annotations

import importlib
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ._backend import (
        CAPABILITY_ATTRIBUTES, SQLiteBackend, SQLiteStore, register_repository, translated,
    )

__all__ = [
    "CAPABILITY_ATTRIBUTES",
    "SQLiteBackend",
    "SQLiteStore",
    "register_repository",
    "translated",
]

_PACKAGE_DIR = Path(__file__).parent


def _module_files() -> list[Path]:
    """Every module file of this package, relative to it. A process pinned to a commit (``hermes_cli.pinned_imports``)
    names the commit's: a deploy under it may have added one here that needs names the held modules lack, and the
    first store it opened then failed (228 worker transcripts, 12-25 to 12-31, t_702019c3)."""
    pinned = getattr(__spec__.loader, "package_files", None)
    return pinned() if pinned else [p.relative_to(_PACKAGE_DIR) for p in _PACKAGE_DIR.rglob("*.py")]


def __getattr__(name: str) -> Any:
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    for module in sorted(_module_files()):
        parts = module.with_suffix("").parts
        if not any(part.startswith("_") for part in parts):
            importlib.import_module(".".join((__name__, *parts)))
    from . import _backend

    for public in __all__:
        globals()[public] = getattr(_backend, public)
    return globals()[name]
