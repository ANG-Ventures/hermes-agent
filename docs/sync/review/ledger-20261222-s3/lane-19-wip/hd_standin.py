f='approval/detection/shell_heredoc.py'
s=open('../x/hd.up.py').read()
def rep(a,b):
    global s
    assert s.count(a)==1,(s.count(a),a[:90]); s=s.replace(a,b)
rep('''def _inert_heredoc_body_ranges(
        command: str, consumer_re: re.Pattern = _INERT_HEREDOC_CONSUMER_RE) -> list[tuple[int, int]]:
''','''def _semicolon_chain_owner_is_inert(
        command: str, start: int, specs: list, operators: list[tuple[int, str]], consumer_re: re.Pattern) -> bool:
    """Fork #920/#933 (cron lifecycle guard): one quoted heredoc whose owning simple command is
    followed by ``;``. The command bearing ``<<`` owns stdin, so ``python3 - <<'EOF'; echo done`` is
    still a python body; a pipe or conditional before the ``;`` stays ambiguous."""
    opener = specs[0][3]
    before = [i + len(op) for i, op in operators if i < opener]
    after = [(i, op) for i, op in operators if i > opener]
    return (len(specs) == 1 and bool(after) and after[0][1] == ";"
            and bool(consumer_re.search(_mask_simple_quotes(command[before[-1] if before else start:after[0][0]]))))


def _inert_heredoc_body_ranges(
        command: str, consumer_re: re.Pattern = _INERT_HEREDOC_CONSUMER_RE, *,
        python_semicolon_chain: bool = False) -> list[tuple[int, int]]:
''')
rep('''            if _heredoc_feeds_only_inert_owner(command, command_start, command_end, specs[0][3], operators, consumer_re):
''','''            if _heredoc_feeds_only_inert_owner(
                command, command_start, command_end, specs[0][3], operators, consumer_re
            ) or (python_semicolon_chain and _semicolon_chain_owner_is_inert(
                command, command_start, specs, operators, consumer_re
            )):
''')
rep('''def strip_inert_heredoc_bodies(command: str, *, mask_code_consumers: bool = True) -> str:
''','''_PYTHON_HEREDOC_CONSUMER_RE = re.compile(_CONSUMER_PREFIX + r"python(?:3(?:\\.\\d+)*)?(?=\\s|$)", re.IGNORECASE)


def inert_python_heredoc_bodies(command: str, *, semicolon_chain: bool = False) -> tuple[str, ...]:
    """Safely bounded python stdin source (fork #920): the cron lifecycle guard scans it as Python."""
    return tuple(command[start:end] for start, end in _inert_heredoc_body_ranges(
        command, _PYTHON_HEREDOC_CONSUMER_RE, python_semicolon_chain=semicolon_chain))


def strip_inert_heredoc_bodies(
        command: str, *, mask_code_consumers: bool = True, python_semicolon_chain: bool = False) -> str:
''')
rep('''    return _replace_ranges(command, _inert_heredoc_body_ranges(command, consumer_re), keep_newlines=True)
''','''    return _replace_ranges(command, _inert_heredoc_body_ranges(
        command, consumer_re, python_semicolon_chain=python_semicolon_chain), keep_newlines=True)
''')
open(f,'w').write(s)
