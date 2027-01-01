"""The ``operator-read: required`` line of a card body. ``kanban create`` does not ask for it (t_76494587).

While pipeline approval is on, hermes-home decides from the PR's changed paths and size (config/kept-classes.json), not
from the card: 2026-12-18 to 2027-01-01, 757 PRs of cards with this line merged on the pipeline's approval. With it
paused (state/derived-approve.disabled, or auto_approve off) the line holds the card's PRs again. Other readers: the
create warning (``kanban_create_warnings``) and the wake router, which sends such a card's handback to the operator.
"""
from __future__ import annotations

import re

# hermes-home scripts/lib/operator_read.py FLAG, copied verbatim from ANG-Ventures/hermes-home#16170 head
# 72a7ee9fbdd033a1806b65137011bb4ed46462e1 (t_90d8166f): the marker counts ANYWHERE in the body unless a backtick or
# a quote (' " and the curly forms) sits directly before it.
REQUIRED_RE = re.compile(r"(?i)(?<![`'\"\u2018\u2019\u201c\u201d])operator-read:\s*required\b")
