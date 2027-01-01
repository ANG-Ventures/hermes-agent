"""The ``/kanban`` forms that act on the computer running Hermes: they name a file or directory there, run the
dispatcher or git, stop a worker, or delete files. In a chat with an admin list they take an admin, because the slash
gate can hand ``kanban`` to members (``user_allowed_commands``) and ``/kanban`` takes every option of the host CLI."""

from __future__ import annotations

import argparse
from typing import Optional

from hermes_cli.kanban_verb_input import names_source

# ``dispatch --dry-run`` too: its reclaim phase stops workers and moves cards like a real pass.
_VERBS = frozenset({"daemon", "attach", "dispatch", "admit", "reclaim", "gc", "reclaim-workspaces", "clone",
                    "base-check", "coordinator", "comment-archive"})
# (verb, argparse dest, option): the verb is a board verb, this option of it is not.
_OPTIONS = (
    ("reassign", "reclaim", "--reclaim"),
    ("set-model", "reclaim", "--reclaim"),
    ("complete", "survivor_ref", "--survivor-ref"),     # git contacts the URL it names
    ("allocation", "gate", "--gate"),
    ("session-closeout", "out", "--out"),
    ("session-closeout", "vault_out", "--vault-out"),
    ("session-closeout", "vault", "--vault"),
    ("session-closeout", "root", "--root"),
)
_JSON_OPTIONS = (("json_input", "--json"), ("coverage", "--coverage"))      # the value may be @PATH


def _boards_form(args: argparse.Namespace) -> Optional[str]:
    sub = getattr(args, "boards_action", None)
    if sub in {"export", "import"}:
        return f"boards {sub}"
    if sub == "set-default-workdir" and getattr(args, "path", None):
        return "boards set-default-workdir <path>"
    if sub == "delete" or getattr(args, "delete", False):
        return "boards rm --delete"
    return f"boards {sub} --default-workdir" if getattr(args, "default_workdir", None) else None


def host_form(args: argparse.Namespace) -> Optional[str]:
    """The form of a parsed ``/kanban`` that acts on this computer, under its full spelling; None for every other.
    Read from the parsed arguments, so an abbreviated option (``--body-f``) is the same form."""
    action = getattr(args, "kanban_action", None)
    if action == "boards":
        return _boards_form(args)
    if action in _VERBS:
        return action
    # ``add`` too: the dispatcher stops what it recorded, by name, on any fleet host, once the card is done.
    if action == "resource" and getattr(args, "resource_action", None) in {"add", "mark", "release"}:
        return f"resource {args.resource_action}"
    if getattr(args, "body_file", None) is not None:
        return f"{action} --body-file"
    if action == "create" and (getattr(args, "workspace", None) or "").strip().startswith(("dir:", "worktree:")):
        return "create --workspace <path>"
    for dest, option in _JSON_OPTIONS:
        if names_source(getattr(args, dest, None)):
            return f"{action} {option} @<path>"
    return next((f"{verb} {option}" for verb, dest, option in _OPTIONS if verb == action and getattr(args, dest, None)),
                None)


def host_form_refusal(form: str) -> str:
    return f"⛔ /kanban {form} is admin-only here: it uses files or processes on the machine running Hermes."
