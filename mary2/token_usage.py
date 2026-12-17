"""Passive per-request OpenRouter accounting; never calls an LLM or persists prompts."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from functools import lru_cache
import os
import subprocess
from typing import Callable
from uuid import uuid4

_CONTEXT: ContextVar[dict] = ContextVar("mary_token_context", default={})
_SINK: ContextVar[Callable[[dict], None] | None] = ContextVar("mary_token_sink", default=None)


_BUDGET: ContextVar[dict | None] = ContextVar("mary_token_budget", default=None)
MAX_INTERACTION_TOKENS = 30000


def _new_budget():
    return {"used": 0, "estimated": 0, "limit": int(os.getenv("MAX_INTERACTION_TOKENS", MAX_INTERACTION_TOKENS))}


@contextmanager
def interaction_budget():
    """Reuse the surrounding turn budget or create a scoped Telegram budget."""
    token = _BUDGET.set(_BUDGET.get() or _new_budget())
    try:
        yield
    finally:
        _BUDGET.reset(token)


def budget_status():
    return dict(_BUDGET.get() or {})


def request_estimate(messages, max_tokens):
    prompt_bytes = sum(len(str(message.get("content", "")).encode("utf-8")) + 16 for message in messages)
    return (prompt_bytes + 3) // 4 + int(max_tokens)


def can_request(estimate):
    budget = _BUDGET.get()
    return budget is None or budget["used"] + budget["estimated"] + estimate <= budget["limit"]


def account_request(event, estimate):
    budget = _BUDGET.get()
    if budget is None:
        return
    total = event["total_tokens"]
    if not isinstance(total, int):
        prompt, completion = event["prompt_tokens"], event["completion_tokens"]
        if isinstance(prompt, int) and isinstance(completion, int):
            total = prompt + completion
    if isinstance(total, int):
        budget["used"] += total
    else:
        budget["estimated"] += estimate



@lru_cache(maxsize=1)
def _app_commit() -> str:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=Path(__file__).resolve().parents[1], stderr=subprocess.DEVNULL,
            timeout=2, text=True,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def begin_turn(*, sink: Callable[[dict], None], run_id: str, seq: int,
               chapter_id: str, line_order: int = 0, guard: bool = False) -> None:
    """Enable collection for this Streamlit script run, including early input routing."""
    _CONTEXT.set({
        "run_id": str(run_id or ""), "seq": int(seq or 0),
        "chapter_id": str(chapter_id or ""), "line_order": int(line_order or 0),
    })
    _SINK.set(sink)
    _BUDGET.set(_new_budget() if guard else None)


def update_line_order(order: int) -> None:
    context = _CONTEXT.get()
    if context:
        _CONTEXT.set({**context, "line_order": int(order or 0)})


def classify_call(filename: str, *, call_type: str = "") -> str:
    if call_type:
        return call_type
    stem = Path(filename).stem
    return {
        "input_router": "INPUT_ROUTER",
        "user_understanding_audit": "USER_UNDERSTANDING",
        "direct_semantic_director": "SEMANTIC_DIRECTOR",
        "conversation_state": "CONVERSATION_STATE",
        "director": "SCENE_DIRECTOR",
        "episodic_memory_shadow": "EPISODIC_MEMORY",
    }.get(stem, "REDACTOR" if stem == "app" else stem.upper())


def _visible_text(message: dict) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for item in content:
            if not isinstance(item, dict):
                continue
            text = item.get("text")
            if isinstance(text, str):
                parts.append(text)
        return "".join(parts).strip()
    return ""


def _reasoning_exhausted(choice: dict, data: dict, budget: int) -> bool:
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    details = usage.get("completion_tokens_details")
    details = details if isinstance(details, dict) else {}
    try:
        output = int(usage.get("completion_tokens") or 0)
        reasoning = int(details.get("reasoning_tokens") or 0)
    except (TypeError, ValueError):
        return False
    # A provider can report a few extra tokens. Require a positive signal of
    # thinking plus a near-zero visible answer; do not classify generic errors.
    return (
        choice.get("finish_reason") == "length"
        and reasoning > 0
        and output >= max(1, budget - 16)
        and output - reasoning <= 32
    )


def _response_diagnostics(data, status, budget, reasoning_tokens):
    choices = data.get("choices")
    first = choices[0] if isinstance(choices, list) and choices else None
    choice = first if isinstance(first, dict) else {}
    message = choice.get("message")
    msg = message if isinstance(message, dict) else {}
    raw = msg.get("content")
    visible = _visible_text(msg)
    if "content" not in msg:
        kind = "missing"
    elif raw is None:
        kind = "null"
    elif isinstance(raw, list):
        kind = "list"
    elif isinstance(raw, str):
        kind = "text" if visible else "empty"
    else:
        kind = "other"

    refusal = msg.get("refusal")
    notice = refusal.strip() if isinstance(refusal, str) else ""
    refused = bool(notice if isinstance(refusal, str) else refusal)
    finish = choice.get("finish_reason")
    native = choice.get("native_finish_reason")
    try:
        counted = int(reasoning_tokens or 0) > 0
    except (TypeError, ValueError, OverflowError):
        counted = False
    has_reasoning = counted or any(msg.get(k) for k in ("reasoning", "reasoning_details", "reasoning_content"))
    if status == "BUDGET_BLOCKED":
        category = status
    elif finish == "content_filter" or native == "content_filter":
        category = "CONTENT_FILTER"
    elif refused:
        category = "STRUCTURED_REFUSAL"
    elif status in ("ERROR", "HTTP_ERROR") or finish == "error" or not choice:
        category = "PROVIDER_ERROR"
    elif finish == "length":
        if visible:
            category = "TRUNCATED"
        elif isinstance(budget, int) and _reasoning_exhausted(choice, data, budget):
            category = "REASONING_EXHAUSTED"
        else:
            category = "EMPTY_LENGTH"
    elif visible and status == "SUCCESS":
        category = "SUCCESS"
    elif finish == "stop" and not visible:
        category = "EMPTY_STOP"
    else:
        category = "EMPTY_OTHER" if not visible else "INCOMPLETE_RESPONSE"
    return {
        "native_finish_reason": native[:100] if isinstance(native, str) else "",
        "refusal_detected": refused if choice else "",
        "refusal_message": notice[:500],
        "content_type": kind,
        "content_length": len(visible) if "content" in msg else "",
        "reasoning_present": has_reasoning if choice else "",
        "failure_category": category,
    }


def make_usage_event(*, model: str, call_type: str, attempt: int,
                     duration_ms: float, status: str, http_status: int | None,
                     request_messages: list[dict], response: dict | None,
                     error_code: str = "", request_config: dict | None = None, retry_strategy: str = "") -> dict:
    """Return numeric provider data when present, blanks otherwise (never guessed)."""
    data = response if isinstance(response, dict) else {}
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    prompt_details = usage.get("prompt_tokens_details") or {}
    completion_details = usage.get("completion_tokens_details") or {}
    prompt_details = prompt_details if isinstance(prompt_details, dict) else {}
    completion_details = completion_details if isinstance(completion_details, dict) else {}
    context = _CONTEXT.get()
    config = request_config if isinstance(request_config, dict) else {}
    reasoning = config.get("reasoning")
    provider = config.get("provider") if isinstance(config.get("provider"), dict) else {}
    return {
        "event_id": uuid4().hex,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "run_id": context.get("run_id", ""),
        "seq": context.get("seq", 0),
        "chapter_id": context.get("chapter_id", ""),
        "line_order": context.get("line_order", 0),
        "call_type": call_type,
        "model": str(data.get("model") or model),
        "attempt": int(attempt),
        "status": status,
        "http_status": http_status if http_status is not None else "",
        "prompt_tokens": usage.get("prompt_tokens", ""),
        "completion_tokens": usage.get("completion_tokens", ""),
        "total_tokens": usage.get("total_tokens", ""),
        "reasoning_tokens": completion_details.get("reasoning_tokens", ""),
        "cached_tokens": prompt_details.get("cached_tokens", ""),
        "cost_usd": usage.get("cost", ""),
        "duration_ms": round(duration_ms, 1),
        "request_chars": sum(len(str(msg.get("content") or "")) for msg in request_messages if isinstance(msg, dict)),
        "error_code": str(error_code or "")[:100],
        "finish_reason": (data.get("choices") or [{}])[0].get("finish_reason", "")
            if isinstance(data.get("choices"), list) and data.get("choices")
            and isinstance(data["choices"][0], dict) else "",
        "max_tokens": config.get("max_tokens", ""),
        "reasoning_config": str(reasoning)[:100] if reasoning is not None else "",
        "provider_preference": (
            ",".join(provider.get("order", []))
            or ("exclude:" + ",".join(provider["ignore"]) if provider.get("ignore") else "")
        ),
        "provider_actual": str(data.get("provider") or ""),
        "generation_id": str(data.get("id") or ""),
        "app_commit": _app_commit(),
        **_response_diagnostics(data, status, config.get("max_tokens"), completion_details.get("reasoning_tokens")),
        "retry_strategy": retry_strategy or ("INITIAL" if attempt == 1 else "REPEAT"),
    }


@contextmanager
def private_call():
    """Keep budget checks, but do not forward cellular requests to audit sinks."""
    token = _SINK.set(None)
    try:
        yield
    finally:
        _SINK.reset(token)


def record(event: dict) -> None:
    """Accounting must never interfere with a successful narrative response."""
    sink = _SINK.get()
    if sink is not None:
        try:
            sink(event)
        except Exception:
            pass
