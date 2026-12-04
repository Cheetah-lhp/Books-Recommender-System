"""HTTP client for the hybrid model service (ALS + content + popularity)."""

from __future__ import annotations

import logging
from typing import Any, Optional

import httpx

from app.core.config import settings

logger = logging.getLogger(__name__)

# One pooled client for both endpoints: TCP/TLS keepalive reused across requests.
_client = httpx.Client(timeout=httpx.Timeout(5.0, connect=2.0), limits=httpx.Limits(max_connections=20, max_keepalive_connections=10))


def _headers() -> dict[str, str]:
    headers = {"content-type": "application/json"}
    if settings.ML_API_KEY:
        headers["authorization"] = f"Bearer {settings.ML_API_KEY}"
    return headers


def session_recommend_from_model(payload: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Call POST /session/recommend (503 = session model not loaded -> None)."""
    base = (settings.ML_RECOMMENDER_URL or "").rstrip("/")
    if not base:
        return None
    try:
        response = _client.post(
            f"{base}/session/recommend", json=payload, headers=_headers(),
            timeout=httpx.Timeout(settings.ML_SESSION_TIMEOUT_SECONDS, connect=2.0),
        )
        response.raise_for_status()
        data = response.json()
        return data if isinstance(data, dict) else None
    except (httpx.HTTPError, ValueError, TypeError) as error:
        logger.warning("Session recommender unavailable: %s", error)
        return None


def recommend_from_model(payload: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Call POST /recommend on the model service.

    Returns the parsed JSON body, or None when the service is unreachable/errors.
    Callers must not fall back to heuristic scoring.
    """
    base = (settings.ML_RECOMMENDER_URL or "").rstrip("/")
    if not base:
        logger.warning("ML_RECOMMENDER_URL is empty; recommendations unavailable")
        return None

    try:
        response = _client.post(
            f"{base}/recommend", json=payload, headers=_headers(),
            timeout=httpx.Timeout(settings.ML_RECOMMEND_TIMEOUT_SECONDS, connect=2.0),
        )
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict):
            return None
        return data
    except (httpx.HTTPError, ValueError, TypeError) as error:
        logger.warning("Hybrid recommender unavailable: %s", error)
        return None
