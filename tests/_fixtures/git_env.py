"""No test, and no child of one, inherits a variable that names a git repository."""
import os

from hermes_cli._subprocess_compat import _GIT_LOCATION_ENV


def pytest_configure() -> None:
    # Under a git hook's GIT_DIR, ``git -C <scratch> commit`` writes the CALLER's repository. Once, before collection:
    # some test modules copy os.environ at import.
    for name in _GIT_LOCATION_ENV:
        os.environ.pop(name, None)
