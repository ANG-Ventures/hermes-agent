"""What ``linear-sync`` and its ``--rebuild`` print about a checkpoint and about what is not in Linear."""
from __future__ import annotations

import sys
import time

from hermes_cli import kanban_db as kb, kanban_linear_intake as kli, kanban_linear_out as lo, kanban_linear_quota as lq
from hermes_cli import kanban_linear_holds as klh, kanban_linear_parts as pt
from hermes_cli.kanban_linear_checkpoint import AS_OF, TEXTS
from hermes_cli.kanban_mirror_egress import FIELD_UNAPPROVED


def utc(at: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))


def as_of_lines(as_of: dict) -> list:
    """t_721ce4c3: what a rebuild from a ``checkpoint_as_of`` checkpoint does not hold, in plain words."""
    at, cards, absent = utc(as_of["at"]), as_of["cards"], as_of["absent"]
    lines = [f"NOT the complete board. This is what Linear held at {at}, when it was last read, and what was sent to it since. "
             f"Everything else written on the board after {at} is not in Linear and not in this rebuild.",
             f"{len(cards)} card(s) had changes that Linear had not confirmed yet; they are missing here:" if cards
             else "No card had a change that Linear had not confirmed, besides what is listed below."]
    for card, (own, comments, links) in sorted(cards.items()):
        what = ["its title, text, status or priority"] * bool(own) + [f"{comments} comment(s)"] * bool(comments) \
            + [f"{links} link(s)"] * bool(links)
        if card in absent:
            what = ["the whole card (" + ("no read-back says whether Linear has it" if card in as_of["unread"]["cards"]
                                          else "Linear does not have it") + ")"]
        lines.append(f"  {card}: " + ", ".join(what))
    return lines


def as_of_note(as_of) -> str:
    """For a checkpoint line: the time it speaks of and the cards it names; '' for a checkpoint of the whole board."""
    if not as_of:
        return ""
    names = sorted(as_of["cards"])
    return (f" as of {utc(as_of['at'])}, later board writes not sent yet are not in Linear; not confirmed in Linear yet: {len(names)} card(s)"
            + (f" ({', '.join(names[:20])}{', ...' if len(names) > 20 else ''})" if names else ""))


def withheld_texts_note(texts) -> str:
    """`` withheld_texts=N (code=n, ...)`` for a checkpoint line; '' when Linear holds every text."""
    return (f" withheld_texts={len(texts['texts'])} ("
            + ", ".join(f"{code}={n}" for code, n in sorted(texts["codes"].items())) + ")") if texts else ""


def published(witness, confirmed: str = "") -> str:
    """The line for what ``publish`` returned. ``confirmed`` only when a rebuild can use it: a send or an unenrol while
    the board was read left none (t_40ee483b), and then the only detail is what this sync withheld by design."""
    texts = withheld_texts_note(witness.get(TEXTS))
    if witness["state"] != "clean":
        return f"checkpoint: pending: a send or an unenrol ended it while the board was read; the next sync writes it{texts}"
    return confirmed or (f"checkpoint: confirmed generation={witness['generation']}{as_of_note(witness.get(AS_OF))}{texts}"
                         "; projected records only")


def past_cap_text(conn) -> str:
    """The line ``linear-sync`` prints for each included card with ``kanban_linear_out.comments_past_cap``."""
    why = pt.closed(conn) if pt.exists(conn) else ""
    return "".join(f"comments: {card} has {len(keys)} past the cap of {lo.comment_cap(conn)} per card: they stay on this "
                   "board, are not sent, and hold neither the card nor the checkpoint"
                   + (f"; no new part for them: {why}\n" if why else "\n")
                   for card, keys in sorted(lo.comments_past_cap(conn).items()) if lo.included(conn, card))


def secret_texts_note(decisions: dict) -> str:
    """t_a8b33652: this run's decisions; a refused card counts its first refused text."""
    states = list(decisions.values())
    masked = f" masked={states.count('masked')}" if "masked" in states else ""
    return (f"secret texts: released={states.count('released')} refused={states.count('refused')}{masked}\n"
            if states else "")


def not_recovered(as_of, past: dict, texts) -> str:
    """What a rebuild does not hold, by name: ``as_of`` changes, comments ``past`` a card's cap, refused ``texts``."""
    lines = as_of_lines(as_of) if as_of else []
    lines += [f"comments past the cap of {card}: {n}, kept on the board only" for card, n in sorted(past.items())]
    if texts and texts != "unknown":   # t_21816ec3: every text Linear was never sent
        lines += [f"withheld text: {card} {field} {code}" + ("; the card is a stub" if field in ("title", "body") else "")
                  for card, field, code, _ in texts["texts"]]
        lines += [f"withheld behind {card}: comments={len(w['comments'])} links={len(w['links'])}"
                  for card, w in sorted(texts["waiting"].items())]
    return "".join(f"{line}\n" for line in lines)


