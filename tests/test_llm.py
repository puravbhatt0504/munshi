import httpx
import openai
import pytest

from munshi import llm

REQ = httpx.Request("POST", "https://example.invalid")


def fake_call(fail_groq_with):
    calls = []

    def _call(provider, messages, tools, **extra):
        calls.append(provider)
        if provider == "groq" and fail_groq_with:
            raise fail_groq_with
        return llm.Reply(None, provider, "m", 0.0, 0, 0)
    return _call, calls


@pytest.mark.parametrize("err", [
    openai.APITimeoutError(request=REQ),
    openai.RateLimitError("429", response=httpx.Response(429, request=REQ), body=None),
])
def test_falls_back_to_gemini_when_groq_is_unavailable(monkeypatch, err):
    _call, calls = fake_call(err)
    monkeypatch.setattr(llm, "_call", _call)
    assert llm.chat([]).provider == "gemini"
    assert calls == ["groq", "gemini"]


def test_no_fallback_when_groq_works(monkeypatch):
    _call, calls = fake_call(None)
    monkeypatch.setattr(llm, "_call", _call)
    assert llm.chat([]).provider == "groq"
    assert calls == ["groq"]


def test_bad_request_is_not_hidden_by_fallback(monkeypatch):
    err = openai.BadRequestError("400", response=httpx.Response(400, request=REQ), body=None)
    _call, calls = fake_call(err)
    monkeypatch.setattr(llm, "_call", _call)
    with pytest.raises(openai.BadRequestError):
        llm.chat([])
    assert calls == ["groq"]
