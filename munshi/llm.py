"""LLM calls: Groq first, then OpenRouter, then Gemini. All three speak the OpenAI chat format,
so one client class and one message format serve them all; only base_url differs."""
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
    # Free tier, 50 requests a day. gpt-oss-120b:free was withdrawn (404) by 2026-12-11; this one passed
    # a refusal, an invoice check and all 3 invoice extractions in a manual check that day.
    "openrouter": ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY", "nvidia/nemotron-3-ultra-550b-a55b:free"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai/", "GEMINI_API_KEY", "gemini-2.5-flash"),
}
# Errors that mean "this provider is unavailable right now", so the other one should be tried.
# A 400 (bad request) is not here: the same request would fail on the other provider too.
FALLBACK_ON = (openai.APITimeoutError, openai.APIConnectionError, openai.RateLimitError, openai.InternalServerError)
AUTO_ORDER = ("groq", "openrouter", "gemini")  # a provider whose key is not set is skipped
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
    """provider='auto' walks AUTO_ORDER, moving on when a provider is down/slow/rate-limited.
    A named provider ('groq', 'openrouter', 'gemini') forces that one (the eval uses this)."""
    if provider != "auto":
        return _call(provider, messages, tools, **extra)
    chain = [p for p in AUTO_ORDER if os.environ.get(PROVIDERS[p][1])] or ["groq"]  # no keys: Groq's KeyError says why
    for p in chain[:-1]:
        try:
            return _call(p, messages, tools, **extra)
        except FALLBACK_ON:
            pass
    for wait in (*RETRY_WAITS_S, None):  # the last provider has nothing behind it, so retry its 503s
        try:
            return _call(chain[-1], messages, tools, **extra)
        except openai.InternalServerError:  # 5xx only: a timeout or a 400 is not retried
            if wait is None:
                raise
            time.sleep(wait)


def ask_json(prompt: str, provider: str = "auto") -> str:
    """One prompt in, one JSON string out. Used for invoice extraction."""
    return chat([{"role": "user", "content": prompt}], provider=provider,
                response_format={"type": "json_object"}).message.content
