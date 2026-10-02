class Search:
    """Product search with prefix autocomplete."""

    def __init__(self, index):
        self.index = index

    def suggest(self, prefix: str) -> list[str]:
        return self.index.completions.create(prefix=prefix, limit=8)
