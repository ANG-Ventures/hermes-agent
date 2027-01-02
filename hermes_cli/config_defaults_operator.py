"""``gateway.*`` defaults for the person who runs the gateway: reaching him, and his off switches.
Also ``delegation.boomerang.*`` and ``goals.*``. Pure data, like ``config_defaults``."""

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
    # Let a local script leave one line (up to 400 characters) in a chat's record without starting a turn: the
    # control-socket verb ``note`` (gateway/session_note.py). False = the verb refuses. Read on every request from
    # the root config only, so a change needs no restart.
    "control_note": False,
    # Keep each profile's resolved secrets between uses and build them again only when a file or secret source they come
    # from changed (hermes_cli/secret_snapshot.py). False builds them on every use. Read before each reuse from the root
    # config only, so a change needs no restart.
    "profile_secret_cache": True,
    # The skin watcher looks at each served profile's config twice a second. True reads one only after its file (or the
    # managed config) changed on disk (tui_gateway/change_watcher.py); False reads them all every time. Read on every
    # pass from the root config only, so a change needs no restart.
    "skin_watch_stat_first": True,
}

# Board-wake children (``delegation.boomerang.wake_child``): the helper that reads a card event for a chat
# (gateway/kanban_wake_child_route.py). Each value is what its reader uses for an absent key. Docs: user-guide/features/kanban.md, Board-wake children.
BOOMERANG_DEFAULTS: dict[str, Any] = {"wake_child": {
    # Slot name, model id or provider/model: a separate helper on that model. "" or "inherit" = the chat's own
    # model (a copy of the chat while it is live). A card's `wake-model:` line and `sessions` win over it.
    "model": "",
    "provider": "",  # provider a slot name or bare model id runs on, not "auto" (empty = the chat's, else model.aliases)
    # Routes tried in order once the override fails (same values as model), never on a flagship model.
    # None = one rerun on the chat's model; [] = no other route (a non-flagship chat still gets its rerun).
    "fallback": None,
    "sessions": {},  # <home session id>: same values as model, for that chat only
    "effort": "",  # reasoning effort word, "none" included (empty or "inherit" = the chat's)
    "effort_sessions": {},  # <home session id>: same values as effort, for that chat only
    # <home session id>: true = helpers of that chat's card events may also close, park, resolve a job's obligation, drop
    # a follow-up and leave a note (gateway/kanban_wake_wide.py). Anything but true = they may not.
    "wide_actions": {},
    "max_concurrent": 10,  # children running at once per gateway, the rest wait; 0 = no cap. limit-reason: the value of DEFAULT_MAX_CONCURRENT (kanban_wake_queue.py)
    "brief_facts": False,  # true = the gateway reads the card, its PR, checks and diff into the child's brief
    "brief_diff_lines": 400,  # with brief_facts: a PR with more changed lines gets its file list, not its diff
    "lean": False,  # true = a separate helper starts with the verdict rules in its brief, ten tools and a short skills index
    "normal_priority": False,  # macOS: true = the child's shell commands leave the background (efficiency-core) tier
    "placement": {},  # <event type>: "studio" (a gateway thread, every type not named) | "pool" (main_train only)
    "pool_profile": "",  # worker profile a pool child runs as; required for placement "pool"
}}

# The ``goals`` block (/goal); every key is explained in the user guide's goals page.
GOALS_DEFAULTS: dict[str, Any] = {
    # Max continuation turns before auto-pause (/goal resume) — guards against judge false
    # negatives and unbounded spend.
    "max_turns": 20,
    # Gateway: a turn whose tool calls were all reads (or none: a NO_REPLY, a page answered in
    # chat) and that the user did not author queues no continuation; the idle check-in is the
    # next nudge. True restores a continuation after every judged-continue turn.
    "nudge_on_read_only_turns": False,
    # Gateway: true lets a continuation the goal queued itself queue the next one (old behaviour).
    # False: the next goal turn is a message, a completion event or the idle check-in.
    "self_chain": False,
    # Gateway: true posts the routine "↻ Continuing toward goal (n/m)" line in chat after every
    # judged-continue turn. False (default) keeps it in the log; pauses, parks and completions post.
    "announce_continuations": False,
    # Gateway: once an hour, an ACTIVE goal/loop whose session no routed key holds and that
    # was idle this many days is retired as ``orphaned`` (/goal resume restores). 0 = off.
    "orphan_gc_days": 7,
    # Gateway: before the goal loop starts a turn of its own, run ``command <session id>``. It prints one
    # JSON line {"verdict": "work"|"nothing"|"unknown", "items": [...], "out": [...]}; on ``nothing`` the
    # goal waits for an event instead. off = never run; shadow = run and log only; on = act on it.
    "pre_turn_probe": {
        "mode": "off",
        "sessions": [],  # only these session ids; empty = every goal
        "command": "",
        "timeout_s": 60,
        "max_wait_minutes": 120,  # longest a goal waits without a turn, whatever the probe says
        "recheck_minutes": 10,  # how often a waiting goal is probed
        # Turns a goal still gets while the probe says ``nothing``, then one every max_wait_minutes.
        # 58, not 60: inside the providers' one-hour prompt cache.
        "quiet_schedule_minutes": [30, 30, 58, 58],
    },
}
