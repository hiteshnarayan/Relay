"""LLM boundary for each workflow step.

`invoke(step, payload)` is the single billable side-effect in the system. It returns
a structured result plus token usage so steps stay observable. Two backends:

  * mock - deterministic, free, used by tests/CI (LLM_MODE=mock, the default).
  * live - external LLM provider (Claude, OpenAI, Gemini, …); JSON-mode prompting.
    Currently wired to Anthropic/Claude (LLM_MODE=live).

This call is the only billable side-effect, so it is wrapped in an idempotency
guard (relay.idempotency.cached_invoke) keyed by the step's logical identity. A
redelivered or retried step reuses the stored completion and never pays twice.
"""
import json
import re
import time
from dataclasses import dataclass, field

from .config import get_settings

_settings = get_settings()

# Naive keyword signals. Good enough for a deterministic benchmark workload.
_CATEGORY_KEYWORDS = {
    "billing": ["refund", "charge", "invoice", "payment", "billed", "subscription", "overcharge"],
    "bug": ["error", "crash", "broken", "doesn't work", "does not work", "bug", "fails", "exception"],
    "feature": ["add", "would love", "feature", "request", "suggestion", "wish", "could you"],
    "spam": ["buy now", "free money", "click here", "winner", "congratulations you won"],
}

# Promises a support reply must never make (validated in the final step).
_FORBIDDEN_PATTERNS = [
    r"refund within 24 hours",
    r"guarantee",
    r"immediately refund",
]


@dataclass
class LLMResult:
    data: dict
    model: str
    tokens_in: int = 0
    tokens_out: int = 0
    raw: str | None = field(default=None, repr=False)


def invoke(step: str, payload: dict) -> LLMResult:
    if _settings.llm_mode == "live":
        return _live(step, payload)
    return _mock(step, payload)


# --------------------------------------------------------------------------- mock


def _mock(step: str, payload: dict) -> LLMResult:
    fn = {
        "parse": _mock_parse,
        "classify": _mock_classify,
        "summarize": _mock_summarize,
        "validate": _mock_validate,
    }.get(step)
    if fn is None:
        raise ValueError(f"unknown step: {step}")
    if _settings.llm_mock_latency_ms:
        # Synthetic latency so benchmarks reflect real LLM round-trips, not just the
        # microseconds of local mock compute. Labeled synthetic wherever reported.
        time.sleep(_settings.llm_mock_latency_ms / 1000.0)
    data = fn(payload)
    text = json.dumps(data)
    # Cheap deterministic token proxy so metrics are non-zero and stable.
    return LLMResult(
        data=data,
        model="mock",
        tokens_in=len(json.dumps(payload)) // 4,
        tokens_out=len(text) // 4,
        raw=text,
    )


def _mock_parse(payload: dict) -> dict:
    ticket = payload["input"]
    message = ticket.get("message", "")
    order = re.search(r"(?:order\s*#?|#)\s*([A-Z0-9]{4,})\b", message, re.IGNORECASE)
    return {
        "subject": ticket.get("subject") or message[:60].strip(),
        "customer_id": ticket.get("customer_id"),
        "body_chars": len(message),
        "order_id": order.group(1) if order else None,
        "language": "en",
    }


def _mock_classify(payload: dict) -> dict:
    message = payload["input"].get("message", "").lower()
    scores = {
        cat: sum(kw in message for kw in kws) for cat, kws in _CATEGORY_KEYWORDS.items()
    }
    best = max(scores, key=scores.get)
    hits = scores[best]
    if hits == 0:
        return {"category": "feature", "confidence": 0.3, "signals": {}}
    confidence = min(0.5 + 0.2 * hits, 0.95)
    return {"category": best, "confidence": round(confidence, 2), "signals": scores}


def _mock_summarize(payload: dict) -> dict:
    message = payload["input"].get("message", "")
    category = payload["classify"]["category"]
    summary = f"[{category}] {message[:120].strip()}"
    # Intentionally tempt the validation gate on billing/refund tickets so the
    # policy check has something real to catch in demos.
    if category == "billing" and "refund" in message.lower():
        draft = "Thanks for reaching out, we will process your refund within 24 hours."
    else:
        draft = "Thanks for reaching out. A support agent will follow up shortly."
    return {"summary": summary, "draft_reply": draft}


def _mock_validate(payload: dict) -> dict:
    draft = payload["summarize"]["draft_reply"].lower()
    violations = [p for p in _FORBIDDEN_PATTERNS if re.search(p, draft)]
    return {"policy_ok": not violations, "violations": violations}


# --------------------------------------------------------------------------- live

_SYSTEM = {
    "parse": "Extract structured fields from a support message. Reply with JSON: "
    '{"subject":str,"customer_id":str|null,"body_chars":int,"order_id":str|null,"language":str}.',
    "classify": "Classify the support ticket as one of billing|bug|feature|spam. "
    'Reply with JSON: {"category":str,"confidence":float,"signals":object}.',
    "summarize": "Write an internal summary and a customer draft reply. Never promise "
    "refunds within a fixed time or use the word guarantee. "
    'Reply with JSON: {"summary":str,"draft_reply":str}.',
    "validate": "Check the draft reply for forbidden promises (timed refunds, guarantees). "
    'Reply with JSON: {"policy_ok":bool,"violations":[str]}.',
}


def _live(step: str, payload: dict) -> LLMResult:
    import anthropic  # lazy import; live mode currently uses the Claude SDK

    system = _SYSTEM.get(step)
    if system is None:
        raise ValueError(f"unknown step: {step}")

    client = anthropic.Anthropic()
    resp = client.messages.create(
        model=_settings.llm_model,
        max_tokens=_settings.llm_max_tokens,
        system=system + " Output ONLY the JSON object, no prose.",
        messages=[{"role": "user", "content": json.dumps(payload)}],
    )
    text = "".join(b.text for b in resp.content if b.type == "text")
    return LLMResult(
        data=_extract_json(text),
        model=resp.model,
        tokens_in=resp.usage.input_tokens,
        tokens_out=resp.usage.output_tokens,
        raw=text,
    )


def _extract_json(text: str) -> dict:
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        raise ValueError(f"no JSON object in model output: {text[:200]!r}")
    return json.loads(match.group(0))
