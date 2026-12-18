"""!ai <question>: ask an AI and get the answer back in the chat.

Free providers are tried first, in this order, and the first one that answers wins (if one is rate limited or down
the next one is used):
  1. Google Gemini   GEMINI_API_KEY      free tier, no card   https://aistudio.google.com/apikey
  2. Groq (Llama 70B) GROQ_API_KEY       free tier, very fast https://console.groq.com/keys
  3. OpenRouter       OPENROUTER_API_KEY free models          https://openrouter.ai/keys
  4. Anthropic Claude ANTHROPIC_API_KEY  paid, optional
Set at least one key. Models can be changed with GEMINI_MODEL / GROQ_MODEL / OPENROUTER_MODEL / AI_MODEL."""
import requests

import config

SYSTEM = ("You are a helpful, accurate AI assistant answering inside an Instagram chat. Reply in the user's language. "
          "Be direct and concise (a few short paragraphs at most). Plain text only: no markdown, no headings, no "
          "asterisks or backticks, because Instagram shows them literally. If you are not sure, say so.")
_S = requests.Session()


class _Skip(Exception):
    """This provider can't answer right now (limit, outage, bad key): try the next one."""


def _openai_style(name, url, key, model, content):
    r = _S.post(url, timeout=config.AI_TIMEOUT, headers={"Authorization": f"Bearer {key}"}, json={
        "model": model, "max_tokens": config.AI_MAX_TOKENS,
        "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": content}]})
    if r.status_code != 200:
        raise _Skip(f"{name} {r.status_code}")
    try:
        text = (r.json()["choices"][0]["message"].get("content") or "").strip()
    except Exception:
        text = ""
    if not text:
        raise _Skip(f"{name} empty")
    return text


def _anthropic(key, model, content):
    r = _S.post("https://api.anthropic.com/v1/messages", timeout=config.AI_TIMEOUT, headers={
        "x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
        json={"model": model, "max_tokens": config.AI_MAX_TOKENS, "system": SYSTEM,
              "messages": [{"role": "user", "content": content}]})
    if r.status_code != 200:
        raise _Skip(f"anthropic {r.status_code}")
    text = "".join(b.get("text", "") for b in r.json().get("content", []) if b.get("type") == "text").strip()
    if not text:
        raise _Skip("anthropic empty")
    return text


def providers():
    """[(name, callable(content))] for every key that is set, free ones first."""
    out = []
    if config.GEMINI_API_KEY:
        out.append(("Gemini", lambda c: _openai_style(
            "gemini", "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
            config.GEMINI_API_KEY, config.GEMINI_MODEL, c)))
    if config.GROQ_API_KEY:
        out.append(("Groq", lambda c: _openai_style(
            "groq", "https://api.groq.com/openai/v1/chat/completions", config.GROQ_API_KEY, config.GROQ_MODEL, c)))
    if config.OPENROUTER_API_KEY:
        out.append(("OpenRouter", lambda c: _openai_style(
            "openrouter", "https://openrouter.ai/api/v1/chat/completions", config.OPENROUTER_API_KEY,
            config.OPENROUTER_MODEL, c)))
    if config.ANTHROPIC_API_KEY:
        out.append(("Claude", lambda c: _anthropic(config.ANTHROPIC_API_KEY, config.AI_MODEL, c)))
    return out


def ask(question, context=None):
    """Return the answer (plain text). `context` is an optional earlier message the user replied to."""
    provs = providers()
    if not provs:
        raise RuntimeError("AI is not set up: add a free GEMINI_API_KEY (aistudio.google.com/apikey) or GROQ_API_KEY "
                           "(console.groq.com/keys)")
    content = question if not context else f"(The user is replying to this message: {context[:1500]!r})\n\n{question}"
    content = content[:6000]
    errors = []
    for name, fn in provs:
        try:
            return fn(content)
        except _Skip as e:
            errors.append(str(e))
        except requests.RequestException as e:
            errors.append(f"{name} {type(e).__name__}")
    raise RuntimeError("every AI provider failed (" + ", ".join(errors) + ")")
