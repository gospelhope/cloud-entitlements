"""Tenant-scoped HTTP API. Run with uvicorn app.main:create_app --factory."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from app.entitlements import Conflict, Entitlements

STATIC = Path(__file__).parent / "static"
Feature = Literal["api_requests", "export_rows"]
Units = Annotated[int, Field(strict=True, ge=1, le=1_000_000)]
EventKey = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")]
bearer = HTTPBearer(auto_error=False)


class Check(BaseModel):
    model_config = ConfigDict(extra="forbid")
    feature: Feature
    units: Units = 1


class UsageEvent(Check):
    event_key: EventKey


def create_app(database: str | Path | None = None, *, store: Entitlements | None = None) -> FastAPI:
    service = store if store is not None else Entitlements(database or os.getenv("ENTITLEMENTS_DB", "entitlements.db"))
    app = FastAPI(title="Cloud Entitlements", version="0.1.0")
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    def tenant(auth: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]) -> str:
        if auth and len(auth.credentials) <= 256:
            identity = service.authenticate(auth.credentials)
            if identity:
                return identity
        raise HTTPException(status_code=401, detail="valid tenant API key required",
                            headers={"WWW-Authenticate": "Bearer"})

    # Use explicit Depends declarations: tenant() is scoped to this app instance.
    @app.middleware("http")
    async def no_cache(request: Request, call_next):
        response = await call_next(request)
        if request.url.path.startswith("/v1/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/", include_in_schema=False)
    def dashboard():
        return FileResponse(STATIC / "index.html")

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get("/v1/features")
    def features(identity: str = Depends(tenant)):
        return service.snapshot(identity)

    @app.get("/v1/usage")
    def usage(identity: str = Depends(tenant)):
        return service.snapshot(identity)

    @app.post("/v1/entitlements/check")
    def check(body: Check, identity: str = Depends(tenant)):
        return service.check(identity, body.feature, body.units)

    @app.post("/v1/usage/events", responses={403: {"description": "Feature disabled"},
              409: {"description": "Event key conflict"}, 429: {"description": "Quota exceeded"}})
    def consume(body: UsageEvent, identity: str = Depends(tenant)):
        try:
            status, result = service.consume(identity, body.event_key, body.feature, body.units)
        except Conflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return JSONResponse(status_code=status, content=result)

    @app.get("/v1/audit")
    def audit(limit: Annotated[int, Query(ge=1, le=100)] = 25, identity: str = Depends(tenant)):
        return {"events": service.audit(identity, limit)}

    return app
