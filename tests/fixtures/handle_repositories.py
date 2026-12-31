"""A base for the fake stores of gateway tests."""


class HandleRepositories:
    """A fake store that is its own storage handle: every repository it is read through is the fake itself."""

    sessions = messages = lineage = coordination = property(lambda self: self)

    def create_with_transcript(self, spec, messages):
        self.create(spec)
        return self.append_batch(spec.session_id, messages)
