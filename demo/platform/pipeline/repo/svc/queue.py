"""The claims queue (SQS in production)."""


def next_claim() -> tuple[str, str]:
    raise NotImplementedError


def save(claim_id: str, fields: dict) -> None:
    raise NotImplementedError
