from openai import AsyncOpenAI
import json
from mini_adk import BaseLlm, Content, Part, FunctionCall

# 安装依赖: pip install openai
class OpenAiLlm(BaseLlm):
    def __init__(self, model: str = "gpt-4o-mini", api_key: str | None = None, base_url: str | None = None):
        self.client = AsyncOpenAI(api_key=api_key, base_url=base_url)
        self.model = model

    async def generate(self, system_instruction, contents, tools) -> Content:
        messages = [{"role": "system", "content": system_instruction}]
        for c in contents:
            if c.role == "user":
                messages.append({"role": "user", "content": c.text})
            elif c.role == "model":
                tcs = [
                    {"id": p.function_call.id, "type": "function",
                     "function": {"name": p.function_call.name, "arguments": json.dumps(p.function_call.args)}}
                    for p in c.parts if p.function_call
                ]
                msg = {"role": "assistant", "content": c.text or None}
                if tcs:
                    msg["tool_calls"] = tcs
                messages.append(msg)
            elif c.role == "tool":
                for p in c.parts:
                    if p.function_response:
                        messages.append({
                            "role": "tool",
                            "tool_call_id": p.function_response.id,
                            "content": json.dumps(p.function_response.response, ensure_ascii=False),
                        })

        oai_tools = [{"type": "function", "function": t} for t in tools] or None
        resp = await self.client.chat.completions.create(
            model=self.model, messages=messages, tools=oai_tools
        )
        msg = resp.choices[0].message
        parts = []
        if msg.content:
            parts.append(Part(text=msg.content))
        for tc in (msg.tool_calls or []):
            parts.append(Part(function_call=FunctionCall(
                id=tc.id, name=tc.function.name, args=json.loads(tc.function.arguments)
            )))
        return Content(role="model", parts=parts)
