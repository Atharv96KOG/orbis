from fastapi import FastAPI

from app.llm import answer, summarize

app = FastAPI()


@app.post("/ask")
def ask(question: str) -> dict:
    return {"answer": answer(question)}


@app.post("/summary")
def summary(text: str) -> dict:
    return {"summary": summarize(text)}
