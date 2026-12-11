"""A scripted stand-in for llm.chat, so loop tests need no network."""
import copy
import json

from openai.types.chat import ChatCompletionMessage

from munshi.llm import Reply


class FakeLLM:
    """Each script item is a reply: a str (final text) or a list of (tool_name, args) tool calls.
    args may be a dict or a raw JSON string. The last item repeats once the script runs out.
    Replies are real SDK message objects, the same type the providers return."""

    def __init__(self, *script):
        self.script = list(script)
        self.seen = []  # the messages each call received

    def __call__(self, messages, tools=None, **kw):
        self.seen.append(copy.deepcopy(messages))
        item = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(item, str):
            msg = {"role": "assistant", "content": item}
        else:
            msg = {"role": "assistant", "tool_calls": [
                {"id": f"call_{len(self.seen)}_{i}", "type": "function",
                 "function": {"name": name, "arguments": args if isinstance(args, str) else json.dumps(args)}}
                for i, (name, args) in enumerate(item)]}
        return Reply(ChatCompletionMessage.model_validate(msg), "fake", "fake", 0.0, 0, 0)
