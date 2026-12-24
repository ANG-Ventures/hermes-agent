"""Prompt-string expansion that runs text the scanners read as data (moved out of :mod:`approval.detection.patterns`, size cap)."""

from approval.detection.ansi_c import expand_ansi_c_quotes

# Bash expands `${name@P}` and, under `set -x`, PS4 as prompt strings: prompt escapes are decoded
# (`\140` is a backtick) and, with `promptvars` on (the default), command substitution then runs, so
# a value that reads as data (`a='\140touch marker\140'`) executes when expanded. The other
# @-transforms (Q K k A a E u U L) do not prompt-expand: they produce a word that is not re-parsed —
# no more hidden than a plain `$name`.
_QUOTE_CHARS = str.maketrans("", "", "'\"\\")


def _may_expand_prompt_string(command: str) -> bool:
    """Whether *command* contains ``@P}`` or names PS4, wherever it appears.

    Bash only accepts the operator as a literal ``@P}`` (modulo backslash-newline), so the text test
    is exact for what runs, but where it runs is not judged: heredoc bodies, ANSI-C quoting, quotes
    inside ``$(…)`` and carriers such as ``xargs bash -c`` or ``trap`` make a quote or comment walk
    disagree with bash. A quoted or commented mention is flagged too. PS4 is matched as a substring
    with quotes and backslashes removed (``export P"S4"=…`` assigns it), with no name boundary: an
    option cluster can carry the name (``printf -vPS4``), so ``GPS4`` or ``$PS40`` prompt too. Both
    checks also run on the ``$'…'``-decoded text, as the hardline floor reads it: a shell started
    with ``bash -c $'${a@\\x50}'`` reads the decoded operator. Both are linear in the length."""
    return any(_names_prompt_expansion(text) for text in (command, expand_ansi_c_quotes(command)))


def _names_prompt_expansion(command: str) -> bool:
    text = command.replace("\\\n", "")  # bash joins backslash-newline before it reads `${`
    return "@P}" in text or "PS4" in text.translate(_QUOTE_CHARS)
