"""Who receives a control wake: the asked member when the store proves it, else nobody.

A phone number, a mailbox or a bot's address can move to another person or be shared, so one matching id is no proof.
The conversation must also have run the session of the asked route, or carry both ids the address names."""
import sqlite3
from dataclasses import replace

import pytest

from gateway.config import Platform as P
from gateway.routing_identity import StoredRouteGone
from tests.gateway.test_kanban_notifier_conversation import rig  # noqa: F401
from hermes_cli import conversations

NUMBER, OTHER_NUMBER, MAIL = "+155****0100", "+155****0199", "desk@x.test"
SIGNAL = dict(platform=P.SIGNAL, chat_id="group:G", user_id=NUMBER)
GOOGLE = dict(platform=P("google_chat"), chat_id="spaces/X", user_id=MAIL)
SLACK = dict(platform=P.SLACK, user_id="U")


class Chats:
    def __init__(self, board):
        self.board = board

    def route(self, **ids):
        origin = replace(self.board.entry.origin, **{"chat_id": "G", "user_id": None, "user_id_alt": None, **ids})
        return self.board.store.get_or_create_session(origin)

    def conv(self, route, session_id=None):
        return conversations.upsert(route.origin, profile="default", session_key=route.session_key,
                                    session_id=session_id or route.session_id)

    def member(self, **ids):
        route = self.route(**ids)
        self.conv(route)
        return route

    def gone(self, **ids):
        """A member whose conversation gave up its route, which was then pruned."""
        route = self.member(**ids)
        conversations.release(route.session_key, profile="default", session_id=route.session_id)
        with self.board.store._lock:
            self.board.store._entries.pop(route.session_key, None)


# Each case returns the address asked and the route that must receive the wake (None: refused).
def number_reused_old_holder_never_recorded(c):
    c.member(**SIGNAL, user_id_alt="UUID-Y")
    return SIGNAL, None


def number_reused_old_holder_pruned(c):
    c.gone(**SIGNAL, user_id_alt="UUID-X")
    c.member(**SIGNAL, user_id_alt="UUID-Y")
    return SIGNAL, None


def number_reused_old_holder_live(c):
    c.member(**SIGNAL, user_id_alt="UUID-X")
    c.member(**SIGNAL, user_id_alt="UUID-Y")
    return SIGNAL, None


def number_reused_old_holder_has_a_route_only(c):
    c.route(**SIGNAL, user_id_alt="UUID-X")
    c.member(**SIGNAL, user_id_alt="UUID-Y")
    return SIGNAL, None


def number_only_conversation_released(c):
    c.gone(**SIGNAL)
    c.member(**SIGNAL, user_id_alt="UUID-Y")
    return SIGNAL, None


def number_only_conversation_live(c):
    old = c.member(**SIGNAL)
    c.member(**SIGNAL, user_id_alt="UUID-Y")
    return SIGNAL, old


def both_ids_asked_row_has_the_number_only(c):
    c.member(**SIGNAL)
    return dict(SIGNAL, user_id_alt="UUID-X"), None


def both_ids_asked_number_has_a_new_holder(c):
    c.member(**SIGNAL, user_id_alt="UUID-Y")
    return dict(SIGNAL, user_id_alt="UUID-X"), None


def number_in_another_group(c):
    c.member(**dict(SIGNAL, chat_id="group:H"), user_id_alt="UUID-Y")
    return SIGNAL, None


def number_on_another_platform(c):
    c.member(**dict(SIGNAL, platform=P.WHATSAPP), user_id_alt="UUID-Y")
    return SIGNAL, None


def number_is_a_prefix(c):
    c.member(**dict(SIGNAL, user_id=NUMBER + "9"), user_id_alt="UUID-Y")
    return SIGNAL, None


def number_reused_old_holder_archived(c):
    old = c.route(**SIGNAL, user_id_alt="UUID-X")
    cid = c.conv(old)
    c.member(**SIGNAL, user_id_alt="UUID-Y")
    with sqlite3.connect(conversations.conversations_db_path()) as conn:
        conn.execute("UPDATE conversations SET state='dead' WHERE conversation_id=?", (cid,))
    return SIGNAL, None


def bot_id_without_a_conversation(c):
    c.member(**SIGNAL, user_id_alt="UUID-Y")
    return dict(SIGNAL, user_id="BOT"), None


def bot_shares_the_mailbox(c):
    c.member(**GOOGLE, user_id_alt="users/BOT")
    return GOOGLE, None


def family_number_partner_spoke(c):
    c.member(**SIGNAL, user_id_alt="UUID-PARTNER")
    return SIGNAL, None


def family_number_both_spoke(c):
    c.member(**SIGNAL, user_id_alt="UUID-OWNER")
    c.member(**SIGNAL, user_id_alt="UUID-PARTNER")
    return SIGNAL, None


def shared_mailbox_colleague_spoke(c):
    c.member(**GOOGLE, user_id_alt="users/2")
    return GOOGLE, None


def mailbox_in_another_case(c):
    c.member(**dict(GOOGLE, user_id=MAIL.upper()), user_id_alt="users/2")
    return GOOGLE, None


def mailbox_reassigned_old_holder_pruned(c):
    c.gone(**GOOGLE, user_id_alt="users/1")
    c.member(**GOOGLE, user_id_alt="users/2")
    return GOOGLE, None


def shared_number_while_a_third_member_resumed_the_session(c):
    asked = c.route(**SIGNAL)
    c.member(**SIGNAL, user_id_alt="UUID-PARTNER")
    c.conv(c.route(**dict(SIGNAL, user_id=OTHER_NUMBER), user_id_alt="UUID-B"), asked.session_id)
    return SIGNAL, None