def flush_report(outs: dict, cards: list, let_go: dict) -> tuple[str, int, int]:
    """``(lines, cards that failed, those of them still to be sent)``. Comments that wait for a later run keep Linear's
    pace: printed, and no failure of this one (t_721ce4c3). Neither is a card in ``let_go``
    (``kanban_linear_holds.let_go``), printed by its line there. Cards that wait for the quota are counted in one line, and
    :func:`quota_report` decides whether that is a failure."""
    lines, failed, unsent, waiting = "", 0, 0, 0
    for card in cards:
        out = outs[card]
        if out.status == lo.CONFIRMED:
            continue
        if card in let_go:
            lines += let_go[card]
            continue
        if out.reason.startswith(f"{lq.PACED}:"):
            waiting += 1
            continue
        lines += f"{out.status} {card}: {out.reason or 'newer local change'}\n"
        if not out.reason.startswith(f"{lo.COMMENTS_WAIT}:"):
            failed += 1
            unsent += out.status == lo.PENDING
    if waiting:
        lines += f"quota: {waiting} card(s) wait for a later run\n"
    return lines, failed, unsent


def over_cap_bodies(conn, enr: dict, outs: dict) -> str:
    """One more line, with a code of its own, for each card that a body refused for its size keeps from being claimed. After
    the refusals: the scheduled job names a held card by the code of its last line, and one without a code as ``other``.
    A body refused for anything else keeps that code: a shorter text would not send it."""
    return "".join(f"{lo.PENDING} {card}: {klh.BODY_OVER_CAP}\n" for card, out in outs.items()
                   if out.status == lo.PENDING and out.reason.endswith(f"egress:{FIELD_UNAPPROVED}:body")
                   and klh.body_holds_claim(conn, card, enr))


def bootstrapped(got: dict) -> str:
    """The line of a ``--checkpoint-bootstrap`` that went through."""
    if got["already_clean"]:
        return f"checkpoint: confirmed generation={got['generation']}; already clean, nothing read"
    return (f"checkpoint: bootstrapped generation={got['generation']} cards={got['cards']} "
            f"comments={got['comments']} links={got['links']} receipts={got['receipts']} "
            f"excluded={got['excluded']} withheld={got['withheld']} unscoped_issues={got['unscoped']}"
            f"{withheld_texts_note(got[TEXTS])}; projected records only")


def intake_report(conn, rep, skipped) -> tuple[str, int]:
    """``(lines, issues held)`` for the native issues of one inbound poll (t_4cc00b6b), one line per issue; ``skipped``:
    those without a kanban record that this board does not take in."""
    lines = []
    for iid, outcome, card, _reason in rep.intake:
        if outcome == kli.CREATED:
            task = kb.get_task(conn, card)
            lines.append(f"intake: created {card} ({task.status if task else 'missing'}) from issue {iid}")
    lines += [f"intake: staged {card}: {why}" for _iid, card, why in rep.intake_staged]
    # bound evidence changed or missing: stays staged
    lines += [f"intake: promotion held {card} (issue {iid}): {why}" for iid, card, why in rep.intake_promotion_held]
    # a collision or tombstone: never mapped onto another card
    lines += [f"intake: held issue {iid}{f' (id {card})' if card else ''}: {why}" for iid, why, card in rep.intake_held]
    if skipped:
        lines.append(f"native: skipped {len(skipped)} issue(s) without a kanban record")
    return "".join(f"{line}\n" for line in lines), len(rep.intake_promotion_held) + len(rep.intake_held)


def quota_exit(paced, board: str, args) -> int:
    """The exit code of a linear-sync that could not even ask whose token it has, its reason printed. A short pause is no
    failure of an ordinary tick, the next one goes on; what an operator asked for by name (``args``) did not run."""
    lines, failed = quota_report(paced.quota, board, paced)
    sys.stdout.write(lines)
    asked = any(getattr(args, name, False) for name in ("dry_run", "checkpoint_bootstrap", "attribution_upgrade"))
    return 3 if failed or asked else 0


def quota_report(quota: lq.Quota, board: str, paced, moved: bool = False) -> tuple[str, bool]:
    """``(lines, failed)`` at the end of a linear-sync of ``board``: what is left of the quota, and when ``paced`` (the
    transport's ``QuotaPaced``) lets the next request go. Only a long pause fails the sync."""
    lines, failed = "", quota.long_pause(board, paced.until if paced else 0.0, moved)
    if paced:
        lines = f"{'poll: failed: ' if failed else ''}quota paused {paced.detail}; what is not sent stays pending\n"
    left = quota.left()
    if left:
        lines += f"quota: {int(left[0])} of {int(left[1])} left\n"
    return lines, failed
