# throwaway: conflicted files of other lanes -> histogram merge, conflict hunks on the given side
side=$1; shift
for f in "$@"; do git show :1:$f>/tmp/b30; git show :2:$f>/tmp/o30; git show :3:$f>/tmp/t30; git merge-file -p --$side --diff-algorithm=histogram /tmp/o30 /tmp/b30 /tmp/t30 > $f; .venv/bin/python -m py_compile $f && echo ok $f; done
