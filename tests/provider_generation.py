"""Undo provider registrations between tests.

The fork's registries (``providers._REGISTRY`` / ``_ALIASES``, ``hermes_cli.auth.PROVIDER_REGISTRY``, the
picker catalog) are additive facades over one ``hermes_cli.provider_seam`` generation: entries cannot be
popped, and replacing a module attribute with a plain dict changes nothing a reader sees. Upstream tests
do both, so they roll the whole generation back through here instead.
"""

from hermes_cli import provider_seam


class _RestoreOnUndo(dict):
    def __delitem__(self, key):
        provider_seam._restore(self.pop(key))


def keep_generation(monkeypatch, *, empty=()):
    """Roll every provider container back when ``monkeypatch`` undoes; ``empty`` names start out empty."""
    import hermes_cli.auth  # noqa: F401 -- the mirrors must exist before the snapshot
    import providers

    providers.list_providers()  # discovery first, so the bundled profiles are part of what is restored
    monkeypatch.setitem(_RestoreOnUndo(), "generation", provider_seam.snapshot())
    if empty:
        provider_seam._reset(*empty)


def drop_providers(*slugs):
    """Take ``slugs`` out of every provider container (upstream tests ``pop`` the rows they registered)."""
    from tests._fixtures.pooled_state_reset import drop_from_provider_seam

    drop_from_provider_seam(provider_seam, set(slugs), "_REGISTRY")
