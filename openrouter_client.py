"""OpenRouter API client for post-processing fallback.

Calls OpenRouter's OpenAI-compatible API when Vertex AI is unavailable (429/timeout).
Uses urllib.request (stdlib) to avoid adding new dependencies.
"""

import json
import logging
import time
import urllib.request
import urllib.error
from pathlib import Path


OPENROUTER_API_URL = "https://openrouter.ai/api/v1/chat/completions"
OPENROUTER_MODEL = "nousresearch/hermes-3-llama-3.1-405b:free"
API_KEY_PATH = Path("~/.config/voice-input/openrouter_api_key").expanduser()


def _read_api_key():
    """Read OpenRouter API key from file. Returns None if unavailable."""
    try:
        key = API_KEY_PATH.read_text(encoding="utf-8").strip()
        if not key:
            return None
        return key
    except (FileNotFoundError, PermissionError, OSError):
        return None


def call_openrouter(system_prompt, user_input, timeout=15):
    """Call OpenRouter API for text polishing.

    Args:
        system_prompt: System prompt string.
        user_input: User input string.
        timeout: Request timeout in seconds.

    Returns:
        Polished text on success, None on any failure.
    """
    api_key = _read_api_key()
    if api_key is None:
        logging.debug("[OPENROUTER] no API key found at %s, skipping", API_KEY_PATH)
        return None

    body = json.dumps({
        "model": OPENROUTER_MODEL,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_input},
        ],
        "temperature": 0.3,
        "provider": {
            "order": ["Venice"],
            "data_collection": "deny",
        },
    }, ensure_ascii=False).encode("utf-8")

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    req = urllib.request.Request(
        OPENROUTER_API_URL, data=body, headers=headers, method="POST"
    )

    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        elapsed = time.time() - t0

        text = data["choices"][0]["message"]["content"]
        logging.info("[TRACE] openrouter: %.2fs (model=%s)", elapsed, OPENROUTER_MODEL)
        return text.strip() if text else None

    except urllib.error.HTTPError as e:
        elapsed = time.time() - t0
        logging.warning(
            "[OPENROUTER] HTTP %d after %.2fs: %s",
            e.code, elapsed, e.reason,
        )
        return None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        elapsed = time.time() - t0
        logging.warning("[OPENROUTER] network error after %.2fs: %s", elapsed, e)
        return None
    except (json.JSONDecodeError, KeyError, IndexError, TypeError) as e:
        elapsed = time.time() - t0
        logging.warning("[OPENROUTER] parse error after %.2fs: %s", elapsed, e)
        return None
