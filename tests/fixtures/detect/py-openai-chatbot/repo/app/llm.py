from openai import OpenAI

from app.config import CHAT_MODEL, EMBEDDING_MODEL

client = OpenAI()


def answer(question: str) -> str:
    response = client.chat.completions.create(
        model=CHAT_MODEL,
        messages=[{"role": "user", "content": question}],
    )
    return response.choices[0].message.content


def summarize(text: str) -> str:
    result = client.responses.create(model="gpt-4.1", input=f"Summarize: {text}")
    return result.output_text


def embed(texts: list[str]) -> list[list[float]]:
    return [d.embedding for d in client.embeddings.create(model=EMBEDDING_MODEL, input=texts).data]
