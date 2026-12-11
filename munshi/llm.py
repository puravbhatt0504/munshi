"""LLM calls. Groq first, Gemini as fallback. Both speak the OpenAI chat format,
so one client class and one message format serve both; only base_url differs."""
import os
import time
from dataclasses import dataclass
from functools import cache

import openai
from dotenv import find_dotenv, load_dotenv
from openai import OpenAI

load_dotenv(find_dotenv())  # walks up from this file to E:\Projects\munshi\.env

TIMEOUT_S = 20
PROVIDERS = {  # name: (base_url, env var with the key, model id)
    "groq": ("https://api.groq.com/openai/v1", "GROQ_API_KEY", "openai/gpt-oss-120b"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai/", "GEMINI_API_KEY", "gemini-2.5-flash"),
}
# Errors that mean "this provider is unavailable right now", so the other one should be tried.
# A 400 (bad request) is not here: the same request would fail on the other provider too.
FALLBACK_ON = (openai.APITimeoutError, openai.APIConnectionError, openai.RateLimitError, openai.InternalServerError)
# Gemini is the last resort, and its free tier often answers 503 "overloaded" for a few seconds.
RETRY_WAITS_S = (2, 4)


@dataclass
class Reply:
    message: object          # has .content and .tool_calls
    provider: str
    model: str
    latency_s: float
    prompt_tokens: int
    completion_tokens: int


@cache
def _client(provider: str) -> OpenAI:
    base_url, key_var, _ = PROVIDERS[provider]
    # max_retries=0: otherwise the SDK silently retries and a 20 s timeout becomes 60 s.
    return OpenAI(base_url=base_url, api_key=os.environ[key_var], timeout=TIMEOUT_S, max_retries=0)


def _call(provider: str, messages: list, tools: list | None, **extra) -> Reply:
    model = PROVIDERS[provider][2]
    if tools:
        extra["tools"] = tools
    t0 = time.perf_counter()
    r = _client(provider).chat.completions.create(model=model, messages=messages, temperature=0, **extra)
    usage = r.usage
    return Reply(r.choices[0].message, provider, model, round(time.perf_counter() - t0, 2),
                 usage.prompt_tokens if usage else 0, usage.completion_tokens if usage else 0)


def chat(messages: list, tools: list | None = None, provider: str = "auto", **extra) -> Reply:
    """provider='auto' tries Groq, then Gemini if Groq is down/slow/rate-limited.
    'groq' or 'gemini' forces one provider (the eval uses this)."""
    if provider != "auto":
        return _call(provider, messages, tools, **extra)
    try:
        return _call("groq", messages, tools, **extra)
    except FALLBACK_ON:
        for wait in (*RETRY_WAITS_S, None):
            try:
                return _call("gemini", messages, tools, **extra)
            except openai.InternalServerError:  # 5xx only: a timeout or a 400 is not retried
                if wait is None:
                    raise
                time.sleep(wait)


def ask_json(prompt: str, provider: str = "auto") -> str:
    """One prompt in, one JSON string out. Used for invoice extraction."""
    return chat([{"role": "user", "content": prompt}], provider=provider,
                response_format={"type": "json_object"}).message.content
