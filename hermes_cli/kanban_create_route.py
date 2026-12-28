"""``create_task``'s checks of the assignee and its model route, made before the board's write lock (t_0413fb9d).

They read profiles, config files and provider plugins, never the board. Under the lock every other writer of the board
waited for those reads.
"""
from __future__ import annotations

from typing import Optional

from hermes_cli import kanban_worker_policy as _kwp


class CreateRouteCheck:
    """Call it with the final assignee: ``(canonical assignee, flagship reason)``, or the refusal is raised."""

    def __init__(self, model, provider, no_worker: bool, flagship_reason, raw_flagship_reason) -> None:
        self._route, self._no_worker = (model, provider), no_worker
        self._flagship_reason, self._raw_reason = flagship_reason, raw_flagship_reason
        self._known: dict[Optional[str], tuple] = {}

    def ahead(self, assignee: Optional[str]) -> None:
        """Check the assignee this create will most likely end with. A ruled parent can still change it under the lock;
        that one is checked there."""
        if assignee and _kwp.is_dispatched_worker():
            assignee = _kwp.resolve_worker_assignee(assignee)[0]
        try:
            self._known[assignee] = (self._check(assignee), None)
        except Exception as exc:  # health: allow BLE001 -- not swallowed: __call__ raises it, in its old place
            self._known[assignee] = (None, exc)

    def __call__(self, assignee: Optional[str]) -> tuple[Optional[str], Optional[str]]:
        verdict, refusal = self._known.get(assignee) or (self._check(assignee), None)
        if refusal is not None:
            raise refusal
        return verdict

    def _check(self, assignee: Optional[str]) -> tuple[Optional[str], Optional[str]]:
        assignee = _kwp.dispatchable_assignee(assignee, no_worker=self._no_worker)
        reason = self._flagship_reason
        if not self._no_worker:
            from hermes_cli.model_policy import validate_assignee_route, validate_worker_alias_pin
            validate_worker_alias_pin(assignee, *self._route)
            if not reason:
                # The assignee is a route choice too (t_9e7ba884): an unpinned card on a flagship-default profile
                # needs the same --allow-flagship reason. Judged on the FINAL (post-remap) assignee (Prism 311c94f92990).
                reason = validate_assignee_route(assignee, model_override=self._route[0],
                                                 allow_flagship_reason=self._raw_reason)
        return assignee, reason
