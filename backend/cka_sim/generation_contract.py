"""Shared response boundary for untrusted scenario generation providers."""
import json

import httpx

from .models import Scenario

SYSTEM = """You design ORIGINAL Kubernetes CKA practice labs.
Return ONLY a valid JSON object following the exact provided schema.
Never include commands, YAML, Kubernetes manifests, URLs, credentials, scripts or grading logic.
deployment_scale: replicas must differ, selectors equal.
service_selector: selectors must differ, replicas equal.
Namespace must start with cka-. All object names must be DNS labels.
Story in Spanish, short, neutral, realistic and without a solution.
"""

MAX_RESPONSE_BYTES = 65_536


class GenerationError(RuntimeError):
    pass


def require_generated_type(scenario_type: str) -> None:
    if scenario_type not in ("deployment_scale", "service_selector"):
        raise ValueError("Unsupported scenario type")


def read_response(response: httpx.Response) -> dict:
    """Bound the received body before JSON decoding; reject compression."""
    response.raise_for_status()
    if response.headers.get("content-encoding", "identity").lower().strip() != "identity":
        raise GenerationError("Provider response encoding rejected")
    body = bytearray()
    for chunk in response.iter_bytes(chunk_size=8192):
        if len(body) + len(chunk) > MAX_RESPONSE_BYTES:
            raise GenerationError("Provider response exceeds size limit")
        body.extend(chunk)
    envelope = json.loads(body)
    if not isinstance(envelope, dict):
        raise GenerationError("Provider response must be a JSON object")
    return envelope


def validate_generated_scenario(raw: str, scenario_type: str) -> Scenario:
    if not isinstance(raw, str):
        raise GenerationError("Provider result is not structured JSON")
    scenario = Scenario.model_validate_json(raw)
    if scenario.scenario_type != scenario_type:
        raise GenerationError("Provider returned another scenario type")
    return scenario
