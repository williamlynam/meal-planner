"""The two small model jobs (parsing ingredient lines, picking an HEB product)
go through here, so they can run on Claude or on a local model via Ollama.

  MEALAGENT_LLM=ollama     local model, no API usage (default model qwen3:4b)
  MEALAGENT_LLM=anthropic  Claude, needs ANTHROPIC_API_KEY
"""
from __future__ import annotations

import os
import re

PROVIDER = os.environ.get("MEALAGENT_LLM", "anthropic").lower()
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434").rstrip("/")
DEFAULT_MODEL = {"anthropic": "claude-sonnet-5-5", "ollama": "qwen3:4b"}
MODEL = os.environ.get("MEALAGENT_MODEL") or DEFAULT_MODEL.get(PROVIDER, "")

# Small local models drop or shift lines when given several at once, so they get one.
PARSE_BATCH = 1 if PROVIDER == "ollama" else 40


class ModelError(RuntimeError):
    """The model couldn't answer, in words that say what to fix."""


def complete(system: str, user: str, max_tokens: int = 4096, json_mode: bool | dict = False) -> str:
    """Return the model's text reply. Pass a JSON schema as json_mode to make the reply
    follow it; True asks Ollama for any valid JSON (Claude gets that from the prompt).
    max_tokens caps a local model only: Claude's cap also has to fit its thinking."""
    if PROVIDER == "ollama":
        return _ollama(system, user, max_tokens, json_mode)
    if PROVIDER != "anthropic":
        raise ValueError(f"MEALAGENT_LLM must be 'anthropic' or 'ollama', not {PROVIDER!r}")
    return _claude(system, user, json_mode)


def _claude(system: str, user: str, json_mode: bool | dict = False) -> str:
    import anthropic

    # Reading an ingredient line or a product label is routine work, so low effort.
    output: dict = {"effort": "low"}
    if isinstance(json_mode, dict):
        output["format"] = {"type": "json_schema", "schema": json_mode}
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise ModelError("Claude needs an API key: " + status()[1])
    try:
        msg = anthropic.Anthropic(timeout=120).messages.create(
            model=MODEL, max_tokens=16000, system=system, output_config=output,
            messages=[{"role": "user", "content": user}])
    except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as e:
        raise ModelError("Claude didn't accept the API key. Check ANTHROPIC_API_KEY.") from e
    except anthropic.NotFoundError as e:
        raise ModelError(f"Claude has no model called {MODEL}. Check MEALAGENT_MODEL.") from e
    except anthropic.RateLimitError as e:
        raise ModelError("Claude is limiting requests right now. Try again in a minute.") from e
    except anthropic.APIStatusError as e:                # includes an empty credit balance
        raise ModelError(f"Claude couldn't answer: {e.message}") from e
    except anthropic.APIConnectionError as e:
        raise ModelError("Couldn't reach Claude. Check the internet connection.") from e
    if msg.stop_reason != "end_turn":                    # cut short or declined: not a full answer
        raise ModelError(f"Claude stopped early ({msg.stop_reason}).")
    return "".join(b.text for b in msg.content if b.type == "text")   # thinking blocks come first


def _ollama(system: str, user: str, max_tokens: int, json_mode: bool | dict = False) -> str:
    import httpx

    body = {"model": MODEL, "stream": False, "think": False,
            "options": {"temperature": 0, "num_predict": max_tokens},
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}]}
    if json_mode:
        body["format"] = json_mode if isinstance(json_mode, dict) else "json"
    res = httpx.post(f"{OLLAMA_URL}/api/chat", timeout=600, json=body)
    res.raise_for_status()
    msg = res.json()["message"]
    # Some models still put the answer in "thinking" when content comes back empty.
    text = msg.get("content") or msg.get("thinking") or ""
    return re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()


def status() -> tuple[bool, str]:
    """(ready, what to fix) for `mealagent doctor`."""
    if PROVIDER == "anthropic":
        if os.environ.get("ANTHROPIC_API_KEY"):
            return True, ""
        return False, "add ANTHROPIC_API_KEY to .env, or set MEALAGENT_LLM=ollama"
    if PROVIDER != "ollama":
        return False, "set MEALAGENT_LLM to anthropic or ollama"
    import httpx

    try:
        tags = httpx.get(f"{OLLAMA_URL}/api/tags", timeout=5).json()
    except Exception:
        return False, "start Ollama (install from ollama.com)"
    names = {m.get("name") for m in tags.get("models", [])}
    if MODEL in names or f"{MODEL}:latest" in names:
        return True, ""
    return False, f"run `ollama pull {MODEL}`"
