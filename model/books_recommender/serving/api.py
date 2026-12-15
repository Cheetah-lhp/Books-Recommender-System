from __future__ import annotations

import logging
import os
import secrets
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal

import httpx
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from books_recommender.data.languages import parse_accept_language
from books_recommender.serving.rrf import SOURCE_RUN_ID
from books_recommender.serving.runtime import DemoRecommender

logger = logging.getLogger(__name__)

BookIds = Annotated[list[str], Field(max_length=1000)]


class Preferences(BaseModel):
    genres: list[str] = Field(default_factory=list, max_length=50)
    favorite_books: BookIds = Field(default_factory=list)
    languages: list[str] = Field(default_factory=list, max_length=20)


class History(BaseModel):
    book_id: str
    status: str = "to-read"


class Rating(BaseModel):
    book_id: str
    rating: float = Field(ge=0, le=5, allow_inf_nan=False)


class Feedback(BaseModel):
    liked: BookIds = Field(default_factory=list)
    disliked: BookIds = Field(default_factory=list)
    hidden: BookIds = Field(default_factory=list)


class RecommendationRequest(BaseModel):
    userId: str | None = None
    preferences: Preferences = Field(default_factory=Preferences)
    history: list[History] = Field(default_factory=list, max_length=1000)
    ratings: list[Rating] = Field(default_factory=list, max_length=1000)
    feedback: Feedback = Field(default_factory=Feedback)
    candidates: BookIds = Field(default_factory=list)
    temporary_languages: list[str] = Field(default_factory=list, max_length=20)
    browser_languages: list[str] = Field(default_factory=list, max_length=20)
    limit: int = Field(default=50, ge=1, le=200)
    # Optional web_id -> book_id_csv map from the catalog API caller (avoids
    # synchronous callback into FastAPI while a worker is blocked on /recommend).
    id_map: dict[str, str] = Field(default_factory=dict, max_length=2000)


class SessionEventIn(BaseModel):
    book_id: str = Field(max_length=32)
    event_type: Literal["weak", "medium", "strong"] = "weak"
    ts: float | None = Field(default=None, allow_inf_nan=False)  # unix seconds


class SessionRequest(BaseModel):
    """Ordered events of ONE reader, newest last; ``book_id`` is in the book_id_csv namespace."""

    events: list[SessionEventIn] = Field(default_factory=list, max_length=200)
    exclude: BookIds = Field(default_factory=list)
    limit: int = Field(default=40, ge=1, le=100)
    hist_total: int | None = Field(default=None, ge=0)  # books in the full history


class CatalogResolver:
    """Translate database books.id via the upstream catalog's goodreads_id field.

    Despite its name, goodreads_id contains book_id_csv in init_sample_data.py.
    Never assume application database IDs are edition IDs, even if both numeric.
    """

    def __init__(self, base_url: str, client: httpx.Client | None = None):
        self.client = client or httpx.Client(base_url=base_url.rstrip("/"), timeout=3.0)
        self.lock = threading.Lock()
        self.cache: dict[str, str] = {}
        self.expires = 0.0

    def resolve(self, ids: list[str]) -> dict[str, str]:
        with self.lock:
            if time.monotonic() >= self.expires:
                self.cache.clear()
                self.expires = time.monotonic() + 60.0
            missing = sorted({value for value in ids if value not in self.cache})
            # The existing backend contract accepts numeric database IDs only.
            numeric = [int(value) for value in missing if value.isdecimal()]
            if numeric:
                response = self.client.post("/api/books/batch", json={"ids": numeric})
                response.raise_for_status()
                for row in response.json():
                    if row.get("goodreads_id") is not None:
                        self.cache[str(row["id"])] = str(row["goodreads_id"])
            if len(self.cache) > 10000:
                self.cache = {value: self.cache[value] for value in ids if value in self.cache}
            return {value: self.cache[value] for value in ids if value in self.cache}

    def close(self):
        self.client.close()


