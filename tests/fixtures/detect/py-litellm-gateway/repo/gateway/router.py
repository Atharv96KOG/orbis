import litellm

from gateway.settings import DEFAULT_MODEL


def complete(prompt: str) -> str:
    response = litellm.completion(model=DEFAULT_MODEL, messages=[{"role": "user", "content": prompt}])
    return response.choices[0].message.content


def complete_cheap(prompt: str) -> str:
    return litellm.completion(model="gpt-4o-mini", messages=[{"role": "user", "content": prompt}])


def complete_local(prompt: str) -> str:
    return litellm.completion(
        model="hosted_vllm/meta-llama/Llama-3.1-8B-Instruct",
        api_base="http://vllm.internal:8000/v1",
        messages=[{"role": "user", "content": prompt}],
    )
