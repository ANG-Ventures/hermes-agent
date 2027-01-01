"""No test, and no child of one, inherits a variable that names a git repository."""
import os

from hermes_cli._subprocess_compat import _GIT_LOCATION_ENV


def pytest_configure() -> None:
    # Under a git hook's GIT_DIR, ``git -C <scratch> commit`` writes the CALLER's repository. Once, before collection:
    # some test modules copy os.environ at import. GIT_CONFIG names the file a plain ``git config <key> <value>`` writes;
    # the GIT_CONFIG_* variables stay, git reads no repository location from them.
    for name in (*_GIT_LOCATION_ENV, "GIT_CONFIG"):
        os.environ.pop(name, None)
