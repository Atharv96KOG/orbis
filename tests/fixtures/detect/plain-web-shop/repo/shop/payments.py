import os

import requests


def charge(amount_cents: int, token: str) -> dict:
    return requests.post(
        "https://api.stripe.com/v1/charges",
        data={"amount": amount_cents, "currency": "usd", "source": token},
        auth=(os.environ["STRIPE_SECRET_KEY"], ""),
        timeout=20,
    ).json()
