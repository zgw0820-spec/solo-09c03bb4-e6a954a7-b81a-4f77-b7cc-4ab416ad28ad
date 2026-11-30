"""FastAPI app for the QinQ (802.1ad) drill.

Run locally:      uvicorn app.main:app --host 0.0.0.0 --port 8000
Run with Docker:   docker compose up --build
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .engine import EngineError, Switch

DEFAULT_PORTS = ["P1", "P2", "P3", "P4"]

# Retention can be configured through the environment for container runs.
DEFAULT_RETENTION = float(os.getenv("QINQ_RETENTION_SECONDS", "30"))

# Frames at least this long are eligible for the decode/assemble stage gate.
LONG_FRAME_BYTES = int(os.getenv("QINQ_LONG_FRAME_BYTES", "128"))


@asynccontextmanager
async def lifespan(_: FastAPI):
    print(
        f"[qinq] ready: ports={DEFAULT_PORTS} "
        f"default_retention={DEFAULT_RETENTION}s "
        f"long_frame_bytes={LONG_FRAME_BYTES}",
        flush=True,
    )
    yield


app = FastAPI(title="QinQ Drill", version="1.1.0", lifespan=lifespan)
engine = Switch(DEFAULT_PORTS, default_retention=DEFAULT_RETENTION,
                long_frame_bytes=LONG_FRAME_BYTES)


def _engine_error(exc: EngineError) -> HTTPException:
    return HTTPException(
        status_code=exc.status,
        detail={"code": exc.code, "message": exc.message},
    )


# --------------------------------------------------------------------- models
class BindRequest(BaseModel):
    port: str = Field(..., description="access port name, e.g. P1")
    svid: int = Field(..., ge=1, le=4094, description="outer 802.1ad S-VID")
    cvid: int = Field(..., ge=1, le=4094, description="inner 802.1Q C-VID")
    retention_seconds: Optional[float] = Field(
        None, ge=0, description="retention window for the old pair; None = switch default"
    )
    keep_old: bool = Field(
        True, description="keep the old pair in retention (False releases at once)"
    )


class FrameRequest(BaseModel):
    ingress: str = Field(..., description="'uplink' or an access port name")
    frame: str = Field(..., description="hexadecimal Ethernet frame, colon/space tolerated")


class RetentionRequest(BaseModel):
    seconds: Optional[float] = Field(None, ge=0)


class ReleaseRequest(BaseModel):
    port: str
    svid: int = Field(..., ge=1, le=4094)
    cvid: int = Field(..., ge=1, le=4094)


class ReclaimRequest(BaseModel):
    port: str
    svid: Optional[int] = Field(None, ge=1, le=4094)
    cvid: Optional[int] = Field(None, ge=1, le=4094)


class UnbindRequest(BaseModel):
    port: str
    release_retention: bool = False


class GateRequest(BaseModel):
    stage: str = Field(..., description="pipeline stage to control: 'decode' or 'assemble'")


# --------------------------------------------------------------------- routes
@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(os.path.join(os.path.dirname(__file__), "static", "index.html"))


@app.get("/api/health")
def health() -> dict:
    return {"status": "ok"}


@app.get("/api/state")
def get_state() -> dict:
    return engine.state()


@app.get("/api/events")
def get_events(limit: int = 50) -> dict:
    limit = max(1, min(limit, engine.max_events))
    return {"events": engine.recent_events(limit)}


@app.post("/api/bind")
def post_bind(req: BindRequest) -> dict:
    try:
        state = engine.bind(
            req.port,
            req.svid,
            req.cvid,
            retention=req.retention_seconds,
            keep_old=req.keep_old,
        )
    except EngineError as exc:
        raise _engine_error(exc)
    return {"ok": True, "state": state}


@app.post("/api/reclaim")
def post_reclaim(req: ReclaimRequest) -> dict:
    try:
        state = engine.reclaim(req.port, req.svid, req.cvid)
    except EngineError as exc:
        raise _engine_error(exc)
    return {"ok": True, "state": state}


@app.post("/api/release")
def post_release(req: ReleaseRequest) -> dict:
    try:
        state = engine.release_retention(req.port, req.svid, req.cvid)
    except EngineError as exc:
        raise _engine_error(exc)
    return {"ok": True, "state": state}


@app.post("/api/unbind")
def post_unbind(req: UnbindRequest) -> dict:
    try:
        state = engine.unbind(req.port, release_retention=req.release_retention)
    except EngineError as exc:
        raise _engine_error(exc)
    return {"ok": True, "state": state}


@app.post("/api/forward")
def post_forward(req: FrameRequest) -> dict:
    decision = engine.forward(req.ingress, req.frame)
    return {"ok": decision.action == "forward", "decision": decision.to_dict()}


@app.post("/api/retention")
def post_retention(req: RetentionRequest) -> dict:
    try:
        if req.seconds is None:
            state = engine.state()
        else:
            state = engine.set_default_retention(req.seconds)
    except EngineError as exc:
        raise _engine_error(exc)
    return {"ok": True, "state": state}


@app.post("/api/sweep")
def post_sweep() -> dict:
    return {"ok": True, **engine.sweep()}


# ------------------------------------------------- pipeline stage gate (debug)
# The gate parks long frames at one pipeline stage so the operator can verify
# that short frames and rebinds still complete while the long frame is held.
@app.get("/api/debug/gate")
def get_gate() -> dict:
    return {"ok": True, "gate": engine.gate_status()}


@app.post("/api/debug/gate/pause")
def post_gate_pause(req: GateRequest) -> dict:
    try:
        status = engine.pause_stage(req.stage)
    except EngineError as exc:
        raise _engine_error(exc)
    return {"ok": True, "gate": status}


@app.post("/api/debug/gate/resume")
def post_gate_resume(req: GateRequest) -> dict:
    try:
        status = engine.resume_stage(req.stage)
    except EngineError as exc:
        raise _engine_error(exc)
    return {"ok": True, "gate": status}


@app.post("/api/reset")
def post_reset() -> dict:
    engine.__init__(DEFAULT_PORTS, default_retention=engine.default_retention,
                    long_frame_bytes=engine.long_frame_bytes)
    return {"ok": True, "state": engine.state()}


# Static assets (kept last so /api routes win).
app.mount(
    "/static",
    StaticFiles(directory=os.path.join(os.path.dirname(__file__), "static")),
    name="static",
)
