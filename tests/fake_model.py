"""MOCKED LLM for deterministic agent tests: a scripted OpenAI Agents SDK Model.

Each step receives the conversation items so far and returns the model's next output: a tool call
(`call(name, args)`, args may be a function of the last tool output) or a final message (`say(text)`).
Real-LLM behaviour is tested separately against Groq.
"""
import json
import uuid

from agents.items import ModelResponse
from agents.models.interface import Model
from agents.usage import Usage
from openai.types.responses import ResponseFunctionToolCall, ResponseOutputMessage, ResponseOutputText


def last_tool_output(items) -> dict:
    for it in reversed(items if isinstance(items, list) else []):
        d = it if isinstance(it, dict) else getattr(it, "model_dump", lambda: {})()
        if d.get("type") == "function_call_output":
            try:
                return json.loads(d.get("output") or "{}")
            except (TypeError, ValueError):
                return {"raw": d.get("output")}
    return {}


def call(name, args=None):
    def step(items):
        a = args(last_tool_output(items)) if callable(args) else (args or {})
        return ResponseFunctionToolCall(id=f"fc_{uuid.uuid4().hex[:8]}", call_id=f"call_{uuid.uuid4().hex[:8]}",
                                        name=name, arguments=json.dumps(a), type="function_call")
    return step


def say(text):
    def step(items):
        return ResponseOutputMessage(id=f"msg_{uuid.uuid4().hex[:8]}", role="assistant", status="completed",
                                     type="message", content=[ResponseOutputText(text=text if isinstance(text, str)
                                                                                  else text(last_tool_output(items)),
                                                                                  type="output_text", annotations=[])])
    return step


def fail(exc):
    def step(items):
        raise exc
    return step


class ScriptedModel(Model):
    def __init__(self, steps):
        self.steps, self.i, self.seen_tools = list(steps), 0, []

    async def get_response(self, system_instructions, input, model_settings, tools, output_schema, handoffs, tracing,
                           *, previous_response_id=None, conversation_id=None, prompt=None):
        self.seen_tools = [t.name for t in tools]
        step = self.steps[self.i]
        self.i += 1
        return ModelResponse(output=[step(input)], usage=Usage(requests=1), response_id=None)

    def stream_response(self, *a, **k):
        raise NotImplementedError