def create_app(
    bundle: Path,
    catalog_url: str = "http://127.0.0.1:8000",
    api_key: str | None = None,
    *,
    engine=None,
    resolver=None,
    session_engine=None,
    session_bundle: Path | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app):
        app.state.engine = engine or DemoRecommender(
            bundle, ranker=os.getenv("ML_RANKER", "weighted")
        )
        app.state.resolver = resolver or CatalogResolver(catalog_url)
        app.state.session = session_engine
        if app.state.session is None and session_bundle is not None:
            try:
                from books_recommender.serving.session_runtime import (
                    SessionHybridRecommender,
                    bundle_ready,
                )

                if bundle_ready(session_bundle):
                    app.state.session = SessionHybridRecommender(session_bundle)
                else:
                    logger.warning(
                        "Session bundle not found at %s; /session/recommend disabled",
                        session_bundle,
                    )
            except Exception:  # never block the main recommender on the optional session model
                logger.exception("Could not load session bundle from %s", session_bundle)
        yield
        app.state.resolver.close()

    app = FastAPI(title="Readora recommender model", lifespan=lifespan)

    @app.get("/health")
    def health():
        session = app.state.session
        session_info = session.health() if hasattr(session, "health") else {"session_ready": False}
        return {
            **session_info,
            "status": "ok",
            "run_id": app.state.engine.manifest["run_id"],
            "ranking": getattr(app.state.engine, "ranker", "weighted"),
            "selected_model": app.state.engine.manifest.get("experiment_weights"),
            "catalog_items": app.state.engine.manifest.get("items"),
            "rrf_weights_selected_on": (
                SOURCE_RUN_ID if getattr(app.state.engine, "ranker", "weighted") == "rrf" else None
            ),
            "available_languages": getattr(app.state.engine, "available_languages", []),
        }

    @app.post("/recommend")
    def recommend(
        request: RecommendationRequest,
        authorization: str | None = Header(default=None),
        accept_language: str | None = Header(default=None),
    ):
        if api_key and not secrets.compare_digest(authorization or "", f"Bearer {api_key}"):
            raise HTTPException(status_code=401, detail="Invalid model API key")
        payload = request.model_dump()
        if not payload.get("browser_languages") and accept_language:
            payload["browser_languages"] = parse_accept_language(accept_language)
        provided = {str(k): str(v) for k, v in (payload.pop("id_map", None) or {}).items() if v}
        ids = list(
            dict.fromkeys(
                [
                    *payload["candidates"],
                    *payload["preferences"]["favorite_books"],
                    *[r["book_id"] for r in payload["history"]],
                    *[r["book_id"] for r in payload["ratings"]],
                    *payload["feedback"]["liked"],
                    *payload["feedback"]["disliked"],
                    *payload["feedback"]["hidden"],
                ]
            )
        )
        missing = [value for value in ids if value not in provided]
        mapping = dict(provided)
        if missing:
            try:
                mapping.update(app.state.resolver.resolve(missing))
            except (httpx.HTTPError, ValueError, KeyError, TypeError) as error:
                raise HTTPException(
                    status_code=503, detail="Catalog ID lookup unavailable"
                ) from error
        limit = int(payload.pop("limit", 50) or 50)
        started = time.monotonic()
        result = app.state.engine.recommend(payload, mapping, limit=limit)
        logger.info(
            "recommend took %.1fms books=%d",
            (time.monotonic() - started) * 1000.0,
            len(result.get("books") or []),
        )
        return result

    @app.post("/session/recommend")
    def session_recommend(
        request: SessionRequest,
        authorization: str | None = Header(default=None),
    ):
        if api_key and not secrets.compare_digest(authorization or "", f"Bearer {api_key}"):
            raise HTTPException(status_code=401, detail="Invalid model API key")
        if app.state.session is None:
            raise HTTPException(status_code=503, detail="Session model unavailable")
        return app.state.session.recommend(
            [event.model_dump() for event in request.events],
            limit=request.limit,
            exclude_book_ids=request.exclude,
            hist_total=request.hist_total,
        )

    return app


def _factory_app() -> FastAPI:
    """Import-string entrypoint so uvicorn can run multiple workers.

    Each worker re-runs this factory and loads its own bundle copy; the
    run dir travels via the environment (inherited across fork/spawn).
    """
    return create_app(
        Path(os.environ["BOOKS_RECOMMENDER_RUN_DIR"]) / "serving",
        catalog_url=os.getenv("ML_CATALOG_URL", "http://127.0.0.1:8000"),
        api_key=os.getenv("ML_API_KEY") or None,
        session_bundle=Path(os.getenv("SESSION_ASSETS_DIR", "/app/session_assets")),
    )


def serve(run_dir: Path, host: str, port: int, workers: int = 2):
    import uvicorn

    os.environ["BOOKS_RECOMMENDER_RUN_DIR"] = str(run_dir)
    if workers and workers > 1:
        uvicorn.run(
            "books_recommender.serving.api:_factory_app",
            host=host,
            port=port,
            workers=workers,
        )
        return
    app = _factory_app()
    uvicorn.run(app, host=host, port=port)
