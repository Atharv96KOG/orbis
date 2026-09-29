class _Completions:
    def create(self, model: str, prompt: str, max_tokens: int = 256):
        raise NotImplementedError("stub: real client posts to base_url")


class _Chat:
    def __init__(self):
        self.completions = _Completions()


class InferenceClient:
    """OpenAI-compatible client pointed at our own vLLM deployment."""

    def __init__(self, base_url: str):
        self.base_url = base_url
        self.chat = _Chat()
