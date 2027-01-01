"""``gateway.*`` defaults for the person who runs the gateway: reaching him, and his off switches. Pure data, like ``config_defaults``."""

from typing import Any

OPERATOR_DEFAULTS: dict[str, Any] = {
    # After a messaging user (matrix/discord/telegram/whatsapp/signal/imessage) gets the "Sorry, I
    # encountered an error" notice, page the operator via <root>/scripts/lib/episode_pager.py:
    # one page per room per episode, cleared after 30 min with no new error. Read per error
    # (no restart to flip). No-op when the pager script is absent.
    "page_on_turn_error": True,
    # Text the owner when a blocking `clarify` question has met 15 min of silence on every gateway of
    # this host, then call him 15 min after the text. owner_ids: platform -> his user id(s), e.g.
    # {discord: "123", telegram: "456", imessage: ["+15551234567", "me@example.com"]}.
    # Empty = off. Read at start from the root config only.
    # Stop file, read before every send: <root>/state/owner-reach/OFF.
    "owner_reach": {"owner_ids": {}},
    # Sign a receipt of each message the owner sends (gateway/owner_receipts.py), for gates that wait on his word. On only
    # on a host with a key in /etc/hermes-owner-receipts. owner_ids: as above; empty = owner_reach.owner_ids. Read at start
    # from the root config only.
    "owner_receipts": {"owner_ids": {}},
    # When a message from an owner id (owner_reach.owner_ids) arrives in a chat with open inbox asks, add a note
    # naming them to its turn, so the session can close the one he answered. The asks come from
    # <root>/scripts/approvals/approve.py; without that script there is no note. Read per message.
    # fast_close: his first typed message in an ask's own Discord post, when it is only an option key of a decision,
    # is recorded by the gateway itself (approve.py close) without a model turn. Read per message.
    # reach: owner_reach also covers the open asks filed as blocking: a text 15 silent minutes after the filing, then one
    # call for all of them. Same owner_ids, limits and stop file. Read at start from the root config only.
    # steer_answers: in busy_input_mode steer, the wake that carries his answer reaches a session inside a turn after
    # its next tool result, as a gateway notice, instead of waiting for the turn to end. Read per wake.
    # call_wake: when he answers the call of reach, the session that filed each ask the call named is woken with his words
    # and the command that closes the ask. Read at each answered call from the root config only.
    "owner_inbox": {"note": True, "fast_close": True, "reach": False, "steer_answers": True, "call_wake": True},
    # Keep each profile's resolved secrets between uses and build them again only when a file or secret source they come
    # from changed (hermes_cli/secret_snapshot.py). False builds them on every use. Read before each reuse from the root
    # config only, so a change needs no restart.
    "profile_secret_cache": True,
    # The skin watcher looks at each served profile's config twice a second. True reads one only after its file (or the
    # managed config) changed on disk (tui_gateway/change_watcher.py); False reads them all every time. Read on every
    # pass from the root config only, so a change needs no restart.
    "skin_watch_stat_first": True,
}
