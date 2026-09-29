"""
A small, realistic RAG-style service: FastAPI front door, a Postgres
lookup, and a call out to an LLM-serving backend. This is the repo Orbis
will build a twin of and then answer "what should we run this on".
"""
import os

from fastapi import FastAPI

from app.db import OrderStore
from app.llm_client import InferenceClient

app = FastAPI()
db = OrderStore(dsn=os.environ.get("DATABASE_URL", "postgres://localhost/orders"))
llm = InferenceClient(base_url=os.environ.get("LLM_ENDPOINT", "http://inference-svc:8000"))


class SupportAgent:
    """Answers a customer support question using order context + an LLM."""

    def __init__(self, store: OrderStore, client: InferenceClient):
        self.store = store
        self.client = client

    def handle(self, order_id: str, question: str) -> str:
        order = self.store.query("SELECT * FROM orders WHERE id = ?", order_id)
        prompt = f"Order: {order}\nQuestion: {question}\nAnswer:"
        response = self.client.chat.completions.create(
            model="llama-3-70b-instruct",
            prompt=prompt,
            max_tokens=256,
        )
        return response.text


agent = SupportAgent(store=db, client=llm)


@app.post("/support/ask")
def ask_support(order_id: str, question: str):
    return {"answer": agent.handle(order_id, question)}


@app.get("/health")
def health():
    return {"status": "ok"}
