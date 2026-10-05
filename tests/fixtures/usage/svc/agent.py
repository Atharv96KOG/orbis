from fastapi import FastAPI
from openai import OpenAI
import chromadb
app = FastAPI()
client = OpenAI()
TOOLS = [{"type": "function", "function": {"name": "lookup_order"}}]

@app.post("/chat")
def chat(history: list):
    messages = list(history)
    while True:
        resp = client.chat.completions.create(model="gpt-4.1", messages=messages, tools=TOOLS, stream=False)
        msg = resp.choices[0].message
        if not msg.tool_calls:
            return msg.content
        messages.append(msg)

def classify(text):
    return client.chat.completions.create(model="gpt-4o-mini", max_tokens=1, logit_bias={"123": 100},
                                          messages=[{"role": "user", "content": text}])

def extract(text):
    return client.beta.chat.completions.parse(model="gpt-4o-mini", messages=[], response_format=Order)

def embed(texts):
    return client.embeddings.create(model="text-embedding-3-small", input=texts)


def nightly(rows):  # module-level imports aren't a reason to call this an agent
    return client.chat.completions.create(model="gpt-4o-mini", messages=[{"role": "user", "content": str(rows)}])
