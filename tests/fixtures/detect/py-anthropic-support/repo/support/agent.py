import os

import anthropic

claude = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
MODEL = os.environ.get("SUPPORT_MODEL", "claude-3-5-haiku-20241022")


def reply(ticket: str) -> str:
    message = claude.messages.create(
        model=MODEL,
        max_tokens=1024,
        messages=[{"role": "user", "content": ticket}],
    )
    return message.content[0].text


def stream_reply(ticket: str):
    with claude.messages.stream(model="claude-3-5-haiku-20241022", max_tokens=512,
                                messages=[{"role": "user", "content": ticket}]) as stream:
        yield from stream.text_stream
