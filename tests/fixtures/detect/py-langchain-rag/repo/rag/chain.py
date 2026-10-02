from langchain_anthropic import ChatAnthropic
from langchain_core.prompts import ChatPromptTemplate
from langchain_openai import ChatOpenAI, OpenAIEmbeddings

llm = ChatOpenAI(model="gpt-4o", temperature=0)
fallback = ChatAnthropic(model_name="claude-3-5-sonnet-latest", max_tokens=1024)
embeddings = OpenAIEmbeddings(model="text-embedding-3-large")

prompt = ChatPromptTemplate.from_messages([("system", "Answer from the context."), ("human", "{question}")])


def build_chain(retriever):
    return {"context": retriever, "question": lambda q: q} | prompt | llm.with_fallbacks([fallback])
