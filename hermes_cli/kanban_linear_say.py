"""What ``linear-sync`` and its ``--rebuild`` print about a checkpoint and about what is not in Linear."""
from __future__ import annotations

import time

from hermes_cli import kanban_db as kb, kanban_linear_intake as kli, kanban_linear_out as lo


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


def flush_report(outs: dict, cards: list) -> tuple[str, int, int]:
    """``(lines, cards that failed, those of them still to be sent)``. Comments that wait for a later run keep Linear's
    pace: printed, and no failure of this one (t_721ce4c3)."""
    lines, failed, unsent = "", 0, 0
    for card in cards:
        out = outs[card]
        if out.status == lo.CONFIRMED:
            continue
        lines += f"{out.status} {card}: {out.reason or 'newer local change'}\n"
        if not out.reason.startswith(f"{lo.COMMENTS_WAIT}:"):
            failed += 1
            unsent += out.status == lo.PENDING
    return lines, failed, unsent
