"""Claims intake: every scanned claim on the queue is read into structured fields, around the clock."""
import json

from openai import OpenAI
from pydantic import BaseModel

from svc.queue import next_claim, save

client = OpenAI()


class Claim(BaseModel):
    member_id: str
    provider_npi: str
    diagnosis_codes: list[str]
    procedure_codes: list[str]
    billed_amount: float
    service_date: str


def extract(document: str) -> Claim:
    return client.beta.chat.completions.parse(
        model="gpt-4.1",
        messages=[{"role": "system", "content": "Read the claim. Return only the fields in the schema."},
                  {"role": "user", "content": document}],
        response_format=Claim,
    ).choices[0].message.parsed


def run() -> None:
    while True:
        claim_id, document = next_claim()
        save(claim_id, json.loads(extract(document).model_dump_json()))
