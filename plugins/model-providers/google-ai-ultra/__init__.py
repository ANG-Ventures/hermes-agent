"""Google AI Ultra plan provider (``google-ai-ultra``) from the vendored official ``google`` plugin.

The plugin source lives unchanged in ``../_google_official/`` (NousResearch/hermes-official-plugins,
``google/`` at the sha in its ``VENDORED_FROM``; bump with ``scripts/vendor-google-plugin.sh <sha>``).
Discovery skips that ``_``-prefixed directory, and this shim registers ONLY ``google-ai-ultra`` from it:
the plugin's package ``__init__`` also registers its own ``gemini`` profile, which would replace this
fork's bundled ``plugins/model-providers/gemini`` for every home. So the vendored package is bound as
a bare package (no ``__init__`` executed) and only its ``account`` module is imported.
"""

from __future__ import annotations

import importlib
import sys
import types
from pathlib import Path

from providers import register_provider

VENDORED_PACKAGE = "_hermes_google_official"
VENDORED_DIR = Path(__file__).resolve().parent.parent / "_google_official"


def _vendored_package() -> types.ModuleType:
    pkg = sys.modules.get(VENDORED_PACKAGE)
    if pkg is None:
        pkg = types.ModuleType(VENDORED_PACKAGE, "Vendored official google plugin (no __init__ executed)")
        pkg.__path__ = [str(VENDORED_DIR)]
        pkg.__file__ = str(VENDORED_DIR / "__init__.py")
        pkg.__package__ = VENDORED_PACKAGE
        sys.modules[VENDORED_PACKAGE] = pkg
    return pkg


_vendored_package()
google_ai_ultra = importlib.import_module(f"{VENDORED_PACKAGE}.account").google_ai_ultra

register_provider(google_ai_ultra)
