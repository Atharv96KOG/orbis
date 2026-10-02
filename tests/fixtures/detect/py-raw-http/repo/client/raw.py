import os

import httpx
import requests

OPENAI_URL = "https://api.openai.com/v1/chat/completions"
ANTHROPIC_BASE = "https://api.anthropic.com"


def openai_chat(prompt: str) -> dict:
    payload = {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": prompt}]}
    headers = {"Authorization": f"Bearer {os.environ['OPENAI_API_KEY']}"}
    return requests.post(OPENAI_URL, json=payload, headers=headers, timeout=30).json()


def claude(prompt: str) -> dict:
    response = httpx.post(
        f"{ANTHROPIC_BASE}/v1/messages",
        json={"model": "claude-3-5-haiku-latest", "max_tokens": 256,
              "messages": [{"role": "user", "content": prompt}]},
        headers={"x-api-key": os.environ["ANTHROPIC_API_KEY"], "anthropic-version": "2023-06-01"},
    )
    return response.json()


def weather(city: str) -> dict:
    return requests.get(f"https://api.weather.example.com/v1/{city}", timeout=10).json()
