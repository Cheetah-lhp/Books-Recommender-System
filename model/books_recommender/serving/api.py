from __future__ import annotations

import json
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

from books_recommender.evaluation.session_fusion import fuse_rrf
from books_recommender.serving.runtime import DemoRecommender

logger = logging.getLogger(__name__)

BookIds = Annotated[list[str], Field(max_length=1000)]


class Preferences(BaseModel):
    genres: list[str] = Field(default_factory=list, max_length=50)
    favorite_books: BookIds = Field(default_factory=list)


class History(BaseModel):
    book_id: str
    status: str = "to-read"


class Rating(BaseModel):
    book_id: str
    rating: float = Field(ge=0, le=5, allow_inf_nan=False)


class SessionEvent(BaseModel):
    book_id: str
    event_type: Literal["weak", "strong"] = "weak"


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
    limit: int = Field(default=50, ge=1, le=200)
    # Optional web_id -> book_id_csv map from the catalog API caller (avoids
    # synchronous callback into FastAPI while a worker is blocked on /recommend).
    id_map: dict[str, str] = Field(default_factory=dict, max_length=2000)
    session_events: list[SessionEvent] = Field(default_factory=list, max_length=30)


def _load_session_gate(path: Path | None, run_id: str, bundle: Path | None) -> dict:
    if path is None or bundle is None or not path.is_file():
        return {"enabled": False, "reason": "gate or bundle missing"}
    gate = json.loads(path.read_text(encoding="utf-8"))
    manifest_path = bundle / "manifest.json"
    if not manifest_path.is_file():
        return {"enabled": False, "reason": "session manifest missing"}
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    valid = (
        gate.get("enabled") is True
        and gate.get("long_term_run_id") == run_id
        and gate.get("session_run_id") == manifest.get("run_id")
        and gate.get("session_vocab_hash") == manifest.get("vocab_hash")
        and manifest.get("book_id_namespace") == "book_id_csv"
    )
    return gate if valid else {"enabled": False, "reason": "gate or model run mismatch"}


def _fuse_live_results(
    base: dict, session: dict, engine, gate: dict, events: list[dict], limit: int,
    id_map: dict[str, str] | None = None,
):
    """Merge by work ID; Session candidates outside the serving catalog are omitted."""
    long_rows = {}
    for row in base.get("books", []):
        if not row.get("work_id"):
            continue
        work = str(row["work_id"])
        # Retrieval may return web IDs when candidates were supplied. The fused
        # response must use one namespace so the backend can hydrate every row.
        source_id = (
            (id_map or {}).get(str(row.get("id", "")))
            if base.get("id_namespace") == "web"
            else row.get("id")
        )
        if source_id is not None:
            long_rows.setdefault(work, {**row, "id": str(source_id)})
    session_rows = {}
    for row in session.get("books", []):
        position = engine.aliases.get(str(row.get("id", "")))
        if position is not None:
            work = str(engine.items[position]["work_id"])
            session_rows.setdefault(work, {**row, "work_id": work})
    blocked = []
    for event in events:
        position = engine.aliases.get(str(event["book_id"]))
        if position is not None:
            blocked.append(str(engine.items[position]["work_id"]))
    works = fuse_rrf(
        list(long_rows), list(session_rows),
        session_weight=float(gate["session_weight"]),
        rank_constant=int(gate["rank_constant"]),
        limit=limit, seen=blocked,
    )
    books = []
    for rank, work in enumerate(works, start=1):
        row = long_rows.get(work) or session_rows[work]
        books.append({
            **row,
            "score": 1.0 / rank,
            "reason": "Based on your recent reading and long-term interests."
            if work in long_rows and work in session_rows
            else row.get("reason", ""),
        })
    return {**base, "books": books, "id_namespace": "book_id_csv", "mode": "session_fusion"}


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
    session_gate_file: Path | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app):
        app.state.engine = engine or DemoRecommender(bundle)
        app.state.resolver = resolver or CatalogResolver(catalog_url)
        app.state.session_gate = _load_session_gate(
            session_gate_file, str(app.state.engine.manifest["run_id"]), session_bundle
        )
        app.state.session = None
        if app.state.session_gate.get("enabled"):
            try:
                from books_recommender.serving.session_runtime import SessionHybridRecommender

                candidate = session_engine or SessionHybridRecommender(session_bundle)
                if candidate.sasrec is None:
                    raise RuntimeError("SASRec unavailable; refusing partial Session rollout")
                app.state.session = candidate
            except Exception:
                logger.exception("Session bundle unavailable; keeping long-term recommendations")
                app.state.session_gate = {"enabled": False, "reason": "session model load failed"}
        yield
        app.state.resolver.close()

    app = FastAPI(title="Readora recommender model", lifespan=lifespan)

    @app.get("/health")
    def health():
        return {
            "status": "ok",
            "run_id": app.state.engine.manifest["run_id"],
            "session_enabled": app.state.session is not None,
            "session_gate": app.state.session_gate.get("reason", "passed"),
        }

    @app.post("/recommend")
    def recommend(request: RecommendationRequest, authorization: str | None = Header(default=None)):
        if api_key and not secrets.compare_digest(authorization or "", f"Bearer {api_key}"):
            raise HTTPException(status_code=401, detail="Invalid model API key")
        payload = request.model_dump()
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
        events = [event.model_dump() for event in request.session_events]
        payload.pop("session_events", None)
        baseline = app.state.engine.recommend(payload, mapping, limit=max(limit, 50))
        if app.state.session is None or not events:
            baseline["books"] = baseline.get("books", [])[:limit]
            return baseline
        try:
            session_result = app.state.session.recommend(events, limit=50)
            return _fuse_live_results(
                baseline, session_result, app.state.engine, app.state.session_gate,
                events, limit, mapping,
            )
        except Exception:
            logger.exception("Session inference failed; returning long-term ranking")
            baseline["books"] = baseline.get("books", [])[:limit]
            return baseline

    return app


def serve(run_dir: Path, host: str, port: int):
    import uvicorn

    app = create_app(
        run_dir / "serving",
        catalog_url=os.getenv("ML_CATALOG_URL", "http://127.0.0.1:8000"),
        api_key=os.getenv("ML_API_KEY") or None,
        session_bundle=Path(os.getenv("SESSION_ASSETS_DIR", "/app/session_assets")),
        session_gate_file=Path(
            os.getenv("SESSION_GATE_FILE", "/app/session_assets/session_gate.json")
        ),
    )
    uvicorn.run(app, host=host, port=port)
