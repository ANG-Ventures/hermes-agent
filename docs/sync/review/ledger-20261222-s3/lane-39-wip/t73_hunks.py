"""Replace diff3 conflict hunks by number, then apply exact-once substitutions."""
import pathlib


class File:
    def __init__(self, path, src=None):
        self.path = pathlib.Path(path)
        self.lines = pathlib.Path(src or path).read_text().split("\n")
        self.hunks = []
        i = 0
        while i < len(self.lines):
            if self.lines[i].startswith("<<<<<<< "):
                a = i
                b = c = None
                while not self.lines[i].startswith(">>>>>>> "):
                    if self.lines[i].startswith("|||||||"):
                        b = i
                    elif self.lines[i] == "=======":
                        c = i
                    i += 1
                self.hunks.append((a, b, c, i))
            i += 1
        self.done = {}

    def ours(self, n):
        a, b, _, _ = self.hunks[n - 1]
        return "\n".join(self.lines[a + 1:b])

    def theirs(self, n):
        _, _, c, d = self.hunks[n - 1]
        return "\n".join(self.lines[c + 1:d])

    def put(self, n, text):
        assert n not in self.done, n
        self.done[n] = text

    def finish(self, subs=()):
        assert set(self.done) == set(range(1, len(self.hunks) + 1)), sorted(
            set(range(1, len(self.hunks) + 1)) - set(self.done))
        out, pos = [], 0
        for n, (a, _, _, d) in enumerate(self.hunks, 1):
            out += self.lines[pos:a]
            if self.done[n] is not None:
                out += self.done[n].split("\n")
            pos = d + 1
        text = "\n".join(out + self.lines[pos:])
        for old, new in subs:
            assert text.count(old) == 1, (text.count(old), old[:120])
            text = text.replace(old, new)
        self.path.write_text(text)
