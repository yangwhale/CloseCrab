"""Gemini calls through a Gemini-API-compatible gateway (e.g. a LiteLLM proxy).

Switch: ``GOOGLE_GEMINI_BASE_URL``. When it is set, Gemini calls use api-key mode —
google-genai reads that variable itself as the base URL and sends the key in
``x-goog-api-key``; the key comes from ``GEMINI_API_KEY`` (or ``GOOGLE_API_KEY``) and can
be any format (a gateway key, not necessarily ``AIza...``). Vertex / ADC is not touched.

When it is not set, callers keep their original behaviour (Vertex with the project from
the environment). Nothing here hard-codes a gateway address.
"""

import os


def gateway_base_url() -> str:
    """Gateway base URL without trailing slash, or "" when gateway mode is off."""
    return os.environ.get("GOOGLE_GEMINI_BASE_URL", "").strip().rstrip("/")


def gateway_enabled() -> bool:
    return bool(gateway_base_url())


def gateway_api_key() -> str:
    return (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()


def gateway_client(**kwargs):
    """google-genai client for gateway mode. ``vertexai=False`` explicitly, so a stray
    ``GOOGLE_GENAI_USE_VERTEXAI=true`` in the environment cannot flip it back to Vertex."""
    from google import genai

    key = gateway_api_key()
    if not key:
        raise RuntimeError("GOOGLE_GEMINI_BASE_URL is set but GEMINI_API_KEY is empty")
    return genai.Client(api_key=key, vertexai=False, **kwargs)