def own_number_linked_by_the_session(c):
    asked, own = c.route(**SIGNAL), c.route(**SIGNAL, user_id_alt="UUID-A")
    c.conv(own, asked.session_id)
    return SIGNAL, own


def own_number_never_linked(c):
    """The store looks the same as for a reused number."""
    c.member(**SIGNAL, user_id_alt="UUID-A")
    return SIGNAL, None


def own_account_id_asked_as_user_id(c):
    own = c.member(**SIGNAL, user_id_alt="UUID-A")
    return dict(SIGNAL, user_id="UUID-A"), own


def own_ids_asked_in_the_other_order(c):
    own = c.member(**SIGNAL, user_id_alt="UUID-A")
    return dict(SIGNAL, user_id="UUID-A", user_id_alt=NUMBER), own


def slack_same_user_in_another_workspace(c):
    c.member(**SLACK, scope_id="T_TWO", user_id_alt="U2")
    return dict(SLACK, scope_id="T_ONE"), None


def slack_workspace_unknown(c):
    c.member(**SLACK, scope_id="T_TWO", user_id_alt="U2")
    return SLACK, None


def number_in_a_thread_of_the_group(c):
    c.member(**SIGNAL, user_id_alt="UUID-Y", thread_id="T")
    return SIGNAL, None


def dm_asked_only_the_group_exists(c):
    c.member(**SIGNAL, user_id_alt="UUID-Y")
    return dict(SIGNAL, chat_type="dm"), None


def other_id_asked_as_user_id(c):
    own = c.member(user_id="Y", user_id_alt="A2")
    return dict(user_id="A2"), own


def own_conversation_released_then_the_id_is_held(c):
    c.gone(user_id="A")
    c.member(user_id="A", user_id_alt="Y")
    return dict(user_id="A"), None


def merged_into_b_while_a_partner_shares_the_number(c):
    """B is the right one, but the partner's row leaves open whose the address is."""
    merged = c.conv(c.route(**SIGNAL))
    survivor = c.conv(c.route(**dict(SIGNAL, user_id=OTHER_NUMBER), user_id_alt="UUID-B"))
    assert conversations.merge(merged, survivor)
    c.member(**SIGNAL, user_id_alt="UUID-PARTNER")
    return SIGNAL, None


def _shared_number_with_a_merged_history(c):
    """C resumed the asked route's session, left it, and was merged into B, which carries the asked number."""
    asked = c.route(**SIGNAL, user_id_alt="UUID-A")
    b = c.conv(c.route(**SIGNAL))
    third = c.route(**dict(SIGNAL, user_id=OTHER_NUMBER), user_id_alt="UUID-C")
    merged = c.conv(third, asked.session_id)
    assert c.conv(third, "later") == merged and conversations.merge(merged, b)
    return asked


def merged_history_while_another_member_runs_the_session(c):
    asked = _shared_number_with_a_merged_history(c)
    c.conv(c.route(**dict(SIGNAL, user_id="D"), user_id_alt="UUID-D"), asked.session_id)
    return dict(SIGNAL, user_id_alt="UUID-A"), None


def merged_history_only(c):
    _shared_number_with_a_merged_history(c)
    return dict(SIGNAL, user_id_alt="UUID-A"), None


def own_number_only_conversation_merged_into_the_full_one(c):
    asked, own = c.route(**SIGNAL), c.route(**SIGNAL, user_id_alt="UUID-A")
    assert conversations.merge(c.conv(asked), c.conv(own))
    return SIGNAL, own


CASES = [
    number_reused_old_holder_never_recorded, number_reused_old_holder_pruned, number_reused_old_holder_live,
    number_reused_old_holder_has_a_route_only, number_only_conversation_released, number_only_conversation_live,
    both_ids_asked_row_has_the_number_only, both_ids_asked_number_has_a_new_holder, number_in_another_group,
    number_on_another_platform, number_is_a_prefix, number_reused_old_holder_archived, bot_id_without_a_conversation,
    bot_shares_the_mailbox, family_number_partner_spoke, family_number_both_spoke, shared_mailbox_colleague_spoke,
    mailbox_in_another_case, mailbox_reassigned_old_holder_pruned,
    shared_number_while_a_third_member_resumed_the_session, own_number_linked_by_the_session, own_number_never_linked,
    own_account_id_asked_as_user_id, own_ids_asked_in_the_other_order, slack_same_user_in_another_workspace,
    slack_workspace_unknown, number_in_a_thread_of_the_group, dm_asked_only_the_group_exists, other_id_asked_as_user_id,
    own_conversation_released_then_the_id_is_held, merged_into_b_while_a_partner_shares_the_number,
    merged_history_while_another_member_runs_the_session, merged_history_only,
    own_number_only_conversation_merged_into_the_full_one,
]


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.__name__)
def test_control_wake_receiver(request, case):
    board = request.getfixturevalue("rig")
    asked, right = case(Chats(board))
    sub = dict(chat_id="G", chat_type="group", thread_id="", user_id="", user_id_alt="", scope_id="")
    sub.update({name: value for name, value in asked.items() if name != "platform"})
    plat = asked.get("platform", P.TELEGRAM)
    if right is None:
        with pytest.raises(StoredRouteGone):
            board.runner()._control_source(plat, board.adapter, sub, None)
        return
    source, _ = board.runner()._control_source(plat, board.adapter, sub, None)
    assert board.store._generate_session_key(source) == right.session_key
