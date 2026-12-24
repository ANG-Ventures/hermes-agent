"""Repository-root shim for ``python -m hermes_parity``."""

from __future__ import annotations

# Every root module ships in the wheel and scripts/ does not, so an installed copy must still import.
try:
    from scripts.hermes_parity import __version__
    from scripts.hermes_parity.cli import main
except ModuleNotFoundError:
    __version__ = "0"

    def main(argv=None) -> int:
        raise SystemExit("hermes_parity runs from a source checkout only (python -m hermes_parity)")

__all__ = ["__version__", "main"]


if __name__ == "__main__":
    raise SystemExit(main())
