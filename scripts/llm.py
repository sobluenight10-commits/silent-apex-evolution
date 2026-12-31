"""OpenAI-compatible chat client with strict JSON extraction and budget guard."""
from __future__ import annotations

import json
import os
from typing import Any

import requests


class LLMError(RuntimeError):
    pass


def _extract_json(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        if cleaned.startswith("json"):
            cleaned = cleaned[4:]
        cleaned = cleaned.strip()
    try:
        value = json.loads(cleaned)
    except json.JSONDecodeError:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start < 0 or end <= start:
            raise LLMError("LLM response did not contain a JSON object")
        value = json.loads(cleaned[start : end + 1])
    if not isinstance(value, dict):
        raise LLMError("LLM response was not a JSON object")
    return value


def complete_json(system_prompt: str, user_payload: dict[str, Any], max_tokens: int = 6000) -> dict[str, Any]:
    api_key = os.environ.get("LLM_API_KEY", "").strip()
    base_url = os.environ.get("LLM_BASE_URL", "https://api.moonshot.ai/v1").rstrip("/")
    model = os.environ.get("LLM_MODEL", "").strip()
    if not api_key or not model:
        raise LLMError("LLM_API_KEY or LLM_MODEL is not configured")

    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
        ],
        "temperature": 0.35,
        "max_tokens": max_tokens,
        "response_format": {"type": "json_object"},
    }
    response = requests.post(
        f"{base_url}/chat/completions",
        headers={"Authorization": f"Bearer {api_key}"},
        json=payload,
        timeout=180,
    )
    if response.status_code in (400, 404, 422):
        # Not every OpenAI-compatible provider supports response_format.
        payload.pop("response_format", None)
        response = requests.post(
            f"{base_url}/chat/completions",
            headers={"Authorization": f"Bearer {api_key}"},
            json=payload,
            timeout=180,
        )
    if response.status_code != 200:
        raise LLMError(f"LLM HTTP {response.status_code}")
    try:
        content = response.json()["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise LLMError("LLM response missing completion content") from exc
    return _extract_json(content)
