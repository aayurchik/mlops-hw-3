import os
from openai import OpenAI

client = OpenAI(base_url=os.environ["LLM_BASE_URL"], api_key=os.environ["LLM_API_KEY"], timeout=30, max_retries=0)
model = os.environ["LLM_MODEL"]

def generate(text, **kwargs):
    return client.chat.completions.create(model=model, messages=[{"role": "user", "content": text}], **kwargs)

response = generate("Что такое облачное хранилище? Ответь одним предложением.")
assert response.choices[0].message.content
print("response:", response.choices[0].message.content)

print("stream:", end=" ")
for chunk in generate("Зачем нужны резервные копии?", stream=True):
    if chunk.choices:
        print(chunk.choices[0].delta.content or "", end="", flush=True)
print()

tools = [{"type": "function", "function": {
    "name": "get_service_status",
    "description": "Get service status",
    "parameters": {"type": "object", "properties": {"service_id": {"type": "string"}}, "required": ["service_id"]}}}]

response = generate("Проверь статус сервиса upload", tools=tools)
calls = response.choices[0].message.tool_calls
assert calls and calls[0].function.name == "get_service_status"
print("tool call:", calls[0].function.name, calls[0].function.arguments)