"""The classic CLI's ``/undo`` confirmation on the thin gateway chat client (fork).

``CLIModalMixin`` owns the question: its text, the inline skip tokens, the accepted answers and the
reports. Only the panel differs: this view has a line composer, not an app with modals. It always asks,
as main does for the same launches: ``--safe-mode`` / ``--ignore-user-config`` read no profile config, so
``approvals.destructive_slash_confirm: false`` does not apply to them.
"""
import asyncio

from agent.i18n import t
from hermes_cli.cli_modal_mixin import CLIModalMixin, undo_confirm_detail


class _LineConfirm(CLIModalMixin):
    def __init__(self, view, loop):
        self._view, self._loop = view, loop

    def _prompt_text_input_modal(self, *, title, detail, choices, timeout=120):
        rows = [f"{'❯' if index == 1 else ' '} [{index}] {label} — {text}"
                for index, (_, label, text) in enumerate(choices, 1)]
        print("\n".join(["", title, detail, *rows]), flush=True)
        answer = asyncio.run_coroutine_threadsafe(
            self._view.read_choice(t("cli.modal.choice_prompt"), len(choices), timeout), self._loop).result()
        # A bare Enter takes the marked choice, as in the classic panel.
        return choices[0][0] if answer is not None and not answer.strip() else answer


async def confirm_undo(view, count, typed):
    """Whether ``/undo`` may go ahead; a refusal has already been reported. The mixin is synchronous (it
    waits for the answer, and may write config.yaml), so it runs off the loop that reads the composer."""
    prompt = _LineConfirm(view, asyncio.get_running_loop())
    return await asyncio.to_thread(prompt._confirm_destructive_slash, "undo", undo_confirm_detail(count),
                                   cmd_original=typed, always_ask=True) is not None
