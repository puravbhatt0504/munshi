import httpx
import openai
import pytest

from munshi import llm

REQ = httpx.Request("POST", "https://example.invalid")


@pytest.fixture(autouse=True)
def keys(monkeypatch):
    """Groq and Gemini configured, OpenRouter not, unless a test sets it. Values are dummies: _call is faked."""
    monkeypatch.setenv("GROQ_API_KEY", "x")
    monkeypatch.setenv("GEMINI_API_KEY", "x")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)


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


def test_gemini_503_is_retried_then_succeeds(monkeypatch):
    calls, waits = [], []

    def _call(provider, messages, tools, **extra):
        calls.append(provider)
        if provider == "groq" or calls.count("gemini") < 3:  # Groq rate-limited, Gemini 503 twice
            raise openai.InternalServerError("503", response=httpx.Response(503, request=REQ), body=None)
        return llm.Reply(None, provider, "m", 0.0, 0, 0)
    monkeypatch.setattr(llm, "_call", _call)
    monkeypatch.setattr(llm.time, "sleep", waits.append)
    assert llm.chat([]).provider == "gemini"
    assert calls == ["groq", "gemini", "gemini", "gemini"] and waits == [2, 4]


def test_gemini_503_gives_up_after_two_retries(monkeypatch):
    calls = []

    def _call(provider, messages, tools, **extra):
        calls.append(provider)
        raise openai.InternalServerError("503", response=httpx.Response(503, request=REQ), body=None)
    monkeypatch.setattr(llm, "_call", _call)
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)
    with pytest.raises(openai.InternalServerError):
        llm.chat([])
    assert calls == ["groq", "gemini", "gemini", "gemini"]


def test_openrouter_sits_between_groq_and_gemini_when_its_key_is_set(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "x")
    calls = []

    def _call(provider, messages, tools, **extra):
        calls.append(provider)
        if provider != "gemini":  # Groq and OpenRouter both rate-limited
            raise openai.RateLimitError("429", response=httpx.Response(429, request=REQ), body=None)
        return llm.Reply(None, provider, "m", 0.0, 0, 0)
    monkeypatch.setattr(llm, "_call", _call)
    assert llm.chat([]).provider == "gemini"
    assert calls == ["groq", "openrouter", "gemini"]


def test_openrouter_answers_when_groq_is_down(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "x")
    _call, calls = fake_call(openai.APITimeoutError(request=REQ))
    monkeypatch.setattr(llm, "_call", _call)
    assert llm.chat([]).provider == "openrouter"
    assert calls == ["groq", "openrouter"]
