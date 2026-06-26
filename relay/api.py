"""Control plane: accept jobs, expose durable run/step state.

POST /runs persists the run and enqueues its first step, returning 202 Accepted
immediately; an async worker (relay.worker) drives the steps and the read endpoints
below are polled for progress. In memory queue mode the API can host an in-process
worker thread (INLINE_WORKER=1) so a single `uvicorn` is self-contained.
"""
import threading
import uuid
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import schemas
from .config import get_settings
from .db import get_db, init_db
from .models import Run
from .worker import enqueue_step, run_forever


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    stop = threading.Event()
    worker_thread: threading.Thread | None = None
    if get_settings().inline_worker:
        worker_thread = threading.Thread(
            target=run_forever, kwargs={"stop": stop}, daemon=True
        )
        worker_thread.start()
    try:
        yield
    finally:
        stop.set()
        if worker_thread is not None:
            worker_thread.join(timeout=5)


app = FastAPI(
    title="Relay",
    version="0.1.0",
    summary="Durable async execution engine for multi-step LLM workflows.",
    lifespan=lifespan,
)


@app.get("/healthz", tags=["meta"])
def healthz() -> dict:
    return {"status": "ok"}


@app.post(
    "/runs",
    response_model=schemas.RunResponse,
    status_code=202,
    tags=["runs"],
)
def create_run(req: schemas.CreateRunRequest, db: Session = Depends(get_db)):
    """Accept a run, enqueue its first step, and return 202 immediately.

    The run starts as `pending`; poll GET /runs/{id} for per-step progress as the
    worker advances it.
    """
    run = Run(workload=req.workload, input=req.input.model_dump())
    db.add(run)
    db.commit()
    db.refresh(run)

    enqueue_step(run.id, 0)  # async: a worker picks up step 0 and chains the rest

    return run


@app.get("/runs", response_model=list[schemas.RunSummary], tags=["runs"])
def list_runs(
    db: Session = Depends(get_db),
    limit: int = Query(50, ge=1, le=200),
):
    stmt = select(Run).order_by(Run.created_at.desc()).limit(limit)
    return list(db.execute(stmt).scalars())


@app.get("/runs/{run_id}", response_model=schemas.RunResponse, tags=["runs"])
def get_run(run_id: uuid.UUID, db: Session = Depends(get_db)):
    run = db.get(Run, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="run not found")
    return run
