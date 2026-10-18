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


def complete(system: str, user: str, max_tokens: int = 4096, json_mode: bool | dict = False) -> str:
    """Return the model's text reply. json_mode asks Ollama to emit valid JSON only;
    pass a JSON schema instead of True to make it follow that schema."""
    if PROVIDER == "ollama":
        return _ollama(system, user, max_tokens, json_mode)
    if PROVIDER != "anthropic":
        raise ValueError(f"MEALAGENT_LLM must be 'anthropic' or 'ollama', not {PROVIDER!r}")
    import anthropic

    msg = anthropic.Anthropic().messages.create(
        model=MODEL, max_tokens=max_tokens, system=system,
        messages=[{"role": "user", "content": user}])
    return msg.content[0].text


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
