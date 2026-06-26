"""LLM-call-level idempotency.

The single billable side-effect in the system is `llm.invoke`. Under at-least-once
delivery a step message can be redelivered (visibility-timeout expiry, a crash that
drops the message back on the queue, a duplicate enqueue). Without a guard the same
completion would be paid for twice.

`cached_invoke` keys each call by the step's logical identity (run, seq, name) and
persists the result the instant it returns, before the step row is updated. So any
redelivery, even of a step a worker left mid-flight when it crashed, reuses the stored
completion and never re-bills. The only window left is a crash during the provider
call itself (before we can persist the result).
"""
from __future__ import annotations

import hashlib
import uuid

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import llm
from .models import LLMCall


def idempotency_key(run_id: uuid.UUID | str, seq: int, name: str) -> str:
    """Deterministic key for one logical LLM call: its (run, step) identity.

    Deliberately *not* content-addressed on the payload. During crash recovery a
    step's upstream context is recomputed and can momentarily differ; binding the
    key to the logical step instead means a retry always reuses the first
    completion, which also keeps the whole replayed run internally consistent.
    """
    return hashlib.sha256(f"{run_id}:{seq}:{name}".encode()).hexdigest()


def cached_invoke(
    db: Session, run_id: uuid.UUID, seq: int, name: str, payload: dict
) -> tuple[llm.LLMResult, bool]:
    """Invoke the model at most once per idempotency key.

    Returns (result, cached) where `cached` is True if the result was served from a
    prior call instead of a fresh, billed one.
    """
    key = idempotency_key(run_id, seq, name)

    hit = db.get(LLMCall, key)
    if hit is not None:
        return _result_of(hit), True

    result = llm.invoke(name, payload)

    db.add(
        LLMCall(
            key=key,
            run_id=run_id,
            step_seq=seq,
            step_name=name,
            output=result.data,
            model=result.model,
            tokens_in=result.tokens_in,
            tokens_out=result.tokens_out,
        )
    )
    try:
        db.commit()  # persist the cache entry before the step row is updated
    except IntegrityError:
        # A concurrent worker raced us to the same key and won. Reuse its result
        # rather than double-counting; at most one wasted call in this rare race.
        db.rollback()
        hit = db.get(LLMCall, key)
        if hit is not None:
            return _result_of(hit), True
        raise
    return result, False


def _result_of(call: LLMCall) -> llm.LLMResult:
    return llm.LLMResult(
        data=call.output,
        model=call.model,
        tokens_in=call.tokens_in,
        tokens_out=call.tokens_out,
    )
