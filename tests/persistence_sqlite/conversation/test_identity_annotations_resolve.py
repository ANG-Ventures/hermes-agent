"""Every name in the message-identity codec's annotations exists.

Parity slice 3 merged a fork helper annotated ``Tuple[...]`` into a module that no longer imported ``Tuple``. With
postponed annotations nothing fails at import, so only resolving them shows it.
"""
import inspect
import typing

from persistence.sqlite.conversation._store import identity


def test_every_annotation_in_the_identity_codec_resolves():
    functions = [f for _name, f in inspect.getmembers(identity, inspect.isfunction) if f.__module__ == identity.__name__]
    assert identity._complete_call_ids in functions
    for function in functions:
        typing.get_type_hints(function)
