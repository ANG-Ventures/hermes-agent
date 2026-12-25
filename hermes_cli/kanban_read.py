"""Pure classification shared by CLI startup and database dispatch."""

READ_ACTIONS = frozenset({
    "show", "list", "ls", "allocation", "placement", "context", "runs", "attachments", "stats",
    "log", "tail", "locate", "cost", "notify-list", "notify-status", "placement-holds",
})


def is_read(args):
    action = getattr(args, "kanban_action", None)
    if action == "placement-holds" and getattr(args, "clear", None):   # --clear writes the end of a card's label
        return False
    return action in READ_ACTIONS
