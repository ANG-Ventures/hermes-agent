"""Batch model switch for live chats: ``hermes sessions set-model`` and ``/model-batch`` (t_3a66d7d5).

One gateway owns its chats' model choices, so the batch runs there and both surfaces only ask for it.

* ``request``: the flags both surfaces share, parsed into a ``BatchRequest``;
* ``selection``: which chats a request names, and why one of them may not be moved;
* ``turns``: run something in a chat between its turns, never inside one;
* ``records``: a batch and its rows, one JSON file each, so a revert survives a restart;
* ``engine``: runs, reverts and expires batches (``engine_of(runner)``);
* ``surfaces``: the control-socket verb, the slash command and the text table.
"""
