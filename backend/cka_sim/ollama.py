"""Ollama generates DSL data, never scripts, manifests or graders."""
import os
from urllib.parse import urlsplit
import httpx
from .models import Scenario

from .generation_contract import (
    GenerationError, SYSTEM, read_response, require_generated_type, validate_generated_scenario,
)


def generate(*, model: str, scenario_type: str = "deployment_scale",
             base_url: str | None = None, transport: httpx.BaseTransport | None = None) -> Scenario:
    require_generated_type(scenario_type)
    if not model or len(model) > 120:
        raise ValueError("Invalid model")
    url = (base_url or os.getenv("OLLAMA_URL", "http://127.0.0.1:11434")).rstrip("/")
    parts = urlsplit(url)
    if (parts.scheme != "http" or parts.hostname not in ("localhost", "127.0.0.1", "::1")
            or parts.username or parts.password or parts.query or parts.fragment
            or parts.path not in ("", "/")):
        raise GenerationError("Ollama must be accessed through a local loopback URL")
    payload = {
        "model": model, "system": SYSTEM,
        "prompt": f"Generate one varied CKA lab of type {scenario_type}.",
        "format": Scenario.model_json_schema(), "stream": False,
        "options": {"temperature": 0.6},
    }
    try:
        with httpx.Client(timeout=120, transport=transport, trust_env=False,
                          follow_redirects=False) as client:
            with client.stream("POST", url + "/api/generate", json=payload,
                               headers={"Accept-Encoding": "identity"}) as response:
                envelope = read_response(response)
        return validate_generated_scenario(envelope["response"], scenario_type)
    except (httpx.HTTPError, ValueError, KeyError, TypeError, RecursionError):
        raise GenerationError("Ollama request or schema validation failed") from None
